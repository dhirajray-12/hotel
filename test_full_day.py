"""Exercise the command-line runner over a complete, accelerated final-length day."""

import io
import json
import os
import tempfile
import unittest
from collections import deque
from contextlib import redirect_stdout
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from hotel import BASE_URL, CLOSE, OPEN, main
from test_hotel import FakeAPI, event, room


class VirtualClock:
    seconds = 0.0

    def monotonic(self):
        return self.seconds

    def sleep(self, seconds):
        self.seconds += seconds


class TruncatedResponse(io.BytesIO):
    def read(self, *args):
        raise IncompleteRead(b"{")


class TimedOutResponse(io.BytesIO):
    def read(self, *args):
        raise TimeoutError("simulated timeout while reading an HTTP error body")


class FullDayAPI(FakeAPI):
    def __init__(self, clock):
        rooms = [
            room(floor * 100 + suffix, kind, clean=suffix != 5 or floor > 2)
            for floor in range(1, 5)
            for suffix, kind in enumerate(("single", "single", "double", "double", "family"), 1)
        ]
        rooms[3]["occupied_by"] = "inspected-guest"
        rooms[5]["occupied_by"] = "departure"
        report = [
            {"booking_id": "inspected-guest", "room_type": "double", "status": "in_house"},
            {"booking_id": "departure", "room_type": "single", "status": "in_house"},
            {"booking_id": "cancelled", "room_type": "single", "status": "expected"},
            {"booking_id": "accessible", "room_type": "single", "step_free": True, "status": "expected"},
            {"booking_id": "larger", "room_type": "single", "comment": "", "status": "expected"},
            {"booking_id": "after-hold", "room_type": "single", "comment": "Room 401, please", "status": "expected"},
        ]
        super().__init__(rooms, [], report)
        self.clock = clock
        self.requests = 0
        self.recent = deque()
        self.faults = set()
        self.cleaning = {}
        self.repairing = {}
        self.replies = {}
        self.replied_at = {}
        self.assignments = []
        self.assigned_at = {}
        self.repaired_at = {}
        self.inspection_samples = 0
        self.schedule = deque([
            (9 * 60, "guest.checked_out", {"booking_id": "departure", "room": 201}),
            (10 * 60, "booking.cancelled", {"booking_id": "cancelled"}),
            (12 * 60, "guest.arrived", {"booking_id": "accessible"}),
            (13 * 60 + 22, "booking.changed", {"booking_id": "larger", "changes": {
                "comment": "My sister is joining me now, so we need a bigger bed than I booked.",
            }}),
            (13 * 60 + 22, "guest.arrived", {"booking_id": "larger"}),
            (14 * 60 + 30, "notice", {"text": (
                "Rooms 104 and 401 must be empty and clean at 16:30 and stay that way for one hour. "
                "Guests in those rooms need to be moved."
            )}),
            (15 * 60, "message.received", {"booking_id": "accessible", "message_id": "hazard",
                                           "text": "My outlet is sparking."}),
            (18 * 60, "guest.arrived", {"booking_id": "after-hold"}),
            (21 * 60 + 40, "message.received", {"booking_id": "larger", "message_id": "refund",
                                                "text": "I would like my money back."}),
        ])

    def emit(self, at, kind, **data):
        item = event(len(self.events) + 1, kind, **data)
        item["occurred_at"] = f"{at // 60:02}:{at % 60:02}"
        self.events.append(item)

    def advance(self):
        self.now = min(CLOSE, OPEN + int(self.clock.seconds * (CLOSE - OPEN) / 3600))
        self.finished = self.now == CLOSE
        while self.schedule and self.schedule[0][0] <= self.now:
            at, kind, data = self.schedule.popleft()
            if kind == "guest.checked_out":
                self.rooms[data["room"]].update(occupied_by=None, clean=False)
            self.emit(at, kind, **data)
        for room_id, due in list(self.cleaning.items()):
            if due <= self.now:
                self.rooms[room_id].update(clean=True, cleaner_inside=False)
                del self.cleaning[room_id]
                self.emit(due, "cleaning.finished", room=room_id)
        for room_id, due in list(self.repairing.items()):
            if due <= self.now:
                del self.repairing[room_id]
                self.emit(due, "repair.finished", room=room_id)
        if 16 * 60 + 30 <= self.now < 17 * 60 + 30:
            self.inspection_samples += 1
            for room_id in (104, 401):
                inspected = self.rooms[room_id]
                assert inspected["occupied_by"] is None and inspected["clean"] and not inspected["cleaner_inside"]

    def open(self, request, timeout):
        self.advance()
        self.requests += 1
        now = self.clock.seconds
        while self.recent and now - self.recent[0] >= 1 - 1e-9:
            self.recent.popleft()
        self.recent.append(now)
        assert len(self.recent) <= 5
        assert request.full_url.startswith(BASE_URL + "/")
        assert request.get_header("Authorization") == "Bearer simulated-key"
        url = urlsplit(request.full_url[len(BASE_URL):])
        path = url.path
        body = json.loads(request.data) if request.data else None
        if path == "/status" and "status_outage" not in self.faults:
            self.faults.add("status_outage")
            raise HTTPError(request.full_url, 503, "temporary failure", {}, TimedOutResponse())
        if path == "/rooms" and "rate_limit" not in self.faults:
            self.faults.add("rate_limit")
            raise HTTPError(request.full_url, 429, "rate limited", {"Retry-After": "1"}, io.BytesIO())
        if path == "/reply" and body["message_id"] in self.replies:
            raise HTTPError(request.full_url, 409, "conflict", {}, io.BytesIO(b"Already answered"))
        if path == "/bookings":
            page = int(parse_qs(url.query).get("page", ["1"])[0])
            result = {"page": page, "pages": 2, "report_time": f"{self.now // 60:02}:00",
                      "bookings": self.report[(page - 1) * 3:page * 3]}
        else:
            route = path + ("?" + url.query if url.query else "")
            result = self.request(route, body)
        if path == "/assign":
            self.assignments.append((body["booking_id"], body["room"]))
            self.assigned_at[body["booking_id"]] = self.now
            if body["booking_id"] == "larger" and "assignment_response_lost" not in self.faults:
                self.faults.add("assignment_response_lost")
                return TruncatedResponse()
        elif path == "/clean":
            assert len(self.cleaning) < 2
            self.cleaning[body["room"]] = self.now + 30
        elif path == "/repair":
            assert not self.repairing
            self.repairing[body["room"]] = self.now + 45
            self.repaired_at[body["room"]] = self.now
        elif path == "/reply":
            self.replies[body["message_id"]] = body
            self.replied_at[body["message_id"]] = self.now
            if body["message_id"] == "hazard":
                self.faults.add("reply_response_lost")
                return TruncatedResponse()
        result["hotel_time"] = f"{self.now // 60:02}:{self.now % 60:02}"
        return io.BytesIO(json.dumps(result).encode("utf-8"))


