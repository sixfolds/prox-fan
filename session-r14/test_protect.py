"""Offline tests of protect.py: a simulated clock and a fake machine; no hardware, systemd or prox-fan process.
Run in this folder: python3 -m unittest test_protect.py"""
import collections
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

import fixture
import protect as pr

pr.log = mock.Mock(lost=0)
pr.pf.log = lambda msg: None
POSIX = unittest.skipUnless(os.name == "posix", "needs colons in file names")
INV, INV2, GINV = "c" * 32, "d" * 32, "e" * 32


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        fixture_dirs = ("run/s14/duty", "run/prox-fan", "var/lib/prox-fan")
        for d in fixture_dirs:
            os.makedirs(os.path.join(self.root, d))
        self.clock = Clock()
        for k, v in dict(ROOT=self.root, RUN=self.root + "/run/s14", clock=self.clock).items():
            m = mock.patch.object(pr, k, v)
            m.start()
            self.addCleanup(m.stop)


def heavy():
    """session-r14/heavy-1hz.txt: 15 minutes of heavy ordinary work at stock power on 2026-12-26, package temperature by the seconds since its start, as it was recorded; the same with every
    11th reading missing; and with every 10th 0.9 s late."""
    with open(os.path.join(pr.HERE, "heavy-1hz.txt")) as f:
        rec = [(float(a), float(b)) for a, b in map(str.split, f)]
    return {"as recorded": rec, "missing": [(t, None if i % 11 == 5 else c) for i, (t, c) in enumerate(rec)], "late": [(t + 0.9 * (i % 10 == 4), c) for i, (t, c) in enumerate(rec)]}


class Recorder:
    """What the judge asks for: trips, stops, duties; (time, key or kind, text, since)."""

    def __init__(self, clock):
        self.clock, self.trips, self.stops, self.owed, self.capped = clock, [], [], [], []
        self.ofs, self.named = [], []

    def trip(self, key, reason, since):
        self.trips.append((self.clock(), key, reason, since))

    def stop(self, reason):
        self.stops.append((self.clock(), reason))

    def owe(self, kind, name, since, within, why, of=None):
        if (kind, name, since) not in [x[:3] for x in self.owed]:
            self.ofs.append(of)
            self.owed.append((kind, name, since, since + within))
        else:
            self.named.append(of)

    def owing(self, kind):
        return any(x[0] == kind for x in self.owed) or bool(self.trips)

    def product_capped(self, why):
        self.capped.append(self.clock())

    def keys(self):
        return [t[1] for t in self.trips]


class Sim:
    """One machine seen once a second: what the test sets is what the watcher reads."""

    def __init__(self, clock):
        self.clock, self.act, self.who = clock, Recorder(clock), {}
        self.ctl, self.inv, self.gstate, self.ginv = "inactive", "", "inactive", ""
        self.temp, self.rpm, self.ovr, self.power, self.vm, self.crit = 50.0, 5600, True, "stock", 1.0, ([], [])
        self.valid = self.guard_ok = self.meter = True
        self.status, self.guard, self.emergency, self.exp, self.owes = {}, {}, None, None, {}
        self.mode, self.expect, self.inhibit, self.attend, self.peer = ("stock", 0.0, None), None, False, 1.0, ("k", 0.5)
        self.free, self.pressure, self.loads, self.workers = 14_000_000, 0.0, (), []
        self.record = None  # the controller's own, of its run
        self.judge = pr.Judge(self.act, clock())

    def on(self, inv=INV):
        self.ctl, self.inv, self.ovr, self.rpm, self.exp = "active", inv, False, 2400, 2400
        self.gstate, self.ginv = "active", GINV

    def end(self, mode="ending"):
        self.status = {"mode": mode, "invocation": self.inv, "by": self.inv, "mono": self.clock(), **self.who}
        self.ctl, self.exp = "deactivating", None

    def units(self):
        u = {n: {"Id": n, "ActiveState": "active" if n in self.loads else "inactive", "InvocationID": "", "MainPID": "0", "Result": "success", "Job": ""} for n in pr.UNITS}
        u[pr.CTL].update(ActiveState=self.ctl, InvocationID=self.inv)
        u[pr.GUARD].update(ActiveState=self.gstate, InvocationID=self.ginv)
        return u

    def second(self):
        self.clock.t += 1
        t = self.clock()
        if self.ctl == "active" and self.valid:
            self.status = {"mode": "curve", "invocation": self.inv, "valid": True, "mono": t - 0.2, "exp_rpm": self.exp, "policy": "p", **self.who}
        if self.gstate == "active" and self.guard_ok:
            self.guard = {"invocation": self.ginv, "mono": t - 0.2, "emergency": self.emergency, "policy": "p", "owes": self.owes}
        one = lambda v: [(t - 0.1, t - 0.05, v)]
        self.judge.see(dict(temp=one(self.temp), fan=one((self.rpm, t - 0.08, self.ovr, t - 0.06)), power=one(None if self.power is None else (self.power, *((20.0, t - 1.12, t - 0.12, t - 0.1) if self.meter else (None,) * 4))),
                            crit=one(self.crit), mgr=one(self.units()), vm=one(self.vm), host=one(None if self.free is None else (self.free, self.pressure, self.workers)), status=self.status, run=self.record, guard=self.guard,
                            mode=self.mode, expect=self.expect, inhibit=self.inhibit, attend_age=self.attend, peer=self.peer))

    def run(self, seconds):
        for _ in range(seconds):
            self.second()


