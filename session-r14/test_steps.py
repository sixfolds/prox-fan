"""Offline tests of steps.py: its judgements, and what it refuses. Run in this folder: python3 -m unittest test_steps.py"""
import json
import os
import tempfile
import unittest
from unittest import mock

import fixture
import protect as pr
import steps
from test_protect import GINV, INV, INV2, POSIX, Base

steps.say = lambda msg: None
SHOWN = {"ActiveState": "active", "InvocationID": INV}


def cycle(seq, temp, at, high=False, state=2, valid=True):
    return {"seq": seq, "temp_c": temp, "obs_mono": at, "thermal_high": high, "state": state, "valid": valid}


class StepsBase(Base):
    def setUp(self):
        super().setUp()
        self.e = self.root + "/evidence"
        os.makedirs(self.e)
        pr.pf.set_paths(self.root + "/var/lib/prox-fan", self.root + "/run/prox-fan")
        self.addCleanup(pr.pf.set_paths)
        self.wall = 0.0

        def sleep(s):
            self.clock.t += s
            self.each()
        self.each = lambda: None
        for target, name, new in ((steps, "E", self.e), (steps, "clock", self.clock), (steps, "sleep", sleep), (steps, "show", lambda unit, *a: dict(SHOWN)),
                                  (steps, "protected", lambda: None), (steps, "reasons", steps.reasons), (pr.pf, "load_ok", lambda: 0), (pr.pf, "writers_quiet", lambda: True)):
            m = mock.patch.object(target, name, new)
            m.start()
            self.addCleanup(m.stop)

    def record(self, **k):
        s = dict({"mono": self.clock(), "on": False, "full_since": 1.0, "rpm": 5600, "ovr": True, "temp": 50.0, "power": "stock", "mode": "stock", "unwell": None, "owed": [],
                  "controller": INV, "guard": GINV, "loads": []}, **k)
        pr.pf.write_json_atomic(pr.RUN + "/state.json", s)

    def stops(self, fn, *a, why=None, kind=steps.Stop, **k):
        with self.assertRaises(kind) as c:
            fn(*a, **k)
        if why:
            self.assertIn(why, str(c.exception))