class FullDayTest(unittest.TestCase):
    def test_final_length_day_with_api_faults_and_inspection(self):
        clock = VirtualClock()
        api = FullDayAPI(clock)
        console = io.StringIO()
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "soak.state.json"
            with (
                patch("hotel.time", clock),
                patch("hotel.build_opener", return_value=api),
                patch("sys.argv", [
                    "hotel.py", "--state", str(state), "--control", str(Path(folder) / "control.json"),
                ]),
                patch.dict(os.environ, {"HOTEL_API_KEY": "simulated-key"}),
                redirect_stdout(console),
            ):
                self.assertEqual(main(), 0)
            checkpoint = json.loads(state.read_text(encoding="utf-8"))

        self.assertTrue(checkpoint["finished"])
        self.assertGreaterEqual(clock.seconds, 3600)
        self.assertLess(clock.seconds, 3605)
        self.assertGreater(api.requests, 10_000)
        self.assertGreater(api.inspection_samples, 100)
        self.assertEqual(api.faults, {
            "status_outage", "rate_limit", "assignment_response_lost", "reply_response_lost",
        })
        self.assertEqual(dict(api.assignments)["accessible"] // 100, 1)
        self.assertIn(dict(api.assignments)["larger"] % 100, {3, 4, 5})
        self.assertEqual(dict(api.assignments)["after-hold"], 401)
        self.assertEqual(len(api.assignments), 4)
        for booking_id, arrival in (("accessible", 720), ("larger", 802), ("after-hold", 1080)):
            self.assertLess(api.assigned_at[booking_id] - arrival, 30)
        self.assertEqual(set(api.replies["hazard"]["topics"]), {"safety", "room_problem"})
        self.assertTrue(api.replies["hazard"]["escalate"])
        self.assertTrue(api.replies["refund"]["escalate"])
        self.assertLess(api.replied_at["hazard"] - 900, 30)
        self.assertLess(api.replied_at["refund"] - 1300, 120)
        self.assertLess(api.repaired_at[dict(api.assignments)["accessible"]] - 900, 120)
        self.assertEqual(set(checkpoint["replied"]), {"hazard", "refund"})
        self.assertFalse(any(checkpoint[key] for key in (
            "waiting", "messages", "dirty", "cleaning", "repairs",
            "repair_queue", "assignment_uncertain", "repair_uncertain",
        )))


if __name__ == "__main__":
    unittest.main()