class JudgeTest(Base):
    def setUp(self):
        super().setUp()
        self.s = Sim(self.clock)
        self.a, self.j = self.s.act, self.s.judge
        self.s.run(5)

    def curve(self):
        self.s.on()
        self.s.run(30)
        self.assertEqual((self.a.trips, self.j.on), ([], True))
        self.a.owed.clear()
        return self.clock()

    def tripped(self, key, within):
        t = self.clock()
        self.s.run(within + 3)
        self.assertIn(key, self.a.keys())
        at = next(x[0] for x in self.a.trips if x[1] == key)
        self.assertLessEqual(at - t, within)
        return at - t

    def test_rest_and_a_whole_run(self):
        self.assertEqual(self.a.owed, [("full", "start", 1000.0, 1030.0)])
        self.s.run(120)
        self.assertIsNotNone(self.j.est_at)
        t = self.curve()
        self.assertIsNone(self.j.est_at)
        self.s.end()
        self.s.rpm, self.s.ovr = 2600, True
        self.s.run(1)
        self.assertEqual(self.a.owed, [("full", "end", t + 0.95, t + 30.95)])  # from that answer of systemd
        self.s.ctl, self.s.rpm = "inactive", 5500
        self.s.run(60)
        self.assertIsNotNone(self.j.est_at)
        self.s.on(INV2)
        self.s.run(20)
        self.s.ctl, self.s.ovr, self.s.rpm, self.s.status = "failed", True, 5500, {}  # a killed controller says nothing
        self.s.run(20)
        self.assertEqual((self.a.trips, self.a.stops, len(self.a.owed)), ([], [], 2))

    def test_a_run_between_two_answers_is_owed(self):
        self.a.owed.clear()
        self.s.inv = INV2
        self.s.run(2)
        self.assertEqual([x[:2] for x in self.a.owed], [("full", "end")])

    def test_override_disabled_at_established_full_speed(self):
        self.s.ovr = False
        self.assertLessEqual(self.tripped("full-lost", 2), 2)
        self.assertAlmostEqual(self.a.trips[0][3], 1005.94, 2)  # owed from the reading itself
        self.assertIsNone(self.j.est_at)
        self.s.ovr = True
        self.s.run(10)
        self.s.ovr = False
        self.s.run(3)
        self.assertEqual(self.a.keys(), ["full-lost"] * 2)

    def test_two_signs_of_one_loss(self):
        """Review 58, 438: it is owed from the first of them, whichever is confirmed first."""
        for first in ("slow", "disabled"):
            with self.subTest(first):
                self.setUp()
                t, units = self.clock(), self.s.units
                if first == "slow":
                    self.s.rpm = 1200
                    self.s.run(4)
                    self.s.ovr = False
                else:
                    self.s.ovr, self.s.units = False, lambda: None  # systemd does not answer yet
                    self.s.run(1)
                    self.s.rpm = 1200
                self.s.run(7)
                self.s.units = units
                self.s.run(2)
                self.assertEqual([round(x[3] - t, 2) for x in self.a.trips if x[1] == "full-lost"], [0.92 if first == "slow" else 0.94])
                self.assertAlmostEqual(self.j.off_since, t + (0.92 if first == "slow" else 0.94), 2)

    def test_the_start_of_the_curve_is_no_loss(self):
        """The override goes off before systemd's next answer; one that was asked for earlier proves nothing."""
        self.s.ovr = False
        self.s.second()
        self.j._manager(self.j.dis_at - 0.5, self.j.dis_at + 0.4, self.s.units())
        self.assertEqual(self.a.trips, [])
        self.j._manager(self.j.dis_at + 0.1, self.j.dis_at + 0.4, self.s.units())
        self.assertEqual(self.a.keys(), ["full-lost"])
        self.setUp()
        self.s.ctl, self.s.inv, self.s.ovr, self.s.gstate, self.s.ginv = "activating", INV, False, "active", GINV
        self.s.run(3)
        self.assertEqual(self.a.trips, [])

    def test_slow_fan_at_established_full_speed(self):
        self.s.rpm = 4400
        self.s.run(4)
        self.assertEqual(self.a.trips, [])
        self.s.rpm = 4600
        self.s.run(2)
        self.s.rpm = 4400
        t = self.clock()
        self.assertGreaterEqual(self.tripped("full-lost", 6), 5)
        self.assertAlmostEqual(self.a.trips[0][3], t + 0.92, 2)

    def test_unreadable(self):
        for name, key, idle, curve in (("temp", "temp", 3, 3), ("rpm", "rpm", 5, 5), ("ovr", "ovr", 10, 3)):
            for on in (False, True):
                with self.subTest(name, on=on):
                    self.setUp()
                    if on:
                        self.curve()
                    setattr(self.s, name, None)
                    limit = curve if on else idle
                    self.assertGreaterEqual(self.tripped(key, limit + 1), limit - 1)

    def test_stopped_and_slow_fan(self):
        self.curve()
        self.s.rpm = 0
        self.assertEqual(self.tripped("stopped", 2), 2)
        self.setUp()
        self.curve()
        self.s.rpm, self.s.exp = 790, 900
        self.assertGreaterEqual(self.tripped("floor", 4), 3)
        self.setUp()
        self.curve()
        self.s.rpm = 1700  # 71 % of 2400
        self.s.run(19)
        self.assertEqual(self.a.trips, [])
        self.s.rpm = 1900
        self.s.run(1)
        self.s.rpm = 1700
        self.assertGreaterEqual(self.tripped("short", 21), 20)

    def test_controller_silent(self):
        t = self.curve()
        self.s.valid = False
        self.assertGreaterEqual(self.tripped("cycle", 5), 4)
        self.assertEqual([x for x in self.a.owed if x[1] == "lost"], [("full", "lost", t - 0.2 + 5, t - 0.2 + 35)])

    def test_the_first_cycle_never_comes(self):
        self.a.owed.clear()
        self.s.on()
        self.s.ctl, self.s.valid = "activating", False
        self.assertLessEqual(self.tripped("cycle", 7), 7)
        self.assertEqual([x[1] for x in self.a.owed if x[0] == "full"][:1], ["lost"])
        self.setUp()
        self.s.on()
        self.s.ctl, self.s.valid, self.s.ovr, self.s.rpm = "activating", False, True, 5600
        self.s.run(30)  # full speed is still there: a slow start is no loss
        self.assertEqual(self.a.trips, [])

    def test_what_the_guard_waits_for_is_owed_here_too(self):
        t = self.curve()
        self.s.owes = {"heat": t + 12.0, "absent": t + 14.0}
        self.s.run(3)
        self.assertEqual(self.a.owed, [("heat", "guard-heat", t - 18, t + 12), ("full", "guard-absent", t - 16, t + 14)])  # cooler readings answer only the first

    def test_a_loss_in_the_batch_that_established_full_speed(self):
        self.setUp()
        t = self.clock()
        s = pr.Judge(self.a, t)
        s.on, s.off_since, s.est_at = False, t, None
        for k in (1, 2, 3):
            s._fan(5600, t + k, True, t + k, t + k)
        self.assertIsNotNone(s.est_at)
        s._fan(5600, t + 4, False, t + 4, t + 4)
        self.assertEqual((s.est_at is None, s.dis_at), (False, t + 4))

    def test_never_without_full_speed_or_a_wait_for_it(self):
        self.a.owed.clear()
        self.j.est_at, self.s.rpm = None, 3000
        self.s.run(1)
        self.assertEqual([x[:2] for x in self.a.owed], [("full", "again")])

    def test_the_first_cycle_is_due_even_if_the_override_comes_back(self):
        self.s.on()
        self.s.ctl, self.s.valid = "activating", False
        self.s.run(2)
        self.s.ovr = True  # EC or firmware; the controller has still not reported
        self.assertLessEqual(self.tripped("cycle", 6), 6)

    def test_a_stop_that_was_asked_for_is_not_forgotten(self):
        """The controller changes, or a load is only queued: the 15 s run on."""
        self.curve()
        self.s.attend = 16.0
        self.s.run(1)
        self.assertEqual(len(self.a.stops), 1)
        self.s.on(INV2)  # another start in between
        self.assertLessEqual(self.tripped("stop", 16), 16)
        self.setUp()
        self.curve()
        real = self.s.units

        def queued():
            u = real()
            u[pr.LOADS[0]]["Job"] = "77"
            return u
        with mock.patch.object(self.s, "units", queued):
            self.s.attend = 16.0
            self.s.run(1)
            self.s.ctl, self.s.ovr, self.s.rpm, self.s.status = "inactive", True, 5600, {}
            self.assertLessEqual(self.tripped("stop", 17), 17)

    def test_a_stop_is_over_only_by_what_was_read_after_it(self):
        self.curve()
        self.s.attend = 16.0
        self.s.run(1)
        self.s.attend, self.s.free = 1.0, None  # nobody can say whether workers are left
        self.s.ctl, self.s.ovr, self.s.rpm, self.s.status = "inactive", True, 5600, {}
        self.s.run(3)
        self.assertIsNotNone(self.j.stop_since)
        self.s.free = 14_000_000
        for change in (dict(workers=["prox-fan.service"]), dict(workers=["system-load.slice"]), dict(ctl="deactivating")):  # not all of it is gone
            was = {k: getattr(self.s, k) for k in change}
            for k, v in change.items():
                setattr(self.s, k, v)
            self.s.run(2)
            self.assertIsNotNone(self.j.stop_since, change)
            for k, v in was.items():
                setattr(self.s, k, v)
        self.s.run(1)
        self.assertIsNone(self.j.stop_since)

    def test_what_began_before_the_stop_does_not_end_it(self):
        self.curve()
        self.s.attend = 16.0
        self.s.run(1)
        self.s.attend = 1.0
        self.s.ctl, self.s.ovr, self.s.rpm, self.s.status = "inactive", True, 5600, {}
        for key in ("mgr", "host"):
            real, asked = self.j.see, self.j.stop_since
            self.assertIsNotNone(asked)
            self.j.see = lambda o: real(dict(o, **{key: [(asked - 0.1, at, v) for _, at, v in o[key]]}))
            self.s.run(2)
            self.j.see = real
            self.assertEqual(self.j.stop_since, asked, key)
        self.s.run(1)
        self.assertIsNone(self.j.stop_since)

    def test_energy_has_its_own_time(self):
        """The counter's own: not when the watcher heard of it."""
        t, now = self.j.at["energy"], self.clock()
        self.assertEqual((t, self.j.t0["energy"], self.j.at["power"]), (now - 0.12, now - 1.12, now - 0.05))
        self.s.meter = False
        self.s.run(1)
        self.assertEqual((self.j.at["energy"], self.j.at["power"]), (t, now + 0.95))
        fresh = pr.Judge(self.a, now)
        self.assertEqual((fresh.at["energy"], fresh.read), (now, set()))  # the time without a reading counts, but it is none

    def test_the_curve_at_capped_power(self):
        self.curve()
        self.s.power, self.s.mode = "capped", ("capped", self.clock(), "t")
        self.s.run(1)
        self.assertEqual(self.a.keys(), ["capped-on"])

    def test_a_slow_manager_hides_no_loss(self):
        self.s.ovr = False
        for _ in range(4):  # every answer of systemd is 2 s old when it comes, and Disabled is read again meanwhile
            with mock.patch.object(self.s, "units", lambda: None):
                self.s.second()
            self.j._manager(self.clock() - 1.5, self.clock(), self.s.units())
        self.assertIn("full-lost", self.a.keys())

    def test_a_loss_that_comes_back_is_one_at_once(self):
        for n in (1, 2):
            self.s.temp = None
            self.s.run(4)
            self.s.temp = 50.0
            self.s.run(3)
            self.assertEqual(self.a.keys(), ["temp"] * n)
        self.s.temp = None
        self.s.run(130)
        self.assertEqual(self.a.keys(), ["temp"] * 5)  # one that stays: every minute

    def test_the_expected_stall_only(self):
        for e, quiet in (({"kind": "stall", "invocation": INV}, True), ({"kind": "stall", "invocation": INV2}, False), ({"kind": "other", "invocation": INV}, False)):
            with self.subTest(e):
                self.setUp()
                self.curve()
                self.s.expect, self.s.valid = dict(e, at=self.clock()), False
                self.s.run(20)
                self.assertEqual("cycle" not in self.a.keys(), quiet)
                self.assertIn("lost", [x[1] for x in self.a.owed])  # the cooling is owed all the same
                self.s.run(12)
                self.assertIn("cycle", self.a.keys())  # not for ever
        self.setUp()
        self.curve()
        self.s.expect, self.s.valid, self.s.rpm = {"kind": "stall", "invocation": INV, "at": self.clock()}, False, 700
        self.tripped("floor", 4)  # nor for the fan

    def test_guard(self):
        self.curve()
        self.s.guard_ok = False
        self.assertGreaterEqual(self.tripped("guard", 5), 4)
        self.setUp()
        self.s.gstate, self.s.ginv = "active", GINV
        self.s.run(20)
        self.s.guard_ok = False
        self.assertGreaterEqual(self.tripped("guard", 15), 14)
        self.setUp()
        self.curve()
        self.s.emergency = "x"
        self.s.run(100)
        self.assertEqual(self.a.keys(), ["guard-emergency"])
        self.s.judge = self.j = pr.Judge(self.a, self.clock())  # another watch begins when that guard has long ended
        self.a.trips.clear()
        self.s.ctl, self.s.gstate, self.s.ovr, self.s.rpm, self.s.status = "inactive", "failed", True, 5600, {}
        self.s.run(30)
        self.assertEqual(self.a.trips, [])
        self.s.gstate = "active"
        self.s.run(2)
        self.assertEqual(self.a.keys(), ["guard-emergency"])

    def test_a_dead_guard_under_the_curve(self):
        self.curve()
        self.s.gstate, self.s.guard_ok = "failed", False
        self.tripped("guard", 6)

    def test_heat(self):
        t = self.curve()
        self.s.temp = 91
        self.s.run(1)
        self.assertEqual([x[:2] + (round(x[3] - t),) for x in self.a.owed], [("heat", "hot", 31)])
        self.s.run(12)
        self.assertEqual((self.a.trips, self.a.stops, self.j.halted), ([], [], set()))
        self.s.run(4)
        self.assertEqual(self.j.halted, {INV})  # this controller's end is not its own any more
        self.assertEqual((self.a.trips, len(self.a.stops)), ([], 1))  # asked to stop, as for a guest that is away: no inhibit, no abort
        self.assertEqual([x[:2] for x in self.a.owed], [("heat", "hot")])  # and the heat keeps its own deadline
        self.assertLessEqual(self.tripped("stop", 16), 16)
        self.setUp()
        self.curve()
        self.s.temp = 91
        self.s.run(16)
        self.s.end()
        self.s.ctl, self.s.rpm, self.s.ovr = "inactive", 5600, True
        self.s.run(30)
        self.assertEqual((self.a.trips, len(self.a.stops)), ([], 1))
        self.setUp()
        self.curve()
        self.s.temp = 91
        self.s.run(3)
        self.s.temp = 80
        self.s.run(30)
        self.s.temp = 91
        self.s.run(1)
        self.assertEqual((len(self.a.owed), self.a.trips), (2, []))  # answered by 3 s under it, then a new one
        self.setUp()
        self.a.owed.clear()
        self.s.temp = 97
        self.s.run(60)
        self.assertEqual((self.a.owed, self.a.trips), ([], []))  # at established full speed heat is only watched

    def test_a_failed_reading_is_not_cooler(self):
        """Review 49, 411: the cooler time begins anew, and the heat goes on."""
        self.curve()
        for temp, n in ((91, 11), (80, 2), (None, 1), (80, 1)):
            self.s.temp = temp
            self.s.run(n)
        self.assertEqual((self.j.hot is not None, len(self.a.stops), self.a.trips), (True, 0, []))
        self.s.temp = 91
        self.s.run(2)
        self.assertEqual((len([x for x in self.a.owed if x[0] == "heat"]), len(self.a.stops)), (1, 1))

    def test_the_recorded_quarter_of_an_hour(self):
        """Review 46, 394: every heat is owed its 30 s from its first reading, once, whatever is missing or late; one that goes on for 15 s ends the authority of the controller. Here as if nobody
        else had asked for it before. Every end is owed full speed by its own time, by the name of that start; the first one gets it only after the caps (review 48)."""
        for name, rec in heavy().items():
            with self.subTest(name):
                self.setUp()
                self.s.who = {"nonce": "n0", "gen": 1}
                self.curve()
                want, stops, since, cool, at, last = [], 0, None, None, None, -1.0
                for t, c in rec:
                    self.clock.t += t - last - 1  # the simulated second adds it
                    last = t
                    self.s.temp = c
                    self.s.run(1)
                    now = self.clock()
                    if c is not None and c >= 90:
                        if since is None:
                            want.append(now)
                        since, cool = now if since is None else since, None
                    elif c is not None and since is not None:
                        cool, at = now if cool is None or now - at > 2.5 else cool, now
                        since = None if now - cool >= 3 else since
                    elif c is None:  # a reading that failed is no cooler one (review 49, 411)
                        cool = None
                    self.assertEqual(self.j.hot is not None, since is not None, t)
                    if since is not None and now - since >= 14.95:  # each reading is 0.05 s old when it is judged
                        stops += 1
                        self.assertEqual((len(self.a.stops), self.j.halted), (1, {self.s.inv}), t)
                        self.s.end()
                        self.s.ctl, self.s.rpm, self.s.ovr, self.s.temp = "inactive", 3000, True, 60
                        heat, n, end = self.a.owed[-1], len(self.a.ofs), self.clock()
                        self.s.run(1)
                        (kind, what, from_, by), = self.a.owed[-1:]
                        self.assertEqual((heat[0], kind, what, by, self.a.ofs[n:]), ("heat", "full", "end", from_ + 30, [{"invocation": self.s.inv, "nonce": f"n{stops - 1}", "gen": 1}]))
                        self.assertTrue(end <= from_ <= self.clock(), (end, from_))
                        if stops == 1:
                            fan, temp, capper = collections.deque(), collections.deque(), FakeCapper()
                            e = pr.Enforcer("w", fan, temp, capper)
                            for k, w, a, b in (heat, self.a.owed[-1]):
                                e.owe(k, w, a, b - a, "why")
                            for _ in range(34):
                                self.s.run(1)
                                now = self.clock()
                                fan.append((now - 0.2, now - 0.1, (3000, now - 0.15, True, now - 0.1)))
                                temp.append((now - 0.2, now - 0.1, 60.0))
                                e.step()
                            self.assertTrue(capper.calls and by <= capper.calls[0] < by + 1, (by, capper.calls))
                            self.assertEqual([d["name"] for d in e.left], ["end"])  # the heat is over, the end of control is not answered
                            self.assertIsNone(self.j.est_at)
                        self.s.rpm = 5600
                        self.s.run(8)
                        self.assertIsNone(self.j.hot)
                        self.assertIsNotNone(self.j.est_at)
                        self.assertEqual(self.a.trips, [])
                        owed = [x for x in self.a.owed if x[0] == "heat"]
                        self.a.stops.clear()
                        self.j.halted.clear()
                        self.s.on(f"{stops:032x}")  # another start
                        self.s.who = {"nonce": f"n{stops}", "gen": 1}
                        self.s.run(8)
                        self.a.owed[:] = owed
                        since = cool = None
                got = [(x[2], x[3]) for x in self.a.owed if x[0] == "heat"]
                self.assertEqual([(round(a, 2), round(b, 2)) for a, b in got], [(round(w - 0.05, 2), round(w + 29.95, 2)) for w in want])
                self.assertEqual((self.a.trips, self.a.stops), ([], []))
                self.assertTrue(want and stops)

    def rests(self, mode, gen, seconds=1, **k):
        """The controller's own record while it recovers, rests or starts again; the unit stays active."""
        for _ in range(seconds):
            self.s.status = dict({"mode": mode, "invocation": INV, "gen": gen, "mono": self.clock(), "valid": True, "policy": "p"}, **k)
            self.s.run(1)

    def test_the_rest_after_heat(self):
        self.curve()
        self.s.valid = False  # the records are those of rests()
        self.rests("curve", 1, exp_rpm=2400)
        self.a.owed.clear()
        for gen in (1, 2):
            self.s.ovr, self.s.rpm = True, 5600
            self.rests("recovering", gen, 3)
            self.assertEqual((self.j.on, self.j.rest, [x[:2] for x in self.a.owed]), (False, True, [("full", "end")]))
            self.s.temp = 97
            self.rests("boost", gen, 60)
            self.s.temp = 50.0
            self.assertEqual((self.j.on, self.a.trips, self.a.stops, len(self.a.owed)), (False, [], [], 1))
            self.assertIsNotNone(self.j.est_at)
            self.a.owed.clear()
            self.s.ovr, self.s.rpm = False, 2400
            self.rests("verifying", gen + 1, 3)
            self.assertEqual((self.j.on, self.j.rest), (True, False))
            self.rests("curve", gen + 1, 30, exp_rpm=2400)
            self.assertEqual((self.j.on, self.a.trips, self.a.stops, self.a.owed), (True, [], [], []))

    def test_a_return_that_was_over_before_it_was_seen(self):
        self.curve()
        self.s.valid = False
        self.s.ovr, self.s.rpm = True, 5600
        self.rests("recovering", 1, 5)
        self.a.owed.clear()
        self.rests("recovering", 2, 5)
        self.assertEqual([x[:2] for x in self.a.owed], [("full", "end")])
        self.a.owed.clear()
        self.rests("ending", 2, 5)
        self.assertEqual(self.a.owed, [])  # no control in between
        self.rests("ending", 3, 5)  # review 45, 294: a return that failed at once
        self.assertEqual([x[:2] for x in self.a.owed], [("full", "end")])

    def test_a_first_start_of_which_only_the_last_word_is_seen(self):
        """Review 48, 408: its end is owed by its own name."""
        for ctl in ("deactivating", "inactive"):
            with self.subTest(ctl):
                self.setUp()
                self.a.owed.clear()
                self.a.ofs.clear()
                self.s.ctl, self.s.inv = ctl, INV
                self.s.status = {"mode": "stopped", "by": INV, "nonce": "n", "gen": 1, "mono": self.clock() + 0.5, "policy": "p"}
                self.s.run(1)
                self.assertEqual(([x[:2] for x in self.a.owed], self.a.ofs), ([("full", "end")], [{"invocation": INV, "nonce": "n", "gen": 1}]))

    def test_the_name_of_a_start_from_the_record_of_its_run(self):
        """Review 49, 408: the last word names no start, but the controller wrote it down; also if that is seen only later, for the same duty."""
        whole = {"invocation": INV, "nonce": "n", "gen": 1}
        for late in (False, True):
            for run, of in ((whole, whole), (dict(whole, invocation=INV2), None), (dict(whole, nonce="other"), None)):
                with self.subTest(late=late, run=run):
                    self.setUp()
                    self.a.owed.clear()
                    self.a.ofs.clear()
                    self.s.ctl, self.s.inv = "inactive", INV
                    self.s.status = {"mode": "stopped", "by": INV, "nonce": "n" if run["nonce"] != "n" else None, "mono": self.clock() + 0.5}
                    self.s.record = None if late else run
                    self.s.run(1)
                    before = dict(whole, nonce=self.s.status["nonce"], gen=None)
                    self.assertEqual(([x[:2] for x in self.a.owed], self.a.ofs, self.a.named), ([("full", "end")], [before if late else of or before], []))
                    self.s.record = run
                    self.s.run(3)
                    self.assertEqual((len(self.a.owed), self.a.named), (1, [of] if late and of else []))

    def enforced(self):
        """Its duties go to a real Enforcer, which reads what the machine of this test shows; one second of both."""
        fan = collections.deque()
        enf = pr.Enforcer("watcher", fan, collections.deque(), FakeCapper())
        self.a.owe, self.a.owing = enf.owe, enf.owing

        def second(n=1):
            for _ in range(n):
                self.s.run(1)
                t = self.clock()
                fan.append((t - 0.1, t - 0.05, (self.s.rpm, t - 0.08, self.s.ovr, t - 0.06)))
                enf.step()
        return enf, second

    def ends(self):
        return [pr.rj(f) for f in sorted(pr.glob.glob(pr.RUN + "/duty/*-full-end.json"))]

    def test_a_name_that_comes_after_the_answer(self):
        """Review 50, 408: the archived duty gets it, and nothing is owed again."""
        self.s.ctl, self.s.inv = "inactive", INV
        self.s.status = {"mode": "stopped", "by": INV, "nonce": "n", "mono": self.clock()}
        enf, second = self.enforced()
        second(6)
        self.assertEqual(len(self.ends()), 1)
        (d,), whole = self.ends(), {"invocation": INV, "nonce": "n", "gen": 1}
        self.assertEqual((enf.left, pr.duties(), d["of"]), ([], [], dict(whole, gen=None)))
        self.s.status = {}  # what was known of it stays known
        for record, of in ((dict(whole, nonce="other"), d["of"]), (whole, whole), (dict(whole, gen=2), whole)):
            self.s.record = record
            second(2)
            self.assertEqual((enf.left, pr.duties(), self.ends()), ([], [], [dict(d, of=of)]))

    def rested(self):
        """Its first start was over after heat, and that is owed for and answered."""
        self.setUp()
        self.curve()
        self.s.valid, self.s.ovr, self.s.rpm = False, True, 5600
        self.rests("boost", 1, 5, nonce="n")
        self.assertEqual(self.j.rest, True)
        return self.enforced()

    def test_a_return_that_nobody_saw(self):
        """Reviews 50 to 53, 408: it was over between two looks, and its last word names no start. It is owed for at once, by the time of that word; the controller's own record says now or
        later which one it was, maybe when that word is gone or another controller is there. If it was the one before, that is one more proof of its end, and nothing is owed again, also when that record cannot be read any more."""
        for late, then in ((0, "same"), (2, "same"), (2, "gone"), (8, "gone"), (2, "another"), (8, "another")):
            for record, n in (({"nonce": "n", "gen": 2}, 1), ({"nonce": "n", "gen": 1}, 1 if late else 0), ({"nonce": "other", "gen": 2}, None)):
                with self.subTest(late=late, then=then, record=record):
                    enf, second = self.rested()
                    open_ = {"invocation": INV, "nonce": "n", "gen": None}
                    self.s.ctl, self.s.status = "inactive", {"mode": "stopped", "by": INV, "mono": self.clock()}
                    at = self.clock() + 1
                    if late:
                        second(1)
                        self.assertEqual([(d["since"], d["by"], d["of"]) for d in enf.left], [(at, at + pr.ANSWER_S, open_)])
                        if then == "another":
                            self.s.ctl, self.s.inv = "active", INV2
                        if then != "same":
                            self.s.status = {}
                        second(late - 1)
                        self.assertEqual([x["of"] for x in self.ends()], [open_])
                    self.s.record = dict(record, invocation=INV)
                    second(6)
                    self.s.record = None
                    second(7)
                    of = open_ if n is None else dict(record, invocation=INV)
                    self.assertEqual(([(x["of"], x["since"], x["by"]) for x in self.ends()], enf.left, pr.duties()), ([] if n == 0 else [(of, at, at + pr.ANSWER_S)], [], []))
                    self.assertEqual([x["late"] for f in pr.glob.glob(pr.RUN + "/duty/*-full-end.json") for x in pr.met(f).values()], [False] * len(self.ends()))
                    self.assertEqual((self.j.on, self.j.inv), (then == "another", INV2 if then == "another" else INV))
                    if then != "another":  # that one reports nothing here
                        self.assertEqual(self.a.trips, [])

    def test_a_name_after_the_answer_in_permanent_use(self):
        """Review 53, 408: no file is kept there, but the journal binds the name to that duty and its answer, once, and nothing is owed again."""
        for then in ("same", "another"):
            for gen in (1, 2):
                with self.subTest(then=then, gen=gen), mock.patch.object(pr, "ATTENDED", False):
                    enf, second = self.rested()
                    self.s.ctl, self.s.status = "inactive", {"mode": "stopped", "by": INV, "mono": self.clock()}
                    second(1)
                    at = self.clock()
                    self.assertEqual([(d["since"], d["by"]) for d in enf.left], [(at, at + pr.ANSWER_S)])
                    if then == "another":
                        self.s.ctl, self.s.inv, self.s.status = "active", INV2, {}
                    second(7)
                    self.assertEqual((enf.left, os.listdir(pr.RUN + "/duty")), ([], []))
                    pr.log.reset_mock()
                    self.s.record = {"invocation": INV, "nonce": "n", "gen": gen}
                    second(3)
                    said = [c.args[0] for c in pr.log.call_args_list if c.args[0].startswith("NAMED ")]
                    self.assertEqual(len(said), 1)
                    self.assertEqual(json.loads(said[0][said[0].rindex("{"):]), self.s.record)
                    self.assertIn(f"{os.path.basename(pr.duty_file('full', 'end', at))}, since {at:.1f}, by {at + pr.ANSWER_S:.1f}, answer {{'how': ", said[0])
                    self.assertIn("'late': False", said[0])
                    self.assertEqual((enf.left, os.listdir(pr.RUN + "/duty")), ([], []))

    def test_an_end_without_its_name_goes_to_the_reserve_at_once(self):
        """Reviews 52 and 53, 418 and 420: with its own deadline, whatever becomes of this process and whatever its name turns out to be; and lost full speed is seen as ever."""
        enf, second = self.rested()
        told = []
        enf.copied = lambda: told.append([(d["since"], d["by"]) for d in enf.left])
        self.s.ctl, self.s.status, self.s.rpm = "inactive", {"mode": "stopped", "by": INV, "mono": self.clock()}, 3000
        second(1)
        t = self.clock()
        self.assertEqual(told, [[(t, t + pr.ANSWER_S)]])
        second(19)
        self.assertIn("full-lost", str(self.a.trips))
        self.s.record = {"invocation": INV, "nonce": "n", "gen": 1}
        second(9)
        self.assertEqual([(d["of"], d["since"], d["by"]) for d in enf.left if d["name"] == "end"], [(self.s.record, t, t + pr.ANSWER_S)])
        self.assertEqual(enf.capper.calls, [])
        second(2)
        self.assertEqual(enf.capper.calls[:1], [t + pr.ANSWER_S])

    def test_the_last_word_after_an_end_that_was_seen(self):
        """It says nothing new, although it names no start."""
        self.curve()
        self.s.valid = False
        self.rests("curve", 1, nonce="n")
        enf, second = self.enforced()
        self.s.ctl, self.s.ovr, self.s.rpm = "inactive", True, 5600
        second(2)
        self.s.status = {"mode": "stopped", "by": INV, "mono": self.clock()}
        second(3)
        self.assertEqual([x["of"] for x in self.ends()], [{"invocation": INV, "nonce": "n", "gen": 1}])

    def test_a_return_that_systemd_already_stops(self):
        """Review 46, 294: whatever comes first, systemd's answer or the record, and whether or not the override was seen off."""
        for seen_off in (False, True):
            for mode in ("ending", "verifying", "stopped"):  # review 47, 294: recovered between two looks, so only its last word is seen
                for lag in (0, 1):
                    with self.subTest(mode, seen_off=seen_off, lag=lag):
                        self.setUp()
                        self.curve()
                        self.s.valid = False
                        self.s.ovr, self.s.rpm = True, 5600
                        self.rests("boost", 1, 5, nonce="n")
                        self.a.owed.clear()
                        self.a.ofs.clear()
                        if seen_off:
                            self.s.ovr = False
                            self.rests("boost", 1, 1, nonce="n")  # the record was read just before the new one was written
                            self.s.ovr = True
                        elif lag:
                            self.s.ctl = "deactivating"
                            self.rests("boost", 1, 1, nonce="n")
                        self.assertEqual(self.a.owed, [])
                        self.s.ctl = "deactivating"
                        if not seen_off:
                            self.rests("ending", 2, 1, nonce="of another start")
                            self.assertEqual(self.a.ofs, [])
                        self.rests(mode, 2, 1, nonce="n", **({"by": INV, "invocation": None} if mode == "stopped" else {}))
                        self.assertEqual((self.a.trips, [x[:2] for x in self.a.owed], self.a.ofs), ([], [("full", "end")], [{"invocation": INV, "nonce": "n", "gen": 2}]))
                        self.rests("ending", 2, 5, nonce="n")
                        self.assertEqual((self.a.trips, len(self.a.owed), self.j.on), ([], 1, False))
                        self.assertIsNotNone(self.j.est_at)

    def test_full_speed_is_owed_all_through_the_rest(self):
        self.curve()
        self.s.valid = False
        self.s.ovr, self.s.rpm = True, 5600
        self.rests("boost", 1, 10)
        self.s.ovr = False
        self.rests("boost", 1, 3)
        self.assertIn("full-lost", self.a.keys())

    def test_a_stop_reaches_a_controller_that_rests(self):
        """It would come back otherwise, unattended."""
        self.curve()
        self.s.valid = False
        self.s.ovr, self.s.rpm = True, 5600
        self.rests("boost", 1, 5)
        self.s.attend = 99.0
        self.rests("boost", 1, 3)
        self.assertEqual((len(self.a.stops), self.a.trips, self.j.halted), (1, [], {INV}))

    def test_power(self):
        for state, mode, key, capped, owed in (("other", "stock", "power", 0, 1), ("capped", "stock", "capped", 1, 0), ("low", "stock", "capped", 1, 0), ("stock", "capped", "power", 0, 1),
                                               ("other", "capped", "power", 0, 1)):
            with self.subTest(state, mode=mode):
                self.setUp()
                self.a.owed.clear()
                self.s.power, self.s.mode = state, (mode, self.clock(), "t")
                self.s.run(1)
                self.assertEqual(self.a.trips, [])  # one sample may be older than the mode
                self.s.run(1)
                self.assertEqual(self.a.keys()[:1], [{"power": "power-state"}.get(key, key)])
                self.assertEqual((len(self.a.capped), len(self.a.owed)), (capped, owed))
                if owed:
                    self.assertEqual((self.a.owed[0][0], self.a.owed[0][3]), ("power", self.a.owed[0][2]))  # due at once
        for state, mode in (("capped", "capped"), ("low", "capped"), ("other", "moving")):
            self.setUp()
            self.s.power, self.s.mode = state, (mode, self.clock(), "t")
            self.s.run(18)
            self.assertEqual(self.a.trips, [], (state, mode))
        self.s.run(4)
        self.assertIn("power-moving", self.a.keys())  # a restoration that does not end
        self.setUp()
        self.s.power = None
        self.assertGreaterEqual(self.tripped("power-unreadable", 6), 5)

    def test_attendance_and_vm(self):
        self.s.attend = 99.0
        self.s.run(30)
        self.assertEqual((self.a.stops, self.a.trips), ([], []))  # nothing runs: nothing to stop
        for name, bad, after in (("attend", 16.0, 1), ("attend", None, 1), ("vm", None, 27), ("free", 1_000_000, 3), ("pressure", 21.0, 3), ("free", None, 11)):
            with self.subTest(name):
                self.setUp()
                self.curve()
                setattr(self.s, name, bad)
                self.s.run(after)
                self.assertEqual((len(self.a.stops), self.a.trips), (1, []))
                self.s.run(10)
                self.assertEqual((len(self.a.stops), self.a.trips), (1, []))
                self.s.run(6)
                self.assertEqual(self.a.keys()[:1], ["stop"])  # it was not obeyed
        self.setUp()
        self.s.workers = ["prox-fan-load@16.service"]  # an inactive unit with workers left
        self.s.attend = 16.0
        self.s.run(1)
        self.s.attend = 1.0  # the reason is gone again, the workers are not
        self.s.run(16)
        self.assertEqual((len(self.a.stops), self.a.keys()), (1, ["stop"]))

    def test_other_trips(self):
        self.s.peer = ("k" * 32, 6.5)
        self.s.run(100)
        self.assertEqual(self.a.keys(), ["keeper-kkkkkkkk"])
        self.s.peer = ("m" * 32, 6.5)
        self.s.run(2)
        self.assertEqual(self.a.keys()[1:], ["keeper-mmmmmmmm"])
        self.setUp()
        self.curve()
        self.s.inhibit = True
        self.assertGreaterEqual(self.tripped("inhibit", 6), 5)
        self.setUp()
        self.s.crit = ([3], [])
        self.s.run(5)
        self.assertEqual(self.a.keys(), ["critical"])
        self.setUp()
        with mock.patch.object(self.s, "units", lambda: None):
            self.assertGreaterEqual(self.tripped("mgr", 6), 5)