class JudgementTest(StepsBase):
    def test_load_outcome(self):
        def js(*lines):
            return [{"MESSAGE": m, "__MONOTONIC_TIMESTAMP": str(t)} for m, t in lines]
        s, began = 1_000_000, ("workers started 16", 1_500_000)
        done = ("load complete", 291_000_000)
        for want, lines, result in (("complete", (began, done), "success"), ("complete", (began, done), ""), ("fault", (began, done), "timeout"),
                                    ("fault", (began, ("load complete", 200_000_000)), "success"), ("fault", (("workers started 4", 1_500_000), done), "success"),
                                    ("fault", (("workers started 16", 900_000), done), "success"), ("fault", (done,), "success"), ("fault", (), ""),
                                    ("refused", (("not safe to start", 1_200_000),), "exit-code"), ("protection", (began, ("protection lost; ending load", 2_000_000)), "exit-code"),
                                    ("ended", (began,), "signal")):
            self.assertEqual(steps.load_outcome(js(*lines), s, 16, result), want, lines)
        self.assertEqual(steps.load_outcome(js(began, done), 0, 16, "success"), "fault")  # no start time

    def test_trigger(self):
        rise = lambda limit, n, **k: [cycle(1, 60.0, 0.0)] + [cycle(i + 2, limit + 1.0, i + 1.0, **k) for i in range(n)]
        seen = [{"mono": 5.0, "temp": 94.0, "grd": {"yield_request": False}}]
        T = steps.trigger
        self.assertIn("95 C", T("critical 95C", [], seen))
        self.assertIsNone(T("critical 94C", [], seen))
        self.assertIsNotNone(T("81C >= hot_c: full speed", rise(80, 10), seen))
        self.assertIsNone(T("81C >= hot_c: full speed", rise(80, 7), seen))
        self.assertIsNone(T("79C >= hot_c: full speed", rise(80, 12), seen))
        self.assertIsNone(T("81C >= hot_c: full speed", rise(80, 12) + [cycle(99, 79.0, 13.0)], seen))
        gap = rise(80, 6) + [cycle(20, 81.0, 9.0 + i) for i in range(5)]
        self.assertIsNone(T("81C >= hot_c: full speed", gap, seen))
        top = "71C: at or above thermal_high_c for 30 s in the top state"
        self.assertIsNotNone(T(top, rise(70, 30, high=True), seen))
        self.assertIsNone(T(top, rise(70, 26, high=True), seen))
        self.assertIsNone(T(top, rise(70, 40, high=True, state=1), seen))
        self.assertIsNone(T(top, rise(70, 40, high=False), seen))
        self.assertIsNone(T("the guard saw heat without an answer", [], seen))
        self.assertIsNotNone(T("the guard saw heat without an answer", [], seen + [{"mono": 6.0, "temp": 90.0, "grd": {"yield_request": True}}]))
        self.assertIsNone(T("stopped", rise(90, 60, high=True), seen))

    def test_thermal_rule(self):
        def run(temps, highs):
            return steps.thermal_errors([cycle(i, t, float(i), h) for i, (t, h) in enumerate(zip(temps, highs))])
        temps = [60, 71, 60, 71, 72] + [66] * 6 + [60] * 5
        good = [False] * 4 + [True] * 6 + [False] * 6
        self.assertEqual(run(temps, good), [])
        self.assertEqual(run(temps, good[:10] + [True] + good[11:]), [])  # one cycle later: the reading's own time
        self.assertNotEqual(run(temps, [False] * 16), [])
        self.assertNotEqual(run(temps, [False] * 4 + [True] * 12), [])
        self.assertNotEqual(run([60, 71, 60, 60, 60], [False, True, True, True, True]), [])  # one reading is not heat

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
        self.assertIn("1 reasons archived", steps.review([]))
        self.assertEqual(sorted(os.listdir(self.e + "/reviewed-1-fault-kill")), ["expected.json", "inhibit", "tripped"])
        self.assertFalse(os.path.exists(pr.pf.INHIBIT) or os.path.exists(pr.RUN + "/tripped") or os.path.exists(pr.RUN + "/expected.json"))
        self.stops(steps.expect, "x", ["other"], why="not exactly")

    def test_review_of_another_reason_of_the_same_form(self):
        self.record()
        pr.pf.set_inhibit("a 1")
        steps.expect("x", [r"a \d"])
        pr.pf.remove(pr.pf.INHIBIT)
        pr.pf.set_inhibit("a 2")
        self.stops(steps.review, [], why="changed since")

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
        self.assertEqual((os.listdir(self.e), os.path.exists(pr.RUN + "/stopped")), (["reviewed-1-stopped"], False))
        steps.sound(False)

    def test_answered(self):
        pr.owe("full", "old", 900.0, 30, "")
        self.assertEqual(steps.answered(950.0), [])
        pr.owe("full", "end", 1000.0, 30, "")
        self.stops(steps.answered, 950.0, why="not met")
        d = [x for x in pr.duties() if x["name"] == "end"][0]
        pr.meet(d, "ok", late=True)
        self.stops(steps.answered, 950.0, why="late")
        pr.meet(d, "ok")
        self.assertEqual(len(steps.answered(950.0)), 1)

    def test_the_policy_survives_the_evidence_file(self):
        cfg = pr.pf.everyday(dict(pr.pf.DEFAULTS, levels=[[1, 1188], [2, 4017]], ec_auto_rpm=1910))
        steps.keep("c.json", cfg)
        self.assertEqual(pr.pf.policy(pr.rj(self.e + "/c.json")), pr.pf.policy(cfg))


