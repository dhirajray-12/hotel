import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hotel import APIError, Runner, describe_notice, match_rooms
from hotel_policy import classify, notice_plan, room_rank


def room(number, kind="single", guest=None, clean=True):
    return {"room": number, "floor": number // 100, "type": kind,
            "occupied_by": guest, "clean": clean, "cleaner_inside": False}


def event(event_id, kind, **data):
    return {"event_id": event_id, "type": kind, "occurred_at": "12:00", "data": data}


class FakeAPI:
    def __init__(self, rooms, events, report=()):
        self.rooms = {item["room"]: item for item in rooms}
        self.events = events
        self.report = report
        self.now = 720
        self.posts = []
        self.finished = False

    def request(self, path, body=None):
        if path == "/status":
            return {"finished": self.finished}
        if path == "/rooms":
            return {"rooms": [item.copy() for item in self.rooms.values()]}
        if path == "/bookings":
            return {"bookings": list(self.report)}
        if path.startswith("/events"):
            after = int(path.split("=")[-1])
            result = [item for item in self.events if item["event_id"] > after][:50]
            return {"events": result, "next": result[-1]["event_id"] if result else after}
        self.posts.append((path, body))
        if path == "/assign":
            target = self.rooms[body["room"]]
            assert target["occupied_by"] is None and target["clean"] and not target["cleaner_inside"]
            for item in self.rooms.values():
                if item["occupied_by"] == body["booking_id"]:
                    item.update(occupied_by=None, clean=False)
            target["occupied_by"] = body["booking_id"]
        if path == "/clean":
            target = self.rooms[body["room"]]
            assert target["occupied_by"] is None and not target["cleaner_inside"]
            target["cleaner_inside"] = True
        return {"ok": True}