class FakeCrew:
    """Does it at once."""

    def __init__(self, zones_=()):
        self.sent, self.busy, self.broken, self.undone, self.whole, self.zones = [], {}, (), [], True, zones_

    def send(self, key, fn, *args, most=20, here=True):
        self.sent.append(key)
        if key[0] in self.broken:
            if here:
                self.undone.append((fn, args))
            return here
        try:
            fn(*args)
        except Exception:
            pass
        return True

    def last_resort(self):
        if self.undone:
            fn, args = self.undone.pop(0)
            fn(*args)
            return True
        return False


class FakeCapper:
    def __init__(self):
        self.ok_at, self.calls, self.works, self.crew = None, [], True, FakeCrew()

    def step(self, why):
        self.calls.append(pr.clock())
        if self.works:
            self.ok_at = pr.clock()


class EnforcerTest(Base):
    def setUp(self):
        super().setUp()
        self.fan, self.temp, self.capper = collections.deque(), collections.deque(), FakeCapper()
        self.e = pr.Enforcer("test", self.fan, self.temp, self.capper)

    def run_for(self, seconds, rpm=5600, on=True, temp=50.0):
        for _ in range(seconds):
            self.clock.t += 1
            t = self.clock()
            self.fan.append((t - 0.2, t - 0.1, (rpm, t - 0.15, on, t - 0.1)))
            self.temp.append((t - 0.2, t - 0.1, temp))
            self.e.step()

    def met(self, name, by="test"):
        for d in os.listdir(pr.RUN + "/duty"):
            if name in d and d.endswith(f".{by}.met"):
                return pr.rj(f"{pr.RUN}/duty/{d}")
        return None

    def test_another_process_discharges_nothing(self):
        other = pr.Enforcer("other", collections.deque(), collections.deque(), FakeCapper())
        t = self.clock()
        pr.owe("full", "x", t, 30, "why")
        self.run_for(1, rpm=3000)
        other.step()
        for k in (0.5, 1.5, 2.5):
            other.proof.add(5600, t + k, True, t + k, t + k)
        other.step()
        self.assertEqual((other.left, (self.met("x", "other") or {}).get("late"), pr.duties()), ([], False, []))
        self.run_for(30, rpm=3000)
        self.assertEqual(self.capper.calls[:1], [t + 30])
        self.assertEqual(pr.met(pr.duty_file("full", "x", t)), {"other": self.met("x", "other")})

    def stages(self, meanwhile):
        """`meanwhile`() comes once, after a record was prepared and before it gets its name."""
        real, once = pr.pf.write_json_atomic, [1]

        def write(*a):
            real(*a)
            if once:
                once.pop()
                meanwhile()
        return mock.patch.object(pr.pf, "write_json_atomic", write)

    def test_the_first_record_of_a_duty_comes_after_its_name(self):
        """Review 51, 416: it was still on its way to the disk when the name was known; the file keeps the name."""
        jobs, whole, t = [], {"invocation": INV, "nonce": "n", "gen": 1}, self.clock()
        self.capper.crew.send = lambda key, fn, *a, **k: jobs.append((fn, a)) or True
        for by in ("owe", "publish"):
            with self.subTest(by):
                e = pr.Enforcer("test", self.fan, self.temp, self.capper)
                jobs.clear()
                e.owe("full", by, t, 30, "why", dict(whole, gen=None))
                if by == "publish":
                    jobs.clear()
                    e.publish()
                e.owe("full", by, t, 30, "why", whole)
                self.assertEqual(len(jobs), 2)
                with self.stages(lambda: jobs[1][0](*jobs[1][1])):
                    jobs[0][0](*jobs[0][1])
                self.assertEqual(pr.rj(pr.duty_file("full", by, t)), {"kind": "full", "name": by, "since": t, "by": t + 30, "why": "why", "of": whole})
        self.assertEqual(len(os.listdir(pr.RUN + "/duty")), 2)

    def test_a_missed_deadline_of_the_permanent_watcher_wants_a_review(self):
        """Review 65, 453: once, as soon as it can be written, also when the cooling comes back; by the watcher alone."""
        for me, attended, n in (("watcher", False, 1), ("watcher", True, 0), ("watch reserve", False, 0), ("watch stop hook", False, 0)):
            with self.subTest(me=me, attended=attended):
                self.setUp()
                self.e, t, said, broken = pr.Enforcer(me, self.fan, self.temp, self.capper), self.clock(), [], [1, 1]

                def inhibit(why, at):
                    return False if broken and broken.pop() else said.append(why) or True
                with mock.patch.object(pr, "ATTENDED", attended), mock.patch.object(pr.pf, "set_inhibit", inhibit):
                    self.e.owe("full", "start", t, 30, "the watch starts")
                    self.run_for(29, rpm=1900)
                    self.assertEqual((said, len(broken), self.capper.calls), ([], 2, []))
                    self.run_for(4, rpm=1900)
                    self.assertEqual((said, self.e.unsaid, self.capper.calls[:1]), ([], n == 1, [t + 30]))
                    self.run_for(12, rpm=1900)
                    self.assertEqual((len(said), self.e.unsaid), (n, False))
                    self.assertTrue(all("full start" in x and f"due by {t + 30:.1f}" in x for x in said), said)
                    self.run_for(6)
                    self.assertEqual((self.e.left, len(said), self.e.missed), ([], n, {}))

    def test_two_missed_deadlines_and_caps_that_are_verified_late(self):
        """Review 66, 453: the second duty is overdue and answered in one and the same look, after caps that were due for the first."""
        self.e, t, said = pr.Enforcer("watcher", self.fan, self.temp, self.capper), self.clock(), []
        self.capper.works = False
        with mock.patch.object(pr, "ATTENDED", False), mock.patch.object(pr.pf, "set_inhibit", lambda why, at: said.append(why) or True):
            self.e.owe("full", "start", t, 30, "the watch starts")
            self.e.owe("heat", "hot", t + 1.5, 30, "95 C")
            self.run_for(31, rpm=1900, temp=95.0)
            self.assertEqual((len(said), len(self.capper.calls)), (1, 2))
            for k in (31.05, 32.0, 32.95):
                self.e.proof.add(5600, t + k, True, t + k, t + k)
            self.clock.t = t + 33.5
            self.capper.ok_at = t + 33.2
            self.e.step()
            self.assertEqual((self.e.left, len(self.capper.calls)), ([], 2))
            self.assertEqual([(x in said[0], y in said[-1]) for x, y in (("full start", "heat hot"), (f"due by {t + 30:.1f}", f"due by {t + 31.5:.1f}"))], [(True, True)] * 2)
            self.run_for(3)
            self.assertEqual((len(said), self.e.missed), (2, {}))

    def test_a_file_that_comes_back_is_removed_again(self):
        """Reviews 53 to 56, 421, 424 and 429: a late write or a removal that failed, in permanent use; and at every end what is answered, and only that."""
        t, late = self.clock(), lambda: pr.owe("full", "x", t, 30, "why")
        with mock.patch.object(pr, "ATTENDED", False):
            self.e.owe("full", "x", t, 30, "why")
            self.run_for(4)
            self.assertEqual((self.e.left, os.listdir(pr.RUN + "/duty")), ([], []))
            late()
            self.run_for(2)
            self.assertEqual((self.e.left, os.listdir(pr.RUN + "/duty"), self.capper.calls), ([], [], []))
            late()
            self.e.owe("full", "y", self.clock(), 30, "why")
            pr.settled(self.e)
            self.assertEqual([d["name"] for d in pr.duties()], ["y"])

    def test_who_takes_over_has_time_for_readings_of_its_own(self):
        """Review 56, 424, 428 and 429: in permanent use, for cooling, and by no more than that."""
        for attended, kind, rpm, late in ((False, "full", 5600, None), (False, "full", 3000, 1 + pr.TAKEN_S), (False, "heat", 3000, 1 + pr.TAKEN_S), (False, "power", 5600, 1), (True, "full", 3000, 1)):
            for how in ("file", "copy"):
                with self.subTest(attended=attended, kind=kind, rpm=rpm, how=how), mock.patch.object(pr, "ATTENDED", attended):
                    self.setUp()
                    t = self.clock()
                    if how == "file":
                        pr.owe(kind, "x", t - 40, 30, "why")
                    self.clock.t += 1
                    if how == "copy":
                        self.e.hold([{"kind": kind, "name": "x", "since": t - 40, "by": t - 10, "why": "why", "of": None, "file": pr.duty_file(kind, "x", t - 40)}])
                    self.clock.t -= 1
                    self.run_for(20, rpm=rpm, temp=95.0)
                    self.assertEqual([x - t for x in self.capper.calls[:1]], [] if late is None else [late])
                    if late is None:
                        self.assertEqual(self.e.left, [])

    def test_an_old_file_that_is_found_during_control(self):
        """Review 57, 436: the scan came late; full speed was there after that duty began, and nothing needs it now. What began later needs new readings."""
        with mock.patch.object(pr, "ATTENDED", False):
            pr.owe("full", "old", self.clock() - 60, 30, "why")
            self.capper.crew.broken = ("store",)
            self.run_for(5)
            self.assertIs(self.e.scanned, False)
            self.run_for(5, rpm=2000, on=False)
            self.capper.crew.broken = ()
            self.run_for(20, rpm=2000, on=False)
            self.assertEqual((self.e.scanned, self.e.left, self.capper.calls, os.listdir(pr.RUN + "/duty")), (True, [], [], []))
            t = self.clock()
            pr.owe("full", "new", t - 22, 30, "why")
            self.run_for(20, rpm=2000, on=False)
            self.assertEqual(self.capper.calls[:1], [t + 8])

    def test_a_folder_that_cannot_be_read_is_no_empty_one(self):
        """Review 58, 436: what is in it is not known yet."""
        with mock.patch.object(pr, "ATTENDED", False):
            pr.pf.write_json_atomic(pr.RUN + "/duty/000000000001-full-bad.json", [1])
            with mock.patch.object(pr.os, "listdir", side_effect=OSError(5, "I/O")):
                self.run_for(5)
                self.assertEqual((self.e.scanned, self.e.looked, self.e.left, self.capper.calls), (False, None, [], []))
            self.run_for(3)
            self.assertEqual((self.e.scanned, len(self.capper.calls) > 0), (True, True))

    def test_answered_duties_cost_no_look_of_their_own(self):
        """They pile up in a session, and the folder is read twice a second: 720 of them took a whole CPU core in the attended run of 2026-12-27."""
        for i in range(50):
            pr.owe("heat", "hot", 900.0 + i, 30, "why")
            pr.pf.write_json_atomic(pr.duty_file("heat", "hot", 900.0 + i)[:-5] + ".keeper.met", {"how": "x", "at": 901.0 + i, "late": False})
        pr.owe("full", "x", 990.0, 30, "why")
        real, asked = pr.glob.glob, []
        with mock.patch.object(pr.glob, "glob", lambda f: asked.append(f) or real(f)):
            self.assertEqual([d["name"] for d in pr.duties()], ["x"])
        self.assertEqual(asked, [pr.duty_file("full", "x", 990.0)[:-5] + ".*.met"])

    def test_a_damaged_duty_holds_up_no_other(self):
        """Review 56, 430: it parses, but is none."""
        t = self.clock()
        good = {"kind": "full", "name": "x", "since": t, "by": t + 30, "why": "w", "of": None}
        for bad in ({"since": 100, "by": 130}, [1], dict(good, kind="x"), dict(good, kind=[]), dict(good, name=None), dict(good, why=3), dict(good, of=5), dict(good, by="1"), dict(good, by=10 ** 400), dict(good, by=t - 1)):
            with self.subTest(str(bad)[:60]):
                self.setUp()
                self.capper.works = False
                pr.pf.write_json_atomic(pr.RUN + "/duty/000000000001-full-bad.json", bad)
                pr.owe("full", "late", self.clock() - 40, 30, "why")
                self.run_for(3, rpm=3000)
                self.assertEqual(([d["kind"] for d in self.e.left], len(self.capper.calls)), (["power", "full"], 3))
        self.assertEqual(pr.sound(good, "f"), dict(good, file="f"))

    def test_a_duty_that_another_process_answers_while_it_is_read(self):
        """Review 55, 425: it is gone between the look at the folder and at the file, and that is no emergency in permanent use. In a session no file goes away."""
        real = pr.pf.read_json

        def read(path):
            if path.endswith("-full-x.json"):
                pr.pf.remove(path)
            return real(path)
        for attended, caps in ((False, 0), (True, 1)):
            with self.subTest(attended=attended), mock.patch.object(pr, "ATTENDED", attended), mock.patch.object(pr.pf, "read_json", read):
                self.capper.calls.clear()
                pr.owe("full", "x", self.clock(), 30, "why")
                self.run_for(3)
                self.assertEqual(len(self.capper.calls[:1]), caps)

    def test_what_is_kept_for_a_name_has_an_end(self):
        """Review 53, 408: in permanent use the last eight."""
        with mock.patch.object(pr, "ATTENDED", False):
            for k in range(10):
                self.e.owe("full", f"end{k}", self.clock(), 30, "why", {"invocation": INV, "nonce": "n", "gen": None})
            self.e.owe("full", "whole", self.clock(), 30, "why", {"invocation": INV, "nonce": "n", "gen": 1})
            self.run_for(5)
        self.assertEqual((self.e.left, [d["name"] for d in self.e.kept.values()]), ([], [f"end{k}" for k in range(2, 10)]))

    def test_without_a_disk(self):
        self.capper.crew.broken = ("record",)
        t = self.clock()
        with mock.patch.object(pr, "duties", mock.Mock(side_effect=OSError)):
            self.e.owe("full", "x", t, 30, "why")
            self.e.owe("full", "y", t, 30, "why")
            self.run_for(31, rpm=3000)
        self.assertEqual((os.listdir(pr.RUN + "/duty"), self.capper.calls), ([], [t + 30, t + 31]))
        self.run_for(4)
        self.assertEqual(self.e.left, [])  # one that cannot be recorded does not keep the next one waiting

    def test_the_earlier_deadline_stays(self):
        t = self.clock()
        self.e.owe("full", "x", t, 30, "why")
        self.e.owe("full", "x", t + 5, 30, "why")
        self.assertEqual([d["by"] for d in self.e.left], [t + 30])
        self.e.owe("full", "x", t - 5, 30, "why")
        self.assertEqual(sorted(d["by"] for d in self.e.left), [t + 25, t + 30])

    def test_a_name_that_comes_later_changes_no_deadline(self):
        """Review 49, 408."""
        t, of = self.clock(), {"invocation": INV, "nonce": "n", "gen": 1}
        self.e.owe("full", "end", t, 30, "why", dict(of, gen=None))
        self.clock.t += 5
        self.e.owe("full", "end", t, 30, "why", of)
        (d,), (there,) = self.e.left, pr.duties()
        self.assertEqual((d["of"], d["by"], there), (of, t + 30, d))

    def test_each_start_has_its_own_duty(self):
        """Review 46, 392: the end of one start is no answer for another; the same end is owed once."""
        t, of = self.clock(), [{"invocation": INV, "nonce": "n", "gen": g} for g in (1, 2)]
        for k, g in enumerate((0, 1, 0)):
            self.e.owe("full", "end", t + k, 30, "why", of[g])
        self.assertEqual([(d["by"], d["of"]) for d in self.e.left], [(t + 30, of[0]), (t + 31, of[1])])
        self.assertEqual([d["of"] for d in pr.duties()], of)

    def test_a_restoration_that_does_not_end(self):
        pr.set_power_mode("moving", "x")
        t = self.clock()
        self.run_for(25)
        self.assertEqual(self.capper.calls[:1], [t + 21])

    def test_full_speed_in_time(self):
        self.run_for(5)
        pr.owe("full", "x", self.clock(), 30, "why")
        self.run_for(2)
        self.assertIsNone(self.met("x"))  # the readings before it do not count
        self.run_for(1)
        self.assertIs((self.met("x") or {}).get("late"), False)
        self.assertEqual((self.capper.calls, pr.duties()), ([], []))

    def test_caps_at_the_deadline_and_not_before(self):
        for bad in (dict(rpm=4400), dict(on=False), dict(on=None), dict(rpm=None)):
            with self.subTest(bad):
                self.setUp()
                t = self.clock()
                pr.owe("full", "x", t, 30, "why")
                pr.owe("full", "y", t + 5, 30, "a later one does not extend it")
                self.run_for(29, **bad)
                self.assertEqual(self.capper.calls, [])
                self.run_for(1, **bad)
                self.assertEqual(self.capper.calls, [t + 30])

    def test_late_cooling_needs_the_caps(self):
        self.capper.works = False
        pr.owe("full", "x", self.clock(), 30, "why")
        self.run_for(31, rpm=3000)
        self.run_for(10)
        self.assertIsNone(self.met("x"))
        self.assertGreater(len(self.capper.calls), 5)
        self.capper.works = True
        self.run_for(2)
        self.assertIs((self.met("x") or {}).get("late"), True)

    def test_a_reading_complete_in_time_but_judged_late(self):
        pr.owe("full", "x", self.clock(), 30, "why")
        t = self.clock()
        for k in (27, 28, 29.9):
            self.fan.append((t + k, t + k, (5600, t + k, True, t + k)))
        self.clock.t += 33
        self.e.step()
        self.assertEqual(((self.met("x") or {}).get("late"), self.capper.calls), (False, []))
        self.setUp()
        pr.owe("full", "x", self.clock(), 30, "why")
        for k in (27, 28, 30.1):
            self.fan.append((t + k, t + k, (5600, t + k, True, t + k)))
        self.clock.t += 33
        self.e.step()
        self.assertEqual(len(self.capper.calls), 1)

    def test_heat_is_answered_by_cooling_down(self):
        pr.owe("heat", "hot", self.clock(), 30, "90 C")
        self.run_for(10, rpm=2500, on=False, temp=90.0)
        self.run_for(2, rpm=2500, on=False, temp=80.0)
        self.run_for(1, rpm=2500, on=False, temp=90.0)
        self.run_for(3, rpm=2500, on=False, temp=80.0)
        self.assertIsNone(self.met("hot"))
        self.run_for(1, rpm=2500, on=False, temp=80.0)
        self.assertIs((self.met("hot") or {}).get("late"), False)
        pr.owe("full", "x", self.clock(), 30, "why")
        self.run_for(12, rpm=2500, on=False, temp=50.0)
        self.assertIsNone(self.met("-x"))  # a cool CPU answers heat only

    def test_power_is_met_by_verified_caps(self):
        self.capper.works = False
        self.run_for(5)
        pr.owe("power", "demo", self.clock(), 0, "why")
        self.run_for(5)
        self.assertEqual((self.met("demo"), len(self.capper.calls)), (None, 5))
        self.capper.works = True
        self.run_for(2)
        self.assertIsNotNone(self.met("demo"))

    def test_an_unreadable_duty_is_due(self):
        with open(pr.RUN + "/duty/000000001000-full-x.json", "w") as f:
            f.write("{")
        self.run_for(1)
        self.assertEqual(len(self.capper.calls), 1)

    def test_the_answer_to_the_challenge(self):
        """Its own proof and its own reading of the disk, both begun after the question; and nothing owed."""
        self.run_for(10)
        answer = lambda: pr.rj(pr.RUN + "/challenge.test.json")
        ask = lambda: pr.pf.write_json_atomic(pr.RUN + "/challenge.json", {"id": "q", "at": self.clock()})
        self.assertFalse(self.e.wanted)
        ask()
        self.run_for(1)
        self.assertTrue(self.e.wanted)
        self.run_for(1)
        self.assertIsNone(answer())  # the readings of before count for nothing
        with mock.patch.dict(os.environ, INVOCATION_ID=INV):
            self.run_for(2)
        self.assertEqual((answer()["id"], answer()["invocation"], self.e.wanted), ("q", INV, False))
        os.remove(pr.RUN + "/challenge.test.json")
        self.run_for(5)
        self.assertIsNone(answer())  # once
        for slow in (True, False):
            pr.pf.write_json_atomic(pr.RUN + "/challenge.json", {"id": f"q{slow}", "at": self.clock() + 1.5})
            self.run_for(1)
            if slow:  # a reading of the disk that began before the question and does not end
                self.e.capper.crew.broken = ("store",)
                self.run_for(8)
                self.assertIsNone(answer())
                self.e.capper.crew.broken = ()
                self.run_for(2)
            else:
                self.e.owe("power", "x", self.clock(), 99, "owed")
                self.run_for(8)
                self.assertIsNone(answer())
                self.e.owed.clear()
                self.run_for(1)
            self.assertEqual(answer()["id"], f"q{slow}")
            os.remove(pr.RUN + "/challenge.test.json")

    def test_a_reading_under_way_answers_nothing(self):
        """The fan speed was asked for just before the challenge and came just after it."""
        proof, q = pr.Proof(), 1000.0
        for k in range(3):
            proof.add(5600, q + 0.1 + k, True, q + 0.2 + k, q - 0.1 + k)
        self.assertIsNone(proof.at(q))
        proof.add(5600, q + 3.1, True, q + 3.2, q + 2.9)
        self.assertEqual(proof.at(q), q + 3.2)
        pr.pf.write_json_atomic(pr.RUN + "/challenge.json", {"id": "q", "at": self.clock() + 0.9})
        for k in range(5):
            self.clock.t += 1
            t = self.clock()
            self.fan.append((t - 0.15, t - 0.05, (5600, t - 0.08, True, t - 0.05)))
            self.e.step()
            self.assertEqual(os.path.exists(pr.RUN + "/challenge.test.json"), k > 2, k)  # the reading at k = 0 began 0.05 s too early

    def test_a_restarted_process_keeps_what_was_owed(self):
        pr.owe("full", "x", self.clock(), 30, "why")
        self.run_for(20, rpm=2000)
        self.e = pr.Enforcer("another", self.fan, self.temp, self.capper)
        t = self.clock()
        self.run_for(11, rpm=2000)
        self.assertEqual(self.capper.calls[:1], [t + 10])


