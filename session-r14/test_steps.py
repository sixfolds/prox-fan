"""Offline tests of steps.py: its judgements, and what it refuses. Run in this folder: python3 -m unittest test_steps.py"""
import hashlib
import json
import os
import types
import unittest
from unittest import mock

import fixture
import protect as pr
import steps
from test_protect import GINV, INV, INV2, POSIX, Base, FakeCrew

steps.say = lambda msg: None
SHOWN = {"ActiveState": "active", "InvocationID": INV}


def cycle(seq, temp, at, high=False, state=2, valid=True):
    return {"seq": seq, "temp_c": temp, "obs_mono": at, "temp_mono": at, "thermal_high": high, "state": state, "valid": valid}


class StepsBase(Base):
    def setUp(self):
        super().setUp()
        self.e = self.root + "/evidence"
        self.d = self.e + "/attempt"
        os.makedirs(self.d)
        os.makedirs(self.e + "/state")
        self.beats = [{"owed": 0, "writers": 0, "aborting": False} for _ in range(2)]
        pr.pf.set_paths(self.root + "/var/lib/prox-fan", self.root + "/run/prox-fan")
        self.addCleanup(pr.pf.set_paths)
        self.wall = 0.0

        def sleep(s):
            self.clock.t += s
            self.each()
        self.each = lambda: None
        for target, name, new in ((steps, "E", self.e), (steps, "D", self.d), (steps, "WATCHER", "watcher"), (steps, "quiet_aborts", lambda: True), (steps, "clock", self.clock), (steps, "sleep", sleep), (steps, "show", lambda unit, *a: dict(SHOWN)),
                                  (steps, "protected", lambda: self.beats), (pr.pf, "load_ok", lambda running=False: 0), (pr.pf, "writers_quiet", lambda: True), (pr, "sleep", sleep)):
            m = mock.patch.object(target, name, new)
            m.start()
            self.addCleanup(m.stop)

    def record(self, **k):
        s = dict({"mono": self.clock(), "on": False, "full_since": 1.0, "rpm": 5600, "ovr": True, "temp": 50.0, "power": "stock", "mode": "stock", "unwell": None, "owed": [],
                  "controller": INV, "guard": GINV, "loads": [], "critical": [], "vm_ms": 1.0, "free_kb": 14_000_000, "pressure": 0.0, "watts": 20.0, "lost_lines": 0,
                  "at": dict.fromkeys(steps.LONGEST, self.clock())}, **k)
        pr.pf.write_json_atomic(pr.RUN + "/watcher.json", s)
        return s

    def got(self, fn, *a):
        try:
            return fn(*a)
        except Exception as e:
            return e

    def stops(self, fn, *a, why=None, kind=steps.Stop, **k):
        with self.assertRaises(Exception) as c:
            fn(*a, **k)
        self.assertIsInstance(c.exception, kind)
        if why:
            self.assertIn(why, str(c.exception))