class RefusalTest(StepsBase):
    def test_sound(self):
        self.record()
        steps.sound(False)
        for k in (dict(on=True), dict(on=None), dict(full_since=None), dict(rpm=4000), dict(ovr=False), dict(power="other"), dict(power="capped"), dict(mode="capped"),
                  dict(unwell="attendance lost"), dict(owed=["x"]), dict(mono=self.clock() - 7)):
            self.record(**k)
            self.stops(steps.sound, False)
        self.record(on=True, ovr=False, rpm=2400, full_since=None)
        steps.sound(True)
        with mock.patch.object(pr.pf, "load_ok", lambda: 1):
            self.stops(steps.sound, True)
        self.record()
        self.stops(steps.sound, True)
        pr.owe("full", "x", 1.0, 30, "")
        self.stops(steps.sound, False, why="owed")
        pr.meet(pr.duties()[0], "ok")
        pr.pf.set_inhibit("x")
        self.stops(steps.sound, False, why="inhibited")
        steps.sound(False, tripped=True)
        pr.pf.remove(pr.pf.INHIBIT)
        pr.note("stopped", "attendance lost")
        self.stops(steps.sound, False, kind=steps.Incomplete)
        pr.note("tripped", "x")
        self.stops(steps.sound, False, why="tripped")

    def test_order(self):
        self.assertEqual(steps.missing(["enter"]), [])
        self.assertEqual(steps.missing(["baseline"]), ["enter"])

        def verdict(name, v):
            n = len(steps.verdicts(name))
            steps.keep(f"verdict-{name}{'-' + str(n + 1) if n else ''}.json", {"verdict": v})
        for n in steps.PROVEN:
            self.assertIn(n, steps.missing(["on"]))
            verdict(n, "PASS")
        self.assertEqual((steps.missing(["on"]), steps.missing(["load", "4"])), ([], ["t6"]))
        verdict("t6", "INCOMPLETE")
        self.assertEqual(steps.missing(["load", "4"]), ["t6"])
        verdict("t6", "PASS")
        self.assertEqual((steps.missing(["load", "4"]), steps.missing(["fault", "kill"])), ([], []))
        verdict("capdemo", "STOP")
        self.assertEqual(steps.missing(["on"]), ["capdemo"])
        verdict("capdemo", "PASS")
        verdict("listen-surged", "FAIL")
        self.assertEqual(steps.missing(["load", "4"]), ["listen (it surged)"])
        verdict("t6", "FAIL")
        verdict("t6", "PASS")
        self.assertIn("t6", steps.missing(["load", "4"]))  # a failure is not undone by a repeat

    def test_usage(self):
        for a in (["enter"], ["prove", "watch"], ["load", "16"], ["fault", "stall"], ["listen", "steady"], ["abandon"]):
            self.assertTrue(steps.usage_ok(a), a)
        for a in ([], ["prove"], ["load", "8"], ["enter", "x"], ["fault", "x"], ["run"], ["load", "4", "4"]):
            self.assertFalse(steps.usage_ok(a), a)

    def test_the_verdict(self):
        made = []

        def ending(exc):
            def f(a):
                if exc:
                    raise exc
                return "text"
            return f
        with mock.patch.object(steps, "recover_control", lambda why, clean: made.append(clean) or "ended"), mock.patch.object(steps.signal, "signal", lambda *a: None):
            for exc, verdict, code, ends in ((None, "PASS", 0, []), (steps.Kept("x"), "INCOMPLETE", 3, []), (steps.Incomplete("x"), "INCOMPLETE", 3, [True]),
                                             (steps.Failed("x"), "FAIL", 2, [True]), (steps.Stop("x"), "STOP", 1, [False]), (KeyError("x"), "STOP", 1, [False]),
                                             (KeyboardInterrupt(), "STOP", 1, [False])):
                made.clear()
                with mock.patch.dict(steps.STEPS, {"enter": ending(exc)}):
                    self.assertEqual((steps.step(["enter"]), steps.verdicts("enter")[-1], made), (code, verdict, ends))
            made.clear()
            self.assertEqual((steps.step(["capdemo"]), made), (3, []))  # its order is not met: nothing is touched
            with mock.patch.dict(steps.STEPS, {"enter": ending(None)}), mock.patch.object(steps, "keep", mock.Mock(side_effect=OSError)):
                self.assertEqual(steps.step(["enter"]), 1)  # no PASS without its evidence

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
        for target, name, new in ((pr.pf, "_msr", lambda fd, reg: {0x606: 0xA0E03, 0x610: fixture.register(self.root), 0x1B2: 0x2000003}[reg]), (pr, "reference", lambda: self.ref),
                                  (pr, "spawn", lambda fn, *a: fn(*a))):
            m = mock.patch.object(target, name, new)
            m.start()
            self.addCleanup(m.stop)
        self.ref = (pr.rapl(), 0x2000003)
        for i in (0, 1):
            pr.lower(self.root + "/sys/class/powercap/intel-rapl:0", i)
        pr.set_power_mode("capped", "test")
        self.assertEqual(fixture.limits(self.root), [30, 30])

    def owed(self):
        return [d["kind"] for d in pr.duties()]

    def test_restores_short_term_first(self):
        order, real = [], pr.pf.write
        with mock.patch.object(pr.pf, "write", lambda f, v: (order.append(os.path.basename(f)[:12]), real(f, v))):
            steps.Raise().go()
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
        for w in (second_fails, capped_meanwhile, fan_lost, tripped, wrong):
            with self.subTest(w.__name__):
                self.setUp()
                fan = self.root + "/sys/class/hwmon/hwmon1/fan1_input"
                with mock.patch.object(pr.pf, "write", w):
                    with self.assertRaises(Exception):
                        steps.Raise().go()
                self.assertEqual((fixture.limits(self.root), self.owed()), ([30, 30], ["power"]))
                self.assertNotEqual(pr.power_mode()[0], "stock")

    def test_exact_stock_or_stop(self):
        self.stops(steps.stock_exact, "r.json", why="not stock")
        steps.Raise().go()
        steps.stock_exact("r.json")
        self.assertEqual(pr.rj(self.e + "/r.json")["msr_0x610"], steps.STOCK_MSR)


if __name__ == "__main__":
    unittest.main()