@POSIX
class CapperTest(Base):
    def setUp(self):
        super().setUp()
        fixture.build(self.root)
        self.follow = True
        self.reg = fixture.register(self.root)

        def msr(fd, reg):
            if self.follow:
                self.reg = fixture.register(self.root)
            return {0x606: 0xA0E03, 0x610: self.reg, 0x1B2: 0x2000003}[reg]
        for target, name, new in ((pr.pf, "_msr", msr), (pr.Capper, "RETRY_S", 0.0)):
            m = mock.patch.object(target, name, new)
            m.start()
            self.addCleanup(m.stop)
        open(self.root + "/dev/cpu/0/msr", "w").close()
        self.ref = (pr.rapl(), 0x2000003)
        self.c = pr.Capper(pr.Crew(pr.zones()))
        self.addCleanup(self.written)

    def written(self):
        """Its record is written by a thread: not into a folder that is being deleted."""
        end = time.monotonic() + 2
        while self.c.crew.busy[("cap", "mode")] and time.monotonic() < end:
            time.sleep(0.01)

    def go(self, wait=True):
        self.c.step("why")
        end = time.monotonic() + 5
        while wait and any(self.c.crew.busy.values()) and time.monotonic() < end:
            time.sleep(0.01)

    def state(self):
        return pr.power_now(self.ref)

    def test_applies_both_and_verifies(self):
        self.assertEqual(self.state(), "stock")
        self.go()
        self.assertEqual((fixture.limits(self.root), self.state(), self.c.ok_at), ([30, 30], "capped", self.clock()))
        time.sleep(0.2)
        self.assertEqual(pr.power_mode()[0], "capped")
        token = pr.power_mode()[2]
        self.go()
        self.assertNotEqual(pr.power_mode()[2], token)  # every attempt shows, though the power was capped before
        self.assertEqual(hex(fixture.register(self.root)), "0x4280f0006180f0")
        self.assertIn("99000000", open(self.root + "/sys/class/powercap/intel-rapl:0:0/constraint_0_power_limit_uw").read())  # no subzone
        self.assertIn("260000000", open(fixture.limit_file(self.root, 2)).read())  # nor PL4
        self.assertEqual(open(fixture.limit_file(self.root, 0, 1)).read().strip(), "0")  # nor a zone that is off

    def test_a_zone_that_is_off_is_left_alone(self):
        f = fixture.limit_file(self.root, 0, 1)
        fixture.put(self.root, os.path.relpath(f, self.root), 90000000)
        self.go()
        self.assertEqual((fixture.limits(self.root), open(f).read().strip()), ([30, 30], "90000000"))

    def test_an_interface_that_comes_later(self):
        """Review 65, 452: only the disabled one is there when the watcher and its reserve begin, and no thread is to be had any more when the power must go down."""
        z = self.root + "/sys/class/powercap/intel-rapl:0"
        os.rename(z, self.root + "/away")
        with mock.patch.object(pr.Sampler, "_run", lambda s: None):
            both = [pr.Monitor("watcher", True).enf.capper, pr.eyes("watch reserve", pr.Crew(pr.zones()), beside=True).capper]
        os.rename(self.root + "/away", z)
        for self.c in both:
            for i, w in ((0, 65), (1, 175)):
                fixture.put(self.root, os.path.relpath(fixture.limit_file(self.root, i), self.root), w * fixture.W)
            with mock.patch.object(pr, "spawn", mock.Mock(side_effect=RuntimeError("no thread"))), mock.patch.object(pr, "zones", mock.Mock(side_effect=AssertionError("too late to look"))):
                self.go()
            self.assertEqual((fixture.limits(self.root), self.c.ok_at), ([30, 30], self.clock()))

    def test_never_raises_a_limit(self):
        fixture.put(self.root, os.path.relpath(fixture.limit_file(self.root, 0), self.root), 15000000)
        self.go()
        self.assertEqual((fixture.limits(self.root), self.state()), ([15, 30], "low"))

    def test_a_blocked_or_failing_write_stops_nothing_else(self):
        gate, real = threading.Event(), pr.lower
        tries = collections.Counter()

        def lower(zone, i):
            if zone.endswith("intel-rapl:0"):
                tries[i] += 1
                if i == 0 and tries[0] == 1:
                    gate.wait(20)
            real(zone, i)
        with mock.patch.object(pr, "lower", lower):
            self.go(False)
            end = time.monotonic() + 5
            while self.c.crew.busy[("verify",)] and time.monotonic() < end:
                time.sleep(0.01)
            self.assertEqual((fixture.limits(self.root), self.c.ok_at, self.c.writers()), ([65, 30], None, 1))
            self.go(False)  # the next attempt does not wait for the first
            while self.c.ok_at is None and time.monotonic() < end:
                time.sleep(0.01)
            self.assertEqual((fixture.limits(self.root), self.c.ok_at), ([30, 30], self.clock()))
            self.assertEqual(self.c.writers(), 1)  # and a restoration must wait for that one
            gate.set()
            while self.c.writers() and time.monotonic() < end:
                time.sleep(0.01)
            self.assertEqual(self.c.writers(), 0)
        self.setUp()
        real_open = open

        def refuse(f, mode="r", *a, **k):
            if "w" in mode and str(f).endswith("constraint_0_power_limit_uw"):
                raise PermissionError(f)
            return real_open(f, mode, *a, **k)
        with mock.patch("builtins.open", refuse):
            self.go()
        self.assertEqual((fixture.limits(self.root), self.c.ok_at), ([65, 30], None))

    def test_no_reading_comes_before_the_writes(self):
        """The register, PL4's window or another zone hangs: both limits are lowered all the same, again and again."""
        gate = threading.Event()
        self.addCleanup(gate.set)
        t0 = time.monotonic()
        with mock.patch.object(pr, "rapl", lambda: gate.wait(20)), mock.patch.object(pr, "power_mode", lambda: gate.wait(20)):
            for n in range(1, 4):
                self.go(False)
                end = time.monotonic() + 5
                while fixture.limits(self.root) != [30, 30] and time.monotonic() < end:
                    time.sleep(0.01)
                self.assertEqual((fixture.limits(self.root), self.c.ok_at, self.c.tries), ([30, 30], None, n))
                for i, w in ((0, 65), (1, 175)):
                    fixture.put(self.root, os.path.relpath(fixture.limit_file(self.root, i), self.root), w * fixture.W)
            self.assertLess(time.monotonic() - t0, 15)  # none of the writers waited for a reading

    def test_no_new_thread(self):
        """The threads started beforehand do it."""
        with mock.patch.object(pr, "spawn", mock.Mock(side_effect=RuntimeError("can't start new thread"))):
            self.go()
        self.assertEqual((fixture.limits(self.root), self.c.ok_at), ([30, 30], self.clock()))

    def test_the_register_decides(self):
        self.follow = False
        self.go()
        self.assertEqual((fixture.limits(self.root), self.c.ok_at), ([30, 30], None))
        self.assertEqual(self.state(), "other")
        self.follow = True
        self.go()
        self.assertIsNotNone(self.c.ok_at)

    def test_step_is_one_attempt_per_retry_time_and_waits_for_none(self):
        with mock.patch.object(pr.Capper, "RETRY_S", 3), mock.patch.object(pr, "lower", lambda *a: time.sleep(0.5)):
            t0 = time.monotonic()
            for _ in range(8):
                self.c.step("why")
                self.clock.t += 1
            self.assertEqual(self.c.tries, 3)
            self.assertLess(time.monotonic() - t0, 0.4)

    def test_power_state(self):
        self.assertEqual(pr.power_state((self.ref[0], 5), pr.rapl(), 0x2000003), "other")  # 0x1B2 differs
        fixture.put(self.root, "sys/devices/system/cpu/intel_pstate/no_turbo", 1)
        self.assertEqual(self.state(), "other")

    def test_the_readings(self):
        self.assertEqual((pr.temp(), pr.rpm(), pr.override()), (50.0, 5600, True))
        self.assertEqual(pr.fan_reading()[::2], (5600, True))
        fixture.put(self.root, "sys/class/hwmon/hwmon1/fan1_input", 65535)
        fixture.put(self.root, "sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value", "?")
        self.assertEqual(pr.fan_reading()[::2], (None, None))
        self.assertEqual(pr.host(), (14000000, 0.0, []))
        m = pr.Meter()
        self.assertEqual(m(), (None,) * 4)
        t = self.clock()
        self.clock.t += 2
        fixture.put(self.root, "sys/class/powercap/intel-rapl:0/energy_uj", 1000 + 80_000_000)
        self.assertEqual(m(), (40.0, t, t + 2.0, t + 2.0))
        real, t = pr.rd, self.clock()

        def slow(path):  # each reading of the counter takes 0.25 s: what is certainly between two of them ends before the second begins
            v = real(path)
            self.clock.t += 0.25 if path.endswith("energy_uj") and "max" not in path else 0
            return v
        with mock.patch.object(pr, "rd", slow):
            self.clock.t += 2
            self.assertEqual(m()[1:], (t, t + 2.0, t + 2.25))
            self.clock.t += 2
            self.assertEqual(m()[1:], (t + 2.25, t + 4.25, t + 4.5))

    def test_the_power_of_the_last_minute(self):
        def fed(*parts, at=0.0):
            m = pr.Minute()
            for watts, seconds in parts:
                m.add(watts, at, at + seconds)
                at += seconds
            return m, at
        m, at = fed(*[(25.0, 1.0)] * 30, *[(46.0, 1.0)] * 29)
        self.assertIsNone(m.mean())  # 59 s
        m.add(46.0, at, at + 1)
        self.assertEqual(m.mean(), {"watts": 35.5, "from": 0.0, "to": 60.0})  # however often a reading was logged
        self.assertEqual(fed(*[(25.0, 5.0)] * 6, *[(46.0, 1.0)] * 30)[0].mean()["watts"], 35.5)  # by the length of each interval
        m, at = fed(*[(90.0, 1.0)] * 100, *[(20.0, 1.0)] * 61)
        self.assertEqual(m.mean(), {"watts": 20.0, "from": 101.0, "to": 161.0})  # only the last minute
        m.add(20.0, at + 1, at + 2)  # a second is missing
        self.assertIsNone(m.mean())
        m, at = fed((20.0, 6.0), *[(36.0, 1.0)] * 59)  # review 44, 368: the minute begins within the first interval, which counts whole
        self.assertEqual(m.mean(), {"watts": 37.4, "from": 5.0, "to": 65.0})
        self.assertAlmostEqual(fed((90.0, 1.5), *[(20.0, 1.5)] * 39, (20.0, 0.75))[0].mean()["watts"], (90 * 1.5 + 20 * 59.25) / 60)
        m.lost()
        m.add(20.0, at, at + 1)
        self.assertIsNone(m.mean())  # the counter wrapped or could not be read: from the beginning
        self.assertIsNone(fed(*[(20.0, 1.0)] * 40, (20.0, 6.5), *[(20.0, 1.0)] * 59)[0].mean())  # too long an interval

    def test_the_guest_answers(self):
        path = self.root + "/g"
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        srv.listen(1)
        self.addCleanup(srv.close)

        def answer():
            c, _ = srv.accept()
            n = json.loads(c.recv(4096))["arguments"]["id"]
            c.sendall(b'{"return": 7}\n' + json.dumps({"return": n}).encode() + b"\n")  # an older answer first
            c.close()
            c, _ = srv.accept()
            c.close()
        pr.spawn(answer)
        with mock.patch.object(pr, "p", lambda rel: path):
            self.assertLess(pr.guest(), 1000)
            with self.assertRaises(OSError):
                pr.guest()