class JudgementTest(StepsBase):
    def test_load_outcome(self):
        def js(*lines):
            return [{"MESSAGE": m, "__MONOTONIC_TIMESTAMP": str(t)} for m, t in lines]
        s, began = 1_000_000, ("workers started 16", 1_500_000)
        done = ("load complete", 291_000_000)
        for want, lines, result in (("complete", (began, done), "success"), ("fault", (began, done), ""), ("fault", (began, done), "timeout"),
                                    ("fault", (began, ("load complete", 200_000_000)), "success"), ("fault", (("workers started 4", 1_500_000), done), "success"),
                                    ("fault", (("workers started 16", 900_000), done), "success"), ("fault", (done,), "success"), ("fault", (), ""),
                                    ("refused", (("not safe to start", 1_200_000),), "exit-code"), ("protection", (began, ("protection lost; ending load", 2_000_000)), "exit-code"),
                                    ("ended", (began,), "signal")):
            self.assertEqual(steps.load_outcome(js(*lines), s, 16, result)[0], want, lines)
        self.assertEqual(steps.load_outcome(js(began, done), s, 16, "success"), ("complete", 1.5, 291.0))
        self.assertEqual(steps.load_outcome(js(began, done), 0, 16, "success")[0], "fault")  # no start time

    def test_trigger(self):
        c = {"controller": INV, "guard": GINV, "nonce": "n", "policy": "p"}

        def T(reason, temps, last, high=True, state=2, end=None, **k):
            """Cycles of `temps`, one a second from 1.0 on, then the deciding observation."""
            recs = [cycle(i, t, i + 1.0, high=high, state=state) for i, t in enumerate(temps)]
            obs = dict({"invocation": INV, "nonce": "n", "policy": "p", "mode": "curve", "valid": True, "temp_c": last, "obs_mono": end or len(temps) + 1.0, "temp_mono": end or len(temps) + 1.0, "cycle_seq": len(temps),
                        "thermal_high": high, "state": state, "guard_asked": None}, **k)
            return steps.trigger({"reason": reason, "last": obs}, recs, c)
        hot, top = "81C >= hot_c: full speed", "71C: at or above thermal_high_c for 30 s in the top state"
        self.assertIn("95", T("critical 95C", [60.0], 95.0))
        self.assertIsNone(T("critical 94C", [60.0], 94.0))
        self.assertIsNone(T("critical 95C", [95.0], 60.0))  # it is the last observation that decides
        self.assertIsNone(T("critical 96C", [60.0], 95.0))
        self.assertIsNotNone(T(hot, [60.0] + [81.0] * 10, 81.0))
        self.assertIsNone(T(hot, [60.0] + [81.0] * 9, 81.0))
        self.assertIsNone(T(hot, [81.0] * 6 + [79.0] + [81.0] * 6, 81.0))
        self.assertIsNone(T("79C >= hot_c: full speed", [81.0] * 12, 79.0))
        self.assertIsNone(T(hot, [81.0] * 12, 81.0, end=16.0))  # a gap before it
        self.assertIsNone(T("critical 95C", [60.0], 95.0, end=9.0))
        self.assertIsNone(T("critical 95C", [60.0], 95.0, cycle_seq=2))  # a cycle before it is missing
        self.assertIsNone(T(hot, [], 81.0))
        late = [cycle(i, 81.0, i + 1.0 + 3 * (i > 5)) for i in range(12)]  # a gap among the cycles
        obs = {"invocation": INV, "nonce": "n", "policy": "p", "mode": "curve", "valid": True, "temp_c": 81.0, "obs_mono": 16.0, "cycle_seq": 12}
        self.assertIsNone(steps.trigger({"reason": hot, "last": obs}, late, c))
        whole = [cycle(i, 81.0, i + 4.0) for i in range(12)]
        self.assertIsNotNone(steps.trigger({"reason": hot, "last": obs}, whole, c))
        self.assertIsNone(steps.trigger({"reason": hot, "last": dict(obs, cycle_seq=13)}, whole, c))  # one is missing before the last
        self.assertIsNone(steps.trigger({"reason": hot, "last": obs}, whole[:6] + whole[7:], c))
        self.assertIsNone(steps.trigger({"reason": hot, "last": obs}, whole[:6] + [dict(whole[6], valid=False)] + whole[7:], c))
        self.assertIsNone(T(hot, [60.0] + [81.0] * 10, 81.0, end=11.9))  # 9.9 s are not 10 s
        self.assertIsNotNone(T(top, [71.0] * 30, 71.0))
        self.assertIsNone(T(top, [71.0] * 29, 71.0))
        self.assertIsNone(T(top, [71.0] * 40, 71.0, state=1))
        self.assertIsNone(T(top, [71.0] * 40, 71.0, high=False))
        for k in (dict(invocation=INV2), dict(nonce="m"), dict(policy="q"), dict(mode="full"), dict(valid=False)):
            self.assertIsNone(T(hot, [81.0] * 12, 81.0, **k), k)
        asked = {"invocation": GINV, "policy": "p", "yield_request": True, "mono": 1.5, "temp_c": 90.0}
        guard = "the guard saw heat without an answer"
        self.assertIsNotNone(T(guard, [60.0], 60.0, guard_asked=asked))
        for k in (dict(invocation=INV), dict(policy="q"), dict(yield_request=False), dict(mono=-2.0)):
            self.assertIsNone(T(guard, [60.0], 60.0, guard_asked=dict(asked, **k)), k)
        self.assertIsNone(T(guard, [60.0], 60.0))
        self.assertIsNone(T("stopped", [90.0] * 60, 90.0))

    def test_gaps(self):
        def seen(n, **k):
            return [{"mono": 100.0 + i, "lost_lines": 0, "at": {c: 100.0 + i - (i - 40) * (k.get(c, 0) and i > 40) for c in steps.LONGEST}} for i in range(n)]
        self.assertEqual(steps.gaps(seen(100), 100.0, 199.0), [])
        for c in steps.LONGEST:
            self.assertEqual([x.split(":")[0] for x in steps.gaps(seen(100, **{c: 1}), 100.0, 199.0)], [c])
        self.assertIn("mono: 10.0", steps.gaps(seen(100)[:50] + seen(100)[59:], 100.0, 199.0)[-1])
        self.assertTrue(steps.gaps([], 100.0, 199.0))
        self.assertTrue(steps.gaps(seen(50), 100.0, 199.0))  # they end early
        lost = seen(100)
        lost[-1]["lost_lines"] = 1
        self.assertEqual(steps.gaps(lost, 100.0, 199.0), ["records were dropped"])

    def test_an_answer_after_its_time_does_not_count(self):
        def slow():
            self.clock.t += 11
            return True
        self.assertIsNone(steps.wait(slow, 10))
        self.assertTrue(steps.wait(lambda: True, 10))

    def test_thermal_rule(self):
        def run(temps, highs):
            return steps.thermal_errors([cycle(i, t, float(i), h) for i, (t, h) in enumerate(zip(temps, highs))])
        temps = [60, 71, 60, 71, 72] + [66] * 6 + [60] * 5
        good = [False] * 4 + [True] * 6 + [False] * 6
        self.assertEqual(run(temps, good), [])
        self.assertNotEqual(run(temps, good[:10] + [True] + good[11:]), [])  # one cycle late
        self.assertNotEqual(steps.thermal_errors([]), [])
        whole = [cycle(i, t, float(i), h) for i, (t, h) in enumerate(zip(temps, good))]
        self.assertEqual(steps.thermal_errors(whole[:2] + whole[3:])[0], {"seq": 2, "missing": True})
        self.assertNotEqual(run(temps, [False] * 16), [])
        self.assertNotEqual(run(temps, [False] * 4 + [True] * 12), [])
        self.assertNotEqual(run([60, 71, 60, 60, 60], [False, True, True, True, True]), [])  # one reading is not heat

    def test_what_the_abort_after_the_killed_guard_explains(self):
        abort, r = "abort: guard ended: signal killed KILL", "FanCtrlOvrd turned on outside prox-fan"
        j = [{"MESSAGE": r, "__MONOTONIC_TIMESTAMP": "1002000000"}]
        self.assertEqual(steps.not_by_abort([abort], abort, [], 1000.0), [])
        self.assertEqual(steps.not_by_abort([r, abort], abort, j, 1000.0), [])
        self.assertEqual(steps.not_by_abort([abort, r], abort, j, 1000.0), [r])  # it was there first
        self.assertEqual(steps.not_by_abort([r, abort], abort, j, 1003.0), [r])  # seen before the kill
        self.assertEqual(steps.not_by_abort([r, abort], abort, [], 1000.0), [r])

    def test_covered(self):
        def log(n, **k):
            with open(self.e + "/watch.log", "w") as f:
                for i in range(n):
                    t = 1000.0 + i
                    f.write("x " + json.dumps(dict({"mono": t, "lost_lines": 0, "at": dict.fromkeys(steps.LONGEST, t)}, **dict(dict.fromkeys(("temp", "rpm", "watts", "vm_ms", "free_kb", "pressure"), 1.0), **k))) + "\n")
        self.clock.t = 1001.5
        log(4)
        self.assertEqual(steps.covered(1000.5)["watts"], [1.0, 1.0])  # one second is an interval too
        t = self.clock()
        log(2)
        self.assertEqual(steps.covered(1000.5)["temp"], [1.0, 1.0])  # it waited for the end, 10 s
        self.assertGreaterEqual(self.clock(), t + 10)
        self.clock.t = 1100.0
        log(60)
        self.stops(steps.covered, 1000.0, kind=steps.Incomplete, why="without a reading")
        self.clock.t = 1100.0
        log(101, watts=None)
        self.stops(steps.covered, 1000.0, kind=steps.Incomplete, why="watts")

    def test_a_yield_counts_for_the_load_it_was_decided_under(self):
        c = {"controller": INV, "guard": GINV, "nonce": "n", "policy": "p"}
        self.record()
        pr.pf.write_json_atomic(pr.pf.GUARD_STATUS, {"invocation": GINV, "emergency": None, "mono": self.clock()})
        last = {"invocation": INV, "nonce": "n", "policy": "p", "mode": "curve", "valid": True, "temp_c": 96.0, "obs_mono": 50.0, "temp_mono": 50.0, "cycle_seq": 2, "thermal_high": False}
        rec, ran = {"nonce": "n", "reason": "critical 96C", "last": last}, []

        def each():
            self.record()
        self.each = each
        with mock.patch.multiple(steps, end_of=lambda *a: rec, full_again=lambda t: None, cycles=lambda *a: [cycle(1, 60.0, 49.0)], stock_exact=lambda n: None,
                                 show=lambda *a: {"ActiveState": "inactive", "InvocationID": ""}), mock.patch.object(pr.pf, "loads_quiet", lambda: True):
            for load, under in (((40.0, 50.0), True), ((40.0, 49.9), False), ((50.0, 60.0), False), (None, False)):
                self.clock.t = 1000.0
                self.record()
                got = self.got(steps.settle_yield, c, "T7-4", 1.0, load)
                self.assertEqual(got, (rec, under))
                ran.append(under)
                self.assertEqual([y["under_load"] for y in steps.get("yields")["list"]], ran)
            last["thermal_high"] = True  # the terminal observation is judged as well
            self.clock.t = 1000.0
            self.record()
            self.stops(steps.settle_yield, c, "T7-4", 1.0, why="thermal priority")

    def test_the_guard_comes_first(self):
        did, owes = [], {"absent": 1.0}
        shown = {"ActiveState": "inactive", "InvocationID": GINV}

        def sh(*a, **k):
            did.append(a[1:])
            shown["ActiveState"] = "active"
            return ""

        def each():
            self.record()
            if self.clock() > 1005:
                owes.clear()
            self.beats[1]["owed"] = int(self.clock() < 1012)  # its readings come later than the guard's
            pr.pf.write_json_atomic(pr.pf.GUARD_STATUS, {"invocation": GINV, "owes": owes})
        self.each = each
        each()
        with mock.patch.multiple(steps, show=lambda *a: dict(shown), sh=sh), mock.patch.object(pr.pf, "guard_healthy", lambda inv: inv == GINV):
            self.assertEqual((steps.guard_alone(), did), (GINV, [("on", "guard")]))
            self.assertGreaterEqual(self.clock(), 1012)
            steps.guard_alone()
            self.assertEqual(len(did), 1)
            self.each = self.record
            pr.pf.write_json_atomic(pr.pf.GUARD_STATUS, {"invocation": GINV, "owes": {"heat": 5.0}})
            self.stops(steps.guard_alone, why="still waits")

    def test_settled_at_30_w(self):
        for drift, kind in ((0.0, None), (-1.9, None), (-2.5, steps.Kept), (2.5, steps.Kept)):
            with self.subTest(drift):
                self.clock.t = t0 = 1000.0
                self.each = lambda: self.record(power="capped", mode="capped", temp=50.0 + (20 if self.clock() < t0 + 170 else drift if self.clock() > t0 + 400 else 0))
                self.each()
                if kind:
                    self.stops(steps.settle, kind=kind, why="not settled")
                else:
                    self.assertIsNone(self.got(steps.settle))
                self.assertGreaterEqual(self.clock(), t0 + 480)

    def test_inhibit_reasons(self):
        U = steps.unexplained
        self.assertEqual(U(["a 1", "b"], [r"a \d", "b"]), [])
        self.assertEqual(U(["a 1", "a 2"], [r"a \d"]), ["a 2"])
        self.assertEqual(U(["a 1"], [r"a \d", "b"]), ["missing: b"])
        self.assertEqual(U(["a 1", "c"], [r"a \d"], ["c", "d"]), [])
        self.assertEqual(U(["a 1 and more"], [r"a \d"]), ["a 1 and more", r"missing: a \d"])

    def test_review_archives_exactly_what_was_shown(self):
        self.record()
        pr.pf.set_inhibit("everyday control ended abnormally (signal killed KILL, recorded end None)")
        self.stops(steps.review, [], why="no step")
        steps.expect("fault-kill", [r"everyday control ended abnormally \(signal killed KILL, recorded end None\)"])
        pr.pf.set_inhibit("something else")
        self.stops(steps.review, [], why="changed since")
        self.assertEqual(len(steps.reasons()), 2)
        pr.pf.remove(pr.pf.INHIBIT)
        pr.pf.set_inhibit("everyday control ended abnormally (signal killed KILL, recorded end None)")
        pr.note("tripped", "x")
        self.assertIn("1 reasons of fault-kill archived", steps.review([]))
        self.assertEqual(sorted(x for x in os.listdir(self.d) if "fault" not in x), ["expected.json", "inhibit", "tripped"])
        self.assertFalse(os.path.exists(pr.pf.INHIBIT + steps.CLAIMED) or os.path.exists(pr.pf.INHIBIT) or os.path.exists(pr.RUN + "/tripped") or os.path.exists(pr.RUN + "/expected.json"))
        self.stops(steps.expect, "x", ["other"], why="not exactly")

    def test_review_of_another_reason_of_the_same_form(self):
        self.record()
        pr.pf.set_inhibit("a 1")
        steps.expect("x", [r"a \d"])
        pr.pf.remove(pr.pf.INHIBIT)
        pr.pf.set_inhibit("a 2")
        self.stops(steps.review, [], why="changed since")

    def test_a_reason_that_comes_during_the_review_stays(self):
        self.record()
        for late in ("before", "after"):
            with self.subTest(late):
                pr.pf.remove(pr.pf.INHIBIT)
                pr.pf.set_inhibit("a 1")
                steps.expect("x", [r"a \d"])
                real = os.rename

                def rename(a, b):
                    if late == "before":
                        with open(a, "a") as f:
                            f.write("2026-01-01T00:00:00Z new\n")
                    real(a, b)
                    if late == "after":
                        with open(a, "w") as f:
                            f.write("2026-01-01T00:00:00Z new\n")
                with mock.patch.object(steps.os, "rename", rename):
                    self.stops(steps.review, [], why="added" if late == "before" else "inhibited")
                self.assertIn("new", steps.reasons())
                self.assertTrue(os.path.exists(pr.RUN + "/expected.json"))
                pr.pf.remove(pr.pf.INHIBIT + steps.CLAIMED)

    def test_an_interrupted_review_goes_on(self):
        self.record()
        pr.pf.set_inhibit("a 1")
        steps.expect("x", [r"a \d"])
        pr.pf.write_json_atomic(pr.RUN + "/restart.json", {"unit": "watch"})
        with mock.patch.object(steps, "established", mock.Mock(side_effect=steps.Stop("no"))):
            self.stops(steps.review, [], why="no")
        self.assertTrue(os.path.exists(pr.RUN + "/expected.json"))
        self.assertIn("1 reasons", steps.review([]))
        self.assertFalse(os.path.exists(pr.pf.INHIBIT + steps.CLAIMED) or os.path.exists(pr.RUN + "/restart.json"))

    def test_review_of_a_stop(self):
        self.record(unwell="attendance lost")
        pr.note("stopped", "attendance lost")
        with mock.patch.object(steps, "released", lambda: None):
            self.stops(steps.review, [], kind=steps.Kept, why="attendance lost")
            self.record()
            for f in ("tripped", "inhibit"):
                (pr.note if f == "tripped" else lambda _, why: pr.pf.set_inhibit(why))(f, "x")
                self.stops(steps.review, [], why="more than a stop")
                pr.pf.remove(pr.RUN + "/tripped")
                pr.pf.remove(pr.pf.INHIBIT)
            self.assertIn("attendance lost", steps.review([]))
        self.assertEqual((os.listdir(self.d), os.path.exists(pr.RUN + "/stopped")), (["stopped"], False))
        steps.sound(False)

    def test_answered(self):
        pr.owe("full", "old", 900.0, 30, "")
        self.assertEqual(self.got(steps.answered, 950.0), [])
        pr.owe("full", "end", 1000.0, 30, "")
        self.stops(steps.answered, 950.0, why="not met")
        f = pr.duty_file("full", "end", 1000.0)[:-5]
        pr.pf.write_json_atomic(f"{f}.watcher.met", {"how": "ok", "at": 1001.0, "late": False})
        self.assertEqual(len(steps.answered(950.0)), 1)
        pr.pf.write_json_atomic(f"{f}.keeper.met", {"how": "ok", "at": 1040.0, "late": True})
        self.stops(steps.answered, 950.0, why="late")  # one process was in time, the other was not

    def test_the_approved_settings(self):
        """everyday.json is what the product makes of the calibration on prox; its policy hash is computed here without the product."""
        want, policy = steps.everyday()
        cfg = pr.pf.everyday(dict(pr.pf.DEFAULTS, levels=[[1, 1188], [2, 4017]], ec_auto_rpm=1910, qualified_kernel=want["qualified_kernel"],
                                  qualified_srcversion="75382D657E888C1546A3278", qualified_fan_control=2))
        self.assertEqual((json.loads(json.dumps(cfg)), pr.pf.policy(cfg)), (want, policy))

    def test_archive(self):
        with open(self.d + "/a", "wb") as f:
            f.write(b"x\r\n")
        self.assertEqual(steps.archive(self.d + "/a", self.d + "/b"), hashlib.sha256(b"x\r\n").hexdigest())
        self.assertEqual(sorted(os.listdir(self.d)), ["a", "b"])


