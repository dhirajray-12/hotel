"""Run a hotel day with Python's standard library."""

import argparse
import getpass
import json
import os
import re
import sys
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from hotel_policy import ROOMS, classify, notice_plan, reply_text, room_rank


BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
OPEN = 6 * 60
CLOSE = 22 * 60


def minute(value):
    if isinstance(value, (int, float)) and 0 <= value <= 24 * 60:
        return int(value)
    match = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?\s*(am|pm)?",
                      str(value), re.I)
    if not match:
        return None
    hour = int(match[1])
    if match[3]:
        hour = hour % 12 + (12 if match[3].lower() == "pm" else 0)
    return hour * 60 + int(match[2])


def status_name(value):
    return str(value or "").lower().replace("-", "_").replace(" ", "_")


STATUS_FIELDS = ("status", "state", "day_status", "phase")
FINISHED_FIELDS = ("finished", "day_finished", "is_finished", "is_day_finished",
                   "ended", "day_ended", "complete", "is_complete")
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
NOTICE_NUMBER = r"(\d+|" + "|".join(NUMBER_WORDS) + r")"


def notice_duration(count, unit):
    amount = int(count) if count.isdecimal() else NUMBER_WORDS[count]
    return amount * (60 if unit.startswith("hour") else 1)


def describe_notice(message, when, deadline=None):
    plan = notice_plan(message)
    clock = r"(\d{1,2}:\d{2}(?:\s*[ap]m)?)"
    absolute = re.search(
        rf"\b(?:by|before|deadline(?:\s+(?:is|at))?)\b[:\s]*{clock}", message, re.I
    )
    if absolute is None and re.search(r"\bmust\b[^.!?]*\b(?:empty|clean|closed)\b", message, re.I):
        absolute = re.search(rf"\bat\s+{clock}", message, re.I)
    relative = re.search(
        rf"\b(?:within(?: the next)?|in the next)\s+{NOTICE_NUMBER}\s+(?:hotel\s+)?(minutes?|hours?)\b",
        message.lower(),
    )
    if deadline is None and absolute:
        deadline = minute(absolute[1])
    if deadline is None and relative:
        deadline = when + notice_duration(*relative.groups())
    until = re.search(rf"\buntil\s+{clock}", message, re.I)
    hold = re.search(
        rf"\b(?:stay|remain)\b[^.!?]{{0,45}}?\bfor\s+{NOTICE_NUMBER}\s+(?:hotel\s+)?(minutes?|hours?)\b",
        message.lower(),
    )
    if until:
        plan["until"] = minute(until[1])
    elif deadline is not None and hold:
        plan["until"] = deadline + notice_duration(*hold.groups())
    return plan, deadline


def day_finished(status):
    return any(response_field(status, key) is True for key in FINISHED_FIELDS) or any(
        status_name(response_field(status, key)) in
        {"finished", "complete", "completed", "ended", "day_finished", "day_ended"}
        for key in STATUS_FIELDS
    )


def occupied(room):
    return room.get("occupied_by") not in (None, "", False)


def response_field(answer, key):
    if key in answer:
        return answer[key]
    data = answer.get("data")
    return data.get(key) if isinstance(data, dict) else None