class CrewTest(Base):
    def quiet(self, crew):
        end = time.monotonic() + 5
        while any(crew.busy.values()) and time.monotonic() < end:
            time.sleep(0.01)

    def test_one_that_blocks_holds_up_only_its_own_kind(self):
        gate, did = threading.Event(), []
        self.addCleanup(gate.set)
        crew = pr.Crew(["z"])
        with mock.patch.object(pr, "spawn", mock.Mock(side_effect=RuntimeError("can't start new thread"))):
            for key in list(crew.lanes)[1:]:  # every kind but the first limit hangs, twice, and no new thread is to be had
                for _ in range(2):
                    self.assertTrue(crew.send(key, gate.wait, 20))
            crew.send(("cap", "z", 0), gate.wait, 20)
            crew.send(("cap", "z", 0), did.append, 0)  # its second attempt does not wait for the first (345)
            end = time.monotonic() + 5
            while not did and time.monotonic() < end:
                time.sleep(0.01)
            self.assertEqual(did, [0])
            crew.send(("cap", "z", 1), did.append, 1)  # waits for its own thread
            self.assertEqual(did, [0])
            gate.set()
            self.quiet(crew)
            self.assertEqual(did, [0, 1])

    def test_without_the_reserve(self):
        """Some or all of the threads could not be started beforehand: nothing that is asked for holds up the caller, and what nobody took is still
        done when it asks for that, the caps first (345)."""
        real, n, did = pr.spawn, [0], []

        def some(fn, *a):
            n[0] += 1
            if n[0] > most:
                raise RuntimeError("can't start new thread")
            real(fn, *a)
        for most in (0, 1, 2, 1000):
            n[0] = 0
            did.clear()
            with mock.patch.object(pr, "spawn", some):
                crew = pr.Crew(["z"])
                self.assertEqual(crew.whole, most == 1000)
                self.assertTrue(crew.send(("note",), did.append, "n"))
                for i in range(3):
                    self.assertTrue(crew.send(("cap", "z", i), did.append, i))
                self.assertEqual(crew.send(("store",), did.append, "s", here=False), most == 1000)
            left = {0: 4, 1: 3, 2: 3, 1000: 0}[most]
            self.assertEqual(len(crew.undone), left)
            self.assertEqual([crew.last_resort() for _ in range(left + 1)], [True] * left + [False])
            self.quiet(crew)
            self.assertEqual((sorted(map(str, did)), sum(crew.busy.values())), (["0", "1", "2", "n"] + ["s"] * (most == 1000), 0))
            if most < 1000:
                self.assertEqual([x for x in did if x != 0][-1], "n")  # 0 may have had a thread

    def test_a_store_that_hangs(self):
        """The duties cannot be read any more: what is owed already is enforced in time."""
        gate = threading.Event()
        self.addCleanup(gate.set)
        capper = FakeCapper()
        capper.crew = pr.Crew()
        e = pr.Enforcer("me", collections.deque(), collections.deque(), capper)
        with mock.patch.object(pr, "duties", lambda: gate.wait(6) and [] or []):
            t0, t = time.monotonic(), self.clock()
            e.owe("full", "x", t, 30, "why")
            for _ in range(32):
                if time.monotonic() - t0 < 5:
                    e.step()
                self.clock.t += 1
            took = time.monotonic() - t0
            gate.set()
            self.quiet(capper.crew)
            self.assertLess(took, 5)
            self.assertEqual(capper.calls[:1], [t + 30])
            self.assertLessEqual(capper.crew.busy[("store",)], 1)


class ActTest(Base):
    def setUp(self):
        super().setUp()
        self.kills, self.aborts, self.inhibits = [], [], []
        self.during = lambda: None
        outer = self

        class Popen:
            code = 0

            def __init__(p, args, **k):
                outer.aborts.append(args[2])

            def wait(p, within):
                outer.during()
                if isinstance(p.code, Exception):
                    raise p.code
                return p.code
        self.popen, self.crew = Popen, FakeCrew()
        self.enf = pr.Enforcer("watcher", collections.deque(), collections.deque(), pr.Capper(self.crew))
        for target, name, new in ((pr.pf, "kill_units", lambda u: self.kills.append(u)), (pr.time, "sleep", lambda s: None), (pr.pf, "set_inhibit", self.inhibits.append), (pr.subprocess, "Popen", Popen)):
            m = mock.patch.object(target, name, new)
            m.start()
            self.addCleanup(m.stop)
        self.act = pr.Act("watcher", self.crew, self.enf.owe, self.enf.owing)

    def test_a_trip(self):
        self.act.trip("cycle", "why", 990.0)
        self.assertEqual((self.kills, self.inhibits, self.aborts), ([pr.LOADS], ["s14 watcher: why"], ["s14 watcher: why"]))
        self.assertEqual([(d["since"], d["by"]) for d in self.enf.left], [(990.0, 1020.0)])
        self.assertEqual([(d["since"], d["by"]) for d in pr.duties()], [(990.0, 1020.0)])
        self.assertIn("watcher: why", pr.rd(pr.RUN + "/tripped"))

    def test_a_trip_and_a_stop_take_the_lease_back_first(self):
        """Review 45, 387, and 46, 391: systemd may answer late, or never, and so may an abort."""
        until = []
        look = lambda *a, **k: until.append(pr.pf.read_json(pr.pf.LEASE)["until"])
        pr.pf.set_paths(self.root + "/var/lib/prox-fan", self.root + "/run/prox-fan")
        self.addCleanup(pr.pf.set_paths)
        self.during = look
        with mock.patch.object(pr.pf, "kill_units", look), mock.patch.object(pr.pf, "systemctl", look):
            pr.pf.write_json_atomic(pr.pf.LEASE, {"until": 1e9})
            self.act.stop("why")
            self.assertEqual(pr.pf.read_json(pr.pf.LEASE)["until"], 0)  # before the record of this round, which may take long to write (review 47, 391)
            self.act.stop("why")
            self.act.dispatch()
            self.assertEqual((set(until), self.crew.sent.count(("lease",))), ({0}, 1))
            until.clear()
            pr.pf.write_json_atomic(pr.pf.LEASE, {"until": 1e9})
            self.crew.sent.clear()
            self.act.trip("cycle", "why", 990.0)
            self.assertEqual((set(until), self.crew.sent[0]), ({0}, ("lease",)))

    def test_a_loss_during_an_abort_is_followed_by_another(self):
        def during():
            if len(self.aborts) == 1:
                self.act.trip("rpm", "b", 1000.0)
                self.act.trip("ovr", "c", 1000.0)
                self.assertEqual(len(self.aborts), 1)  # one at a time
        self.during = during
        self.act.trip("temp", "a", 1000.0)
        self.assertEqual((self.aborts, self.act.aborting), (["s14 watcher: a", "s14 watcher: c"], False))

    def test_an_abort_that_hangs_or_fails(self):
        for bad in (pr.subprocess.TimeoutExpired("x", 180), OSError("no fork")):
            self.popen.code = bad
            self.act.trip("x", "why", self.clock())
            self.assertFalse(self.act.aborting)
        self.assertEqual(len(self.aborts), 2)

    def test_nothing_that_fails_stops_the_rest(self):
        for broken in ("record", "note", "kill", "inhibit", "abort"):
            with self.subTest(broken):
                self.setUp()
                self.crew.broken = (broken,)
                self.act.trip("x", "why", 1000.0)
                self.assertEqual([d["name"] for d in self.enf.left], ["x"])
                self.assertEqual([len(x) for x in (self.kills, self.inhibits, self.aborts)], [int(broken != k) for k in ("kill", "inhibit", "abort")])
                while self.crew.last_resort():
                    pass
                self.assertEqual([len(x) for x in (self.kills, self.inhibits, self.aborts)], [1, 1, 1])

    def test_stop_hook(self):
        env = {"SERVICE_RESULT": "watchdog", "EXIT_CODE": "killed", "EXIT_STATUS": "ABRT", "INVOCATION_ID": INV}
        pr.pf.write_json_atomic(pr.RUN + "/watch.hb", {"invocation": INV, "mono": 990.0})
        made, cool = [], [True]

        def start(sampler):
            made.append(sampler)

        def sleep(s):
            self.clock.t += 1
            for x in made:
                x.poll()
        with mock.patch.dict(os.environ, env), mock.patch.object(pr.Sampler, "_run", start), mock.patch.object(pr, "sleep", sleep), mock.patch.object(pr, "Crew", FakeCrew), \
                mock.patch.object(pr, "reference", mock.Mock(side_effect=AssertionError("a hook needs no reference"))), mock.patch.object(pr, "temp", lambda: 50.0), \
                mock.patch.object(pr, "fan_reading", lambda: (5600 if cool[0] else 3000, self.clock(), True, self.clock())):
            self.assertEqual(pr.post("watch"), 0)
            self.assertEqual((self.inhibits, self.aborts), (["s14 watch stop hook: watch ended (watchdog killed ABRT)"],) * 2)
            d = [pr.rj(f"{pr.RUN}/duty/{f}") for f in os.listdir(pr.RUN + "/duty") if f.endswith(".json")]
            self.assertEqual(min(x["by"] for x in d), 990.0 + 6 + 30)  # from its last sign of life, not from now
            self.assertEqual(pr.rj(pr.RUN + "/watch.ended")["invocation"], INV)
            for how, retired, acts in (("success exited 0", INV, 1), ("success exited 0", INV2, 2), ("signal killed KILL", INV, 3)):
                pr.pf.write_json_atomic(pr.RUN + "/watch.retired", {"invocation": retired})
                os.environ.update(zip(("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS"), how.split()))
                made.clear()
                pr.post("watch")
                self.assertEqual(len(self.aborts), acts, how)
            cool[0], t = False, self.clock()
            made.clear()
            self.assertEqual(pr.post("watch"), 1)  # no cooling: it stays its whole time, with the caps
            self.assertGreaterEqual(self.clock() - t, 150)
            self.assertEqual(self.aborts[3:], ["s14 watch stop hook: watch ended (signal killed KILL)"])


    def test_the_stop_hook_of_the_permanent_watcher(self):
        """Review 46, 396: what it could not answer has somebody to go on with it; and 397: without any thread the caps come before what may hang."""
        env = {"SERVICE_RESULT": "signal", "EXIT_CODE": "killed", "EXIT_STATUS": "KILL", "INVOCATION_ID": INV}
        for name, rpm, thread, started in (("cool", 5600, True, 0), ("no cooling, no caps", 3000, True, 1), ("no thread", 5600, False, 1)):
            with self.subTest(name):
                self.setUp()
                made, did, asked = [], [], []

                def sleep(s):
                    self.clock.t += 1
                    for x in made:
                        x.poll()

                def owe(*a, **k):
                    did.append("owe")
                crew = FakeCrew if thread else pr.Crew
                with mock.patch.dict(os.environ, env), mock.patch.object(pr.Sampler, "_run", lambda s: made.append(s)), mock.patch.multiple(
                        pr, ATTENDED=False, sleep=sleep, Crew=crew, temp=lambda: 50.0, fan_reading=lambda: (rpm, self.clock(), True, self.clock()), zones=lambda: ["z"],
                        lower=lambda z, i: did.append("cap"), caps_bad=lambda: [] if not thread else ["no"], spawn=pr.spawn if thread else mock.Mock(side_effect=RuntimeError("no thread"))), \
                        mock.patch.object(pr, "create", owe), mock.patch.object(pr.pf, "systemctl", lambda *a, **k: asked.append(a)):
                    pr.pf.write_json_atomic(pr.RUN + "/duty/x-1.json", {"kind": "full", "name": "x", "since": self.clock(), "by": self.clock() + 30, "why": "w"})
                    pr.post("watch")
                self.assertEqual(asked.count(("start", "--no-block", "prox-fan-watch.service")), started)
                self.assertEqual(bool(pr.duties()), bool(started))
                if not thread:
                    self.assertEqual(did[:4], ["cap"] * 3 + ["owe"])