class RefusalTest(StepsBase):
    def test_sound(self):
        self.record()
        steps.sound(False)
        for k in (dict(on=True), dict(on=None), dict(full_since=None), dict(rpm=4000), dict(ovr=False), dict(power="other"), dict(power="capped"), dict(mode="capped"),
                  dict(unwell="attendance lost"), dict(owed=["x"]), dict(mono=self.clock() - 7), dict(critical=["x"]), dict(critical=None), dict(vm_ms=None), dict(temp=None),
                  dict(at=dict(dict.fromkeys(steps.LONGEST, self.clock()), temp=self.clock() - 4)), dict(at=dict(dict.fromkeys(steps.LONGEST, self.clock()), power=self.clock() - 7))):
            self.record(**k)
            self.stops(steps.sound, False)
        self.record(on=True, ovr=False, rpm=2400, full_since=None)
        steps.sound(True)
        with mock.patch.object(pr.pf, "load_ok", lambda running: 1):
            self.stops(steps.sound, True)
        self.record()
        self.stops(steps.sound, True)
        pr.owe("full", "x", 1.0, 30, "")
        self.stops(steps.sound, False, why="owed")
        pr.pf.write_json_atomic(pr.duty_file("full", "x", 1.0)[:-5] + ".watcher.met", {"how": "ok", "at": 2.0, "late": False})
        for k in ("owed", "aborting"):
            self.beats[1][k] = 1
            self.stops(steps.sound, False, why="owed")
            self.beats[1][k] = 0
        pr.pf.set_inhibit("x")
        self.stops(steps.sound, False, why="inhibited")
        steps.sound(False, tripped=True)
        pr.pf.remove(pr.pf.INHIBIT)
        pr.note("stopped", "attendance lost")
        self.stops(steps.sound, False, kind=steps.Incomplete)
        pr.note("tripped", "x")
        self.stops(steps.sound, False, why="tripped")

    def verdict(self, name, v="PASS", tried=False):
        n = len([x for x in os.listdir(self.e) if x[:3].isdigit()]) + 1
        d = f"{self.e}/{n:03d}-{name}"
        os.mkdir(d)
        if v:
            pr.pf.write_json_atomic(d + "/verdict.json", {"verdict": v})
        if tried:
            pr.pf.write_json_atomic(d + "/attempted.json", {})
        return d

    def may(self, name):
        a = name.split("-", 1) if name.split("-")[0] in steps.ARGS else [name]
        return steps.missing(a) == []

    def everything(self):
        return {n for n in (*steps.ORDER, "on", "review", "close", "abandon", "listen-surged", "listen-not-heard") if self.may(n)} - {"enter"}

    def test_the_whole_order(self):
        """After every step exactly the next one, and the ways out."""
        self.assertEqual(self.everything(), set())
        out = {"abandon", "review", "close"}
        for i, n in enumerate(steps.ORDER):
            if i:
                heard = {"listen-surged", "listen-not-heard"} if n == "listen-steady" else set()
                self.assertEqual(self.everything(), out | {n} | heard | ({"on"} if i >= steps.ORDER.index("t6") else set()), n)
            self.verdict(n)
        self.assertEqual(self.everything(), out | {"on"})
        pr.pf.write_json_atomic(self.e + "/session.json", {})
        self.assertEqual(self.everything(), set())

    def test_after_a_failure_only_the_way_out(self):
        for v in ("FAIL", "STOP", None):  # None: ended from outside, without a verdict
            with self.subTest(v):
                self.setUp()
                for n in steps.ORDER[:-2]:
                    self.verdict(n)
                self.verdict("fault-kill", v)
                self.assertEqual(self.everything(), {"abandon"})
                pr.set_power_mode("capped", "an emergency")
                self.assertEqual(self.everything(), {"abandon", "restore"})
                self.verdict("abandon", "INCOMPLETE")
                self.verdict("restore")
                self.assertTrue(self.may("abandon"))

    def test_a_repeated_t6_needs_its_own_listening(self):
        for n in steps.ORDER[:steps.ORDER.index("listen-steady")]:
            self.verdict(n)
        self.verdict("listen-not-heard", "INCOMPLETE")
        self.assertFalse(self.may("listen-steady") or self.may("load-4"))
        self.assertTrue(self.may("t6"))
        self.verdict("t6", "INCOMPLETE")
        self.assertFalse(self.may("listen-steady"))
        self.assertTrue(self.may("t6"))
        self.verdict("t6")
        self.assertTrue(self.may("listen-steady"))
        self.verdict("listen-steady")
        self.assertTrue(self.may("load-4") and not self.may("t6"))

    def test_a_load_is_tried_twice_at_most(self):
        for n in steps.ORDER[:steps.ORDER.index("load-4")]:
            self.verdict(n)
        self.verdict("load-4", "INCOMPLETE")  # not started
        self.assertTrue(self.may("load-4"))
        self.verdict("load-4", "INCOMPLETE", tried=True)
        self.assertFalse(self.may("load-4"))
        self.verdict("review")
        self.assertTrue(self.may("load-4"))
        self.verdict("load-4", "INCOMPLETE", tried=True)
        self.verdict("review")
        self.assertFalse(self.may("load-4") or self.may("load-16"))

    def test_what_passed_is_not_repeated(self):
        for n in steps.ORDER[:steps.ORDER.index("load-16")]:
            self.verdict(n, tried=n == "load-4")
        self.verdict("load-4", "INCOMPLETE")
        self.verdict("review")
        self.assertFalse(self.may("load-4") or self.may("baseline"))
        self.assertTrue(self.may("load-16"))

    def test_an_interrupted_review_is_the_one_stop_that_goes_on(self):
        for n in steps.ORDER[:3]:
            self.verdict(n)
        self.verdict("review", None)
        self.assertEqual(self.everything(), {"abandon"})
        pr.pf.write_json_atomic(pr.RUN + "/expected.json", {})
        self.assertEqual(self.everything(), {"abandon", "review"})
        self.verdict("review")
        self.assertTrue(self.may("prove-keeper"))
        self.verdict("prove-keeper", "FAIL")
        self.verdict("review", None)
        self.assertEqual(self.everything(), {"abandon"})  # an interrupted review excuses no other failure

    def test_an_unfinished_review_puts_its_reasons_back(self):
        pr.pf.set_inhibit("a 1")
        pr.pf.set_inhibit("a 2")
        steps.claim_inhibit(["a 2", "a 1"])
        self.assertEqual(steps.reasons(), [])
        pr.pf.set_inhibit("new")
        steps.reinstate()
        self.assertEqual((steps.reasons(), os.path.exists(pr.pf.INHIBIT + steps.CLAIMED)), (["a 2", "a 1", "new"], False))
        steps.reinstate()
        self.assertEqual(len(steps.reasons()), 3)

    def test_a_repeated_t6_has_its_own_interval(self):
        did, runs = [], [{"controller": INV, "mono": 1.0}, {"controller": INV2, "mono": 2.0}]
        steps.put("t6", {"controller": INV})

        class Enough(Exception):
            pass
        with mock.patch.multiple(steps, running=lambda: runs.pop(0), end_cleanly=did.append, on=lambda a: did.append("on") or "", sound_or_yield=mock.Mock(side_effect=Enough)):
            self.stops(steps.t6, [], kind=Enough)
            self.assertEqual((did, runs), (["T6-before", "on"], []))
            runs[:] = [{"controller": INV2, "mono": 2.0}]
            self.stops(steps.t6, [], kind=Enough)
            self.assertEqual(len(did), 2)

    def test_enter_leaves_another_session_alone(self):
        other = self.root + "/other"
        os.mkdir(other)
        pr.pf.write_sync(pr.RUN + "/evidence", other)
        ran = []
        with mock.patch.object(steps, "sh", lambda *a, **k: "s14-step.service loaded active" if "list-units" in a else ""), mock.patch.object(steps, "recover_control", lambda *a: ran.append(a)):
            self.stops(steps.enter, ["0" * 64], kind=steps.Refused, why="was not closed")
            self.assertEqual(steps.step(["enter", "0" * 64]), 3)
            self.assertEqual((ran, pr.rd(pr.RUN + "/evidence")), ([], other))
            pr.pf.write_json_atomic(other + "/session.json", {})
            self.assertIsNone(steps.unresolved())
            self.assertEqual(steps.step(["enter", "0" * 64]), 3)  # not the approved manifest
            with mock.patch.object(steps, "keep", mock.Mock(side_effect=OSError("disk full"))):
                self.assertEqual(steps.step(["enter", "0" * 64]), 1)
            with mock.patch.object(steps.os, "mkdir", mock.Mock(side_effect=OSError("disk full"))):
                self.assertEqual(steps.step(["enter", "0" * 64]), 1)
            self.assertEqual(ran, [])  # not even then
        with mock.patch.object(steps, "sh", lambda *a, **k: "s14-step.service x\nprox-fan.service x"):
            self.stops(steps.enter, ["0" * 64], kind=steps.Refused, why="running")

    def test_ended_from_outside(self):
        made = []
        with mock.patch.object(steps, "recover_control", lambda why, clean: made.append(clean) or "ended"):
            pr.pf.write_sync(pr.RUN + "/evidence", self.e)
            self.verdict("on")
            self.assertEqual((steps.ended(), made), (0, []))
            d = self.verdict("load-4", None)
            steps.ended()
            self.assertEqual((made, pr.rj(d + "/verdict.json")["verdict"]), ([False], "STOP"))
            d = self.verdict("close")
            steps.ended()
            self.assertEqual((len(made), pr.rj(d + "/verdict.json")["verdict"]), (2, "STOP"))  # no mark of a finished session: it was not finished
            d = self.verdict("abandon")
            pr.pf.write_json_atomic(self.e + "/session.json", {})
            with open(self.e + "/step-1-abandon.log", "w") as f:
                f.write("x")
            steps.ended()
            self.assertEqual((len(made), pr.rj(d + "/verdict.json")["verdict"]), (2, "PASS"))
            self.assertIn(hashlib.sha256(b"x").hexdigest(), pr.rd(self.e + "/last-log.sha256"))

    def test_a_restoration_ended_from_outside_is_undone_first(self):
        did = []
        pr.pf.write_sync(pr.RUN + "/evidence", self.e)
        pr.pf.write_json_atomic(steps.PHASE(), {"invocation": INV})
        self.verdict("restore", None)
        with mock.patch.object(pr, "Crew", FakeCrew), mock.patch.object(pr, "rollback", lambda c, why: did.append("caps") or True), mock.patch.object(steps, "recover_control", lambda *a: did.append("control") or "ended"):
            steps.ended()
            self.assertEqual((did, os.path.exists(steps.PHASE())), (["caps", "control"], False))
            steps.ended()
        self.assertEqual(len(did), 2)

    def test_no_result_without_full_speed(self):
        proof = [False]
        with mock.patch.object(steps, "show", lambda *a: {"ActiveState": "inactive"}), mock.patch.object(pr.pf, "loads_quiet", lambda: True), \
                mock.patch.object(pr, "fan_reading", lambda: (5600 if proof[0] else 2400, self.clock(), proof[0], self.clock())), \
                mock.patch.object(steps.subprocess, "run", mock.Mock(return_value=types.SimpleNamespace(returncode=0, stdout="ok"))) as run:
            self.assertIn("abort", steps.recover_control("x", True))
            self.assertEqual(run.call_count, 1)
            proof[0] = True
            self.assertIn("full speed verified", steps.recover_control("x", True))
            self.assertEqual(run.call_count, 1)

    def test_usage(self):
        for a in (["enter", "0" * 64], ["prove", "watch"], ["load", "16"], ["fault", "stall"], ["listen", "steady"], ["abandon"]):
            self.assertTrue(steps.usage_ok(a), a)
        for a in ([], ["prove"], ["load", "8"], ["enter"], ["enter", "x"], ["fault", "x"], ["run"], ["load", "4", "4"]):
            self.assertFalse(steps.usage_ok(a), a)

    def test_the_verdict(self):
        made = []

        def ending(exc):
            def f(a):
                if exc:
                    raise exc
                return "text"
            return f
        pr.pf.write_sync(pr.RUN + "/evidence", self.e)
        last = lambda: steps.rj(sorted(x for x in (f"{self.e}/{y}/verdict.json" for y in os.listdir(self.e)) if os.path.exists(x))[-1])["verdict"]
        with mock.patch.object(steps, "recover_control", lambda why, clean: made.append(clean) or "ended"), mock.patch.object(steps.signal, "signal", lambda *a: None):
            for exc, verdict, code, ends in ((None, "PASS", 0, []), (steps.Kept("x"), "INCOMPLETE", 3, []), (steps.Refused("x"), "INCOMPLETE", 3, []), (steps.Incomplete("x"), "INCOMPLETE", 3, [True]),
                                             (steps.Failed("x"), "FAIL", 2, [True]), (steps.Stop("x"), "STOP", 1, [False]), (KeyError("x"), "STOP", 1, [False]),
                                             (KeyboardInterrupt(), "STOP", 1, [False])):
                made.clear()
                with mock.patch.dict(steps.STEPS, {"enter": ending(exc)}):
                    self.assertEqual((steps.step(["enter"]), last(), made), (code, verdict, ends))
            made.clear()
            self.assertEqual((steps.step(["capdemo"]), made), (3, []))  # its order is not met: nothing is touched
            with mock.patch.dict(steps.STEPS, {"enter": ending(None)}), mock.patch.object(steps, "keep", mock.Mock(side_effect=OSError)):
                self.assertEqual((steps.step(["enter"]), made), (1, [False]))  # no PASS without its evidence, and no curve without a result
            with mock.patch.dict(steps.STEPS, {"enter": lambda a: ("text", {"overall": "PASS"})}):
                with mock.patch.object(steps, "hashes", mock.Mock(side_effect=OSError)):
                    self.assertEqual((steps.step(["enter"]), os.path.exists(self.e + "/session.json")), (1, False))
                self.assertEqual(steps.step(["enter"]), 0)
            self.assertEqual(pr.rj(self.e + "/session.json")["evidence"], steps.sha(self.e + "/SHA256SUMS"))

    def test_a_process_that_has_just_started_is_waited_for(self):
        self.record(vm_ms=None)
        self.each = self.record
        t = self.clock()
        steps.established()
        self.assertEqual(self.clock(), t + 1)

    def test_the_end(self):
        """The keeper takes over although a record of an earlier takeover lies there, and nothing is left to be done after its retirement."""
        did, old = [], self.record()
        pr.pf.write_json_atomic(pr.RUN + "/keeper.json", dict(old, mono=1.0))
        pr.pf.write_json_atomic(pr.pf.OWNER, {"state": "released"})

        def each():
            self.record()
            if "watch" in did:
                pr.pf.write_json_atomic(pr.RUN + "/keeper.json", self.record())
        self.each = each
        with mock.patch.multiple(steps, retire=did.append, stock_exact=lambda n: did.append("stock"), observe=lambda: "seen", journal=lambda *a: did.append("journal") or "",
                                 sh=lambda *a, **k: "disabled"):
            self.assertEqual((self.got(steps.finish, "close"), did), ("seen", ["stock", "watch", "stock", "journal", "journal", "keeper"]))

    def test_the_gate(self):
        temps = iter([60.0, 54.0, 56.0, 55.0, 54.0, 53.0])
        self.each = lambda: self.record(temp=next(temps))
        self.record(temp=70.0)
        steps.cool_gate()
        self.assertEqual(self.clock(), 1060.0)
        self.each = lambda: self.record(temp=50.0)
        self.record(temp=50.0)
        steps.cool_gate()
        self.assertEqual(self.clock(), 1080.0)  # three readings, not one
        self.each = lambda: self.record(temp=56.0)
        self.record(temp=56.0)
        self.stops(steps.cool_gate, why="NOT STARTED", kind=steps.Incomplete)
        self.each = lambda: self.record(ovr=False)
        self.record(temp=56.0)
        self.stops(steps.cool_gate)

    def test_yield_or_fault_during_the_curve(self):
        c = {"controller": INV, "guard": GINV}
        self.record(on=True, ovr=False, rpm=2400)
        self.assertIsNone(steps.sound_or_yield(c))
        self.assertIsNone(steps.sound_or_yield(c))
        pr.pf.write_json_atomic(pr.pf.EVERYDAY_RUN, {"invocation": INV, "end": None, "ending": 8, "reason": "critical 96C"})
        self.assertEqual(steps.sound_or_yield(c)["reason"], "critical 96C")
        for rec in ({"invocation": INV2, "end": 8}, {"invocation": INV, "end": 3}, {"invocation": INV, "end": None}):
            pr.pf.write_json_atomic(pr.pf.EVERYDAY_RUN, rec)
            self.each = self.record  # the curve is gone
            self.record()
            self.stops(steps.sound_or_yield, c)
        pr.pf.write_json_atomic(pr.pf.EVERYDAY_RUN, {"invocation": INV, "end": 8, "reason": "x"})
        pr.note("tripped", "x")
        self.stops(steps.sound_or_yield, c, why="tripped")  # a yield does not hide a trip