class HotelTest(unittest.TestCase):
    def test_checkpoint_retries_a_temporary_windows_file_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "practice.state.json"
            runner = Runner(FakeAPI([], []), state, logger=lambda _: None)
            original_replace = Path.replace
            attempts = []

            def replace(source, target):
                attempts.append(target)
                if len(attempts) == 1:
                    raise PermissionError("simulated file lock")
                return original_replace(source, target)

            with patch.object(Path, "replace", replace), patch("hotel.time.sleep"):
                runner.save()
                runner.save()

            self.assertEqual(attempts, [state, state])
            self.assertEqual(Runner(runner.api, state).state, runner.state)

    def test_matching_preserves_a_specific_preference(self):
        self.assertEqual(match_rooms({
            "flexible": {"401": 0, "402": 0},
            "preference": {"401": 0, "402": 4_000},
        }), {"flexible": "402", "preference": "401"})

    def test_newer_events_win_and_the_only_step_free_room_is_available(self):
        api = FakeAPI(
            [room(101), room(201), room(203, "double")],
            [
                event(1, "guest.arrived", booking_id="walk"),
                event(2, "booking.changed", booking_id="access", changes={"step_free": {"new": True}}),
                event(3, "guest.arrived", booking_id="access"),
                event(4, "guest.arrived", booking_id="cancel"),
                event(5, "booking.cancelled", booking_id="cancel"),
            ],
            [
                {"booking_id": "walk", "room_type": "single", "comment": "First floor please"},
                {"booking_id": "access", "room_type": "single", "step_free": False},
                {"booking_id": "cancel", "room_type": "double", "status": "booked"},
            ],
        )
        Runner(api, logger=lambda _: None).tick()
        assigned = {body["booking_id"]: body["room"] for path, body in api.posts if path == "/assign"}
        self.assertEqual(assigned, {"walk": 201, "access": 101})

    def test_three_staggered_arrivals_on_later_booking_report_pages(self):
        report_rows = [
            {"booking_id": "other", "room_type": "single"},
            {"booking_id": "arrival-1", "room_type": "double", "step_free": True},
            {"booking_id": "arrival-2", "room_type": "family", "comment": "Third floor please"},
            {"booking_id": "arrival-3", "room_type": "single", "comment": "Room 402, if possible"},
        ]

        class PaginatedReport(FakeAPI):
            def request(self, path, body=None):
                if path.startswith("/bookings"):
                    page = int(path.split("=")[-1]) if "=" in path else 1
                    return {"page": page, "pages": 4, "report_time": "12:00",
                            "bookings": [report_rows[page - 1]]}
                return super().request(path, body)

        api = PaginatedReport(
            [room(101), room(103, "double"), room(203, "double"), room(305, "family"),
             room(405, "family"), room(401), room(402)],
            [],
        )
        runner = Runner(api, logger=lambda _: None)
        for index, (now, arrival_time) in enumerate(((754, "12:34"), (755, "12:35"), (815, "13:35")), 1):
            api.now = now
            arrival = event(index, "guest.arrived", booking_id=f"arrival-{index}")
            arrival["occurred_at"] = arrival_time
            api.events.append(arrival)
            runner.tick()
        self.assertEqual(api.posts, [
            ("/assign", {"booking_id": "arrival-1", "room": 103}),
            ("/assign", {"booking_id": "arrival-2", "room": 305}),
            ("/assign", {"booking_id": "arrival-3", "room": 402}),
        ])
        self.assertFalse(runner.state["waiting"])

    def test_floor_range_and_nearby_booking_comments(self):
        low = {"room_type": "single", "comment": "Second floor or below, please"}
        self.assertLess(room_rank(low, room(201), []), room_rank(low, room(401), []))
        nearby = {"booking_id": "guest", "room_type": "single", "comment": "Next door to booking B-200"}
        neighbors = [{"booking_id": "B-200", "room": 302}]
        self.assertLess(room_rank(nearby, room(301), neighbors), room_rank(nearby, room(202), neighbors))
        accessible = {"room_type": "double", "comment": "Stairs aren't an option for me."}
        self.assertIsNone(room_rank(accessible, room(203, "double"), []))

    def test_cannot_manage_a_single_step_requires_floor_one(self):
        booking = {
            "booking_id": "arrival", "room_type": "double", "children": 1, "step_free": False,
            "comment": "I'm on crutches after knee surgery and can't manage a single step.",
        }
        api = FakeAPI(
            [room(101), room(103, "double", guest="other"), room(204, "double")],
            [event(1, "guest.arrived", booking_id="arrival")],
            [booking],
        )
        runner = Runner(api, logger=lambda _: None)
        runner.tick()
        self.assertEqual(api.posts, [])
        self.assertIn("arrival", runner.state["waiting"])
        api.now += 5
        api.rooms[103]["occupied_by"] = None
        runner.tick()
        self.assertEqual(api.posts, [("/assign", {"booking_id": "arrival", "room": 103})])

    def test_bigger_bed_comment_overrides_a_single_room_booking(self):
        api = FakeAPI(
            [room(202), room(203, "double", guest="departure"), room(205, "family", clean=False)],
            [
                event(1, "booking.changed", booking_id="arrival", changes={
                    "comment": "My sister is joining me now, so we need a bigger bed than I booked.",
                }),
                event(2, "guest.arrived", booking_id="arrival"),
            ],
            [{"booking_id": "arrival", "room_type": "single", "comment": "See you soon"}],
        )
        runner = Runner(api, logger=lambda _: None)
        runner.tick()
        self.assertFalse(any(path == "/assign" for path, _ in api.posts))
        self.assertIn("arrival", runner.state["waiting"])
        api.now += 20
        api.rooms[205].update(clean=True, cleaner_inside=False)
        runner.tick()
        self.assertIn(("/assign", {"booking_id": "arrival", "room": 205}), api.posts)

    def test_optional_upgrade_still_allows_booked_room_type(self):
        optional = {"room_type": "single", "comment": "A bigger bed if available, please."}
        self.assertLess(room_rank(optional, room(203, "double"), []),
                        room_rank(optional, room(202), []))
        together = {"room_type": "single", "comment": "There will be two of us now."}
        self.assertIsNone(room_rank(together, room(202), []))
        disabled = {"room_type": "single", "step_free": True,
                    "comment": "We need a larger room."}
        self.assertIsNone(room_rank(disabled, room(203, "double"), []))

    def test_implicit_second_guest_requires_double_or_family(self):
        comment = "Booked for one but my partner got the days off too, hope that's ok!"
        booking = {"booking_id": "arrival", "room_type": "single", "comment": comment}
        api = FakeAPI(
            [room(301), room(303, "double"), room(305, "family")],
            [event(1, "guest.arrived", booking_id="arrival")],
            [booking],
        )
        Runner(api, logger=lambda _: None).tick()
        self.assertEqual(api.posts, [("/assign", {"booking_id": "arrival", "room": 303})])
        separate = booking | {"comment": comment + " They have their own room."}
        self.assertIsNotNone(room_rank(separate, room(301), []))

    def test_restart_uses_last_complete_booking_report_during_outage(self):
        class FlakyReport(FakeAPI):
            report_out = False

            def request(self, path, body=None):
                if path == "/bookings" and self.report_out:
                    raise APIError(503)
                return super().request(path, body)

        api = FlakyReport(
            [room(201)], [],
            [{"booking_id": "guest", "room_type": "single", "status": "expected"}],
        )
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "practice.state.json"
            Runner(api, state, logger=lambda _: None).tick()
            api.report_out = True
            api.events.append(event(1, "guest.arrived", booking_id="guest"))
            Runner(api, state, logger=lambda _: None).tick()
        self.assertEqual(api.posts, [("/assign", {"booking_id": "guest", "room": 201})])

    def test_paged_events_messages_cleaners_and_restart(self):
        events = [event(i, "booking.created", booking_id=f"future-{i}") for i in range(1, 51)]
        events += [
            event(51, "message.received", message_id=6, booking_id=17,
                  text="My outlet is sparking. I want my money back."),
            event(52, "message.received", message_id=7, booking_id=17,
                  text="The people next door are shouting."),
        ]
        api = FakeAPI([room(101, guest=17), room(102, clean=False),
                       room(201, clean=False), room(202, clean=False)], events)
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "practice.state.json"
            runner = Runner(api, state, logger=lambda _: None)
            runner.tick()
            self.assertEqual(runner.state["cursor"], 52)
            answers = [body for path, body in api.posts if path == "/reply"]
            self.assertEqual([item["message_id"] for item in answers], [6, 7])
            self.assertEqual(set(answers[0]["topics"]), {"room_problem", "safety", "refund"})
            self.assertTrue(answers[0]["escalate"])
            self.assertFalse(answers[1]["escalate"])
            self.assertEqual([path for path, _ in api.posts].count("/clean"), 2)
            self.assertEqual([path for path, _ in api.posts].count("/repair"), 1)

            resumed = Runner(api, state, logger=lambda _: None)
            resumed.tick()
            self.assertEqual(len(api.posts), 5)
            api.rooms[102].update(clean=True, cleaner_inside=False)
            api.events.append(event(53, "cleaning.finished", room=102))
            resumed.tick()
            self.assertEqual(api.posts[-1], ("/clean", {"room": 202}))
            api.finished = True
            self.assertFalse(resumed.tick())

    def test_notice_evacuates_an_occupied_room_and_preserves_access(self):
        api = FakeAPI(
            [room(101, guest="access"), room(102), room(201), room(301, guest="existing")],
            [event(1, "notice", text="Evacuate room 101 by 12:30. Send maintenance to room 101.")],
            [{"booking_id": "access", "room_type": "single", "step_free": True}],
        )
        runner = Runner(api, logger=lambda _: None)
        runner.tick()
        self.assertEqual(api.posts[:2], [
            ("/assign", {"booking_id": "access", "room": 102}),
            ("/repair", {"room": 101}),
        ])
        self.assertEqual(api.rooms[301]["occupied_by"], "existing")
        self.assertEqual(runner.state["notices"]["1"]["deadline"], 750)

    def test_notice_destination_is_not_evacuated(self):
        plan = notice_plan("Move all guests on floor 3 to floor 2, then clean room 301.")
        self.assertEqual(plan["evacuate"], [301, 302, 303, 304, 305])
        self.assertEqual(plan["destinations"][301], [201, 202, 203, 204, 205])
        self.assertEqual(notice_plan("Close rooms 301–303.")["block"], [301, 302, 303])
        self.assertEqual(notice_plan("Do not clean room 303."), {"no_clean": [303]})

    def test_distinct_topics_and_no_automatic_refund_commitment(self):
        self.assertEqual(classify("My train is delayed and I left my passport in the room."),
                         (["late_arrival", "lost_property"], False))
        self.assertEqual(classify("The shower won't turn on. What time is breakfast?"),
                         (["room_problem", "question"], True))
        self.assertEqual(classify("Where are the fire exits?"), (["question"], False))
        self.assertEqual(classify("I don't want a refund. The neighbours are shouting."),
                         (["noise"], False))
        self.assertEqual(classify("The radiator does not switch on."), (["room_problem"], True))
        self.assertEqual(classify("The neighbours are shouting. Can you help?"), (["noise"], False))
        self.assertEqual(classify("We won't be there until 9:30pm. Is there parking?"),
                         (["late_arrival", "question"], False))

    def test_late_room_does_not_revive_expired_guest(self):
        api = FakeAPI(
            [room(101, guest="existing"), room(201)],
            [event(1, "guest.arrived", booking_id="access")],
            [{"booking_id": "access", "room_type": "single", "comment": "I must be on floor 1."}],
        )
        runner = Runner(api, logger=lambda _: None)
        runner.tick()
        self.assertEqual(list(runner.state["waiting"]), ["access"])
        api.now += 30
        api.rooms[101]["occupied_by"] = None
        runner.tick()
        self.assertFalse(api.posts)
        self.assertEqual(runner.booking("access")["status"], "no_show")

    def test_a_lost_assignment_response_does_not_move_a_guest_twice(self):
        class DelayedAssignment(FakeAPI):
            def __init__(self, *args):
                super().__init__(*args)
                self.pending = None

            def request(self, path, body=None):
                if path == "/assign" and self.pending is None:
                    self.posts.append((path, body))
                    self.pending = body
                    raise APIError(None)
                return super().request(path, body)

        api = DelayedAssignment(
            [room(201), room(202)],
            [event(1, "guest.arrived", booking_id="guest")],
            [{"booking_id": "guest", "room_type": "single"}],
        )
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "practice.state.json"
            Runner(api, state, logger=lambda _: None).tick()
            self.assertEqual(len(api.posts), 1)
            resumed = Runner(api, state, logger=lambda _: None)
            api.now += 3
            resumed.tick()
            self.assertEqual(len(api.posts), 1)
            api.rooms[api.pending["room"]]["occupied_by"] = "guest"
            resumed.tick()
            self.assertEqual(len(api.posts), 1)
            self.assertFalse(resumed.state["assignment_uncertain"])
            self.assertFalse(resumed.state["waiting"])

    def test_repairs_prioritize_hazards_without_double_booking_staff(self):
        api = FakeAPI(
            [room(201, guest="ordinary"), room(301, guest="urgent")],
            [
                event(1, "message.received", booking_id="ordinary", message_id="normal",
                      text="The shower is broken."),
                event(2, "message.received", booking_id="urgent", message_id="urgent",
                      text="There are sparks coming from the outlet."),
            ],
        )
        runner = Runner(api, logger=lambda _: None)
        runner.tick()
        runner.tick()
        self.assertEqual([body["room"] for path, body in api.posts if path == "/repair"], [301])
        api.now += 45
        completion = event(3, "repair.finished", room=301)
        completion["occurred_at"] = "12:45"
        api.events.append(completion)
        runner.tick()
        self.assertEqual([body["room"] for path, body in api.posts if path == "/repair"], [301, 201])

    def test_notice_honors_relocation_destination(self):
        api = FakeAPI(
            [room(301, guest="guest"), room(201), room(401)],
            [event(1, "notice", text="Relocate guests from room 301 to floor 4 by 12:30.")],
            [{"booking_id": "guest", "room_type": "single", "comment": "Floor 2 preferred."}],
        )
        Runner(api, logger=lambda _: None).tick()
        self.assertEqual(api.posts[0], ("/assign", {"booking_id": "guest", "room": 401}))

    def test_inspection_notice_has_a_deadline_and_hold(self):
        plan, deadline = describe_notice(
            "A safety inspector is coming. Rooms 104 and 202 must be empty and clean at 17:14 "
            "and stay that way for one hour. Guests in those rooms need to be moved.",
            14 * 60 + 30,
        )
        self.assertEqual(deadline, 17 * 60 + 14)
        self.assertEqual(plan["until"], 18 * 60 + 14)
        self.assertEqual(plan["evacuate"], [104, 202])

    def test_fire_door_notice_evacuation_applies_to_floors_above(self):
        plan, deadline = describe_notice(
            "The fire door on floor 3 is stuck. Until it is fixed tomorrow, nobody can stay above that floor. "
            "Guests who are up there need another room by 16:55, and nobody new can be sent there.",
            13 * 60 + 55,
        )
        self.assertEqual(deadline, 16 * 60 + 55)
        self.assertEqual(plan, {"block": [401, 402, 403, 404, 405], "evacuate": [401, 402, 403, 404, 405]})


if __name__ == "__main__":
    unittest.main()