class PostTest(Base):
    """What comes after the permanent watcher: its reserve, and the command that retires it."""
    ENV = {"INVOCATION_ID": INV, "MAINPID": "77"}

    def setUp(self):
        super().setUp()
        pr.pf.set_paths(self.root + "/var/lib/prox-fan", self.root + "/run/prox-fan")
        self.addCleanup(pr.pf.set_paths)
        self.alive, self.each, self.did, self.made, self.rpm = {77: True, 1: True}, lambda: None, [], [], 3000

        t0 = self.clock()

        def sleep(s):
            self.clock.t += s
            self.assertLess(self.clock() - t0, 2000, "it never ends")
            for x in self.made:
                if x.when():
                    x.poll()
            self.each()
        ctx = [mock.patch.object(pr.time, "sleep", lambda s: None), mock.patch.dict(os.environ, self.ENV), mock.patch.object(pr.Sampler, "_run", lambda s: self.made.append(s)), mock.patch.object(pr.pf, "pid_alive", lambda pid: self.alive.get(pid, False)),
               mock.patch.object(pr.pf, "let_go", lambda: self.did.append("let go")), mock.patch.object(pr.pf, "set_inhibit", lambda why: self.did.append("inhibit")),
               mock.patch.object(pr.Act, "protect", lambda a, why: self.did.append("abort")),
               mock.patch.multiple(pr, ATTENDED=False, sleep=sleep, Crew=FakeCrew, zones=lambda: ["z"], temp=lambda: 50.0, caps_bad=lambda: self.bad, lower=lambda z, i: self.did.append(self.clock()),
                                   fan_reading=lambda: (self.rpm, self.clock(), True, self.clock()), spawn=lambda fn, *a: fn(*a))]
        for m in ctx:
            m.start()
            self.addCleanup(m.stop)
        self.bad = []

    def reserve(self, dies=lambda: None, owed=(), *judged):
        """The watcher tells it what is `owed`, once for each time in `judged`, and is cut off in the middle of the next line."""
        failed = []

        def lines():
            for n, j in enumerate(judged or (None,)):
                yield pr.sealed({"at": self.clock(), "judged": j, "rev": n + 1, "owed": owed})
            try:
                dies()
            except AssertionError as e:
                failed.append(e)  # a worker's own errors end nothing
            yield b'{"at": 1, "owed": ['
        with mock.patch.object(pr.sys, "stdin", mock.Mock(buffer=lines())):
            try:
                return pr.reserve()
            finally:
                self.assertEqual(failed, [])

    def stands_still(self, told, until):
        """When it first lowers the power, in seconds from now: the watcher says what it owes, line by line (bytes: a line as it is), stands still in the middle of the next one, and is
        gone after `until` s. The cooling is back 20 s after that."""
        t, (r, w), heard, listener = self.clock(), os.pipe(), threading.Semaphore(0), []
        pipe = [w]
        os.write(w, b"".join(x if isinstance(x, bytes) else pr.sealed({"at": t, "judged": None, "rev": n + 1, "owed": x}) for n, x in enumerate(told)) + b'{"at": 1, "ow')

        def crew(zones_):
            c = FakeCrew()
            now = c.send

            def send(key, fn, *a, **k):
                if key != ("told",):
                    now(key, fn, *a, **k)
                    return key != ("record",) or heard.release() or True
                listener.append(threading.Thread(target=fn, daemon=True))
                listener[0].start()
                return all([heard.acquire(timeout=5) for x in told if not isinstance(x, bytes)])
            c.send = send
            return c

        def each():
            if pipe and self.clock() - t >= until:
                os.close(pipe.pop())
                listener[0].join(5)
            if self.clock() - t > until + 20:
                self.rpm = 5600
        self.each = each
        with os.fdopen(r, "rb") as f, mock.patch.object(pr.sys, "stdin", mock.Mock(buffer=f)), mock.patch.object(pr, "Crew", crew):
            self.assertEqual(pr.reserve(), 0)
        return [round(x - t, 2) for x in self.did if not isinstance(x, str)][:1]

    def test_the_watcher_stands_still_before_a_deadline(self):
        """Review 59, 439: the reserve keeps what it was told by its own readings while the pipe is still open, and its end begins no new time for that."""
        for name, rpm, until, lines, caps in (("no cooling", 3000, 45, 1, True), ("gone just before", 3000, 28, 1, True), ("cooled", 5600, 45, 1, False), ("answered by the watcher", 3000, 45, 2, False)):
            with self.subTest(name):
                self.setUp()
                self.rpm, t = rpm, self.clock()
                d = {"kind": "full", "name": "start", "since": t, "by": t + 30, "why": "x", "of": None, "file": pr.duty_file("full", "start", t)}
                if lines == 1:
                    pr.pf.write_json_atomic(d["file"], d)
                first = self.stands_still([[d], []][:lines], until)
                self.assertEqual(len(first), int(caps), first)
                self.assertTrue(not caps or 30 <= first[0] <= 31, first)
                self.assertEqual(pr.duties(), [])

    def test_the_disk_is_the_watchers_while_that_one_is_there(self):
        """Review 59, 439: its reserve answers for itself, and reads the machine only while something is owed."""
        t, crew = self.clock(), FakeCrew()
        d = {"kind": "full", "name": "start", "since": t, "by": t + 30, "why": "x", "of": None, "file": pr.duty_file("full", "start", t)}
        pr.pf.write_json_atomic(d["file"], d)
        e = pr.eyes("watch reserve", crew, beside=True)
        self.rpm = 5600
        self.assertEqual([x.when() for x in self.made], [False] * 2)
        e.hold([d])
        self.assertEqual([x.when() for x in self.made], [True] * 2)
        for _ in range(8):
            pr.pulse(e)
            pr.sleep(1)
        self.assertEqual((e.left, e.looked, os.path.exists(d["file"]), [x.when() for x in self.made]), ([], None, True, [False] * 2))
        e.hold([d])  # still in the watcher's list: answered here all the same
        self.assertEqual(e.left, [])
        e.beside = False
        pr.pulse(e)
        pr.pulse(e)
        self.assertEqual((os.path.exists(d["file"]), [x.when() for x in self.made]), (False, [True] * 2))

    def test_what_was_never_published_is_owed_by_the_reserve(self):
        """Review 49, 410: no record of it reached the disk before the watcher died."""
        t, seen = self.clock(), []
        d = {"kind": "full", "name": "start", "since": t - 16, "by": t + 14, "why": "x", "of": None, "file": pr.duty_file("full", "start", t - 16)}

        def dies():
            self.assertEqual((pr.duties(), pr.rj(pr.RUN + "/reserve.json")), ([], {"invocation": INV, "pid": os.getpid(), "at": t, "rev": 1, "owed": [d["file"]]}))
            self.each = lambda: seen.append(pr.rj(d["file"])) or self.clock() - t > 40 and setattr(self, "rpm", 5600)
        self.assertEqual(self.reserve(dies, [d]), 0)
        self.assertEqual([x for x in self.did if isinstance(x, str)], [])  # the hook does the rest
        self.assertTrue(self.did and 14 <= self.did[0] - t <= 15, self.did)
        self.assertEqual((seen[0], pr.duties()), ({k: v for k, v in d.items() if k != "file"}, []))  # for whoever comes next, with its own time

    def test_the_reserve_keeps_the_deadlines_from_the_loss_on(self):
        """Review 48, 397 and 405: whatever systemd does meanwhile, and with the threads that it already has."""
        def dies():
            pr.owe("full", "start", self.clock() - 16, 30, "never answered")
            t = self.t = self.clock()
            self.each = lambda: self.clock() - t > 40 and setattr(self, "rpm", 5600)
        self.assertEqual(self.reserve(dies), 0)
        self.assertEqual([x for x in self.did if isinstance(x, str)], [])  # the hook does the rest
        self.assertTrue(self.did and 14 <= self.did[0] - self.t <= 15, self.did)
        self.did.clear()
        self.rpm = 5600
        self.assertEqual(self.reserve(), 0)
        self.assertEqual((self.did, pr.duties()), ([], []))
        pr.pf.write_json_atomic(pr.RUN + "/watch.retired", {"invocation": INV})
        t = self.clock()
        self.assertEqual((self.reserve(), self.clock()), (0, t))  # it had retired

    def test_the_reserve_stays_until_a_later_one_is_there(self):
        self.bad, t = ["not lowered"], self.clock()

        def each():
            now, owed = self.clock(), [d["file"] for d in pr.duties()]
            good = {"invocation": INV2, "pid": 1, "at": now, "owed": owed}
            for at, not_yet in ((300, {}), (280, {"owed": []}), (260, {"pid": 99}), (240, {"at": now - 6}), (220, {"at": None}), (200, {"invocation": INV})):  # reviews 49 and 50, 410
                if now - t > at:
                    return pr.pf.write_json_atomic(pr.RUN + "/reserve.json", dict(good, **not_yet))
        self.each = each
        self.assertEqual(self.reserve(), 0)
        self.assertTrue(300 <= self.clock() - t < 303)
        self.assertGreater(len(self.did), 9)  # again and again

    def test_the_reserve_waits_for_no_disk(self):
        """Review 50, 414: the watcher dies half a second before what it could not publish is due, and neither its retirement nor a later reserve can be read."""
        t, real = self.clock(), pr.rj
        d = {"kind": "full", "name": "start", "since": t - 29.5, "by": t + 0.5, "why": "x", "of": None, "file": pr.duty_file("full", "start", t - 29.5)}
        self.bad = ["not lowered"]

        def crew(zones_):
            c = FakeCrew()
            c.broken = ("ended", "relief")  # there the read hangs
            return c

        def each():
            if self.clock() - t > 200:
                self.bad, self.rpm = [], 5600
        self.each = each
        hangs = lambda f: self.fail("it would hang") if f.endswith(("reserve.json", "watch.retired")) else real(f)
        with mock.patch.multiple(pr, Crew=crew, rj=hangs, soon=lambda *a: self.fail("it waited")):
            self.assertEqual(self.reserve(owed=[d]), 0)
        self.assertEqual([x for x in self.did if isinstance(x, str)], [])  # the hook does the rest
        self.assertTrue(self.did and pr.TAKEN_S <= self.did[0] - t <= pr.TAKEN_S + 1, self.did)
        self.assertTrue(self.did[-1] - t >= 200 and max(b - a for a, b in zip(self.did, self.did[1:])) <= 3.5, self.did)

    def test_the_reserve_leaves_no_duty_behind(self):
        """Reviews 54 to 56, 421, 424 and 429: it published it, and no worker could remove it again."""
        t, seen = self.clock(), []
        d = {"kind": "full", "name": "end", "since": t - 24, "by": t + 6, "why": "x", "of": None, "file": pr.duty_file("full", "end", t - 24)}

        def crew(zones_):
            c = FakeCrew()
            now = c.send
            c.send = lambda key, fn, *a, **k: fn is not pr.pf.remove and now(key, fn, *a, **k)
            return c
        self.each, self.rpm = lambda: seen.append(os.path.exists(d["file"])), 5600
        with mock.patch.object(pr, "Crew", crew):
            self.assertEqual(self.reserve(owed=[d]), 0)
        self.assertEqual((seen[0], os.listdir(pr.RUN + "/duty"), self.did), (True, [], []))

    def test_what_the_watcher_saw_last_and_told_nobody(self):
        """Review 56, 427: its end counts from its last complete round of judgement, for the reserve and for the hook; but there is always time for readings."""
        for ago, by in ((5, 25), (40, 6), (None, 30)):
            for hook in (False, True):
                with self.subTest(ago, hook=hook):
                    self.setUp()
                    t = self.clock()
                    judged = None if ago is None else t - ago
                    self.each = lambda: self.clock() - t > 40 and setattr(self, "rpm", 5600)
                    if hook:
                        pr.pf.write_json_atomic(pr.RUN + "/watch.hb", {"invocation": INV, "mono": t, "judged": judged})
                    pr.post("watch") if hook else self.reserve(lambda: None, (), judged)
                    caps = [x - t for x in self.did if not isinstance(x, str)]
                    self.assertTrue(caps and by <= caps[0] <= by + 1, caps)

    def test_damage_in_the_pipe(self):
        """Reviews 56 to 60, 430, 437, 440 to 442: a line that is not just as the watcher wrote it changes nothing, and ends nothing."""
        t = self.clock()
        d = {"kind": "full", "name": "start", "since": t, "by": t + 30, "why": "x", "of": None, "file": pr.duty_file("full", "start", t)}
        good = pr.sealed({"at": t, "judged": None, "rev": 9, "owed": []})
        bad = [good.partition(b" ")[0] + b' {"at": 1, "judged": 1, "rev": 9, "owed": %s}\n' % x for x in (b"{}", b'""', b"[]", b"5")] + [good[1:], good[:-3] + b"\n", b"\n", b"\xff\n", good.partition(b" ")[2]]
        first = self.stands_still([[d], *bad], 45)
        self.assertEqual((len(first), pr.rj(pr.RUN + "/reserve.json")["rev"]), (1, 1))
        self.assertTrue(30 <= first[0] <= 31, first)
        self.setUp()
        first = self.stands_still([[d], *bad, []], 45)  # and what comes after them counts
        self.assertEqual((first, pr.rj(pr.RUN + "/reserve.json")["rev"]), ([], len(bad) + 2))

    def test_a_duty_that_cannot_be_read_is_told_again_and_again(self):
        """Review 60, 442: every second, like any other."""
        t, self.rpm = self.clock(), 5600
        d = {"kind": "full", "name": "start", "since": t, "by": t + 30, "why": "x", "of": None, "file": pr.duty_file("full", "start", t)}
        bad = pr.sound(None, pr.RUN + "/duty/000000000001-full-bad.json")
        first = self.stands_still([[bad], [bad, d], [bad, d]], 45)
        self.assertEqual((len(first), pr.rj(pr.RUN + "/reserve.json")["rev"]), (1, 3))
        self.assertLessEqual(first[0], 1)

    def test_a_damaged_judgement_in_the_heartbeat(self):
        """Review 59 and 60, 440: it is no time, for the hook and for the reserve; what the pipe said stands."""
        for bad in (10 ** 400, "x", -1.0, 9.0):
            for hook in (False, True):
                with self.subTest(str(bad)[:20], hook=hook):
                    self.setUp()
                    t = self.clock()
                    self.each = lambda: self.clock() - t > 40 and setattr(self, "rpm", 5600)
                    pr.pf.write_json_atomic(pr.RUN + "/watch.hb", {"invocation": INV, "mono": t - 10, "judged": t - bad if bad == 9.0 else bad})
                    pr.post("watch") if hook else self.reserve(lambda: None, (), t - 5)
                    caps, by = [x - t for x in self.did if not isinstance(x, str)], 30 if hook else 25
                    self.assertTrue(caps and by <= caps[0] <= by + 1, caps)

    def test_no_reserve_without_every_thread(self):
        with mock.patch.object(pr, "Crew", lambda z: mock.Mock(whole=False)), self.assertRaisesRegex(RuntimeError, "emergency thread"):
            self.reserve()
        self.assertFalse(os.path.exists(pr.RUN + "/reserve.json"))

    def test_bye_waits_only_for_a_watcher_that_lives(self):
        """Review 48, 405: the stop hook must not come late to what is due already."""
        ask, t = pr.RUN + "/watch.retire", self.clock()
        for pid in ("", "78"):  # none, or gone
            with mock.patch.dict(os.environ, MAINPID=pid):
                self.assertEqual((pr.bye(), self.clock(), os.path.exists(ask)), (0, t, False))
        self.each = lambda: self.alive.update({77: self.clock() - t < 3})  # it dies while it is asked
        self.assertEqual(pr.bye(), 0)
        self.assertTrue(os.path.exists(ask) and 3 <= self.clock() - t <= 3.5)
        self.alive[77], t = True, self.clock()
        self.each = lambda: self.clock() - t > 3 and pr.pf.write_json_atomic(pr.RUN + "/watch.retired", {"invocation": INV})
        self.assertEqual((pr.bye(), self.did), (0, ["let go"]))
        pr.pf.remove(pr.RUN + "/watch.retired")
        self.each, t = lambda: None, self.clock()
        with mock.patch.object(pr, "spawn", lambda *a: None):  # and a disk that hangs holds nothing up
            pr.bye()
        self.assertTrue(20 <= self.clock() - t <= 20.5)