@POSIX
class RaiseTest(StepsBase):
    def setUp(self):
        super().setUp()
        fixture.build(self.root)
        open(self.root + "/dev/cpu/0/msr", "w").close()
        self.ref = None
        for target, name, new in ((pr.pf, "_msr", lambda fd, reg: {0x606: 0xA0E03, 0x610: fixture.register(self.root), 0x1B2: 0x2000003}[reg]), (pr, "reference", lambda: self.ref), (steps, "released", lambda: None),
                                  (steps, "product_gone", lambda: True), (pr, "Crew", FakeCrew), (pr.time, "sleep", lambda s: None)):
            m = mock.patch.object(target, name, new)
            m.start()
            self.addCleanup(m.stop)
        self.ref = (pr.rapl(), 0x2000003)
        for i in (0, 1):
            pr.lower(self.root + "/sys/class/powercap/intel-rapl:0", i)
        pr.set_power_mode("capped", "test")
        self.assertEqual(fixture.limits(self.root), [30, 30])
        self.deaf = False
        self.each = self.live
        self.live()

    def live(self, **k):
        """What the watcher and the keeper publish every second."""
        mode, _, token = pr.power_mode()
        self.record(**dict(dict(power=pr.power_now(), mode=mode), **k))
        for name, b in zip(steps.PROTECTORS, self.beats):
            pr.pf.write_json_atomic(f"{pr.RUN}/{name}.hb", dict(b, mono=self.clock(), moving=token if mode == "moving" and not self.deaf else None))
        pr.pf.write_json_atomic(pr.RUN + "/attend", {"mono": self.clock()})

    def owed(self):
        return [d["kind"] for d in pr.duties()]

    def test_restores_short_term_first(self):
        order, real = [], pr.pf.write
        with mock.patch.object(pr.pf, "write", lambda f, v: (order.append(os.path.basename(f)[:12]), real(f, v))):
            self.assertIsNone(self.got(steps.Raise().go, "r.json"))
        self.assertEqual((order, fixture.limits(self.root), pr.power_mode()[0], self.owed()), (["constraint_1", "constraint_0"], [65, 175], "stock", []))

    def test_every_failure_puts_the_caps_back(self):
        real = pr.pf.write
        fan = self.root + "/sys/class/hwmon/hwmon1/fan1_input"

        def second_fails(f, v):
            if "constraint_0" in f:
                raise OSError("no")
            real(f, v)

        def capped_meanwhile(f, v):
            real(f, v)
            pr.set_power_mode("capped", "the keeper")

        def fan_lost(f, v):
            real(f, v)
            with open(fan, "w") as out:
                out.write("3000")

        def tripped(f, v):
            real(f, v)
            pr.note("tripped", "x")

        def wrong(f, v):
            real(f, v - 8_000_000)

        def after(**k):
            def f(path, v):
                real(path, v)
                self.live(**k)
            return f

        def beat(k):
            def f(path, v):
                real(path, v)
                self.beats[1][k] = 1
                self.live()
            f.__name__ = k
            return f

        def silent(f, v):
            real(f, v)
            m = mock.patch.object(steps, "protected", mock.Mock(side_effect=steps.Stop("keeper is not running fresh")))
            m.start()
            self.addCleanup(m.stop)

        def abort_runs(f, v):
            real(f, v)
            m = mock.patch.object(steps, "quiet_aborts", lambda: False)
            m.start()
            self.addCleanup(m.stop)

        def too_late(f, v):
            real(f, v)
            self.clock.t += pr.MOVING_S
            self.live()

        def old_guest(f, v):
            real(f, v)
            self.live(at=dict(dict.fromkeys(steps.LONGEST, self.clock()), vm=self.clock() - pr.VM_S - 1))

        def alone(f, v):
            real(f, v)
            os.remove(pr.RUN + "/attend")

        def quiet_keeper(f, v):
            real(f, v)
            self.clock.t += pr.BEAT_S
            self.record(power=pr.power_now(), mode="moving")

        def guard_left(f, v):
            real(f, v)
            m = mock.patch.object(steps, "product_gone", lambda: False)
            m.start()
            self.addCleanup(m.stop)

        def owed_now(f, v):
            real(f, v)
            pr.owe("full", "lost", self.clock(), 30, "x")
        for w in (second_fails, capped_meanwhile, fan_lost, tripped, wrong, after(unwell="attendance lost"), after(on=True), after(loads=["x"]), after(temp=None), beat("owed"), beat("writers"),
                  beat("aborting"), silent, abort_runs, owed_now, too_late, old_guest, alone, quiet_keeper, guard_left):
            with self.subTest(w.__name__):
                self.setUp()
                fan = self.root + "/sys/class/hwmon/hwmon1/fan1_input"
                raised = []
                with mock.patch.object(pr.pf, "write", lambda f, v: (raised.append(os.path.basename(f)[:12]), w(f, v))):
                    with self.assertRaises(Exception):
                        steps.Raise().go("r.json")
                # what is seen after the first write stops the second; a write that failed or went wrong shows only later
                self.assertEqual(raised, ["constraint_1", "constraint_0"] if w in (second_fails, wrong) else ["constraint_1"])
                self.assertEqual((fixture.limits(self.root), "power" in self.owed()), ([30, 30], True))
                self.assertNotEqual(pr.power_mode()[0], "stock")
                self.assertTrue(os.path.exists(steps.PHASE()))  # for the stop hook, which caps and verifies once more

    def test_nothing_is_written_before_both_took_note(self):
        self.deaf = True
        with mock.patch.object(pr.pf, "write", mock.Mock()) as w:
            self.stops(steps.Raise().go, "r.json", why="take note")
            self.assertEqual(w.call_count, 0)

    def test_the_checks_that_take_time_are_followed_by_those_that_do_not(self):
        """The watcher dies while systemd answers slowly: the second write does not happen."""
        n = []

        def slow():
            n.append(1)
            if len(n) == 3:
                self.clock.t += pr.BEAT_S
        with mock.patch.object(steps, "released", slow), mock.patch.object(pr.pf, "write", mock.Mock()) as w:
            self.stops(steps.Raise().go, "r.json", why="no fresh record")
            self.assertEqual(w.call_count, 1)

    def test_nothing_is_written_while_something_is_outstanding(self):
        self.beats[0]["writers"] = 1
        with mock.patch.object(pr.pf, "write", mock.Mock()) as w:
            self.stops(steps.Raise().go, "r.json", why="outstanding")
            self.assertEqual((w.call_count, pr.power_mode()[0]), (0, "capped"))

    def test_a_loss_after_the_commit(self):
        """Verified, committed, and the protection sees the fan slow down in the 4 s after it."""
        def later():
            self.live(rpm=3000 if pr.power_mode()[0] == "stock" else 5600)
        self.each = later
        self.stops(steps.Raise().go, "r.json", why="full speed")
        self.assertEqual((fixture.limits(self.root), self.owed()), ([30, 30], ["power"]))

    def test_exact_stock_or_stop(self):
        self.stops(steps.stock_exact, "r.json", why="not stock")
        self.assertIsNone(self.got(steps.Raise().go, "r.json"))
        steps.stock_exact("r.json")
        self.assertEqual(pr.rj(self.d + "/r.json")["msr_0x610"], steps.STOCK_MSR)


if __name__ == "__main__":
    unittest.main()
