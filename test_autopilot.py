import unittest

import brain
from main import Autopilot
from planner import make_plan, parse_time


def need(kind="single", step=False, at=600, allowed=None, near=None, holds=None):
    return {"room_type": kind, "step_free": step, "at": at, "deadline": at + 28, "allowed": allowed, "near": near, "holds": holds}


class Tests(unittest.TestCase):
    def test_times(self):
        for text, want in {"17:10": 1030, "5:05pm": 1025, "4:00pm": 960, "12:15am": 15, "12:30 PM": 750, "9 am": 540,
                           "2026-12-28T16:05:00": 965, "16.05": 965}.items():
            self.assertEqual(parse_time(text), want, text)

    def test_step_free_gets_floor_one(self):
        ready = {104: 500, 303: 500}
        plan = make_plan({"A": need("double"), "B": need("double", step=True)}, ready, 500)
        self.assertEqual(plan, {"A": 303, "B": 104})

    def test_never_smaller_and_upgrade_when_needed(self):
        self.assertEqual(make_plan({"A": need("double")}, {101: 500, 205: 500}, 500), {"A": 205})
        self.assertEqual(make_plan({"A": need("family")}, {101: 500, 203: 500}, 500), {"A": None})

    def test_comment_beats_cheaper_room(self):
        self.assertEqual(make_plan({"A": need(allowed={404})}, {201: 500, 404: 500}, 500), {"A": 404})

    def bot(self):
        b = Autopilot.__new__(Autopilot)
        b.bookings, b.assigned, b.assigned_at, b.now = {}, {}, {}, 700
        b.log = lambda *a: None
        return b

    def test_late_created_event_does_not_revive_cancelled(self):
        b = self.bot()
        b.merge("X", {"status": "cancelled"}, 630, "cancelled")
        b.merge("X", {"status": "expected", "room_type": "double"}, 624, "created")
        self.assertEqual(b.bookings["X"]["status"], "cancelled")

    def test_stale_report_does_not_undo_change(self):
        b = self.bot()
        b.merge("X", {"arrival_time": "17:10"}, 600, "report")
        b.merge("X", {"arrival_time": "16:05"}, 650, "changed")
        b.merge("X", {"arrival_time": "17:10"}, 640, "report")
        self.assertEqual(b.bookings["X"]["arrival_time"], "16:05")

    def test_refund_never_promised(self):
        d = brain.finish_message({"topics": ["refund"], "reply": "We will refund you tonight."}, "money back", 201)
        self.assertTrue(d["escalate"])
        self.assertEqual(d["reply"], brain.SAFE_REFUND)


unittest.main()
