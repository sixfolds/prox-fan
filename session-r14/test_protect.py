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

pr.log = lambda msg: None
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


class Recorder:
    """What the judge asks for: trips, stops, duties; (time, key or kind, text, since)."""

    def __init__(self, clock):
        self.clock, self.trips, self.stops, self.owed, self.capped = clock, [], [], [], []

    def trip(self, key, reason, since):
        self.trips.append((self.clock(), key, reason, since))

    def stop(self, reason):
        self.stops.append((self.clock(), reason))

    def owe(self, kind, name, since, within, why):
        if (kind, name, since) not in [x[:3] for x in self.owed]:
            self.owed.append((kind, name, since, since + within))

    def product_capped(self, why):
        self.capped.append(self.clock())

    def keys(self):
        return [t[1] for t in self.trips]


class Sim:
    """One machine seen once a second: what the test sets is what the watcher reads."""

    def __init__(self, clock):
        self.clock, self.act = clock, Recorder(clock)
        self.ctl, self.inv, self.gstate, self.ginv = "inactive", "", "inactive", ""
        self.temp, self.rpm, self.ovr, self.power, self.vm, self.crit = 50.0, 5600, True, "stock", 1.0, ([], [])
        self.valid = self.guard_ok = True
        self.status, self.guard, self.emergency, self.exp = {}, {}, None, None
        self.mode, self.expect, self.inhibit, self.attend, self.peer = ("stock", 0.0, None), None, False, 1.0, ("k", 0.5)
        self.free, self.pressure, self.loads = 14_000_000, 0.0, ()
        self.judge = pr.Judge(self.act, clock())

    def on(self, inv=INV):
        self.ctl, self.inv, self.ovr, self.rpm, self.exp = "active", inv, False, 2400, 2400
        self.gstate, self.ginv = "active", GINV

    def end(self, mode="ending"):
        self.status = {"mode": mode, "invocation": self.inv, "by": self.inv, "mono": self.clock()}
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
            self.status = {"mode": "curve", "invocation": self.inv, "valid": True, "mono": t - 0.2, "exp_rpm": self.exp, "policy": "p"}
        if self.gstate == "active" and self.guard_ok:
            self.guard = {"invocation": self.ginv, "mono": t - 0.2, "emergency": self.emergency, "policy": "p"}
        one = lambda v: [(t - 0.1, t - 0.05, v)]
        self.judge.see(dict(temp=one(self.temp), fan=one((self.rpm, t - 0.08, self.ovr, t - 0.06)), power=one(None if self.power is None else (self.power, 20.0, 1.0)),
                            crit=one(self.crit), mgr=one(self.units()), vm=one(self.vm), host=one((self.free, self.pressure, [])), status=self.status, guard=self.guard,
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

    def test_a_dead_guard_under_the_curve(self):
        self.curve()
        self.s.gstate, self.s.guard_ok = "failed", False
        self.tripped("guard", 6)

    def test_heat(self):
        t = self.curve()
        self.s.temp = 86
        self.s.run(1)
        self.assertEqual([x[:2] + (round(x[3] - t),) for x in self.a.owed], [("heat", "hot", 31)])
        self.s.run(12)
        self.assertEqual(self.a.trips, [])
        self.assertLessEqual(self.tripped("heat", 4), 4)
        self.setUp()
        self.curve()
        self.s.temp = 86
        self.s.run(3)
        self.s.temp = 80
        self.s.run(30)
        self.s.temp = 86
        self.s.run(1)
        self.assertEqual((len(self.a.owed), self.a.trips), (2, []))  # answered by 5 s under it, then a new one
        self.setUp()
        self.a.owed.clear()
        self.s.temp = 97
        self.s.run(60)
        self.assertEqual((self.a.owed, self.a.trips), ([], []))  # at established full speed heat is only watched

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
                self.assertEqual(self.a.keys()[:1], [key])
                self.assertEqual((len(self.a.capped), len(self.a.owed)), (capped, owed))
                if owed:
                    self.assertEqual((self.a.owed[0][0], self.a.owed[0][3]), ("power", self.a.owed[0][2]))  # due at once
        for state, mode in (("capped", "capped"), ("low", "capped"), ("other", "moving")):
            self.setUp()
            self.s.power, self.s.mode = state, (mode, self.clock(), "t")
            self.s.run(18)
            self.assertEqual(self.a.trips, [], (state, mode))
        self.s.run(4)
        self.assertIn("power", self.a.keys())  # a restoration that does not end
        self.setUp()
        self.s.power = None
        self.assertGreaterEqual(self.tripped("power", 6), 5)

    def test_attendance_and_vm(self):
        self.s.attend = 99.0
        self.s.run(30)
        self.assertEqual((self.a.stops, self.a.trips), ([], []))  # nothing runs: nothing to stop
        for name, bad, after in (("attend", 16.0, 1), ("attend", None, 1), ("vm", None, 27), ("free", 1_000_000, 3), ("pressure", 21.0, 3)):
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


class FakeCapper:
    def __init__(self):
        self.ok_at, self.calls, self.works = None, [], True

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

    def met(self, name):
        for d in os.listdir(pr.RUN + "/duty"):
            if name in d and d.endswith(".met"):
                return pr.rj(f"{pr.RUN}/duty/{d}")
        return None

    def test_full_speed_in_time(self):
        self.run_for(5)
        pr.owe("full", "x", self.clock(), 30, "why")
        self.run_for(2)
        self.assertIsNone(self.met("x"))  # the readings before it do not count
        self.run_for(1)
        self.assertIs(self.met("x")["late"], False)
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
        self.assertIs(self.met("x")["late"], True)

    def test_a_reading_complete_in_time_but_judged_late(self):
        pr.owe("full", "x", self.clock(), 30, "why")
        t = self.clock()
        for k in (27, 28, 29.9):
            self.fan.append((t + k, t + k, (5600, t + k, True, t + k)))
        self.clock.t += 33
        self.e.step()
        self.assertEqual((self.met("x")["late"], self.capper.calls), (False, []))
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
        self.run_for(3, rpm=2500, on=False, temp=80.0)
        self.run_for(1, rpm=2500, on=False, temp=90.0)
        self.run_for(5, rpm=2500, on=False, temp=80.0)
        self.assertIsNone(self.met("hot"))
        self.run_for(1, rpm=2500, on=False, temp=80.0)
        self.assertIs(self.met("hot")["late"], False)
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

    def test_a_restarted_process_keeps_what_was_owed(self):
        pr.owe("full", "x", self.clock(), 30, "why")
        self.run_for(20, rpm=2000)
        self.e = pr.Enforcer("another", self.fan, self.temp, self.capper)
        t = self.clock()
        self.run_for(11, rpm=2000)
        self.assertEqual(self.capper.calls[0], t + 10)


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
        self.c = pr.Capper()

    def state(self):
        return pr.power_now(self.ref)

    def test_applies_both_and_verifies(self):
        self.assertEqual(self.state(), "stock")
        self.c.attempt("why")
        self.assertEqual((fixture.limits(self.root), self.state(), self.c.ok_at), ([30, 30], "capped", self.clock()))
        time.sleep(0.2)
        self.assertEqual(pr.power_mode()[0], "capped")
        self.assertEqual(hex(fixture.register(self.root)), "0x4280f0006180f0")
        self.assertIn("99000000", open(self.root + "/sys/class/powercap/intel-rapl:0:0/constraint_0_power_limit_uw").read())  # no subzone
        self.assertIn("260000000", open(fixture.limit_file(self.root, 2)).read())  # nor PL4
        self.assertEqual(open(fixture.limit_file(self.root, 0, 1)).read().strip(), "0")  # nor a zone that is off

    def test_a_zone_that_is_off_is_left_alone(self):
        f = fixture.limit_file(self.root, 0, 1)
        fixture.put(self.root, os.path.relpath(f, self.root), 90000000)
        self.c.attempt("why")
        self.assertEqual((fixture.limits(self.root), open(f).read().strip()), ([30, 30], "90000000"))

    def test_never_raises_a_limit(self):
        fixture.put(self.root, os.path.relpath(fixture.limit_file(self.root, 0), self.root), 15000000)
        self.c.attempt("why")
        self.assertEqual((fixture.limits(self.root), self.state()), ([15, 30], "low"))

    def test_a_blocked_or_failing_write_stops_nothing_else(self):
        gate, real = threading.Event(), pr.lower
        tries = collections.Counter()

        def lower(zone, i):
            if zone.endswith("intel-rapl:0"):
                tries[i] += 1
                if i == 0 and tries[0] == 1:
                    gate.wait(10)
            real(zone, i)
        with mock.patch.object(pr, "lower", lower):
            t = pr.spawn(self.c.attempt, "why")
            end = time.monotonic() + 5
            while fixture.limits(self.root)[1] != 30 and time.monotonic() < end:
                time.sleep(0.01)
            self.assertEqual((fixture.limits(self.root), self.c.ok_at), ([65, 30], None))
            self.c.attempt("why")  # the next attempt does not wait for the first
            self.assertEqual((fixture.limits(self.root), self.c.ok_at), ([30, 30], self.clock()))
            gate.set()
            t.join(5)
        self.setUp()
        os.chmod(fixture.limit_file(self.root, 0), 0o400)
        real_open = open

        def refuse(f, mode="r", *a, **k):
            if "w" in mode and str(f).endswith("constraint_0_power_limit_uw"):
                raise PermissionError(f)
            return real_open(f, mode, *a, **k)
        with mock.patch("builtins.open", refuse):
            self.c.attempt("why")
        self.assertEqual((fixture.limits(self.root), self.c.ok_at), ([65, 30], None))

    def test_the_register_decides(self):
        self.follow = False
        self.c.attempt("why")
        self.assertEqual((fixture.limits(self.root), self.c.ok_at), ([30, 30], None))
        self.assertEqual(self.state(), "other")
        self.follow = True
        self.c.attempt("why")
        self.assertIsNotNone(self.c.ok_at)

    def test_step_is_one_attempt_per_retry_time_and_waits_for_none(self):
        with mock.patch.object(pr.Capper, "RETRY_S", 3), mock.patch.object(self.c, "attempt", lambda why: time.sleep(0.5)):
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
        self.assertEqual(m(), (None, None))
        self.clock.t += 2
        fixture.put(self.root, "sys/class/powercap/intel-rapl:0/energy_uj", 1000 + 80_000_000)
        self.assertEqual(m(), (40.0, 2.0))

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


class ActTest(Base):
    def setUp(self):
        super().setUp()
        self.kills, self.aborts, self.inhibits = [], [], []

        class Popen:
            code = None

            def __init__(p, args, **k):
                self.aborts.append(args[2])

            def poll(p):
                return p.code
        self.popen = Popen
        for target, name, new in ((pr.pf, "kill_units", lambda u: self.kills.append(u)), (pr.pf, "set_inhibit", self.inhibits.append), (pr.subprocess, "Popen", Popen),
                                  (pr, "spawn", lambda fn, *a: fn(*a))):
            m = mock.patch.object(target, name, new)
            m.start()
            self.addCleanup(m.stop)
        self.act = pr.Act("watcher")

    def names(self):
        return [d["name"] for d in pr.duties()]

    def test_a_trip(self):
        self.act.trip("cycle", "why", 990.0)
        self.assertEqual((self.kills, self.inhibits, self.aborts), ([pr.LOADS], ["s14 watcher: why"], ["s14 watcher: why"]))
        self.assertEqual([(d["since"], d["by"]) for d in pr.duties()], [(990.0, 1020.0)])
        self.assertIn("watcher: why", pr.rd(pr.RUN + "/tripped"))
        self.clock.t += 1
        self.act.trip("cycle", "why", 991.0)
        self.assertEqual((len(self.aborts), self.names()), (1, ["cycle"]))  # one abort, one deadline, the earlier one

    def test_a_second_loss_is_owed_again_at_once(self):
        self.act.trip("full-lost", "why", 1000.0)
        pr.meet(pr.duties()[0], "ok")
        self.act.trip("full-lost", "why", 1010.0)
        self.assertEqual([(d["name"], d["since"]) for d in pr.duties()], [("full-lost", 1010.0)])

    def test_abort_again(self):
        self.act.trip("temp", "a", 1000.0)
        self.act.trip("rpm", "b", 1000.0)
        self.assertEqual(self.aborts, ["s14 watcher: a"])  # the first still runs
        self.popen.code = 4
        self.clock.t += 61
        self.act.trip("rpm", "b", 1061.0)
        self.assertEqual(self.aborts[1:], ["s14 watcher: b"])
        self.popen.code = None
        self.clock.t += 181  # that one hangs
        self.act.trip("rpm", "b", 1300.0)
        self.assertEqual(len(self.aborts), 3)

    def test_nothing_that_fails_stops_the_rest(self):
        with mock.patch.object(pr, "note", mock.Mock(side_effect=OSError)), mock.patch.object(pr.subprocess, "Popen", mock.Mock(side_effect=OSError)):
            self.act.trip("x", "why", 1000.0)
        self.assertEqual((self.names(), len(self.inhibits)), (["x"], 1))

    def test_stop_hook(self):
        env = {"SERVICE_RESULT": "watchdog", "EXIT_CODE": "killed", "EXIT_STATUS": "ABRT", "INVOCATION_ID": INV}
        pr.pf.write_json_atomic(pr.RUN + "/watch.hb", {"invocation": INV, "mono": 990.0})
        self.popen.code = 0
        quiet = lambda *a: {"fan": pr.Sampler(lambda: (5600, self.clock(), True, self.clock())), "temp": pr.Sampler(lambda: 50.0)}
        seconds = []

        def sleep(s):
            self.clock.t += 1
            seconds.append(1)
            for x in made.values():
                x.poll()
        made = quiet()
        with mock.patch.dict(os.environ, env), mock.patch.object(pr, "samplers", lambda *a: made), mock.patch.object(pr.Sampler, "start", lambda s: s), \
                mock.patch.object(pr, "sleep", sleep):
            self.assertEqual(pr.post("watch"), 0)
            self.assertEqual((self.inhibits, self.aborts), (["s14 watch stop hook: watch ended (watchdog killed ABRT)"],) * 2)
            d = [pr.rj(f"{pr.RUN}/duty/{f}") for f in os.listdir(pr.RUN + "/duty") if f.endswith(".json")]
            self.assertEqual([x["by"] for x in d], [990.0 + 6 + 30])  # from its last sign of life, not from now
            self.assertEqual(pr.rj(pr.RUN + "/watch.ended")["invocation"], INV)
            for how, retired, acts in (("success exited 0", INV, 1), ("success exited 0", INV2, 2), ("signal killed KILL", INV, 3)):
                pr.pf.write_json_atomic(pr.RUN + "/watch.retired", {"invocation": retired})
                os.environ.update(zip(("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS"), how.split()))
                pr.post("watch")
                self.assertEqual(len(self.aborts), acts, how)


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
