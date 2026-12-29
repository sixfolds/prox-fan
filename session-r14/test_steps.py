"""Offline tests of steps.py: its judgements, and what it refuses. Run in this folder: python3 -m unittest test_steps.py"""
import hashlib
import contextlib
import json
import os
import subprocess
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
    return {"cycle_dropped": 0, "cycle_errors": 0, "seq": seq, "temp_c": temp, "obs_mono": at, "temp_mono": at, "thermal_high": high, "state": state, "valid": valid}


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
        for target, name, new in ((steps, "E", self.e), (steps, "D", self.d), (steps, "WATCHER", "watcher"), (steps, "quiet_aborts", lambda *a: True), (steps, "clock", self.clock), (steps, "sleep", sleep), (steps, "show", lambda unit, *a: dict(SHOWN)),
                                  (steps, "protected", lambda: self.beats), (pr.pf, "load_ok", lambda running=False: 0), (pr.pf, "writers_quiet", lambda: True), (pr, "sleep", sleep)):
            m = mock.patch.object(target, name, new)
            m.start()
            self.addCleanup(m.stop)

    def record(self, **k):
        s = dict({"mono": self.clock(), "on": False, "full_since": 1.0, "rpm": 5600, "ovr": True, "temp": 50.0, "power": "stock", "mode": "stock", "unwell": None, "owed": [],
                  "controller": INV, "guard": GINV, "loads": [], "critical": [], "halted": [], "vm_ms": 1.0, "free_kb": 14_000_000, "pressure": 0.0, "watts": 20.0, "minute": {"watts": 20.0, "from": self.clock() - 61, "to": self.clock()}, "lost_lines": 0,
                  "at": dict.fromkeys(steps.LONGEST, self.clock())}, **k)
        pr.pf.write_json_atomic(pr.RUN + "/watcher.json", s)
        return s

    def entry(self, inv=INV, **k):
        """A yield as settle_yield() lists it, of a curve that `on` had started; INV2 is the later one."""
        for n, x in enumerate((INV, INV2), 1):
            os.makedirs(f"{self.e}/00{n}-on", exist_ok=True)
            pr.pf.write_json_atomic(f"{self.e}/00{n}-on/control.json", {"controller": x})
        return dict({"step": "x", "controller": inv, "reason": "hot", "under_load": False, "of": None, "at": 950.0, "there": {}, "tried": None, "halted": False, "returned": None}, **k)

    def control(self, c):
        """The curve that the last `on` started."""
        os.makedirs(self.e + "/003-on", exist_ok=True)
        pr.pf.write_json_atomic(self.e + "/003-on/control.json", c)
        steps.put("control", c)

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
        s, began, last = 1_000_000, ("workers started 16", 1_500_000), ("workers alive 16", 290_900_000)
        done, lost = ("load complete", 291_000_000), ("protection lost; ending load", 2_000_000)
        ids = [f"{100 + k}:{k}" for k in range(16)]
        who = ("worker ids " + " ".join(ids), 1_400_000)
        for want, lines, result in (("complete", (began, last, done), "success"), ("fault", (began, last, done), ""), ("fault", (began, last, done), "timeout"),
                                    ("fault", (began, ("workers alive 16", 200_000_000), ("load complete", 200_000_000)), "success"),
                                    ("fault", (("workers started 4", 1_500_000), last, done), "success"),
                                    ("fault", (("workers started 16", 900_000), last, done), "success"), ("fault", (last, done), "success"), ("fault", (), ""),
                                    ("fault", (began, done), "success"), ("fault", (began, ("workers alive 16", 280_000_000), done), "success"),  # the workers were not seen at the end
                                    ("fault", (began, lost), "exit-code"), ("fault", (began, last, ("worker lost; ending load", 291_000_000)), "exit-code"),
                                    ("refused", (("not safe to start", 1_200_000),), "exit-code"), ("protection", (began, ("workers alive 16", 1_900_000), lost), "exit-code"),
                                    ("protection", (began, ("workers alive 16", 1_900_000), lost), "signal"), ("fault", (began, ("workers alive 16", 1_900_000), lost), "timeout"),
                                    ("ended", (began,), "signal")):
            self.assertEqual(steps.load_outcome(js(*lines), s, 16, result)["how"], want, lines)
        self.assertEqual(steps.load_outcome(js(who, began, last, done), s, 16, "success"),
                         {"how": "complete", "began": 1.5, "end": 291.0, "alive": 290.9, "workers": ids, "result": "success"})
        for bad in (ids[1:], ids[:15] + ids[:1], ids[:15] + ["115:"], []):  # not known of every one
            self.assertEqual(steps.load_outcome(js(("worker ids " + " ".join(bad), 1), began, last, done), s, 16, "success")["workers"], [], bad)
        self.assertEqual(steps.load_outcome(js(began, last, done), 0, 16, "success")["how"], "fault")  # no start time

    def test_decided_under_the_load(self):
        """Only by who was there between the decision and the kill, whatever the load itself wrote and when."""
        ids, unit = [f"{k}:7" for k in range(1, 17)], "prox-fan-load@16.service"
        there = lambda who=ids, at=50.01, u=unit: {"from": at, "to": at + 0.01, "by": {u: ["99:7", *who]}}
        ways = ({}, {"how": "protection", "end": 50.01, "alive": 50.0, "result": "exit-code"}, {"how": "complete", "end": 50.01, "alive": 50.0, "result": "success"})
        for way in ways:
            U = lambda at=50.0, seen=there(), **k: steps.under_load(at, dict(dict({"how": "ended", "began": 40.0, "end": None, "alive": 49.0, "workers": ids, "result": "signal", "unit": unit}, **way), **k), seen)
            self.assertTrue(U())
            self.assertFalse(U(seen=there(ids[1:])))             # one lost just before the decision, after the load's last look: 15 are not 16
            self.assertFalse(U(seen=there(ids[1:] + ["1:8"])))   # its number, another process
            self.assertFalse(U(seen=there(u="prox-fan-load@4.service")))
            self.assertFalse(U(seen=there(at=49.9)) or U(seen=there(at=52.6)))
            self.assertFalse(U(seen=None) or U(seen={}))         # not known in time
            self.assertFalse(U(workers=[]) or U(end=49.9))
            self.assertFalse(U(began=50.0) or U(began=None, how="refused") or U(how="fault"))
        for r in ("exit-code", "timeout", "unknown", ""):        # ended without a word of its own, but not by the kill
            self.assertFalse(steps.under_load(50.0, {"how": "ended", "began": 40.0, "end": None, "workers": ids, "result": r, "unit": unit}, there()), r)
        self.assertFalse(steps.under_load(50.0, None, there()))

    def test_whose_yield_it_is(self):
        rec = {"reason": "hot", "last": {"obs_mono": 50.0, "invocation": INV}}
        for ran, under, kind in ((None, False, steps.Failed), ({"end": 49.9}, False, steps.Failed), ({"end": 50.0}, False, steps.Incomplete), ({"end": None}, False, steps.Incomplete),
                                 ({"end": 50.0}, True, None), ({"end": None}, True, None)):
            steps.put("yields", {"list": [self.entry(INV2), self.entry()]})
            if kind:
                self.stops(steps.belongs, rec, ran, under, kind=kind)
            else:
                self.assertIsNone(self.got(steps.belongs, rec, ran, under))
            self.assertEqual([y["of"] for y in steps.get("yields")["list"]], [None, {steps.Failed: "idle", steps.Incomplete: None, None: "load"}[kind]])

    def ran_load(self, at, end=290.0, **k):
        """`load 4`, which completed and whose curve yielded, decided at `at`."""
        who = [f"{k}:7" for k in range(4)]
        ran = {"how": "complete", "began": 1.0, "end": end, "alive": end - 0.1, "workers": who, "result": "success", "unit": "prox-fan-load@4.service"}
        rec = {"reason": "hot", "last": {"obs_mono": at, "invocation": INV}, "load": {"from": at + 0.01, "to": at + 0.02, "by": {"prox-fan-load@4.service": who if at < end else []}}}
        self.record()
        shown = {"InvocationID": INV2, "ExecMainStartTimestampMonotonic": "5", "MainPID": "1", "ActiveState": "inactive"}
        with mock.patch.multiple(steps, running=lambda: {"controller": INV, "nonce": "n"}, last_cycle=lambda c: 1, admit=lambda curve: None, sh=lambda *a, **k: "",
                                 show=lambda *a: shown, load_ran=lambda x, n: ran, sound_or_yield=lambda c: rec, slow_smm=lambda n: None, covered=lambda t: {"temp": [50, 90]},
                                 settle_yield=lambda *a, **k: (rec, steps.under_load(at, ran, rec["load"])), D=self.e), \
                mock.patch.multiple(pr.pf, loads_quiet=lambda: True, load_ok=lambda *a: 0), mock.patch.object(steps.subprocess, "run", lambda *a, **k: None):
            steps.put("yields", {"list": [self.entry(tried="d", there=rec["load"])]})
            return self.got(steps.load, ["4"])

    def test_a_yield_after_the_load_is_one_at_idle_for_the_load_step_too(self):
        self.assertIn("YIELDED: hot; the load: complete", self.ran_load(289.0))
        got = self.ran_load(292.0)
        self.assertIsInstance(got, steps.Failed)
        self.assertIn("at idle", str(got))
        self.assertEqual(steps.get("yields")["list"][0]["of"], "idle")

    def test_a_load_that_completed_leaves_what_a_later_step_goes_by(self):
        self.ran_load(289.0)
        self.assertEqual((steps.rj(self.e + "/ran.json") or {}).get("end"), 290.0)

    def test_whole(self):
        recs = [cycle(n, 60.0, 40.0 + n) for n in range(1, 11)]
        self.assertEqual(steps.whole(recs, 2, 10, 42.5, 50.0), "")
        self.assertIn("8 of 9", steps.whole(recs[:4] + recs[5:], 2, 10))
        self.assertIn("9 of 10", steps.whole(recs, 2, 11))
        self.assertIn("reach", steps.whole(recs, 2, 10, 41.9))
        self.assertIn("reach", steps.whole(recs, 2, 10, 42.5, 50.1))
        self.assertIn("gaps", steps.whole([*recs[:5], dict(recs[5], valid=False), *recs[6:]], 2, 10))
        self.assertIn("gaps", steps.whole([*recs[:9], dict(recs[9], obs_mono=52.0)], 2, 10))
        self.assertIn("gaps", steps.whole([*recs[:9], dict(recs[9], obs_mono=49.0)], 2, 10))
        for k in ("cycle_dropped", "cycle_errors"):
            for v in (1, None):
                self.assertIn("errors", steps.whole([*recs[:5], dict(recs[5], **{k: v}), *recs[6:]], 2, 10))

    def test_trigger(self):
        c = {"controller": INV, "guard": GINV, "nonce": "n", "policy": "p"}

        def T(reason, temps, last, high=True, state=2, end=None, **k):
            """Cycles of `temps`, one a second from 1.0 on, then the deciding observation."""
            recs = [cycle(i, t, i + 1.0, high=high, state=state) for i, t in enumerate(temps)]
            obs = dict({"invocation": INV, "nonce": "n", "policy": "p", "mode": "curve", "valid": True, "temp_c": last, "obs_mono": end or len(temps) + 1.0, "temp_mono": end or len(temps) + 1.0, "cycle_seq": len(temps),
                        "thermal_high": high, "state": state, "guard_asked": None}, **k)
            return steps.trigger({"reason": reason, "last": obs}, recs, c)
        hot, top = "91C >= hot_c: full speed", "86C: at or above thermal_high_c for 30 s in the top state"
        self.assertIn("95", T("critical 95C", [60.0] + [95.0] * 5, 95.0) or "")
        self.assertIsNone(T("critical 95C", [95.0] * 3 + [60.0] + [95.0] * 4, 95.0))  # what is shorter than 5 s is a spike
        self.assertIsNone(T("critical 95C", [60.0] + [95.0] * 5, 95.0, end=6.9))
        self.assertIsNone(T("critical 94C", [94.0] * 6, 94.0))
        self.assertIsNone(T("critical 95C", [95.0] * 6, 60.0))  # it is the last observation that decides
        self.assertIsNone(T("critical 96C", [60.0] + [95.0] * 5, 95.0))
        self.assertIsNotNone(T(hot, [60.0] + [91.0] * 10, 91.0))
        self.assertIsNone(T(hot, [60.0] + [91.0] * 9, 91.0))
        self.assertIsNone(T(hot, [91.0] * 6 + [89.0] + [91.0] * 6, 91.0))
        self.assertIsNone(T("89C >= hot_c: full speed", [91.0] * 12, 89.0))
        self.assertIsNone(T(hot, [91.0] * 12, 91.0, end=16.0))  # a gap before it
        self.assertIsNone(T("critical 95C", [60.0] + [95.0] * 5, 95.0, end=10.0))
        self.assertIsNone(T("critical 95C", [60.0] + [95.0] * 5, 95.0, cycle_seq=7))  # a cycle before it is missing
        self.assertIsNone(T(hot, [], 91.0))
        late = [cycle(i, 91.0, i + 1.0 + 3 * (i > 5)) for i in range(12)]  # a gap among the cycles
        obs = {"invocation": INV, "nonce": "n", "policy": "p", "mode": "curve", "valid": True, "temp_c": 91.0, "obs_mono": 16.0, "temp_mono": 16.0, "cycle_seq": 12}
        self.assertIsNone(steps.trigger({"reason": hot, "last": obs}, late, c))
        whole = [cycle(i, 91.0, i + 4.0) for i in range(12)]
        self.assertIsNotNone(steps.trigger({"reason": hot, "last": obs}, whole, c))
        self.assertIsNone(steps.trigger({"reason": hot, "last": dict(obs, cycle_seq=13)}, whole, c))  # one is missing before the last
        self.assertIsNone(steps.trigger({"reason": hot, "last": obs}, whole[:6] + whole[7:], c))
        self.assertIsNone(steps.trigger({"reason": hot, "last": obs}, whole[:6] + [dict(whole[6], valid=False)] + whole[7:], c))
        self.assertIsNone(steps.trigger({"reason": hot, "last": obs}, whole[:6] + [dict(whole[6], obs_mono=11.65)] + whole[7:], c))  # review 50, 412: complete 2.65 s after the last one
        self.assertIsNone(steps.trigger({"reason": hot, "last": dict(obs, temp_mono=13.9)}, whole, c))  # and 9.9 s by the temperatures
        self.assertIsNone(T(hot, [60.0] + [91.0] * 10, 91.0, end=11.9))  # 9.9 s are not 10 s
        self.assertIsNotNone(T(top, [86.0] * 30, 86.0))
        self.assertIsNone(T(top, [86.0] * 29, 86.0))
        self.assertIsNone(T(top, [86.0] * 40, 86.0, state=1))
        self.assertIsNone(T(top, [86.0] * 40, 86.0, high=False))
        for k in (dict(invocation=INV2), dict(nonce="m"), dict(policy="q"), dict(mode="full"), dict(valid=False)):
            self.assertIsNone(T(hot, [91.0] * 12, 91.0, **k), k)
        asked = {"invocation": GINV, "policy": "p", "yield_request": True, "mono": 1.5, "temp_c": 90.0}
        guard = "the guard saw heat without an answer"
        self.assertIsNotNone(T(guard, [60.0], 60.0, guard_asked=asked))
        for k in (dict(invocation=INV), dict(policy="q"), dict(yield_request=False), dict(mono=-2.0)):
            self.assertIsNone(T(guard, [60.0], 60.0, guard_asked=dict(asked, **k)), k)
        self.assertIsNone(T(guard, [60.0], 60.0))
        self.assertIsNone(T(guard, [60.0], 60.0, guard_asked=asked, cycle_seq=2))  # a cycle before it is missing
        self.assertIsNone(T(guard, [60.0], 60.0, end=9.0, guard_asked=dict(asked, mono=8.5)))  # a gap before it
        self.assertIsNone(T("stopped", [90.0] * 60, 90.0))

    def test_gaps(self):
        def seen(n, **k):
            return [{"mono": 100.0 + i, "lost_lines": 0, "energy_from": 99.0 + i, "energy_to": 100.0 + i, "at": {c: 100.0 + i - (i - 40) * (k.get(c, 0) and i > 40) for c in steps.LONGEST}} for i in range(n)]
        self.assertEqual(steps.gaps(seen(100), 100.0, 199.0), [])
        for c in steps.LONGEST:
            self.assertEqual([x.split(":")[0] for x in steps.gaps(seen(100, **{c: 1}), 100.0, 199.0)], [c])
            hole = [dict(r, at=dict(r["at"], **({c: 140.0} if 40 < i < 70 else {})), **({"energy_from": 139.0, "energy_to": 140.0} if c == "energy" and 40 < i < 70 else {})) for i, r in enumerate(seen(100))]
            self.assertEqual(steps.gaps(hole, 100.0, 199.0), [f"{c}: {30.0 - (c == 'energy')} s without a reading"])
        self.assertEqual(steps.gaps(seen(100)[:50] + seen(100)[59:], 100.0, 199.0)[-1], "mono: 10.0 s without a reading")
        self.assertTrue(steps.gaps([], 100.0, 199.0))
        self.assertTrue(steps.gaps(seen(50), 100.0, 199.0))  # they end early
        self.assertEqual(steps.gaps(seen(100), 110.0, 110.5), [])  # a short interval has its readings around it
        late = steps.gaps(seen(100), 99.5, 110.0)
        self.assertEqual((len(late), any(x.startswith("energy") for x in late)), (len(steps.LONGEST), False))  # nothing real before the start, but the power's window
        self.assertEqual(steps.gaps(seen(100)[:12], 105.0, 111.5), [f"{k}: no reading after the end" for k in dict(steps.LONGEST, mono=1)])
        for k in steps.LONGEST:  # nothing was read before the start: that is no reading
            none = [dict(r, at=dict(r["at"], **({k: None} if i < 11 else {})), **({"energy_from": None, "energy_to": None} if i < 11 and k == "energy" else {})) for i, r in enumerate(seen(100))]
            self.assertEqual(steps.gaps(none, 109.5, 150.0), [f"{k}: no reading before the start"])
        heard_late = [dict(r, at=dict(r["at"], energy=r["at"]["energy"] - 0.4)) for r in seen(100)]
        self.assertEqual(steps.gaps(heard_late, 110.0, 198.8), ["energy: no reading after the end"])
        slow = [dict(r, at=dict(r["at"], energy=t), energy_from=a, energy_to=b) for r, (a, t, b) in zip(seen(12), [(99.0, 99.9, 100.0)] * 7 + [(100.0, 104.0, 107.5)] + [(107.5, 108.5, 108.6)] * 4)]
        self.assertEqual(steps.gaps(slow, 100.0, 108.4), ["energy: 7.5 s without a reading"])  # as long as the measurement was, wherever its reading began
        slow[7:] = [dict(r, energy_to=106.5) if r["energy_to"] == 107.5 else dict(r, energy_from=106.5) for r in slow[7:]]
        self.assertEqual(steps.gaps(slow, 100.0, 108.4), [])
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
        temps = [60] + [86] * 4 + [60] + [86, 87, 86, 87, 86] + [80] * 6 + [60] * 5
        good = [False] * 10 + [True] * 6 + [False] * 6
        self.assertEqual(run(temps, good), [])
        self.assertNotEqual(run(temps, good[:16] + [True] + good[17:]), [])  # one cycle late
        self.assertNotEqual(steps.thermal_errors([]), [])
        whole = [cycle(i, t, float(i), h) for i, (t, h) in enumerate(zip(temps, good))]
        self.assertEqual(steps.thermal_errors(whole[:2] + whole[3:])[:1], [{"seq": 2, "missing": True}])
        self.assertNotEqual(run(temps, [False] * 22), [])
        self.assertNotEqual(run(temps, [False] * 10 + [True] * 12), [])
        self.assertNotEqual(run([60, 86, 86, 86, 86, 60], [False] * 4 + [True] * 2), [])  # four readings are a burst, not heat

    def test_what_the_abort_after_the_killed_guard_explains(self):
        abort, r, f = "abort: guard ended: signal killed KILL", "FanCtrlOvrd turned on outside prox-fan", "inhibit file present"
        at = lambda text, t: [{"MESSAGE": text, "__MONOTONIC_TIMESTAMP": str(int(t * 1e6))}]
        wrote = at("protect: FanCtrlOvrd was False, written at 1001.000, then read True", 1001.2)
        N = lambda found, js, guard, t0, seen=1002.0: steps.not_by_abort(found, abort, js, guard, t0, seen)
        self.assertEqual(N([abort], [], [], 1000.0), [])
        self.assertEqual(N([r, abort], [], wrote, 1000.0), [])
        self.assertEqual(N([abort, r], [], wrote, 1000.0), [r])         # it was there first
        self.assertEqual(N([r, abort], [], [], 1000.0), [r])            # the abort found it Enabled and wrote nothing
        self.assertEqual(N([r, abort], [], wrote, 1000.0, 1000.9), [r])  # that reading began before the write was done
        self.assertEqual(N([r, abort], [], at("protect: FanCtrlOvrd was False, written at 1001.0004, then read True", 1001.2), 1000.0, 1001.0002), [r])  # within one millisecond
        self.assertEqual(N([r, abort], [], wrote, 1000.0, None), [r])
        self.assertEqual(N([r, abort], [], wrote, 1001.5), [r])         # a write before the kill
        for other in ("protect: FanCtrlOvrd write FAILED: x", "protect: FanCtrlOvrd was None, written at 1001.000, then read True",
                      "protect: FanCtrlOvrd was False, written at 1001.000, then read None"):
            self.assertEqual(N([r, abort], [], at(other, 1001.2), 1000.0), [r], other)
        self.assertEqual(N([f, abort], at(f, 1000.5), [], 1000.0), [])
        self.assertEqual(N([f, abort], at(f, 999.5), [], 1000.0), [f])

    def test_covered(self):
        def log(n, **k):
            with open(self.e + "/watch.log", "w") as f:
                for i in range(n):
                    t = 1000.0 + i
                    f.write("x " + json.dumps(dict({"mono": t, "lost_lines": 0, "energy_from": t - 1, "energy_to": t, "at": dict.fromkeys(steps.LONGEST, t)}, **dict(dict.fromkeys(("temp", "rpm", "watts", "vm_ms", "free_kb", "pressure"), 1.0), **k))) + "\n")
        self.clock.t = 1001.5
        log(4)
        got = self.got(steps.covered, 1000.5)
        self.assertIsInstance(got, dict)
        self.assertEqual(got["watts"], [1.0, 1.0])  # one second is an interval too
        self.assertEqual(len(pr.rd(self.d + "/watcher.jsonl").splitlines()), 3)  # with a record on either side
        self.assertFalse(steps.reach({"mono": 1003.0, "at": dict(dict.fromkeys(steps.LONGEST, 1003.0), energy=None)}, 1002.0))
        self.stops(steps.covered, 999.5, kind=steps.Incomplete, why="before the start")
        self.clock.t = 1001.5
        log(2)
        self.stops(steps.covered, 1000.5, kind=steps.Incomplete, why="do not reach the end")  # one record inside is no evidence
        self.clock.t = 1050.0
        log(101, watts=None)
        self.stops(steps.covered, 1000.0, kind=steps.Incomplete, why="watts")

    def test_a_yield_counts_for_the_load_it_was_decided_under(self):
        c = {"controller": INV, "guard": GINV, "nonce": "n", "policy": "p"}
        self.record()
        pr.pf.write_json_atomic(pr.pf.GUARD_STATUS, {"invocation": GINV, "emergency": None, "mono": self.clock()})
        last = {"invocation": INV, "nonce": "n", "policy": "p", "mode": "curve", "valid": True, "temp_c": 96.0, "obs_mono": 50.0, "temp_mono": 50.0, "cycle_seq": 6, "thermal_high": True}
        rec, listed = {"nonce": "n", "reason": "critical 96C", "last": last, "cycle_log": {"seq": 5, "dropped": 0, "errors": 0}, "load": {"from": 50.1, "to": 50.1, "by": {"u": ["1:7"]}}}, []
        recs = [cycle(n, 96.0, 44.0 + n, n > 4) for n in range(1, 6)]
        self.each = self.record
        self.entry()
        steps.put("yields", {"list": []})
        ran = lambda **k: dict({"how": "protection", "began": 48.5, "end": 50.0, "alive": 49.9, "workers": ["1:7"], "result": "exit-code", "unit": "u"}, **k)
        with mock.patch.multiple(steps, end_of=lambda *a: rec, full_again=lambda t: None, cycles=lambda *a: recs, stock_exact=lambda n: None,
                                 show=lambda *a: {"ActiveState": "inactive", "InvocationID": ""}), mock.patch.object(pr.pf, "loads_quiet", lambda: True):
            for load, under in (((1, ran()), True), ((1, ran(workers=["1:7", "2:7"])), False), (None, False)):
                self.clock.t = 1000.0
                self.record()
                self.assertEqual(self.got(steps.settle_yield, c, "T7-4", 1.0, load), (rec, under))
                listed.append(under)
                self.assertEqual([y["under_load"] for y in steps.get("yields")["list"]], listed)
            for first, k in ((0, {}), (5, {})):  # a cycle missing; none from before the workers
                self.clock.t = 1000.0
                self.record()
                self.stops(steps.settle_yield, c, "T7-4", 1.0, (first, ran(**k)), kind=steps.Incomplete, why="no complete cycles")
            for log in ({"seq": 5, "dropped": 0, "errors": 1}, {"seq": 5, "dropped": 1, "errors": 0}, None):  # counted after the last record that can be read
                self.clock.t = 1000.0
                self.record()
                with mock.patch.dict(rec, cycle_log=log):
                    self.stops(steps.settle_yield, c, "T7-4", 1.0, (1, ran()), kind=steps.Incomplete, why="lost records or had errors")
            self.each = lambda: self.record(halted=[INV])  # the watcher had asked for a stop, whether or not it could note it
            self.clock.t = 1000.0
            self.each()
            self.assertEqual(self.got(steps.settle_yield, c, "T7-4", 1.0, (1, ran())), (rec, False))
            self.each = self.record
            last["thermal_high"] = False  # the terminal observation is judged as well
            self.clock.t = 1000.0
            self.record()
            self.stops(steps.settle_yield, c, "T7-4", 1.0, why="thermal priority")

    def test_the_guard_comes_first(self):
        did, owes = [], {"absent": 1.0}
        shown = {"ActiveState": "inactive", "InvocationID": GINV}
        for unit, inv in (("watch", "W"), ("keeper", "K")):
            pr.pf.write_json_atomic(f"{pr.RUN}/{unit}.unit", {"invocation": inv})

        def fan_on(*a):
            did.append(a)
            shown["ActiveState"] = "active"
        slow = {"watcher": ("W", 1010), "keeper": ("K", 1015)}

        def each():
            self.record()
            if self.clock() > 1005:
                owes.clear()
            pr.pf.write_json_atomic(pr.pf.GUARD_STATUS, {"invocation": GINV, "owes": owes, "pending": self.clock() <= 1007})
            ask = pr.rj(pr.RUN + "/challenge.json")
            for me, (inv, when) in slow.items():
                if ask and self.clock() >= when:
                    pr.pf.write_json_atomic(f"{pr.RUN}/challenge.{me}.json", {"id": ask["id"], "invocation": inv})
        self.each = each
        each()
        with mock.patch.multiple(steps, show=lambda *a: dict(shown), fan_on=fan_on), mock.patch.object(pr.pf, "guard_healthy", lambda inv: inv == GINV):
            self.assertEqual((self.got(steps.guard_alone), did), (GINV, [("guard",)]))
            self.assertGreaterEqual(self.clock(), 1015)  # the keeper's own answer is waited for
            asked = pr.rj(self.d + "/challenge.json")["asked"]
            self.assertEqual(asked["guard"], GINV)
            self.assertGreaterEqual(asked["at"], 1007)
            self.assertFalse(os.path.exists(pr.RUN + "/challenge.json"))
            self.assertEqual((self.got(steps.guard_alone), len(did)), (GINV, 1))
            until = self.clock() + 20
            self.each = lambda: (each(), self.record(full_since=None if self.clock() < until else 1.0))  # a loss that the answers do not show
            self.assertEqual(self.got(steps.guard_alone), GINV)
            self.assertGreaterEqual(self.clock(), until)
            self.each = each
            slow["keeper"] = ("another", 0)  # the keeper of before
            self.stops(steps.guard_alone, why="did not both")
            slow["keeper"] = ("K", 9e9)
            self.stops(steps.guard_alone, why="did not both")
            self.each = self.record
            pr.pf.write_json_atomic(pr.pf.GUARD_STATUS, {"invocation": GINV, "owes": {"heat": 5.0}, "pending": False})
            self.stops(steps.guard_alone, why="still waits")

    def test_admission_by_the_clock_of_now(self):
        attend = lambda age=1.0: pr.pf.write_json_atomic(pr.RUN + "/attend", {"mono": self.clock() - age})

        def beats(**k):
            for name in steps.PROTECTORS:
                pr.pf.write_json_atomic(f"{pr.RUN}/{name}.unit", {"invocation": name})
                pr.pf.write_json_atomic(f"{pr.RUN}/{name}.hb", dict({"invocation": name, "mono": self.clock(), "owed": False, "aborting": False}, **(k if name == "keeper" else {})))

        def well(age=1.0, **k):
            self.record(**k)
            attend(age)
            beats()
        well()
        self.assertIsNotNone(steps.admit(False)["mono"])
        self.stops(steps.admit, True, why="not run")
        well(unwell="VM 100 does not answer")
        self.stops(steps.admit, False, kind=steps.Kept, why="VM 100")
        well(age=16.0)
        self.stops(steps.admit, False, kind=steps.Kept, why="attendance")
        for k, limit in steps.LONGEST.items():  # exactly at its limit for the guest and the host, 1 s for the watcher's round on the others
            for over in (False, True):
                well(at=dict(dict.fromkeys(steps.LONGEST, self.clock()), **{k: self.clock() - limit - (k not in ("vm", "host")) + (-0.2 if over else 0.2)}))
                with mock.patch.object(steps, "sound", lambda curve: None):
                    if over:
                        self.stops(steps.admit, False, kind=steps.Kept, why=k)
                    else:
                        self.assertIsNotNone(self.got(steps.admit, False)["mono"], k)
        for change in ({"mono": self.clock() - 6.1}, {"invocation": "another"}, {"owed": True}, {"aborting": True}, {"mono": None}):
            well()
            beats(**change)
            self.stops(steps.admit, False, why="silent or not at rest")
        # whatever came while the slow checks ran
        for change, why in ((lambda: pr.note("tripped", "x"), "tripped"), (lambda: pr.pf.set_inhibit("x"), "inhibited"), (lambda: self.record(on=True), "changed"),
                            (lambda: self.record(power="capped"), "changed"), (lambda: pr.owe("full", "x", self.clock(), 30, "x"), "owed"), (lambda: attend(16.0), "attendance")):
            well()
            with mock.patch.object(steps, "sound", lambda curve: change()):
                self.stops(steps.admit, False, kind=steps.Kept if why == "attendance" else steps.Stop, why=why)
            for f in (pr.RUN + "/tripped", pr.pf.INHIBIT):
                pr.pf.remove(f)
            for f in os.listdir(pr.RUN + "/duty"):
                os.remove(f"{pr.RUN}/duty/{f}")
        def runs(control=1.0, guard=1.0, **k):
            t = self.clock()
            well(on=True, full_since=None, ovr=False, rpm=2400)
            pr.pf.write_json_atomic(pr.pf.STATUS, {"invocation": INV, "pid": 1, "mode": "curve", "valid": True, "ovr": False, "mono": t - control, "policy": "p"})
            pr.pf.write_json_atomic(pr.pf.GUARD_STATUS, dict({"invocation": GINV, "pid": 1, "emergency": None, "healthy": True, "mono": t - guard, "policy": "p"}, **k))
        with mock.patch.multiple(pr.pf, unit_invocation=lambda u: INV if u == steps.CTL else GINV, pid_alive=lambda p: True, load_ok=lambda running=False: 0), \
                mock.patch.object(pr, "attend_age", lambda: setattr(self.clock, "t", self.clock.t + 0.3) or 1.0):
            runs()
            self.assertEqual(self.got(steps.admit, True)["on"], True)
            for m in (None, {"watts": 35.1, "from": -60.0, "to": 0.0}, {"watts": 20.0, "from": -70.0, "to": -7.5}):  # not known, busy, old by the time of the start
                runs()
                self.record(on=True, full_since=None, ovr=False, rpm=2400, minute=m and dict(m, **{"from": self.clock() + m["from"], "to": self.clock() + m["to"]}))
                self.stops(steps.admit, True, kind=steps.Kept, why="busy")
            waits = {"healthy": False, "everyday": True, "owes": {"heat": 1}, "temp_c": 91.0, "rpm": 3000}
            for k in (dict(guard=2.9), dict(control=2.9), waits):  # good a moment ago, too old once the rest was read; strict, though a running load may go on
                runs(**k)
                self.stops(steps.admit, True, why="not run verified by now")
            with mock.patch.object(pr.pf, "load_ok", lambda running=False: 0 if running else 1):
                runs()
                self.stops(steps.admit, True, why="does not run verified")
        well()
        with mock.patch.object(steps, "quiet_aborts", lambda what="": what != "steps.py step restore"):
            self.stops(steps.admit, False, why="restoration")
        pr.pf.write_json_atomic(steps.PHASE(), {})
        self.stops(steps.admit, False, why="restoration")

    def test_nothing_that_waits_between_the_admission_and_the_start(self):
        did = []
        with mock.patch.multiple(steps, show=lambda *a: did.append("show") or {}, rj=lambda f: did.append("read"), say=lambda t: None), \
                mock.patch.object(steps.subprocess, "run", lambda *a, **k: did.append("start") or subprocess.CompletedProcess(a, 0, "", "")):
            steps.fan_on(last=lambda: did.append("admit"))
        self.assertEqual(did[-2:], ["admit", "start"])
        did.clear()

        class Enough(Exception):
            pass

        def sh(*a, **k):
            did.append(a)
            raise Enough
        with mock.patch.multiple(steps, running=lambda: {"controller": INV, "nonce": "n"}, last_cycle=lambda c: 1, admit=lambda curve: did.append("admit"), sh=sh, state=lambda: {"temp": 50.0},
                                 keep=lambda *a: did.append("keep")), \
                mock.patch.object(pr.pf, "loads_quiet", lambda: True), mock.patch.object(steps.subprocess, "run", lambda *a, **k: did.append("run")):
            self.stops(steps.load, ["4"], kind=Enough)
        self.assertEqual(did, ["run", "admit", ("systemctl", "start", "prox-fan-load@4.service")])

    def test_too_warm_at_the_start_is_not_started(self):
        self.record()
        unit, out = {"ActiveState": "inactive", "InvocationID": "I"}, {"code": 1, "err": "fan: CPU at 67 C; wait until it is at or under 65 C\n"}
        pr.pf.write_json_atomic(pr.pf.EVERYDAY_RUN, {"nonce": "old"})
        after = []

        def run(*a, **k):
            for f in after:
                f()
            return subprocess.CompletedProcess(a, out["code"], "", out["err"])
        with mock.patch.object(steps.subprocess, "run", run), mock.patch.multiple(steps, show=lambda *a: dict(unit), stock_exact=lambda n: None):
            self.stops(steps.fan_on, kind=steps.Kept, why="NOT STARTED")
            out["err"] = "fan: CPU at 66C; wait until it is under 65C\n"  # by the controller's own start
            self.stops(steps.fan_on, kind=steps.Kept, why="NOT STARTED")
            for f in (lambda: pr.pf.write_json_atomic(pr.pf.EVERYDAY_RUN, {"nonce": "new"}), lambda: unit.update(InvocationID="II"), lambda: pr.pf.write_json_atomic(pr.pf.RESUME_AUTH, {})):
                after[:] = [f]
                self.stops(steps.fan_on, why="exit 1")  # something was started
                after.clear()
                pr.pf.remove(pr.pf.RESUME_AUTH)
            out["err"] = "fan: the curve did not start; `fan` shows the state"
            self.stops(steps.fan_on, why="exit 1")
            out["err"] = "fan: CPU at 67 C; wait until it is at or under 65 C\n"
            self.record(ovr=False)
            self.stops(steps.fan_on, why="full speed")
            out["code"] = 0
            self.assertIsNone(self.got(steps.fan_on))

    def test_every_end_of_a_curve_is_accounted_for(self):
        c = {"controller": INV, "nonce": "n", "mono": 900.0, "guard": GINV, "policy": "p"}
        rec, did = {"invocation": INV, "nonce": "n", "end": pr.pf.EXIT_YIELD, "reason": "hot", "last": {"obs_mono": 950.0, "invocation": INV}, "load": {"from": 950.1, "to": 950.2, "by": {"u": ["1:7"]}}}, []
        write = lambda **k: pr.pf.write_json_atomic(pr.pf.EVERYDAY_RUN, dict(rec, **k))
        steps_ = [("load-4", "PASS", self.e + "/001-load-4")]
        os.makedirs(steps_[0][2])
        ran = {"how": "complete", "began": 700.0, "end": 960.0, "alive": 959.0, "workers": ["1:7"], "result": "success", "unit": "u"}
        attempted = lambda **k: pr.pf.write_json_atomic(steps_[0][2] + "/attempted.json", dict({"controller": INV, "nonce": "n", "at": 699.0}, **k))
        self.record()
        steps.put("yields", {"list": []})
        with mock.patch.multiple(steps, settle_yield=lambda *a, **k: did.append(a), end_of=lambda *a: did.append(a), history=lambda: steps_, load_ran=lambda x, name: ran):
            self.stops(steps.account, why="history of this session cannot be read (control)")  # `enter` began it: it is never missing
            steps.put("control", {"controller": None})
            steps.account()
            self.assertEqual(did, [])  # no curve yet
            steps.put("yields", {"list": [self.entry(tried=steps_[0][2], there=rec["load"])]})
            self.control(c)
            steps.put("last-end", {"kind": "none", "controller": None})
            self.stops(steps.account, why="left no record")
            write(nonce="another")
            self.stops(steps.account, why="left no record")
            write(end=1)
            self.stops(steps.account, why="ended between two steps")
            write(end=pr.pf.EXIT_STOPPED)
            self.stops(steps.account, why="ended between two steps")
            self.assertEqual(did, [])
            write()
            attempted()
            self.assertIsNone(self.got(steps.account))  # decided while that load's workers were there
            self.assertEqual(did, [(c, "between", 900.0)])
            for k in ({"controller": INV2}, {"nonce": "of another start"}):
                attempted(**k)
                self.stops(steps.account, kind=steps.Failed, why="at idle")
            attempted()
            ran["how"], ran["end"] = "ended", None
            self.stops(steps.account, kind=steps.Incomplete, why="no proof")
            ran["how"], ran["end"] = "complete", 830.0  # the load was over two minutes before
            self.stops(steps.account, kind=steps.Failed, why="at idle")
            os.remove(steps_[0][2] + "/attempted.json")
            self.stops(steps.account, kind=steps.Failed, why="at idle")
            did.clear()
            write(end=pr.pf.EXIT_STOPPED)
            self.assertIsNone(self.got(steps.account, True))  # the watcher had it stopped
            self.assertEqual((did, steps.get("last-end")), ([(INV, "between", pr.pf.EXIT_STOPPED)], {"kind": "stop", "controller": INV}))
            write(end=1)
            self.assertIsNone(self.got(steps.account))  # known already
            steps.put("last-end", {"kind": "none", "controller": None})
            self.record(on=True)
            self.assertIsNone(self.got(steps.account))  # it still runs

    def test_a_history_that_cannot_be_read_is_no_empty_one(self):
        """Review 44, 371: neither by a later step nor by the last one, and nothing is written over it."""
        c, entry = {"controller": INV, "nonce": "n", "mono": 900.0, "guard": GINV, "policy": "p"}, self.entry(of="idle")
        ended = {"nonce": "n", "reason": "hot", "last": {"obs_mono": 950.0, "invocation": INV}}
        self.record()
        for name, uses in (("control", (lambda: steps.account(), lambda: steps.on([]), lambda: steps.close(None), lambda: steps.running())),
                           ("yields", (lambda: steps.account(), lambda: steps.unsettled(), lambda: steps.belongs(ended, None, False), lambda: steps.on([]), lambda: steps.close(None)))):
            bad = [json.dumps({"list": x}) for x in ({}, [dict(entry, controller=1)], [dict(entry, of="x")], [dict(entry, under_load=None)], [dict(entry, returned="")])]
            bad += [json.dumps(x) for x in ({"controller": INV}, dict(c, nonce=None), dict(c, mono="1"), dict(c, controller=""), dict(c, controller=None))]
            for how in ("gone", "", "{", "[]", "{}", '{"list": [{}]}', *bad):
                self.control(c)
                steps.put("last-end", {"kind": "yield", "controller": INV})
                steps.put("yields", {"list": [entry]})
                f = f"{self.e}/state/{name}.json"
                if how == "gone":
                    os.remove(f)
                else:
                    with open(f, "w") as h:
                        h.write(how)
                for i, use in enumerate(uses):
                    with self.subTest(name=name, how=how, use=i):
                        self.stops(use, why=f"history of this session cannot be read ({name})")
                        self.assertEqual(steps.rd(f) if os.path.exists(f) else "gone", how)

    def test_only_the_approved_settings_are_started(self):
        """Review 44, 373: another curve that the product would accept starts neither the guard nor the curve."""
        want, policy = steps.everyday()
        conf, did = self.root + "/conf", []

        class Enough(Exception):
            pass

        def guard_alone():
            did.append("guard")
            pr.pf.write_json_atomic(pr.pf.GUARD_STATUS, {"policy": guard[0]})
            meanwhile[0]()
            return GINV

        def fan_on(*a, last):
            last()
            did.append("curve")
            raise Enough
        guard, meanwhile = [policy], [lambda: None]
        test = dict({k: want[k] for k in pr.pf.CALIBRATED}, curve=want["curve"])
        other = dict(want, curve=[[40, 2000], [70, 4017]])
        put = lambda c: pr.pf.write_json_atomic(conf, c)
        load = lambda: pr.pf.validate(dict(pr.pf.DEFAULTS, **pr.pf.read_json(conf)))
        steps.put("control", {"controller": None})
        self.record()
        with mock.patch.multiple(steps, account=lambda: None, unsettled=lambda: None, released=lambda: None, qualified=lambda: None, cool_gate=lambda: None, admit=lambda curve: None,
                                 guard_alone=guard_alone, fan_on=fan_on), \
                mock.patch.multiple(pr.pf, CONF=conf, load_config=load, guard_down=lambda: True, guard_healthy=lambda inv: inv == GINV):
            for name, config, more, kind, ran in (("a test configuration", test, None, Enough, ["guard", "curve"]), ("the approved one", want, None, Enough, ["guard", "curve"]),
                                                  ("with the return after heat", dict(want, auto_return=True), None, Enough, ["guard", "curve"]),
                                                  ("another curve", other, None, steps.Stop, []), ("another curve meanwhile", want, lambda: put(other), steps.Stop, ["guard"])):
                with self.subTest(name):
                    did.clear()
                    put(config)
                    meanwhile[0] = more or (lambda: None)
                    self.stops(steps.on, [], kind=kind)
                    self.assertEqual(did, ran)
                    if kind is Enough:
                        self.assertEqual(pr.pf.read_json(conf), want)
            did.clear()
            put(want)
            guard[0], meanwhile[0] = "another", lambda: None
            self.stops(steps.on, [], why="the guard does not run the approved settings")
            self.assertEqual(did, ["guard"])
            put(test)
            with mock.patch.object(pr.pf, "guard_down", lambda: False):
                self.stops(steps.on, [], why="a guard runs with other settings")
            self.assertEqual(did, ["guard"])

    def test_no_curve_yet_is_not_believed_after_one(self):
        """Review 45, 371."""
        steps.put("control", {"controller": None})
        self.assertEqual(steps.history_of("control"), {"controller": None})
        os.makedirs(self.e + "/004-on")
        pr.pf.write_json_atomic(self.e + "/004-on/control.json", {"controller": INV})
        self.stops(steps.history_of, "control", why="history of this session cannot be read")

    def test_a_history_that_contradicts_itself(self):
        """Review 46, 371: of another start than the last one, or a class without what it was taken from."""
        c = {"controller": INV, "nonce": "n", "mono": 900.0, "guard": GINV, "policy": "p"}
        self.control(c)
        self.assertEqual(steps.history_of("control"), c)
        pr.pf.write_json_atomic(self.e + "/state/control.json", dict(c, nonce="of an earlier one"))
        self.stops(steps.history_of, "control", why="history of this session cannot be read")
        os.remove(self.e + "/003-on/control.json")
        load = dict(of="load", under_load=True, tried="d", there={"by": {}})
        for good in (self.entry(), self.entry(of="idle"), self.entry(**load), self.entry(**load, returned=INV2), self.entry(INV2)):
            steps.put("yields", {"list": [good]})
            self.assertEqual(steps.history_of("yields")["list"], [good])
        for bad in (self.entry("unknown"), self.entry(**load, returned="unrelated"), self.entry(returned=INV), self.entry(INV2, returned=INV), self.entry(of="idle", under_load=True),
                    self.entry(**dict(load, under_load=False)), self.entry(**dict(load, tried=None)), self.entry(**dict(load, there={})), self.entry(**load, halted=True), self.entry(at=None), self.entry(reason="")):
            with self.subTest(bad):
                steps.put("yields", {"list": [bad]})
                self.stops(steps.history_of, "yields", why="history of this session cannot be read")

    def test_a_start_without_a_name_proves_nothing(self):
        """Review 49, 371: equal names count only if there are any."""
        tried = self.e + "/002-load-4"
        for f in ("001-on", "002-load-4"):
            os.makedirs(f"{self.e}/{f}")
        for c, n, ok in ((INV, "n", True), ("", "n", False), (INV, "", False)):
            with self.subTest(c=c, n=n):
                pr.pf.write_json_atomic(self.e + "/001-on/control.json", {"controller": c, "nonce": n})
                pr.pf.write_json_atomic(tried + "/attempted.json", {"controller": c, "nonce": n})
                y = {"controller": c, "reason": "hot", "under_load": False, "of": None, "at": 950.0, "there": {}, "tried": tried, "halted": False, "returned": None}
                self.assertIs(steps.its_own(y), ok)
                self.assertIs(steps.a_yield(y, [c]), c != "")

    def test_a_yield_of_unknown_class_is_never_passed_over(self):
        """Review 43, 360: load 4 completed, later a yield whose load the journal does not know any more."""
        folder = self.e + "/001-load-4"
        os.makedirs(folder)
        rec = {"invocation": INV, "nonce": "n", "end": pr.pf.EXIT_YIELD, "reason": "hot", "last": {"obs_mono": 950.0, "invocation": INV}, "load": {}}
        pr.pf.write_json_atomic(pr.pf.EVERYDAY_RUN, rec)
        pr.pf.write_json_atomic(folder + "/attempted.json", {"controller": INV, "nonce": "n"})
        lost = {"how": "fault", "began": None, "end": None, "alive": None, "workers": [], "result": "unknown", "unit": "u"}
        self.control({"controller": INV, "nonce": "n", "mono": 900.0, "guard": GINV, "policy": "p"})
        steps.put("yields", {"list": []})

        def settle(c, name, since, ran=None, tried=None):
            steps.put("last-end", {"kind": "yield", "controller": INV})
            steps.put("yields", {"list": [self.entry(tried=tried)]})
        self.entry()
        gone = mock.Mock(side_effect=steps.Failed("went on"))
        done = [(n, "PASS", folder) for n in steps.ORDER]
        self.record()
        with mock.patch.multiple(steps, settle_yield=settle, history=lambda: done, load_ran=lambda x, name: lost, released=gone, guard_off=lambda x: "guard g acknowledged its disarm",
                                 show=lambda *a: {"InvocationID": GINV, "ActiveState": "active"}, established=lambda *a: None, finish=lambda x: {}):
            for _ in range(3):  # the first and every further `on`
                self.stops(steps.on, [], kind=steps.Incomplete, why="no proof")
            self.assertEqual(self.got(steps.close, None)[1]["overall"], "INCOMPLETE")
            entry = steps.get("yields")["list"][0]
            steps.put("yields", {"list": [dict(entry, returned=INV2, under_load=True)]})
            self.assertEqual(self.got(steps.close, None)[1]["overall"], "INCOMPLETE")  # by its class alone
            pr.pf.write_json_atomic(folder + "/ran.json", dict(lost, how="complete", began=700.0, end=830.0))  # as the load's own step had verified it
            self.stops(steps.on, [], kind=steps.Failed, why="at idle")
            self.assertEqual(steps.get("yields")["list"][0]["of"], "idle")
            y = dict(entry, returned=INV2, under_load=True, of="load", there={"from": 951.0, "by": {"u": ["w"]}})
            ran = dict(lost, how="complete", began=700.0, end=960.0, workers=["w"])
            for bad, was, by in ((dict(y, there={"by": {}}), ran, "n"), (dict(y, there={"from": 951.0, "by": {"u": ["v"]}}), ran, "n"), (y, dict(ran, end=940.0), "n"), (y, dict(ran, workers=[]), "n"), (y, ran, "of another")):  # review 47, 371
                steps.put("yields", {"list": [bad]})
                pr.pf.write_json_atomic(folder + "/ran.json", was)
                pr.pf.write_json_atomic(folder + "/attempted.json", {"controller": INV, "nonce": by})
                self.assertEqual(self.got(steps.close, None)[1]["overall"], "INCOMPLETE")
                self.stops(steps.on, [], kind=steps.Incomplete, why="no evidence that this yield")
            for by in ({"controller": INV, "nonce": "of another"}, {"controller": INV}, {"controller": INV2, "nonce": "n"}):  # review 48: also of one that gets its class just now
                steps.put("yields", {"list": [dict(y, of=None)]})
                pr.pf.write_json_atomic(folder + "/ran.json", ran)
                pr.pf.write_json_atomic(folder + "/attempted.json", by)
                self.stops(steps.on, [], kind=steps.Incomplete, why="of the start that yielded")
            pr.pf.write_json_atomic(folder + "/attempted.json", {"controller": INV, "nonce": "n"})
            steps.put("yields", {"list": [y]})
            self.stops(steps.on, [], kind=steps.Failed, why="went on")
            self.assertEqual(self.got(steps.close, None)[1]["overall"], "PASS")
            steps.put("yields", {"list": [y, dict(entry, returned=INV2, of="idle")]})
            self.assertEqual(self.got(steps.close, None)[1]["overall"], "INCOMPLETE")  # one more, at idle

    def test_the_short_way_back_only_from_the_demonstration(self):
        did = []
        self.record(mode="capped", power="capped")

        demo = lambda: steps.put("demo", steps.Raise.emergency())
        stop = type("Enough", (Exception,), {})
        pr.set_power_mode("capped", "demo")
        with mock.patch.multiple(steps, cool_gate=lambda *a: None, settle=lambda: did.append("settle")), mock.patch.object(pr, "rapl", mock.Mock(side_effect=stop)), mock.patch.object(pr, "reference", lambda: ({}, 0)):
            demo()
            self.stops(steps.restore, [], kind=stop)
            self.assertEqual(did, [])
            for change in (lambda: pr.set_power_mode("capped", "again"), lambda: pr.note("tripped", "x"), lambda: pr.pf.set_inhibit("x")):
                demo()
                change()
                did.clear()
                self.stops(steps.restore, [], kind=stop)
                self.assertEqual(did, ["settle"])
            demo()  # and one that comes in the very last reading before it
            did.clear()
            with mock.patch.object(pr, "rapl", lambda: pr.set_power_mode("capped", "again")), mock.patch.object(steps.r11, "rapl_diff", lambda *a: {}), \
                    mock.patch.object(steps.Raise, "safe", lambda x: None), mock.patch.object(pr, "Crew", FakeCrew), mock.patch.object(pr, "reference", lambda: ({"zones": {"intel-rapl:0": {}}}, 0)):
                self.stops(steps.restore, [], kind=steps.Kept, why="capped again")
            self.assertEqual((did, pr.power_mode()[0], os.path.exists(steps.PHASE())), ([], "capped", False))
            real, undone = pr.pf.write_json_atomic, mock.Mock()

            def phase(path, x):  # or while its own record is written: a cap attempt under way ends and renews the token
                real(path, x)
                if path == steps.PHASE():
                    pr.set_power_mode("capped", "an attempt under way")
            demo()
            with mock.patch.object(pr, "rapl", dict), mock.patch.object(steps.r11, "rapl_diff", lambda *a: {}), mock.patch.object(pr.pf, "write_json_atomic", phase), mock.patch.object(pr, "rollback", undone), \
                    mock.patch.object(steps.Raise, "safe", lambda x: None), mock.patch.object(pr, "Crew", FakeCrew), mock.patch.object(pr, "reference", lambda: ({"zones": {"intel-rapl:0": {}}}, 0)):
                self.stops(steps.restore, [], kind=steps.Kept, why="capped again")
            self.assertEqual((did, pr.power_mode()[:1], os.path.exists(steps.PHASE()), undone.called), ([], ("capped",), False, False))
            os.remove(f"{self.e}/state/demo.json")
            did.clear()
            self.stops(steps.restore, [], kind=stop)
            self.assertEqual(did, ["settle"])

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

    def test_the_review_of_a_fault_closes_exactly_its_run(self):
        """Review 48, 407: an abnormal end leaves its run open on the disk, and nothing would start after the review."""
        why = "everyday control ended abnormally (signal killed KILL, recorded end None)"
        self.record()
        self.control({"controller": INV, "nonce": "n", "mono": 900.0, "guard": GINV, "policy": "p"})
        for run, owner, good in (({"invocation": INV, "nonce": "m"}, "released", False), ({"invocation": INV2, "nonce": "n"}, "released", False), ({"invocation": INV, "nonce": "n"}, "held", False),
                                 ({"invocation": INV, "nonce": "n"}, "released", True)):
            with self.subTest(run, owner=owner):
                pr.pf.remove(pr.pf.INHIBIT + steps.CLAIMED)
                pr.pf.set_inhibit(why)
                pr.pf.write_json_atomic(f"{pr.RUN}/expected.json", {"step": "fault-kill", "found": [why], "required": [r"everyday control ended abnormally \(.*\)"], "optional": []})
                pr.pf.write_json_atomic(pr.pf.OPEN, run)
                pr.pf.write_json_atomic(pr.pf.OWNER, {"state": owner})
                if good:
                    self.assertIn("1 reasons of fault-kill", steps.review([]))
                    self.assertEqual(pr.rj(self.d + "/open-run.json"), run)
                    self.assertEqual((os.path.exists(pr.pf.OPEN), pr.pf.unfinished()), (False, []))
                else:
                    self.stops(steps.review, [], why="not the last curve" if owner == "released" else "not released")
                    self.assertTrue(os.path.exists(pr.pf.OPEN) and pr.pf.unfinished())

    def test_a_second_review_takes_nothing_from_the_first(self):
        """Review 48, 399."""
        self.record()
        pr.pf.write(pr.pf.INHIBIT + steps.CLAIMED, "T of the first\n")
        pr.pf.set_inhibit("a 1")
        steps.expect("x", [r"a \d"])
        self.stops(steps.review, [], why="earlier review is not finished")
        self.assertEqual((pr.rd(pr.pf.INHIBIT + steps.CLAIMED), steps.reasons()), ("T of the first", ["a 1"]))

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
                    self.stops(steps.review, [], why="added")
                self.assertIn("new", steps.reasons())
                self.assertTrue(os.path.exists(pr.RUN + "/expected.json"))
                pr.pf.remove(pr.pf.INHIBIT + steps.CLAIMED)

    def test_an_interrupted_review_keeps_its_reasons(self):
        """Wherever it is cut off, `abandon` finds them: in the claim, or in the copy of that attempt."""
        for late in (False, True):
            with self.subTest(late=late):
                self.setUp()
                self.record()
                pr.pf.set_inhibit("a 1")
                steps.expect("x", [r"a \d"])
                real = os.remove

                def remove(f):
                    if f.endswith("expected.json"):
                        raise steps.Stop("no")
                    real(f)
                with mock.patch.object(steps, "established", lambda *a: None) if late else mock.patch.object(steps, "established", mock.Mock(side_effect=steps.Stop("no"))), \
                        mock.patch.object(steps.os, "remove", remove):
                    self.stops(steps.review, [], why="no")
                self.assertEqual((steps.reasons(), os.path.exists(pr.pf.INHIBIT + steps.CLAIMED)), ([], not late))
                self.stops(steps.review, [], why="changed since")
                steps.reinstate(self.d)
                self.assertEqual((steps.reasons(), os.path.exists(pr.pf.INHIBIT + steps.CLAIMED)), (["a 1"], False))

    def test_review_of_a_stop(self):
        self.record(unwell="attendance lost")
        steps.put("control", {"controller": None})
        steps.put("yields", {"list": []})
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
        self.assertEqual(([f for f in os.listdir(self.d) if not f.endswith(".json")], os.path.exists(pr.RUN + "/stopped")), (["stopped"], False))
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

    def test_who_may_have_had_the_fan_last(self):
        self.assertTrue(steps.handed_back({"invocation": INV}, INV))
        self.assertFalse(steps.handed_back({"invocation": INV2}, INV) or steps.handed_back({}, INV))
        for run, good in (({}, True), ({"end": pr.pf.EXIT_STOPPED}, True), ({"end": pr.pf.EXIT_FAULT}, False), ({"confirmed": None}, False), ({"invocation": INV}, False)):
            pr.pf.write_json_atomic(pr.pf.EVERYDAY_RUN, dict({"invocation": INV2, "end": pr.pf.EXIT_YIELD, "confirmed": True}, **run))
            self.assertEqual(steps.handed_back({"invocation": INV2}, INV), good, run)

    def test_the_approved_settings(self):
        """everyday.json is what the product makes of the calibration on prox; its policy hash is computed here without the product."""
        want, policy = steps.everyday()
        cfg = pr.pf.everyday(dict(pr.pf.DEFAULTS, levels=[[1, 1188], [2, 4017]], ec_auto_rpm=1910, qualified_kernel=want["qualified_kernel"],
                                  qualified_srcversion="75382D657E888C1546A3278", qualified_fan_control=2))
        self.assertIs(cfg["auto_return"], True)
        cfg = pr.pf.validate(dict(cfg, auto_return=False))  # this session does without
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
        self.record(at=dict(dict.fromkeys(steps.LONGEST, self.clock()), energy=None))
        self.stops(steps.sound, False, why="not read")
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

    def test_a_load_runs_once(self):
        for n in steps.ORDER[:steps.ORDER.index("load-4")]:
            self.verdict(n)
        self.verdict("load-4", "INCOMPLETE")  # not started
        self.assertTrue(self.may("load-4"))
        self.verdict("load-4", "INCOMPLETE", tried=True)
        self.verdict("review")
        self.assertFalse(self.may("load-4") or self.may("load-16"))
        self.assertTrue(self.may("close"))

    def test_what_passed_is_not_repeated(self):
        for n in steps.ORDER[:steps.ORDER.index("load-16")]:
            self.verdict(n, tried=n == "load-4")
        self.verdict("load-4", "INCOMPLETE")
        self.verdict("review")
        self.assertFalse(self.may("load-4") or self.may("baseline"))
        self.assertTrue(self.may("load-16"))

    def test_an_interrupted_review_is_a_stop(self):
        for n in steps.ORDER[:3]:
            self.verdict(n)
        self.verdict("review", None)
        pr.pf.write_json_atomic(pr.RUN + "/expected.json", {})
        self.assertEqual(self.everything(), {"abandon"})
        self.verdict("review")
        self.assertEqual(self.everything(), {"abandon"})

    def test_an_unfinished_review_puts_its_reasons_back(self):
        pr.pf.set_inhibit("a 1")
        pr.pf.set_inhibit("a 2")
        steps.D = self.d
        steps.claim_inhibit(["a 2", "a 1"])
        self.assertEqual(steps.reasons(), [])
        pr.pf.set_inhibit("new")
        real = pr.pf.write_sync

        def only_one(path, text):  # the whole history cannot be written, a single line could
            if text.count("\n") > 1:
                raise OSError("no space")
            real(path, text)
        with mock.patch.object(pr.pf, "write_sync", only_one):
            self.stops(steps.reinstate, self.d, kind=OSError)
        self.assertEqual((steps.reasons(), os.path.exists(pr.pf.INHIBIT + steps.CLAIMED)), (["new"], True))  # nothing in force is lost, nor its source
        for k in range(10):
            pr.pf.set_inhibit(f"later {k}")
        now = steps.reasons()
        steps.reinstate(self.d)
        self.assertEqual((steps.reasons(), os.path.exists(pr.pf.INHIBIT + steps.CLAIMED)), ([*now, "a 2", "a 1"], False))  # more than set_inhibit() keeps
        steps.reinstate(self.d)
        self.assertEqual(len(steps.reasons()), len(now) + 2)

    def unlocked(self, reason):
        """What a protecting process does that has waited 1 s for the lock in vain."""
        with mock.patch.object(pr.pf, "file_lock", lambda *a: contextlib.nullcontext(False)):
            self.assertTrue(pr.pf.set_inhibit(reason))

    def test_a_reason_written_without_the_lock_is_not_lost(self):
        steps.D = self.d
        pr.pf.set_inhibit("a")
        steps.claim_inhibit(["a"])
        pr.pf.set_inhibit("b")
        real = pr.pf.write_sync

        def slow(path, text):
            if path == pr.pf.INHIBIT:  # the replacement is held up, and meanwhile comes a new emergency
                with mock.patch.object(pr.pf, "write_sync", real):
                    self.unlocked("c")
            real(path, text)
        with mock.patch.object(pr.pf, "write_sync", slow):
            steps.reinstate(self.d)
        self.assertEqual((sorted(steps.reasons()), len(pr.pf.inhibits())), (["a", "b", "c"], 2))
        self.assertTrue(pr.inhibited().endswith(" c"))  # a change for the restoration and the retirement as well
        steps.reinstate(self.d)  # the next one takes it in
        self.assertEqual((sorted(line.split(" ", 1)[1] for line in steps.rd(pr.pf.INHIBIT).splitlines()), pr.pf.inhibits()), (["a", "b", "c"], [pr.pf.INHIBIT]))
        # a review takes it only if it was read
        self.unlocked("d")
        self.stops(steps.claim_inhibit, [r for r in steps.reasons() if r != "d"], why="added during the review")
        self.assertIn("d", steps.reasons())
        found = steps.reasons()
        rename = os.rename

        def late(a, b):  # written before the inhibit is taken away, so no inhibit of its own
            self.unlocked("e")
            rename(a, b)
        with mock.patch.object(os, "rename", late):
            self.stops(steps.claim_inhibit, found, why="added during the review")
        self.assertEqual((sorted(steps.reasons()), os.path.exists(pr.pf.INHIBIT)), (["a", "b", "c", "d", "e"], True))
        steps.claim_inhibit(steps.reasons())
        self.assertIsNone(pr.inhibited())

    def test_a_writer_that_was_held_up_undoes_no_reinstatement(self):
        """Review 43, 366: it has published its reason; the reinstatement takes that in before the writer goes on."""
        steps.D = self.d
        pr.pf.set_inhibit("a")
        steps.claim_inhibit(["a"])
        pr.pf.set_inhibit("b")
        real = pr.pf.write_sync

        def published(path, text):
            real(path, text)
            if ".late-" in path:
                steps.reinstate(self.d)
        with mock.patch.object(pr.pf, "write_sync", published):
            self.unlocked("c")
        self.assertEqual((sorted(steps.reasons()), pr.pf.inhibits()), (["a", "b", "c"], [pr.pf.INHIBIT]))

    def test_gathering_looks_once_and_removes_only_what_it_read(self):
        pr.pf.set_inhibit("a")
        self.unlocked("b")
        both, real = pr.pf.inhibits(), pr.pf.read
        self.unlocked("c")
        with mock.patch.object(pr.pf, "inhibits", mock.Mock(side_effect=[both, pr.pf.inhibits()])):  # it comes after the first look
            steps.gather()
        self.assertEqual((sorted(steps.reasons()), len(pr.pf.inhibits())), (["a", "b", "c"], 2))

        def bad(path):
            if ".late-" in path:
                raise OSError("unreadable")
            return real(path)
        with mock.patch.object(pr.pf, "read", bad):
            self.stops(steps.gather, kind=OSError)
        with mock.patch.object(os, "listdir", mock.Mock(side_effect=OSError("no"))):
            self.stops(steps.gather, kind=OSError)
        self.assertEqual((sorted(steps.reasons()), len(pr.pf.inhibits())), (["a", "b", "c"], 2))

    def test_an_interrupted_claim_and_a_reason_beside_it(self):
        steps.D = self.d
        pr.pf.set_inhibit("a")
        self.record()
        rename = os.rename

        def killed(a, b):
            self.unlocked("b")
            rename(a, b)
            raise KeyboardInterrupt
        with mock.patch.object(os, "rename", killed), self.assertRaises(KeyboardInterrupt):
            steps.claim_inhibit(["a"])
        self.assertFalse(os.path.exists(pr.pf.INHIBIT))
        self.assertEqual((pr.pf.blocked(), steps.reasons()), (True, ["b"]))
        self.stops(steps.sound, False, why="inhibited")
        steps.reinstate(self.d)
        self.assertEqual(sorted(steps.reasons()), ["a", "b"])

    def test_an_inhibit_without_a_reason_blocks_as_well(self):
        steps.D = self.d
        self.record()
        with open(pr.pf.INHIBIT, "w"):
            pass
        self.assertEqual((pr.inhibited().split(" ", 1)[-1], steps.reasons()), ("no reason given (inhibit)", ["no reason given (inhibit)"]))
        self.stops(steps.sound, False, why="inhibited")
        self.stops(steps.expect, "x", [], ["a"], why="not exactly the expected ones")

    def test_an_empty_file_is_not_lost_among_reasons(self):
        """Review 44, 372: beside an expected one, whichever of the two is empty; also the empty file that a full disk leaves."""
        steps.D = self.d
        self.record()
        for empty, full, name in ((".late-1-1", "", "inhibit.late-1-1"), ("", ".late-1-1", "inhibit")):
            with self.subTest(empty):
                with open(pr.pf.INHIBIT + empty, "w") as f:
                    f.write(" \n")
                with open(pr.pf.INHIBIT + full, "w") as f:
                    f.write("2026-01-01T00:00:00Z a\n")
                both = ["a", f"no reason given ({name})"]
                self.assertEqual(sorted(steps.reasons()), both)
                self.stops(steps.expect, "x", ["a"], why="not exactly the expected ones")
                steps.gather()
                self.assertEqual((sorted(steps.reasons()), pr.pf.inhibits()), (both, [pr.pf.INHIBIT]))
                steps.gather()
                self.assertEqual(sorted(steps.reasons()), both)
                self.stops(steps.expect, "x", ["a"], why="not exactly the expected ones")
                os.remove(pr.pf.INHIBIT)

    def test_a_file_of_the_last_resort_stays_for_the_operator(self):
        """Review 44, 366: it may be half written; no review takes it."""
        steps.D = self.d
        pr.pf.set_inhibit("a")
        raw = pr.pf.INHIBIT + ".raw-1-1"
        with open(raw, "w") as f:
            f.write("2026-01-01T00:00:00Z b")
        steps.gather()
        self.assertEqual((sorted(steps.reasons()), pr.pf.inhibits()), (["a", "b"], [pr.pf.INHIBIT, raw]))
        self.stops(steps.claim_inhibit, ["a"], why="added during the review")
        self.assertEqual((sorted(steps.reasons()), pr.pf.inhibits()), (["a", "b"], [pr.pf.INHIBIT, raw]))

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
            steps.ended()
            self.assertEqual((len(made), pr.rj(d + "/verdict.json")["verdict"]), (2, "PASS"))

    def test_a_restoration_ended_from_outside_is_undone_first(self):
        did = []
        pr.pf.write_sync(pr.RUN + "/evidence", self.e)
        self.verdict("restore", None)
        phase = lambda **k: pr.pf.write_json_atomic(steps.PHASE(), dict({"session": self.e, "invocation": INV}, **k))
        with mock.patch.object(pr, "Crew", FakeCrew), mock.patch.object(pr, "rollback", lambda c, why: did.append("caps") or True), \
                mock.patch.object(steps, "recover_control", lambda *a: did.append("control") or "ended"), mock.patch.dict(os.environ, INVOCATION_ID=INV):
            phase()
            steps.ended()
            self.assertEqual((did, os.path.exists(steps.PHASE())), (["caps", "control"], False))
            steps.ended()
            self.assertEqual(len(did), 2)
            for k in ({"session": "another"}, {"invocation": INV2}):  # not this step's: it stays, and `on` refuses
                phase(**k)
                steps.ended()
                self.assertEqual((len(did), os.path.exists(steps.PHASE())), (2, True))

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
            m = mock.patch.object(steps, "quiet_aborts", lambda *a: False)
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

    def test_what_happens_before_the_last_check(self):
        """Both limits are back and exact; in the 4 s after it the fan slows down, or a trip comes and is over again. The mode is still `moving`."""
        def slow():
            self.live(rpm=3000 if fixture.limits(self.root) == [65, 175] else 5600)

        def tripped():
            self.live()
            if fixture.limits(self.root) == [65, 175] and not os.path.exists(pr.RUN + "/tripped"):
                self.assertEqual(pr.power_mode()[0], "moving")
                pr.note("tripped", "x")
        for each, why in ((slow, "full speed"), (tripped, "tripped meanwhile")):
            with self.subTest(why):
                self.setUp()
                self.each = each
                self.stops(steps.Raise().go, "r.json", why=why)
                self.assertEqual((fixture.limits(self.root), self.owed()), ([30, 30], ["power"]))

    def test_exact_stock_or_stop(self):
        self.stops(steps.stock_exact, "r.json", why="not stock")
        self.assertIsNone(self.got(steps.Raise().go, "r.json"))
        steps.stock_exact("r.json")
        self.assertEqual(pr.rj(self.d + "/r.json")["msr_0x610"], steps.STOCK_MSR)


if __name__ == "__main__":
    unittest.main()