class Helper:
    """The reserve of a watcher, as a process."""
    made, pid, code, silent, told = [], 4242, None, False, None

    def __init__(self, args, **k):
        self.made.append(args[-2:])
        self.stdin = self

    def poll(self):
        return self.code

    def write(self, line):
        if self.code is not None:
            raise BrokenPipeError
        if not self.silent:
            Helper.told = pr.unsealed(line)
            pr.pf.write_json_atomic(pr.RUN + "/reserve.json", {"pid": self.pid, "at": self.told["at"], "rev": self.told["rev"], "owed": [d["file"] for d in self.told["owed"]]})

    def flush(self):
        pass


class MonitorTest(Base):
    """The two processes, second by second, on one simulated machine."""

    def setUp(self):
        super().setUp()
        Helper.made, Helper.code, Helper.silent, Helper.told = [], None, False, None
        m = mock.patch.object(pr.subprocess, "Popen", Helper)
        m.start()
        self.addCleanup(m.stop)
        self.fan, self.ovr, self.pwr, self.acts = 5600, True, "stock", []
        self.units = lambda: {n: {"Id": n, "ActiveState": "inactive", "InvocationID": "", "MainPID": "0", "Result": "success", "Job": ""} for n in pr.UNITS}
        self.beats, self.host = {"watch": None}, pr.host
        pr.pf.set_paths(self.root + "/var/lib/prox-fan", self.root + "/run/prox-fan")
        self.addCleanup(pr.pf.set_paths)
        for target, name, new in ((pr, "reference", lambda: None), (pr, "Crew", FakeCrew), (pr, "Meter", lambda: lambda: (20.0, self.clock() - 1, self.clock(), self.clock())), (pr, "power_state", lambda *a: self.pwr),
                                  (pr, "rapl", dict), (pr, "msr", lambda *a: 0), (pr, "manager", lambda: self.units()), (pr, "critical", lambda: ([], [])), (pr, "guest", lambda: 1.0),
                                  (pr, "host", lambda: (14_000_000, 0.0, [])), (pr, "temp", lambda: 50.0), (pr, "zones", lambda: ["z"]), (pr, "attend_age", lambda: 1.0),
                                  (pr, "fan_reading", lambda: (self.fan, self.clock(), self.ovr, self.clock())), (pr.Sampler, "start", lambda s: s), (pr, "caps_bad", lambda: []),
                                  (pr, "lower", lambda z, i: self.acts.append(("cap", i, self.clock()))), (pr.time, "sleep", lambda s: None), (pr.pf, "notify", lambda m: None), (pr.pf, "set_inhibit", lambda why, at=None: True),
                                  (pr.Act, "protect", lambda a, why: self.acts.append((a.me, why, self.clock())))):
            m = mock.patch.object(target, name, new)
            m.start()
            self.addCleanup(m.stop)

    def process(self, main, inv):
        """Its round and its enforcer's step, without the loop."""
        got = []
        with mock.patch.object(pr.Monitor, "go", lambda m, name, fn: got.extend((m, name, fn))), mock.patch.object(pr, "spawn", lambda *a: None):
            main()
        m, name, fn = got

        def second():
            for k, s in m.src.items():
                if s.when():
                    s.poll()
            m.enf.step()
            with mock.patch.dict(os.environ, INVOCATION_ID=inv):
                done = fn()
                m.beat(name)
            return done
        return m, second

    def run_all(self, seconds, *procs):
        for _ in range(seconds):
            self.clock.t += 1
            for x in procs:
                x()

    def test_the_keeper_stands_by_and_takes_over(self):
        w, watch = self.process(pr.watch, INV)
        k, keeper = self.process(pr.keeper, INV2)
        self.run_all(20, keeper, watch)
        self.assertEqual((k.active, k.judge, self.acts, w.enf.left, k.enf.left), (False, None, [], [], []))
        self.assertEqual(pr.rj(pr.RUN + "/watcher.json")["owed"], [])
        self.run_all(12, keeper)
        self.assertEqual([(a[0], a[1]) for a in self.acts], [("keeper", "the watcher is silent")])
        self.assertTrue(k.active and k.judge.est_at)
        self.acts.clear()
        for _ in range(2):  # and a second loss after a recovery is one again
            self.ovr = False
            self.run_all(3, keeper)
            self.ovr = True
            self.run_all(5, keeper)
        self.assertEqual([a[1] for a in self.acts], ["full speed lost: FanCtrlOvrd Disabled"] * 2)
        self.fan = 2000
        self.run_all(45, keeper)
        self.assertIn("cap", [a[0] for a in self.acts])

    def test_the_power_after_the_watchers_death(self):
        w, watch = self.process(pr.watch, INV)
        k, keeper = self.process(pr.keeper, INV2)
        self.run_all(10, keeper, watch)
        pr.set_power_mode("moving", "restoration")
        self.pwr, t = "other", self.clock()
        self.run_all(24, keeper)
        self.assertEqual([a[2] - t for a in self.acts if a[0] == "cap"][:1], [21])

    def test_the_permanent_watcher(self):
        """Nobody attends, the guest is silent and the power is not stock: none of it stops anything or lowers the power. Lost cooling is answered as ever."""
        pr.pf.write_sync(pr.RUN + "/tripped", "{}")  # of a watcher before, whose stop hook has ended
        self.pwr, stops = "other", []

        def silent():
            raise OSError("no guest")
        with mock.patch.multiple(pr, ATTENDED=False, attend_age=lambda: None, guest=silent), mock.patch.object(pr.Act, "stop", lambda a, why: stops.append(why)):
            w, watch = self.process(pr.watch, INV)
            self.assertFalse(os.path.exists(pr.RUN + "/tripped"))
            pr.log.reset_mock()
            self.run_all(60, watch)
            said = [c for c in pr.log.call_args_list if str(c.args[0]).startswith("{")]
            self.assertTrue(6 <= len(said) <= 12, len(said))  # not every second into the journal
            self.assertEqual((self.acts, stops, w.enf.left, os.listdir(pr.RUN + "/duty")), ([], [], [], []))
            hb = pr.rj(pr.RUN + "/watch.hb")
            self.assertEqual((hb["owed"], hb["writers"], hb["aborting"], hb["stock"], hb["mono"], hb["judged"]), (0, 0, False, False, self.clock(), self.clock()))
            self.pwr = "stock"
            self.run_all(3, watch)
            hb = pr.rj(pr.RUN + "/watch.hb")
            self.assertEqual((hb["stock"], hb["reserve"], Helper.made), (True, True, [["reserve", "always"]]))
            self.assertTrue(self.clock() - 2 <= hb["stock_at"] <= self.clock())
            with mock.patch.object(pr, "rapl", mock.Mock(side_effect=OSError("x"))):  # review 48, 406: a reading that fails says nothing about now
                self.run_all(1, watch)
                self.assertIs(pr.rj(pr.RUN + "/watch.hb")["stock"], False)
            self.run_all(1, watch)
            self.assertIs(pr.rj(pr.RUN + "/watch.hb")["stock"], True)
            Helper.code = 1  # its reserve is gone: nothing is admitted, and there is another one, but not one a second
            self.run_all(1, watch)
            self.assertIs(pr.rj(pr.RUN + "/watch.hb")["reserve"], False)
            self.run_all(20, watch)
            self.assertIn(len(Helper.made), (3, 4))
            Helper.code = None
            self.run_all(12, watch)
            self.assertIs(pr.rj(pr.RUN + "/watch.hb")["reserve"], True)
            self.fan = 2000
            self.run_all(45, watch)
            self.assertIn("full speed lost: under 4,500 RPM for 5 s", [a[1] for a in self.acts])
            self.assertIn("cap", [a[0] for a in self.acts])
            self.fan, self.pwr = 5600, "capped"
            self.run_all(1, watch)
            self.assertIs(pr.rj(pr.RUN + "/watch.hb")["stock"], False)  # known at once: nothing is admitted at other limits (review 46, (b))
            pr.pf.write_sync(pr.RUN + "/tripped", "x")
            self.run_all(20, watch)
            pr.pf.write_json_atomic(pr.RUN + "/watch.retire", {"invocation": INV, "inhibit": None, "at": self.clock()})
            self.fan = 2000  # not without full speed
            self.run_all(3, watch)
            self.assertFalse(pr.retired("watch", INV))
            self.fan = 5600
            self.run_all(15, watch)
            self.assertTrue(pr.retired("watch", INV))  # what had tripped is over and inhibits by itself

    def test_what_was_seen_and_not_concluded_yet_is_told(self):
        """Review 57, 434 and 436: Disabled, while systemd's answer is still to come; and nothing is owed only once the disk was read."""
        with mock.patch.multiple(pr, ATTENDED=False, attend_age=lambda: None):
            w, watch = self.process(pr.watch, INV)
            w.crew.broken = ("store",)
            self.run_all(20, watch)
            owed = lambda: pr.rj(pr.RUN + "/watch.hb")["owed"]
            self.assertEqual((owed(), w.enf.left), (None, []))
            w.crew.broken = ()
            self.run_all(3, watch)
            self.assertEqual(owed(), 0)
            units, t = self.units, self.clock()

            def silent():
                raise OSError("no answer yet")
            self.units, self.ovr = silent, False
            self.run_all(5, watch)
            self.assertEqual((pr.rj(pr.RUN + "/watch.hb")["judged"], Helper.told["judged"], self.acts), (t + 1, t + 1, []))
            self.units = units
            self.run_all(3, watch)
            self.assertEqual([a[1] for a in self.acts], ["full speed lost: FanCtrlOvrd Disabled"])
            self.assertEqual(pr.rj(pr.RUN + "/watch.hb")["judged"], self.clock())

    def test_the_reserve_is_told_every_duty(self):
        """Review 49, 410: whatever the disk does; and it counts as there only while it answers for all of it."""
        there = lambda: pr.rj(pr.RUN + "/watch.hb")["reserve"]
        with mock.patch.multiple(pr, ATTENDED=False, attend_age=lambda: None):
            w, watch = self.process(pr.watch, INV)
            w.crew.broken = ("record",)
            self.fan = 3000
            self.run_all(3, watch)
            (d,) = w.enf.left
            self.assertEqual((pr.duties(), d["name"], Helper.told["owed"], Helper.told["judged"], there()), ([], "start", [d], self.clock() - 1, True))
            Helper.silent = True
            w.enf.owe("full", "x", self.clock(), 30, "why")
            self.run_all(1, watch)
            self.assertIs(there(), False)
            Helper.silent = False
            self.run_all(1, watch)
            self.assertEqual((there(), len(Helper.told["owed"])), (True, 2))
            self.fan = 5600
            self.run_all(10, watch)
            self.assertEqual((w.enf.left, there()), ([], True))
            for how in ("owed", "answered", "both", "found"):  # an answer from before any change says nothing, also if all of it came between two heartbeats (439)
                Helper.silent = how != "answered"
                if how == "found":
                    pr.owe("full", how, self.clock(), 30, "why")
                else:
                    w.enf.owe("full", how, self.clock(), 30, "why")
                if how == "answered":
                    self.run_all(1, watch)
                    self.assertIs(there(), True)
                    Helper.silent = True
                for d in w.enf.left[-1:] if how in ("answered", "both") else ():
                    w.enf._met(d, "test", False)
                self.run_all(1, watch)
                self.assertIs(there(), False, how)
                Helper.silent = False
                self.run_all(8, watch)
                self.assertEqual((w.enf.left, there()), ([], True))
            real, rev = pr.rj, w.enf.rev
            self.assertIs(w.reserve.there(rev), True)
            self.assertEqual((pr.rj(pr.RUN + "/watch.hb").get("rev"), pr.rj(pr.RUN + "/reserve.json")["rev"]), (rev, rev))  # whoever starts compares them himself (444)
            with mock.patch.object(pr, "rj", lambda f: (real(f), w.enf.owe("full", "just now", self.clock(), 30, "why"))[0]):
                self.assertIs(w.reserve.there(rev), False)
            self.run_all(8, watch)
            self.assertIs(there(), True)
            Helper.silent = True  # it hangs
            self.run_all(4, watch)
            self.assertIs(there(), True)
            self.run_all(4, watch)
            self.assertIs(there(), False)

    def test_what_is_told_is_of_one_moment(self):
        """Review 61, 443: a message that was held up between two looks may be the last one, and must not say that a loss was judged without the duty of it."""
        with mock.patch.multiple(pr, ATTENDED=False, attend_age=lambda: None):
            w, watch = self.process(pr.watch, INV)
            self.run_all(20, watch)
            t, told = self.clock(), w.enf.told

            def slow():
                del w.enf.told
                x = told()
                w.crew.broken, self.fan = ("told", "record"), 3000
                self.run_all(10, watch)
                return x
            w.enf.told = slow
            w.reserve._tell()
            self.assertEqual([d["since"] for d in w.enf.left], [t + 1])
            self.assertEqual((Helper.told["owed"], pr.rj(pr.RUN + "/watch.hb")["judged"]), ([], self.clock()))
            self.assertLessEqual(Helper.told["judged"], t)

    def test_a_new_permanent_watcher_takes_over_what_is_owed(self):
        """Review 46, 396: by its own deadline; and one that retired leaves nothing for the next one."""
        t = self.clock()
        pr.owe("full", "end", t - 5, 30, "never answered")
        with mock.patch.multiple(pr, ATTENDED=False, attend_age=lambda: None):
            w, watch = self.process(pr.watch, INV)
            self.fan = 3000
            self.run_all(3, watch)
            self.assertIn(("end", t + 25), [(d["name"], d["by"]) for d in w.enf.left])
            self.run_all(20, watch)
            self.assertNotIn("cap", [a[0] for a in self.acts])
            self.run_all(4, watch)
            self.assertIn("cap", [a[0] for a in self.acts])
            self.fan = 5600
            self.run_all(20, watch)
            self.assertEqual((w.enf.left, pr.duties()), ([], []))
            pr.pf.write_json_atomic(sorted(w.enf.seen)[0], {"kind": "full", "name": "end", "since": t, "by": t + 1, "why": "written late"})
            pr.pf.write_json_atomic(pr.RUN + "/watch.retire", {"invocation": INV, "inhibit": None, "at": self.clock()})
            with mock.patch.object(pr, "duties", lambda: []):
                self.run_all(5, watch)
            self.assertEqual((pr.retired("watch", INV), pr.duties()), (True, []))

    def test_the_hosts_figures_while_the_guest_is_off(self):
        fixture.build(self.root)
        os.remove(self.root + "/sys/fs/cgroup/qemu.slice/100.scope/cpu.pressure")
        with mock.patch.object(pr, "host", self.host):
            with self.assertRaises(OSError):
                pr.host()
            with mock.patch.object(pr, "ATTENDED", False):
                self.assertEqual(pr.host(), (14_000_000, 0.0, []))

    def test_no_start_without_every_emergency_thread(self):
        with mock.patch.object(FakeCrew, "whole", False, create=True), mock.patch.object(FakeCrew, "__init__", lambda c, z=(): c.__dict__.update(sent=[], busy={}, broken=(), undone=[], zones=z)):
            for one in (pr.watch, pr.keeper):
                with self.assertRaisesRegex(RuntimeError, "emergency thread"):
                    one()

    def test_the_units_say_which_watcher_it_is(self):
        with mock.patch.multiple(pr, ATTENDED=True, RUN=pr.RUN, watch=lambda: (pr.ATTENDED, pr.RUN), post=lambda n: (n, pr.ATTENDED, pr.RUN), bye=lambda: (pr.ATTENDED, pr.RUN)):
            session, own = pr.RUN, pr.pf.WATCH_RUN
            self.assertEqual(pr.main(["x", "watch"]), (True, session))
            self.assertEqual(pr.main(["x", "post", "watch"]), ("watch", True, session))
            self.assertEqual(pr.main(["x", "watch", "always"]), (False, own))
            self.assertEqual(pr.main(["x", "post", "watch", "always"]), ("watch", False, own))
            self.assertEqual(pr.main(["x", "bye"]), (False, own))
            with self.assertRaises(SystemExit):
                pr.main(["x", "always"])

    def test_what_was_never_read_has_no_time(self):
        with mock.patch.object(pr, "Meter", lambda: lambda: (None,) * 4):
            w, watch = self.process(pr.watch, INV)
        self.run_all(3, watch)
        s = pr.rj(pr.RUN + "/watcher.json")
        self.assertEqual(([k for k, t in s["at"].items() if t is None], s["energy_from"], s["energy_to"]), (["energy"], None, None))
        with mock.patch.object(pr, "Meter", lambda: lambda: (20.0, self.clock() - 1, self.clock() - 0.25, self.clock())):
            w, watch = self.process(pr.watch, INV)
        self.run_all(3, watch)
        s = pr.rj(pr.RUN + "/watcher.json")
        self.assertEqual((s["energy_to"] - s["energy_from"], s["energy_to"] - s["at"]["energy"]), (1, 0.25))
        self.assertIsNone(s["minute"])
        self.run_all(65, watch)
        self.assertEqual(pr.rj(pr.RUN + "/watcher.json")["minute"]["watts"], 20.0)

    def test_both_take_note_of_a_restoration(self):
        w, watch = self.process(pr.watch, INV)
        k, keeper = self.process(pr.keeper, INV2)
        self.run_all(5, keeper, watch)
        self.assertEqual([pr.rj(f"{pr.RUN}/{n}.hb")["moving"] for n in ("watch", "keeper")], [None, None])
        token = pr.set_power_mode("moving", "x")
        self.run_all(2, keeper, watch)
        self.assertEqual([pr.rj(f"{pr.RUN}/{n}.hb")["moving"] for n in ("watch", "keeper")], [token, token])

    def test_retirement(self):
        w, watch = self.process(pr.watch, INV)
        k, keeper = self.process(pr.keeper, INV2)
        self.run_all(10, keeper, watch)
        pr.pf.write_json_atomic(pr.RUN + "/keeper.retire", {"invocation": INV2, "at": self.clock()})
        self.run_all(28, keeper, watch)
        self.assertFalse(os.path.exists(pr.RUN + "/keeper.retire") or pr.retired("keeper", INV2))  # never before the watcher
        pr.pf.write_json_atomic(pr.RUN + "/watch.retire", {"invocation": INV, "at": self.clock()})
        self.clock.t += 1
        self.assertFalse(watch())  # not by what it read before it was asked
        self.fan = 4000
        self.run_all(3, keeper, watch)
        self.assertFalse(pr.retired("watch", INV))
        self.fan = 5600
        for _ in range(9):
            self.clock.t += 1
            keeper()
            if not pr.retired("watch", INV) and watch():
                keeper()
                self.assertTrue(k.active)  # at once, not when the last heartbeat is old
        self.assertTrue(pr.retired("watch", INV) and k.active)
        self.run_all(12, keeper)
        self.assertEqual(self.acts, [])
        pr.pf.write_json_atomic(pr.RUN + "/keeper.retire", {"invocation": INV2, "inhibit": "T another", "at": self.clock()})  # something changed since it was asked
        self.run_all(28, keeper)
        self.assertFalse(pr.retired("keeper", INV2) or os.path.exists(pr.RUN + "/keeper.retire"))
        pr.pf.write_json_atomic(pr.RUN + "/keeper.retire", {"invocation": INV2, "inhibit": None, "at": self.clock()})
        self.run_all(5, keeper)
        self.assertTrue(pr.retired("keeper", INV2))
        for f in ("watch.retired", "watch.hb"):  # a new watcher is started
            pr.pf.remove(f"{pr.RUN}/{f}")
        self.run_all(8, keeper)
        self.assertEqual(self.acts, [])


    def test_a_missed_deadline_is_written_down_before_the_watcher_goes(self):
        """Review 67, 456: the disk takes nothing until long after the cooling is back, and the next ordinary attempt would come too late."""
        t, broken, said = self.clock(), [1], []
        pr.owe("full", "start", t, 30, "never answered")
        with mock.patch.multiple(pr, ATTENDED=False, attend_age=lambda: None), mock.patch.object(pr.pf, "set_inhibit", lambda why, at: not broken and (said.append(why) or True)):
            w, watch = self.process(pr.watch, INV)
            self.fan = 1900
            self.run_all(40, watch)
            self.fan = 5600
            self.run_all(20, watch)
            self.assertEqual((w.enf.left, w.enf.unsaid, w.enf.leaving), ([], True, False))
            broken.clear()
            self.run_all(3, watch)
            self.assertEqual(said, [])
            pr.pf.write_json_atomic(pr.RUN + "/watch.retire", {"invocation": INV, "inhibit": None, "at": self.clock()})
            self.run_all(3, watch)
            self.assertEqual(len([x for x in said if "full start" in x and f"due by {t + 30:.1f}" in x]), 1, said)
            self.run_all(12, watch)
            self.assertTrue(pr.retired("watch", INV))
            pr.pf.write_json_atomic(pr.RUN + "/watch.retire", {"invocation": INV, "inhibit": None, "at": self.clock() - 99})
            self.run_all(1, watch)
            self.assertFalse(w.enf.leaving)

    def test_a_deadline_missed_while_the_retirement_is_decided(self):
        """Review 68, 458: the enforcer answers a duty late while the monitor waits for a file; nothing of that duty is on the disk."""
        now, look = [lambda: None], [lambda: None]
        with mock.patch.multiple(pr, ATTENDED=False, attend_age=lambda: now[0]()), mock.patch.object(pr, "inhibited", lambda: look[0]()), mock.patch.dict(os.environ, INVOCATION_ID=INV):
            w, watch = self.process(pr.watch, INV)
            self.run_all(10, watch)
            t = self.clock()
            self.run_all(6, watch)
            w.ask_at = t
            pr.pf.write_json_atomic(pr.RUN + "/watch.retire", {"invocation": INV, "inhibit": None, "at": self.clock()})
            self.assertTrue(w.may_go(t, self.clock()))
            w.crew.broken = ("record", "inhibit")
            w.enf.owe("heat", "hot", self.clock() - 31, 30, "95 C")
            self.assertEqual((pr.duties(), len(w.enf.left)), ([], 1))
            self.assertFalse(w.may_go(t, self.clock()))
            for d in w.enf.left:
                w.enf._met(d, "full speed", True)
            self.assertEqual((w.enf.left, w.enf.unsaid), ([], True))
            self.assertFalse(w.leave("watch"))
            for m in w.enf.missed.values():
                m[2] = True  # it is written now
            self.assertTrue(w.may_go(t, self.clock()))
            w.crew.broken = ("record",)

            def late():  # and it is written at once, after the reasons in force were looked at
                w.enf.owe("heat", "hot", self.clock() - 32, 30, "95 C")
                for d in w.enf.left:
                    w.enf._met(d, "full speed", True)
                w.enf._blame(())
            now[0] = late
            self.assertFalse(w.may_go(t, self.clock()))
            self.assertEqual((w.enf.left, w.enf.unsaid), ([], False))
            now[0] = lambda: None
            self.assertTrue(w.may_go(t, self.clock()))
            for what in (lambda: "new", lambda: setattr(self.clock, "t", self.clock.t + 5.2)):  # another reason; or the same after so long that what was read is too old (460)
                seen = []
                look[0] = lambda: what() if seen else seen.append(1)
                self.assertFalse(w.leave("watch"))
                self.assertEqual((len(seen), pr.retired("watch", INV)), (1, False))

    def test_no_retirement_by_old_readings_or_at_other_power(self):
        w, watch = self.process(pr.watch, INV)
        self.run_all(10, watch)
        t = self.clock()
        self.run_all(6, watch)
        self.assertTrue(w.may_go(t, self.clock()))
        w.enf.missed["x"] = ["why", 0, False]  # review 65, 453: not before that is on the disk
        self.assertFalse(w.may_go(t, self.clock()))
        w.enf.missed.clear()
        for k, most in (("temp", 3), ("power", 6), ("mgr", 6), ("vm", 25), ("host", 10), ("ovr", 3), ("rpm", 3)):
            at = w.judge.at[k]
            w.judge.at[k] = self.clock() - most - 0.1
            self.assertFalse(w.may_go(t, self.clock()), k)
            w.judge.at[k] = at
        for k in ("temp", "power", "mgr", "vm", "host", "rpm", "ovr"):  # complete after it was asked, but begun before
            t0 = w.judge.t0[k]
            w.judge.t0[k] = t - 0.1
            self.assertFalse(w.may_go(t, self.clock()), k)
            w.judge.t0[k] = t0
        self.assertTrue(w.may_go(t, self.clock()))
        with mock.patch.object(pr, "duties", lambda: setattr(self.clock, "t", self.clock.t + 6) or []):
            self.assertFalse(w.may_go(t, self.clock()))  # the disk took so long that they are old
        self.run_all(3, watch)
        with mock.patch.object(pr, "duties", side_effect=OSError(5, "I/O")):
            self.assertFalse(w.may_go(t, self.clock()))  # what is owed is not known
        self.assertTrue(w.may_go(t, self.clock()))
        with mock.patch.object(pr, "attend_age", lambda: setattr(self.clock, "t", self.clock.t + 0.5) or 1.0):
            ask = lambda ago: pr.pf.write_json_atomic(pr.RUN + "/watch.retire", {"invocation": INV, "inhibit": None, "at": self.clock() - ago})
            w.ask_at = t
            with mock.patch.dict(os.environ, INVOCATION_ID=INV):
                ask(pr.RETIRE_S - 0.2)  # in time when it was looked at, too late by the time of the answer
                self.assertFalse(w.leave("watch"))
                self.assertTrue(os.path.exists(pr.RUN + "/watch.retire"))
                for ago in (pr.RETIRE_S + 0.2, -1):  # seen just now for the first time, but older than that; or of a time to come
                    ask(ago)
                    self.assertFalse(w.leave("watch"))
                    self.assertFalse(os.path.exists(pr.RUN + "/watch.retire"))
                ask(pr.RETIRE_S - 1)
                self.assertTrue(w.leave("watch"))
        t = self.clock()
        self.run_all(6, watch)
        self.assertTrue(w.may_go(t, self.clock()))
        pr.set_power_mode("capped", "x")
        self.pwr = "capped"
        self.run_all(3, watch)
        self.assertEqual(w.judge.pbad, 0)
        self.assertFalse(w.may_go(t, self.clock()))

    def test_a_stop_is_on_record_before_it_is_made(self):
        """Even if the note cannot be written: `halted` names the controller whose end is not its own any more."""
        w, watch = self.process(pr.watch, INV)
        self.run_all(6, watch)
        real, seen = self.units, []
        self.units = lambda: dict(real(), **{pr.CTL: dict(real()[pr.CTL], ActiveState="active", InvocationID=INV2)})
        self.run_all(2, watch)
        self.assertEqual(pr.rj(pr.RUN + "/watcher.json")["halted"], [])

        def send(key, fn, *args, **k):
            if key[0] == "stop":
                seen.append(pr.rj(pr.RUN + "/watcher.json")["halted"])
            return key[0] not in ("note", "stop")
        with mock.patch.object(w.act.crew, "send", send), mock.patch.object(pr, "attend_age", lambda: 16.0):
            self.run_all(1, watch)
            self.assertEqual(seen, [[INV2]])
        self.units = real
        self.run_all(8, watch)
        self.assertEqual((w.judge.stop_since, pr.rj(pr.RUN + "/watcher.json")["halted"], os.path.exists(pr.RUN + "/stopped")), (None, [INV2], False))
        w.act.stop("x")  # and one whose record cannot be written is made all the same
        with mock.patch.object(w.act.crew, "send", lambda key, *a, **k: seen.append(key)), mock.patch.object(pr.pf, "write_json_atomic", mock.Mock(side_effect=OSError)):
            with self.assertRaises(OSError), mock.patch.dict(os.environ, INVOCATION_ID=INV):
                w.look()
        self.assertIn(("stop",), seen)

    def test_nothing_read_for_the_log_delays_a_stop(self):
        w, watch = self.process(pr.watch, INV)
        self.run_all(3, watch)
        real, seen, before = pr.rj, [], []

        def rj(f):
            if f == pr.pf.OWNER:  # the disk hangs here
                before.append(list(seen))
            return real(f)
        with mock.patch.object(w.act.crew, "send", lambda key, *a, **k: seen.append(key[0])), mock.patch.object(pr, "rj", rj), mock.patch.dict(os.environ, INVOCATION_ID=INV):
            w.act.stop("the guest does not answer")
            w.look()
        self.assertEqual((before, seen), ([["lease", "note", "stop"]], ["lease", "note", "stop"]))

    def test_the_keeper_answers_the_challenge_while_it_stands_by(self):
        w, watch = self.process(pr.watch, INV)
        k, keeper = self.process(pr.keeper, INV2)
        self.run_all(20, keeper, watch)
        pr.pf.write_json_atomic(pr.RUN + "/challenge.json", {"id": "q", "at": self.clock()})
        self.run_all(6, keeper, watch)
        self.assertEqual([(pr.rj(f"{pr.RUN}/challenge.{x}.json") or {}).get("id") for x in ("watcher", "keeper")], ["q", "q"])
        self.assertFalse(k.active or k.src["fan"].when())

    def test_a_late_retirement_is_refused_though_all_is_well(self):
        w, watch = self.process(pr.watch, INV)
        self.run_all(10, watch)
        pr.pf.write_json_atomic(pr.RUN + "/watch.retire", {"invocation": INV, "inhibit": None, "at": self.clock() - 30})
        self.run_all(1, watch)
        self.assertFalse(pr.retired("watch", INV) or os.path.exists(pr.RUN + "/watch.retire"))


class LogTest(unittest.TestCase):
    def test_a_blocked_output_blocks_nobody(self):
        gate, out = threading.Event(), pr.Log()
        with mock.patch("builtins.print", lambda *a, **k: gate.wait(10)):
            t0 = time.monotonic()
            for _ in range(3000):
                out("x")
            self.assertLess(time.monotonic() - t0, 2)
            gate.set()
            out.flush(10)


if __name__ == "__main__":
    unittest.main()