class APIError(Exception):
    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__(f"HTTP {code}" if code else "connection or response error")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HotelAPI:
    def __init__(self, key):
        self.key = key
        self.now = OPEN
        self.last_request = 0.0
        self.opener = build_opener(NoRedirect())

    def request(self, path, body=None):
        encoded = None if body is None else json.dumps(body).encode("utf-8")
        request = Request(
            BASE_URL + path, data=encoded,
            headers={"Authorization": f"Bearer {self.key}", "Accept": "application/json",
                     "Content-Type": "application/json"},
        )
        for attempt in range(2):
            time.sleep(max(0, 0.22 - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            try:
                with self.opener.open(request, timeout=4) as response:
                    answer = json.load(response)
                if not isinstance(answer, dict):
                    raise APIError(None)
                observed = minute(response_field(answer, "hotel_time"))
                if observed is not None:
                    self.now = max(self.now, observed)
                return answer
            except HTTPError as error:
                try:
                    detail = error.read(4096).decode("utf-8", errors="replace")
                except (HTTPException, OSError):
                    detail = ""
                finally:
                    error.close()
                if error.code == 429 and attempt == 0:
                    try:
                        delay = float(error.headers.get("Retry-After", "1"))
                    except ValueError:
                        delay = 1
                    time.sleep(max(0.22, min(delay, 4)))
                    continue
                if body is None and error.code in {502, 503, 504} and attempt == 0:
                    continue
                raise APIError(error.code, detail) from None
            except (HTTPException, URLError, OSError, ValueError):
                if body is None and attempt == 0:
                    continue
                raise APIError(None) from None


def empty_state():
    return {
        "cursor": 0, "report": {}, "overrides": {}, "waiting": {}, "messages": {},
        "replied": [], "dirty": {}, "cleaning": {}, "repairs": {},
        "repair_queue": {}, "repair_uncertain": [], "assignment_uncertain": {},
        "notices": {}, "commands": [],
        "finished": False,
    }


def match_rooms(choices):
    """Find a maximum matching, minimizing room preferences among feasible assignments."""
    guest_rooms = {}
    room_guests = {}
    rooms = sorted({room for candidates in choices.values() for room in candidates})
    for _ in range(min(len(choices), len(rooms))):
        guest_distances = {
            guest: index * 10_000 for index, guest in enumerate(choices)
            if guest not in guest_rooms
        }
        room_distances = {}
        predecessors = {}
        # Traverse unused guest-to-room edges at their cost and existing matches
        # in reverse at negative cost. A free room ends an augmenting path.
        for _ in range(len(guest_rooms) + 1):
            changed = False
            for guest, candidates in choices.items():
                if guest not in guest_distances:
                    continue
                for room, cost in candidates.items():
                    if guest_rooms.get(guest) == room:
                        continue
                    distance = guest_distances[guest] + cost
                    if distance < room_distances.get(room, float("inf")):
                        room_distances[room] = distance
                        predecessors[room] = guest
                        changed = True
            if not changed:
                break
            for room, guest in room_guests.items():
                if room in room_distances:
                    distance = room_distances[room] - choices[guest][room]
                    if distance < guest_distances.get(guest, float("inf")):
                        guest_distances[guest] = distance
        reachable = [room for room in rooms if room in room_distances and room not in room_guests]
        if not reachable:
            break
        room = min(reachable, key=room_distances.get)
        while room is not None:
            guest = predecessors[room]
            previous = guest_rooms.get(guest)
            guest_rooms[guest] = room
            room_guests[room] = guest
            room = previous
    return guest_rooms


class Runner:
    def __init__(self, api, state_path=None, control_path=None, logger=print):
        self.api = api
        self.state_path = state_path
        self.control_path = control_path
        self.logger = logger
        self.state = empty_state()
        self.saved_snapshot = None
        if state_path and state_path.exists():
            self.saved_snapshot = state_path.read_text(encoding="utf-8")
            self.state.update(json.loads(self.saved_snapshot))
        self.bookings = self.state["report"]
        self.rooms = {}
        self.control = {}
        self.control_stamp = None
        self.blocked = set()
        self.evacuate = set()
        self.destinations = {}
        self.clean_orders = {}
        self.repair_orders = {}
        self.no_clean = set()
        self.no_repair = set()
        self.next_report = -1000
        self.retry_at = {}
        self.report_urgent = False

    def log(self, message):
        self.logger(f"{self.now // 60:02}:{self.now % 60:02} {message}")

    @property
    def now(self):
        return self.api.now

    def save(self):
        if self.state_path:
            temporary = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            snapshot = json.dumps(self.state, ensure_ascii=False)
            if snapshot == self.saved_snapshot:
                return
            for attempt in range(10):
                try:
                    temporary.write_text(snapshot, encoding="utf-8")
                    temporary.replace(self.state_path)
                    self.saved_snapshot = snapshot
                    return
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.05 * (attempt + 1))

    def booking(self, booking_id):
        return self.bookings.get(booking_id, {}) | self.state["overrides"].get(booking_id, {})

    def booking_list(self):
        occupied_rooms = {
            str(room["occupied_by"]): room["room"] for room in self.rooms.values() if occupied(room)
        }
        return [
            self.booking(booking_id) | {"booking_id": booking_id, "room": occupied_rooms.get(booking_id)}
            for booking_id in self.bookings.keys() | self.state["overrides"].keys()
        ]

    def record_booking(self, booking_id, fields):
        self.state["overrides"].setdefault(booking_id, {}).update(fields)

    def read_report(self):
        answer = self.api.request("/bookings")
        rows = response_field(answer, "bookings")
        if not isinstance(rows, list):
            raise APIError(None)
        rows = list(rows)
        start = response_field(answer, "page")
        pages = response_field(answer, "pages")
        report_time = response_field(answer, "report_time")
        if type(start) is int and type(pages) is int:
            last = pages - 1 if start == 0 else pages
            for page in range(start + 1, last + 1):
                result = self.api.request("/bookings?" + urlencode({"page": page}))
                batch = response_field(result, "bookings")
                if (not isinstance(batch, list) or response_field(result, "page") != page
                        or response_field(result, "report_time") != report_time):
                    raise APIError(None)
                rows.extend(batch)
        self.bookings = {
            str(row["booking_id"]): row for row in rows if row.get("booking_id") is not None
        }
        self.state["report"] = self.bookings
        report_minute = minute(report_time)
        self.next_report = max(self.now + 8, report_minute + 60) if report_minute is not None else self.now + 8
        self.report_urgent = False

    def read_events(self):
        while True:
            cursor = self.state["cursor"]
            answer = self.api.request("/events?" + urlencode({"after": cursor}))
            events = response_field(answer, "events")
            if not isinstance(events, list):
                raise APIError(None)
            next_cursor = response_field(answer, "next")
            for event in events:
                self.apply_event(event)
            if next_cursor is not None:
                self.state["cursor"] = next_cursor
            elif events and events[-1].get("event_id") is not None:
                self.state["cursor"] = events[-1]["event_id"]
            if events or self.state["cursor"] != cursor:
                self.save()
            if len(events) < 50 or self.state["cursor"] == cursor:
                break

    def apply_event(self, event):
        kind = event.get("type")
        data = event.get("data") or {}
        if not isinstance(data, dict):
            return
        when = minute(event.get("occurred_at"))
        if when is None:
            when = self.now
        booking_data = data.get("booking")
        fields = data | booking_data if isinstance(booking_data, dict) else data
        original_id = fields.get("booking_id")
        booking_id = str(original_id) if original_id is not None else None
        if booking_id is not None:
            self.record_booking(booking_id, {"booking_id": original_id})
        room = fields.get("room")
        room = str(room) if room is not None else None

        if kind in {"booking.created", "booking.changed"} and booking_id is not None:
            changes = fields.get("changes", fields.get("changed"))
            if isinstance(changes, dict):
                changes = {
                    key: value.get("new", value.get("to", value.get("new_value", value)))
                    if isinstance(value, dict) else value
                    for key, value in changes.items()
                }
            elif isinstance(changes, list):
                changes = {
                    change["field"]: change.get("new_value", change.get("value", change.get("new")))
                    for change in changes if isinstance(change, dict) and "field" in change
                }
            else:
                changes = {}
            if fields.get("field") and any(key in fields for key in ("new_value", "value", "new")):
                changes[fields["field"]] = fields.get("new_value", fields.get("value", fields.get("new")))
            update = {
                key: value for key, value in (fields | changes).items()
                if key in {"guest", "room_type", "children", "step_free", "nights", "status",
                           "room", "comment", "arrival_time", "checkout_due"}
            }
            self.record_booking(booking_id, update)
            if status_name(update.get("status")) in {"cancelled", "canceled", "checked_out", "no_show"}:
                self.state["waiting"].pop(booking_id, None)
        elif kind == "booking.cancelled" and booking_id is not None:
            self.record_booking(booking_id, {"status": "cancelled", "room": None})
            self.state["waiting"].pop(booking_id, None)
        elif kind == "guest.arrived" and booking_id is not None:
            self.record_booking(booking_id, {"status": "arrived"})
            self.state["waiting"].setdefault(booking_id, when)
            self.report_urgent |= not bool(self.booking(booking_id).get("room_type"))
        elif kind == "guest.checked_out" and booking_id is not None:
            old_room = room or self.booking(booking_id).get("room")
            self.record_booking(booking_id, {"status": "checked_out", "room": None})
            self.state["waiting"].pop(booking_id, None)
            if old_room is not None:
                self.state["dirty"][str(old_room)] = when
        elif kind == "message.received" and data.get("message_id") is not None:
            message_id = str(data["message_id"])
            if message_id not in self.state["replied"]:
                self.state["messages"].setdefault(message_id, {
                    "id": data["message_id"], "booking_id": booking_id,
                    "text": str(data.get("text") or ""), "time": when,
                })
        elif kind == "cleaning.finished" and room:
            self.state["cleaning"].pop(room, None)
            self.state["dirty"].pop(room, None)
        elif kind == "repair.finished" and room:
            self.state["repairs"].pop(room, None)
            if room in self.state["repair_uncertain"]:
                self.state["repair_uncertain"].remove(room)
            for message_id, job in list(self.state["repair_queue"].items()):
                if job["room"] == room and job["time"] <= when:
                    self.mark_repaired(message_id)
            for notice in self.state["notices"].values():
                key = f"repair:{room}"
                if room in self.room_ids(notice["plan"].get("repair", [])) and key not in notice["done"]:
                    notice["done"].append(key)
        elif kind == "notice" and data.get("text"):
            notice_id = str(event.get("event_id", when))
            if notice_id not in self.state["notices"]:
                message = str(data["text"])
                plan, deadline = describe_notice(message, when, minute(data.get("deadline")))
                deadline_text = f" Deadline {deadline // 60:02}:{deadline % 60:02}." if deadline is not None else ""
                self.state["notices"][notice_id] = {
                    "text": message, "time": when, "deadline": deadline, "plan": plan, "done": [],
                }
                self.log(f"NOTICE {notice_id} {message}")
                self.log(f"Notice {notice_id} automatic plan {json.dumps(plan)}.{deadline_text} "
                         "Review the notice and use the control file for additional instructions.")

    def read_rooms(self):
        result = response_field(self.api.request("/rooms"), "rooms")
        if not isinstance(result, list):
            raise APIError(None)
        self.rooms = {str(room["room"]): room for room in result}
        for booking_id, attempt in list(self.state["assignment_uncertain"].items()):
            confirmed = self.current_room(booking_id) == attempt["room"]
            if confirmed:
                self.record_booking(booking_id, {"room": int(attempt["room"]), "status": "checked_in"})
                self.log(f"Confirmed assignment of booking {booking_id} to room {attempt['room']}")
            if confirmed or self.now >= attempt["retry_at"]:
                self.state["assignment_uncertain"].pop(booking_id)
        for room_id, room in self.rooms.items():
            if occupied(room):
                booking_id = str(room["occupied_by"])
                self.state["waiting"].pop(booking_id, None)
                continue
            if room.get("clean") is True and not room.get("cleaner_inside"):
                self.state["dirty"].pop(room_id, None)
                self.state["cleaning"].pop(room_id, None)
            elif room.get("clean") is False:
                self.state["dirty"].setdefault(room_id, self.now)
        for room_id, finish in list(self.state["repairs"].items()):
            if self.now >= finish:
                self.state["repairs"].pop(room_id)
                if room_id in self.state["repair_uncertain"]:
                    self.state["repair_uncertain"].remove(room_id)

    def read_control(self):
        if not self.control_path:
            return
        try:
            stat = self.control_path.stat()
        except FileNotFoundError:
            self.control = {}
            self.control_stamp = None
            return
        stamp = (stat.st_mtime_ns, stat.st_size)
        if stamp == self.control_stamp:
            return
        self.control_stamp = stamp
        try:
            control = json.loads(self.control_path.read_text(encoding="utf-8-sig"))
            if not isinstance(control, dict):
                raise ValueError("expected a JSON object")
            for name in ("ignore_notices", "block", "unblock", "evacuate", "clean", "repair",
                         "no_clean", "no_repair", "move"):
                if name in control and not isinstance(control[name], list):
                    raise ValueError(f"{name} must be a list")
            for name, maximum in (("cleaners", 2), ("repair_people", 1)):
                if name in control and (type(control[name]) is not int or not 0 <= control[name] <= maximum):
                    raise ValueError(f"{name} must be an integer from 0 to {maximum}")
        except (OSError, ValueError) as error:
            self.log(f"Control file could not be read ({error})")
            return
        self.control = control
        self.log("Loaded hotel control file")

    def room_ids(self, values):
        return {str(value) for value in values if str(value).isdigit() and int(value) in ROOMS}

    def active_orders(self):
        ignored = {str(value) for value in self.control.get("ignore_notices", [])}
        blocked = set()
        evacuated = set()
        clean = {}
        repair = {}
        self.destinations = {}
        self.no_clean = self.room_ids(self.control.get("no_clean", []))
        self.no_repair = self.room_ids(self.control.get("no_repair", []))
        for notice_id, notice in self.state["notices"].items():
            if notice_id in ignored:
                continue
            plan = notice["plan"]
            if plan.get("until") is None or self.now < plan["until"]:
                blocked.update(self.room_ids(plan.get("block", [])))
                evacuated.update(self.room_ids(plan.get("evacuate", [])))
                self.destinations.update({str(room): self.room_ids(targets)
                                          for room, targets in plan.get("destinations", {}).items()})
                self.no_clean.update(self.room_ids(plan.get("no_clean", [])))
                self.no_repair.update(self.room_ids(plan.get("no_repair", [])))
            for action, orders in (("clean", clean), ("repair", repair)):
                for room_id in self.room_ids(plan.get(action, [])):
                    if f"{action}:{room_id}" not in notice["done"]:
                        orders.setdefault(room_id, []).append(notice_id)
        self.evacuate = evacuated | self.room_ids(self.control.get("evacuate", []))
        self.blocked = (
            (blocked | self.room_ids(self.control.get("block", [])))
            - self.room_ids(self.control.get("unblock", []))
        ) | self.evacuate
        for action, orders in (("clean", clean), ("repair", repair)):
            for room_id in self.room_ids(self.control.get(action, [])):
                if f"{action}:{room_id}" not in self.state["commands"]:
                    orders.setdefault(room_id, [])
        self.clean_orders = clean
        self.repair_orders = repair

    def finish_order(self, action, room_id, orders):
        key = f"{action}:{room_id}"
        for notice_id in orders.get(room_id, []):
            self.state["notices"][notice_id]["done"].append(key)
        if room_id in self.room_ids(self.control.get(action, [])) and key not in self.state["commands"]:
            self.state["commands"].append(key)
        orders.pop(room_id, None)

    def post(self, action, body, key):
        attempt = (action, key)
        if self.now < self.retry_at.get(attempt, -1):
            return "deferred"
        try:
            answer = self.api.request("/" + action, body)
            if answer.get("ok") is False or answer.get("success") is False:
                raise APIError(422, json.dumps(answer))
        except APIError as error:
            if error.code in {401, 403}:
                raise
            if action == "reply" and error.code in {400, 409, 422} and re.search(
                r"already.{0,35}(?:repl|respond|answer)|(?:repl|respond|answer).{0,35}already",
                error.detail, re.I,
            ):
                return "accepted"
            if (error.code is None or error.code >= 500) and action in {"repair", "assign"}:
                return "uncertain"
            self.retry_at[attempt] = self.now + 3
            self.log(f"{action.capitalize()} {key} deferred after {error}")
            return "deferred"
        self.retry_at.pop(attempt, None)
        return "accepted"

    def available(self, room_id):
        room = self.rooms.get(room_id)
        return bool(room and not occupied(room) and room.get("clean") is True
                    and not room.get("cleaner_inside") and room_id not in self.blocked
                    and room_id not in self.state["cleaning"] and room_id not in self.state["repairs"]
                    and room_id not in self.repair_orders and room_id not in self.clean_orders
                    and not any(attempt["room"] == room_id
                                for attempt in self.state["assignment_uncertain"].values()))

    def current_room(self, booking_id):
        return next((room_id for room_id, room in self.rooms.items()
                     if occupied(room) and str(room["occupied_by"]) == booking_id), None)

    def assign(self, booking_id, room_id):
        if booking_id in self.state["assignment_uncertain"] or not self.available(room_id):
            return False
        arrived = self.state["waiting"].get(booking_id)
        if arrived is not None and self.now >= arrived + 30:
            return False
        previous = self.current_room(booking_id)
        result = self.post("assign", {"booking_id": self.api_booking_id(booking_id), "room": int(room_id)},
                           f"{booking_id}/{room_id}")
        if result == "uncertain":
            self.state["assignment_uncertain"][booking_id] = {"room": room_id, "retry_at": self.now + 6}
            self.save()
            self.log(f"Assignment outcome for booking {booking_id} is uncertain. Waiting for the room inventory.")
        if result != "accepted":
            return False
        self.rooms[room_id]["occupied_by"] = booking_id
        if previous:
            self.rooms[previous].update(occupied_by=None, clean=False)
            self.state["dirty"][previous] = self.now
        self.record_booking(booking_id, {"room": int(room_id), "status": "checked_in"})
        self.state["waiting"].pop(booking_id, None)
        self.save()
        verb = "Moved" if previous else "Assigned"
        self.log(f"{verb} booking {booking_id} to room {room_id}")
        return True

    def api_booking_id(self, booking_id):
        return self.booking(booking_id).get("booking_id", booking_id)

    def manual_moves(self):
        others = self.booking_list()
        for item in self.control.get("move", []):
            if not isinstance(item, dict) or "booking_id" not in item or "room" not in item:
                continue
            booking_id, room_id = str(item["booking_id"]), str(item["room"])
            command = f"move:{booking_id}:{room_id}"
            if command in self.state["commands"]:
                continue
            current_room = self.current_room(booking_id)
            if current_room == room_id:
                self.state["commands"].append(command)
                self.save()
            elif (current_room or booking_id in self.state["waiting"]) and self.available(room_id):
                if room_rank(self.booking(booking_id), self.rooms[room_id], others) is not None:
                    if self.assign(booking_id, room_id):
                        self.state["commands"].append(command)
                        self.save()

    def assignment_candidates(self):
        for booking_id, arrived in list(self.state["waiting"].items()):
            if self.now >= arrived + 30:
                self.state["waiting"].pop(booking_id)
                self.record_booking(booking_id, {"status": "no_show"})
                self.log(f"Arrival window expired for booking {booking_id}")
        evacuation = [
            str(self.rooms[room_id]["occupied_by"])
            for room_id in sorted(self.evacuate)
            if room_id in self.rooms and occupied(self.rooms[room_id])
        ]
        arrivals = sorted(self.state["waiting"], key=self.state["waiting"].get)
        return [booking_id for booking_id in dict.fromkeys(evacuation + arrivals)
                if booking_id not in self.state["assignment_uncertain"]]

    def assign_rooms(self):
        pending = self.assignment_candidates()
        failures = set()
        while pending:
            rooms = [room_id for room_id in sorted(self.rooms) if self.available(room_id)]
            others = self.booking_list()
            upcoming = [
                booking for booking in others
                if booking["booking_id"] not in pending
                and status_name(booking.get("status")) in
                {"", "booked", "confirmed", "reserved", "pending", "expected"}
                and (arrival := minute(booking.get("arrival_time"))) is not None
                and self.now - 15 <= arrival <= self.now + 180
                and not booking.get("room")
            ]
            reserve_cost = {room_id: 0 for room_id in rooms}
            for future in upcoming:
                scores = {
                    room_id: score for room_id in rooms
                    if (score := room_rank(future, self.rooms[room_id], others)) is not None
                }
                if scores:
                    best = min(scores.values())
                    preferred = [room_id for room_id, score in scores.items() if score == best]
                    for room_id in preferred:
                        reserve_cost[room_id] += 60 // len(preferred) + (90 if len(scores) == 1 else 0)

            choices = {}
            for booking_id in pending:
                candidates = {}
                booking = self.booking(booking_id)
                destinations = self.destinations.get(self.current_room(booking_id))
                for room_id in rooms:
                    if (booking_id, room_id) in failures:
                        continue
                    if destinations is not None and room_id not in destinations:
                        continue
                    score = room_rank(booking, self.rooms[room_id], others)
                    if score is not None:
                        candidates[room_id] = score + reserve_cost[room_id]
                choices[booking_id] = candidates
            planned = match_rooms(choices)
            if not planned:
                return
            booking_id = next(booking_id for booking_id in pending if booking_id in planned)
            room_id = planned[booking_id]
            if self.assign(booking_id, room_id):
                pending.remove(booking_id)
            else:
                failures.add((booking_id, room_id))
                # Refresh occupancy before offering another room after an ambiguous write.
                self.read_rooms()
                current = self.current_room(booking_id)
                if (current and current not in self.evacuate) or booking_id in self.state["assignment_uncertain"]:
                    pending.remove(booking_id)

    def queue_messages(self):
        classified = []
        for message_id, message in self.state["messages"].items():
            topics, needs_repair = classify(message["text"])
            booking_id = message["booking_id"]
            room_id = self.current_room(booking_id) if booking_id is not None else None
            status = status_name(self.booking(booking_id).get("status"))
            if not room_id and status == "checked_out":
                room_id = message.get("room")
            if room_id:
                message["room"] = room_id
            if needs_repair and message_id not in self.state["repair_queue"] and not message.get("repair_started"):
                self.state["repair_queue"][message_id] = {
                    "booking_id": booking_id, "room": room_id,
                    "time": message["time"], "urgent": "safety" in topics,
                }
            due = message["time"] + (30 if "safety" in topics else 120)
            classified.append((due, message_id, topics, needs_repair))
        return sorted(classified)

    def do_repairs(self):
        queue = self.state["repair_queue"]
        targets = {}
        for message_id, job in list(queue.items()):
            room_id = job["room"]
            if room_id is None:
                room_id = self.current_room(job["booking_id"])
                job["room"] = room_id
            if room_id in self.state["repairs"] and room_id not in self.state["repair_uncertain"]:
                self.mark_repaired(message_id)
            elif room_id in self.rooms:
                targets.setdefault(room_id, []).append(message_id)
        for room_id in list(self.repair_orders):
            if room_id in self.state["repairs"] and room_id not in self.state["repair_uncertain"]:
                self.finish_order("repair", room_id, self.repair_orders)

        for room_id in self.repair_orders:
            targets.setdefault(room_id, [])

        def priority(item):
            room_id, messages = item
            due = [queue[message_id]["time"] + (30 if queue[message_id]["urgent"] else 120)
                   for message_id in messages]
            due.extend(self.state["notices"][notice_id]["deadline"] or CLOSE
                       for notice_id in self.repair_orders.get(room_id, []))
            if room_id in self.room_ids(self.control.get("repair", [])):
                due.append(self.now)
            return min(due, default=self.now), room_id

        for room_id, messages in sorted(targets.items(), key=priority):
            if len(self.state["repairs"]) >= self.control.get("repair_people", 1):
                return
            if room_id not in self.rooms or room_id in self.state["repairs"] or room_id in self.no_repair:
                continue
            result = self.post("repair", {"room": int(room_id)}, room_id)
            if result in {"accepted", "uncertain"}:
                self.state["repairs"][room_id] = self.now + 45
                if result == "accepted":
                    for message_id in messages:
                        self.mark_repaired(message_id)
                    self.finish_order("repair", room_id, self.repair_orders)
                    self.log(f"Dispatched maintenance to room {room_id}")
                else:
                    self.state["repair_uncertain"].append(room_id)
                    self.log(f"Repair outcome for room {room_id} is uncertain. Waiting for a completion event or the repair interval.")
                self.save()

    def mark_repaired(self, message_id):
        self.state["repair_queue"].pop(message_id, None)
        if message_id in self.state["messages"]:
            self.state["messages"][message_id]["repair_started"] = True

    def answer_messages(self, classified):
        for _, message_id, topics, needs_repair in classified:
            message = self.state["messages"][message_id]
            started = bool(message.get("repair_started"))
            payload = {
                "message_id": message.get("id", message_id),
                "text": reply_text(message["text"], topics, needs_repair, started,
                                   known_room=bool(message.get("room"))),
                "topics": topics,
                "escalate": "safety" in topics or "refund" in topics,
            }
            if self.post("reply", payload, message_id) == "accepted":
                self.state["messages"].pop(message_id)
                self.state["replied"].append(message_id)
                self.save()
                self.log(f"Replied to message {message_id} ({', '.join(topics)})")

    def do_cleaning(self):
        active = {
            room_id for room_id, room in self.rooms.items() if room.get("cleaner_inside")
        } | {
            room_id for room_id, finish in self.state["cleaning"].items() if self.now < finish
        }
        candidates = self.state["dirty"].keys() | self.clean_orders.keys()

        def priority(room_id):
            deadline = self.state["dirty"].get(room_id, self.now) + 240
            notice_dates = [self.state["notices"][notice_id]["deadline"] or CLOSE
                            for notice_id in self.clean_orders.get(room_id, [])]
            if room_id in self.room_ids(self.control.get("clean", [])):
                notice_dates.append(self.now)
            return min([deadline] + notice_dates), room_id

        for room_id in sorted(candidates, key=priority):
            room = self.rooms.get(room_id)
            if room is None or occupied(room):
                continue
            if room_id in active:
                self.finish_order("clean", room_id, self.clean_orders)
                continue
            if len(active) >= self.control.get("cleaners", 2):
                return
            if room_id in self.no_clean:
                continue
            if room_id in self.state["repairs"] and room_id not in self.clean_orders:
                continue
            if ((room.get("clean") is False or room_id in self.clean_orders)
                    and self.post("clean", {"room": int(room_id)}, room_id) == "accepted"):
                active.add(room_id)
                self.state["cleaning"][room_id] = self.now + 30
                self.finish_order("clean", room_id, self.clean_orders)
                self.save()
                self.log(f"Dispatched a cleaner to room {room_id}")

    def tick(self):
        status = self.api.request("/status")
        if day_finished(status):
            self.state["finished"] = True
            self.save()
            self.log("Hotel day finished")
            return False
        if any(status_name(response_field(status, key)) in {"idle", "not_started", "waiting_to_start"}
               for key in STATUS_FIELDS):
            return True
        self.read_events()
        if self.report_urgent or self.now >= self.next_report:
            try:
                self.read_report()
            except APIError as error:
                if error.code in {401, 403}:
                    raise
                self.log(f"Booking report temporarily unavailable ({error})")
        self.read_rooms()
        self.read_control()
        self.active_orders()
        classified = self.queue_messages()
        urgent = [entry for entry in classified if "safety" in entry[2]]
        if urgent:
            self.do_repairs()
            self.answer_messages(urgent)
        self.manual_moves()
        self.assign_rooms()
        self.do_repairs()
        self.answer_messages([entry for entry in classified if "safety" not in entry[2]])
        self.do_cleaning()
        self.save()
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="read the live API status and exit")
    parser.add_argument("--state", type=Path, default=Path("hotel.state.json"))
    parser.add_argument("--control", type=Path, default=Path("hotel-control.json"))
    parser.add_argument("--interval", type=float, default=0.75, help="seconds between polling cycles")
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval must be positive")
    key = ""
    try:
        key = os.environ.get("HOTEL_API_KEY") or getpass.getpass("Hotel API key (hidden): ")
        if not key.strip():
            parser.error("a hotel API key is required")
        api = HotelAPI(key.strip())
        if args.check:
            status = api.request("/status")
            print(json.dumps(status, indent=2, ensure_ascii=True).replace(key.strip(), "[hidden]"))
            return 0
        runner = Runner(api, args.state, args.control,
                        logger=lambda message: print(message, flush=True))
        if runner.state["finished"]:
            parser.error("this checkpoint belongs to a finished day. Use a new --state path.")
        print(f"Polling hotel. Checkpoint {args.state}. Control file {args.control}.", flush=True)
        while True:
            started = time.monotonic()
            try:
                if not runner.tick():
                    return 0
            except APIError as error:
                if error.code in {401, 403}:
                    print("The hotel API rejected the credentials or permissions.", file=sys.stderr)
                    return 1
                runner.log(f"Polling will retry after {error}")
            time.sleep(max(0, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        print("\nRunner stopped. Use the same checkpoint to resume this day.")
        return 130
    except APIError as error:
        print(f"The hotel API status check failed ({error}).", file=sys.stderr)
        if args.check and error.detail:
            detail = error.detail.replace(key.strip(), "[hidden]") if key.strip() else error.detail
            print(detail, file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"Runner stopped ({error})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
