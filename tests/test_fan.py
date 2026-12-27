"""Offline tests for bin/fan. Nothing here touches hardware, systemd or /etc.
Run: python3 -m unittest tests/test_fan.py -v"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
_loader = importlib.machinery.SourceFileLoader("fan_cli", os.path.join(HERE, "..", "bin", "fan"))
fan = importlib.util.module_from_spec(importlib.util.spec_from_loader("fan_cli", _loader))
_loader.exec_module(fan)
pf = fan.pf

CONFIG = {"levels": [[1, 1188], [2, 4017]], "ec_auto_rpm": 1910, "guard_max_w": 35}


class FakeHw:
    ovr = True

    def temp(self):
        return 48.0

    def rpm(self):
        return 5600

    def get_ovr(self):
        return self.ovr

    def energy(self):
        raise OSError("no counter")

    def p(self, rel):
        return "/nonexistent" + rel


class FanTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        saved = (pf.CONF, pf.systemctl, pf.pid_alive, pf.STATE_DIR, pf.RUN_DIR)

        def restore():
            pf.CONF, pf.systemctl, pf.pid_alive = saved[:3]
            pf.set_paths(*saved[3:])
        self.addCleanup(restore)
        self.dir, self.units, self.jobs, self.answers, self.state, self.boot = tmp.name, [], [], True, "active", "inactive"
        pf.CONF = os.path.join(self.dir, "prox-fan.json")
        pf.set_paths(self.dir + "/state", self.dir + "/run")
        os.mkdir(self.dir + "/state")
        os.mkdir(self.dir + "/run")
        pf.pid_alive = lambda pid: True
        pf.systemctl = self.systemctl
        with open(pf.CONF, "w") as f:
            json.dump(CONFIG, f)

    def systemctl(self, *args, **_kw):
        if not self.answers:
            return None
        if args[0] == "show":
            out = "INV\n"
        elif args[0] == "is-active":
            out = (self.boot if args[1] == "prox-fan-boot.service" else self.state) + "\n"
        elif args[0] == "list-jobs":
            out = "".join(f"7 {u} start waiting\n" for u in self.jobs)
        elif args[-1] == "s14-*":
            out = "".join(f"{u} loaded active running x\n" for u in self.units if u.startswith("s14-"))
        else:
            out = "".join(f"{u} loaded active running x\n" for u in self.units)
        return subprocess.CompletedProcess(args, 0, out, "")

    def config(self):
        with open(pf.CONF) as f:
            return json.load(f)

    def run_fan(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = fan.main(["fan", *args])
        self.assertEqual([n for n in os.listdir(self.dir) if n.startswith("prox-fan.json.")], [])  # no leftovers
        return rc, out.getvalue()

    def status(self, hw=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(fan.status(hw or FakeHw()), 0)
        return out.getvalue()

    def refused(self, text, *args):
        rc, out = self.run_fan(*args)
        self.assertEqual(rc, 1, out)
        self.assertIn(text, out)
        self.assertEqual(self.config(), CONFIG)

    def test_set_changes_only_that_key(self):
        rc, out = self.run_fan("set", "ema_tau_s", "15")
        self.assertEqual(rc, 0, out)
        self.assertIn("ema_tau_s: 10.0 -> 15", out)
        self.assertEqual(self.config(), dict(CONFIG, ema_tau_s=15))

    def test_set_curve(self):
        rc, out = self.run_fan("set", "curve", "45:1200", "60:2500", "85:4000")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.config(), dict(CONFIG, curve=[[45, 1200], [60, 2500], [85, 4000]]))

    def test_set_without_a_config_file(self):
        os.remove(pf.CONF)
        self.assertEqual(self.run_fan("set", "modulation", "step")[0], 0)
        self.assertEqual(self.config(), {"modulation": "step"})

    def test_bad_values_change_nothing(self):
        self.refused("must be a number in", "set", "ema_tau_s", "9999")
        self.refused("must be a number in", "set", "ema_tau_s", "NaN")
        self.refused("needs a number", "set", "ema_tau_s", "fast")
        self.refused("takes one value", "set", "ema_tau_s", "1", "2")
        self.refused("modulation must be", "set", "modulation", "loud")
        self.refused("TEMP:RPM", "set", "curve", "45-1200", "60-2000")
        self.refused("pairs", "set", "curve", "45:1200:3", "60:2000")
        self.refused("must not fall", "set", "curve", "45:2000", "60:1200")
        self.refused("within the calibrated levels", "set", "curve", "45:1200", "85:9000")

    def test_safety_calibration_and_unknown_keys_refused(self):
        for key in ("hot_c", "crit_c", "guard_abort_c", "guard_max_w", "require_guard", "levels", "thermal_high_c"):
            if key not in pf.DEFAULTS:
                continue  # revision 10 has no thermal_high_c
            self.refused("not changed from here", "set", key, "80")
        self.refused("no setting called", "set", "colour", "1")

    def test_refused_while_running_or_unknown(self):
        self.units = ["prox-fan-guard.service"]
        self.refused("running: prox-fan-guard.service", "set", "ema_tau_s", "15")
        self.units, self.jobs = [], ["prox-fan.service"]
        self.refused("prox-fan.service (queued)", "set", "ema_tau_s", "15")
        self.answers = False
        self.refused("systemd did not answer", "set", "ema_tau_s", "15")

    def test_a_queued_start_becoming_active_is_seen(self):
        self.jobs, call = ["prox-fan.service"], self.systemctl

        def moves(*args, **kw):  # the job turns into an active unit right after systemd's first answer
            r = call(*args, **kw)
            self.units, self.jobs = ["prox-fan.service"], []
            return r
        pf.systemctl = moves
        self.assertTrue(fan.running())
        self.jobs, self.units = ["prox-fan.service"], []
        self.refused("running: prox-fan.service", "set", "ema_tau_s", "15")

    def test_a_unit_starting_during_the_change_stops_it(self):
        real = pf.write_json_atomic

        def start_then_write(path, obj):
            self.units = ["prox-fan.service"]
            real(path, obj)
        pf.write_json_atomic = start_then_write
        self.addCleanup(setattr, pf, "write_json_atomic", real)
        self.refused("running: prox-fan.service", "set", "ema_tau_s", "15")

    @unittest.skipIf(os.name == "nt", "flock is POSIX only")
    def test_second_change_waits_then_refuses(self):
        with pf.file_lock(pf.RUN_DIR + "/config.lock", 0, True, "test"):
            self.refused("config lock busy", "set", "ema_tau_s", "15")

    def test_unusable_config_is_never_overwritten(self):
        with open(pf.CONF, "w") as f:
            f.write("{broken")
        self.assertEqual(self.run_fan("set", "ema_tau_s", "15")[0], 1)
        with open(pf.CONF) as f:
            self.assertEqual(f.read(), "{broken")
        self.assertIn("CONFIG UNUSABLE", self.status())

    def test_status_stopped_and_blocked(self):
        with open(pf.INHIBIT, "w") as f:
            f.write("2026-12-24T02:32:01+00:00 abort: one\n2026-12-24T02:26:34+00:00 abort: two\n")
        out = self.status()
        for text in ("48 C", "5600 RPM", "off; the BIOS override holds", "Guard        off", "CPU power    unreadable",
                     "45:1200 60:2000", "BLOCKED", "abort: one", "abort: two"):
            self.assertIn(text, out)

    def test_status_running(self):
        self.units = ["prox-fan.service", "prox-fan-guard.service"]
        rec = {"invocation": "INV", "pid": 1, "mono": time.monotonic()}
        pf.write_json_atomic(pf.STATUS, dict(rec, mode="curve", valid=True, target_rpm=2100))
        pf.write_json_atomic(pf.GUARD_STATUS, dict(rec, healthy=True, emergency=None))
        out = self.status()
        self.assertIn("on, target 2100 RPM", out)
        self.assertIn("on, healthy", out)
        self.assertNotIn("BLOCKED", out)
        pf.write_json_atomic(pf.GUARD_STATUS, dict(rec, healthy=False, emergency="guard: 90C"))
        self.assertIn("EMERGENCY: guard: 90C", self.status())
        pf.write_json_atomic(pf.STATUS, dict(rec, mode="curve", valid=False, target_rpm=2100))
        self.assertIn("NOT valid", self.status())

    def test_status_during_calibration(self):
        self.units = ["prox-fan-calibrate.service"]
        out = self.status()
        self.assertIn("prox-fan-calibrate.service is running a fan test", out)
        self.assertNotIn("BIOS", out)

    def test_status_age_is_judged_after_the_systemd_calls(self):
        self.units = ["prox-fan.service"]
        pf.write_json_atomic(pf.STATUS, {"invocation": "INV", "pid": 1, "mono": 100.0, "mode": "curve", "valid": True})
        now, real, call = [100.0], time.monotonic, self.systemctl

        def slow(*args, **kw):
            now[0] += 0.8  # four calls: 3.2 s old at the end, still fresh before the last one
            return call(*args, **kw)
        pf.systemctl = slow
        time.monotonic = lambda: now[0]
        self.addCleanup(setattr, time, "monotonic", real)
        self.assertIn("STALE", self.status())

    def test_zero_energy_range_is_unreadable(self):
        hw = FakeHw()
        hw.energy = lambda: (5, 0)
        self.assertIn("CPU power    unreadable", self.status(hw))

    def test_status_does_not_trust_old_or_foreign_records(self):
        self.units = ["prox-fan.service", "prox-fan-guard.service"]
        now = time.monotonic()
        pf.write_json_atomic(pf.STATUS, {"invocation": "INV", "pid": 1, "mono": now - 60, "mode": "curve"})
        pf.write_json_atomic(pf.GUARD_STATUS, {"invocation": "OTHER", "pid": 1, "mono": now, "healthy": True})
        self.assertEqual(self.status().count("STALE"), 2)
        self.answers = False
        self.assertEqual(self.status().count("systemd did not answer"), 2)

    def test_status_survives_unreadable_hardware(self):
        class Broken(FakeHw):
            def temp(self):
                raise RuntimeError("gone")
            rpm = get_ovr = temp
        out = self.status(Broken())
        self.assertIn("CPU temp     unreadable", out)
        self.assertIn("BIOS override unreadable", out)

    def switch(self, **over):
        """Fakes for `fan on` and `fan off`; returns the calls made."""
        calls, real = [], self.systemctl

        def systemctl(*args, **kw):
            if args[0] in ("start", "stop", "reset-failed"):
                calls.append(args[:2])
                rc = over.get("start_rc", 0) if args[0] == "start" else over.get("stop_rc", 0)
                if args[0] == "start" and rc == 0:
                    self.units.append(args[1])
                return subprocess.CompletedProcess(args, rc, "", "")
            return real(*args, **kw)

        def act(name, rc=0):
            def f(hw):
                calls.append((name,))
                if isinstance(rc, Exception):
                    raise rc
                return rc
            return f
        now = [0.0]
        fakes = dict(systemctl=systemctl, guard_healthy=lambda inv=None: over.get("healthy", True), healthy_guard=lambda inv=None: {} if over.get("healthy", True) else None, _resume=act("resume", over.get("resume", 0)),
                     _guard_disarm=act("disarm", over.get("disarm", 0)), recover=act("recover", over.get("recover", True)),
                     qualify=lambda *a: over.get("why", []), identity=lambda hw: {}, load_ok=lambda: over.get("load_ok", 0),
                     writers_quiet=lambda: over.get("quiet", True), clock=lambda: now[0],
                     sleep=lambda s: now.__setitem__(0, now[0] + s), Hw=over.get("hw", FakeHw))
        for k, v in fakes.items():
            self.addCleanup(setattr, pf, k, getattr(pf, k))
            setattr(pf, k, v)
        return calls

    def test_on_sets_the_everyday_configuration_starts_the_guard_then_the_curve(self):
        calls = self.switch()
        rc, out = self.run_fan("on")
        self.assertEqual(rc, 0, out)
        self.assertEqual(calls, [("reset-failed", "prox-fan-guard.service"), ("start", "prox-fan-guard.service"), ("resume",)])
        saved = pf.load_config(pf.CONF)
        self.assertEqual(saved, pf.everyday(saved))
        self.assertEqual((saved["heat_yields"], saved["guard_max_w"], saved["curve"], saved["levels"]),
                         (True, None, [[55, 1500], [65, 2000], [77, 3650], [80, 4017]], CONFIG["levels"]))
        self.assertIs(saved["auto_return"], True)
        rc, out = self.run_fan("set", "ema_tau_s", "15")  # refused while the guard runs, and afterwards as not qualified
        self.assertIn("running", out)
        self.units = []
        rc, out = self.run_fan("set", "ema_tau_s", "15")
        self.assertEqual((rc, pf.load_config(pf.CONF)), (1, saved), out)
        self.assertIn("qualified everyday settings", out)

    def test_the_operators_own_curve(self):
        for bad, why in ((("60:2000", "90:4017"), "must not be slower"), (("45:3000", "60:5000"), "calibrated levels"), (("45",), "curve must be")):
            self.refused(why, "curve", *bad)
        self.units = ["prox-fan-guard.service"]
        self.refused("running", "curve", "45:2500", "65:4017")
        self.units = []
        rc, out = self.run_fan("curve", "45:2500", "65:4017")
        self.assertEqual(rc, 0, out)
        saved = pf.load_config(pf.CONF)
        self.assertEqual((saved, saved["curve"], saved["heat_yields"]), (pf.everyday(saved), [[45, 2500], [65, 4017]], True))
        calls = self.switch()
        self.assertEqual(self.run_fan("on")[0], 0)
        self.assertEqual((calls[-1], pf.load_config(pf.CONF)), (("resume",), saved))  # kept by every later start
        self.assertEqual(self.run_fan("curve")[0], 2)
        self.units = []
        for arg, value in (("off", False), ("on", True)):
            self.assertEqual(self.run_fan("return", arg)[0], 0)
            self.assertEqual(pf.load_config(pf.CONF), dict(saved, auto_return=value))
        self.assertEqual(self.run_fan("return", "maybe")[0], 2)

    def test_always(self):
        """Its watcher and its start at boot are no reason that settings cannot change, and `fan on` starts the watcher first."""
        self.units, self.jobs = ["prox-fan-watch.service", "prox-fan-boot.service"], ["prox-fan-boot.service"]
        self.assertEqual(self.run_fan("boot")[0], 1)  # not without the setting
        self.assertEqual(self.run_fan("always", "on")[0], 0)
        saved = pf.load_config(pf.CONF)
        self.assertEqual((saved["always"], saved["auto_return"], saved), (True, True, pf.everyday(saved)))
        self.assertEqual((self.run_fan("always", "x")[0], self.run_fan("return", "on")[0], pf.load_config(pf.CONF)), (2, 0, saved))
        self.assertIn("NOT reporting", self.status())
        self.units, self.jobs, there = [], [], []
        self.addCleanup(setattr, pf, "watcher_ready", pf.watcher_ready)
        pf.watcher_ready = lambda *a: bool(there)
        calls = self.switch()
        rc, out = self.run_fan("on")
        self.assertEqual((rc, calls), (1, [("start", "prox-fan-watch.service")]), out)
        self.assertIn("the permanent watcher is not ready", out)
        there.append(1)
        self.units, seen = ["prox-fan-watch.service"], []
        pf.watcher_ready = lambda *a: seen.append(1) or "prox-fan-guard.service" not in self.units or len(seen) > 9  # busy with the new guard for a while
        calls.clear()
        self.assertEqual(self.run_fan("on")[0], 0)
        self.assertEqual(calls, [("reset-failed", "prox-fan-guard.service"), ("start", "prox-fan-guard.service"), ("start", "prox-fan-watch.service"), ("resume",)])
        self.assertGreater(len(seen), 9)
        pf.watcher_ready = lambda g=None: g is None  # it has not judged since this guard is well: the start waits for that (444), but not for a guard that is not healthy any more
        for g, rc in (({}, 1), (None, 0)):
            self.units, pf.healthy_guard = ["prox-fan-watch.service", "prox-fan-guard.service"], lambda inv=None: g
            calls.clear()
            self.assertEqual((self.run_fan("on")[0], ("resume",) in calls), (rc, rc == 0))
        for took, rc in ((50, 1), (44, 0)):  # review 64, 448: it is lost between the two waits, and its new start counts towards the 45 s of the second
            with self.subTest(took=took):
                self.units, calls, up, limit = ["prox-fan-watch.service", "prox-fan-guard.service"], self.switch(), [], []
                answer = pf.systemctl

                def slow(*args, **kw):
                    if args == ("start", "prox-fan-watch.service"):
                        limit.append(kw["timeout"])
                        up.append(pf.sleep(took))
                    return answer(*args, **kw)
                pf.systemctl, pf.watcher_ready = slow, lambda g=None: g is None or bool(up)
                self.assertEqual((self.run_fan("on")[0], ("resume",) in calls, limit), (rc, rc == 0, [45]))
        for ask, first in ((5, 40), (45, None)):  # review 65, 448: nothing is asked for, or started, once the 45 s are over
            with self.subTest(ask=ask):
                calls, left, t, slept, real = self.switch(), [], pf.clock(), [], pf.sleep
                pf.sleep = lambda s: slept.append(s) or real(s)

                def never(end):
                    s = end - pf.clock()
                    left.append(s)
                    pf.sleep(min(ask, s))
                    return False
                with mock.patch.object(pf, "systemctl", lambda *a, **kw: calls.append(kw["timeout"]) or subprocess.CompletedProcess(a, 0, "", "")), self.assertRaisesRegex(ValueError, "not ready"):
                    fan.ready(never, "x.service", "x", again=True)
                self.assertEqual((pf.clock() - t, calls), (45, [first] if first else []))
                self.assertGreater(min(left + slept), 0)
        for slow, held, asked in (("manager", 0, [3]), ("guard", 0, [3, "guard"]), (None, 0, [3, "guard", "watcher"]),  # review 66: nor are the records read any more
                                  ("manager", 2, [1]), (None, 2, [1, "guard", "watcher"]), (None, 3, [])):  # review 67: `held` up after the time was looked at
            with self.subTest(slow=slow, held=held):
                self.switch()
                did, end, took = [], pf.clock() + 3, lambda who, s: slow == who and pf.sleep(s)
                pf.sleep(held)
                with mock.patch.multiple(pf, unit_invocation=lambda u, s: did.append(s) or took("manager", s) or "INV", healthy_guard=lambda inv: did.append("guard") or took("guard", 3) or {},
                                         watcher_ready=lambda g: did.append("watcher") or True):
                    self.assertEqual((fan.watched(end), did), (asked[-1:] == ["watcher"], asked))
        pf.watcher_ready = lambda *a: bool(there)
        self.units = ["prox-fan-watch.service"]
        self.switch(start_rc=1)
        there.clear()
        self.assertIn("the permanent watcher did not start", self.run_fan("on")[1])
        there.append(1)
        for units, owner, over, why in ((["s14-keeper.service"], "released", {}, "a supervised session"), ([], "held", {"recover": False}, "could not be given back")):  # reviews 46, 399 and 401
            with self.subTest(why):
                self.units, calls = list(units), self.switch(**over)
                pf.set_owner(owner, "test")
                self.assertIn(why, self.run_fan("on")[1])
                self.assertEqual(calls, [("recover",)] * (owner == "held"))
        self.units, calls = [], self.switch()
        self.assertEqual((self.run_fan("on")[0], calls[0], calls[-1]), (0, ("recover",), ("resume",)))

    @unittest.skipIf(os.name == "nt", "flock is POSIX only")
    def test_boot_waits_only_for_the_heat(self):
        self.assertEqual(self.run_fan("always", "on")[0], 0)
        self.addCleanup(setattr, pf, "watcher_ready", pf.watcher_ready)
        pf.watcher_ready = lambda *a: True
        calls, temps = self.switch(), [90, 80]

        def resume(hw):
            calls.append(("resume",))
            if temps:
                raise pf.NotYet(f"CPU at {temps.pop(0)}C; wait until it is under 65C")
            return 0
        pf._resume = resume
        rc, out = self.run_fan("boot")
        self.assertEqual((rc, calls.count(("resume",)), calls[-1], out.count("not yet: CPU at")), (0, 3, ("resume",), 2), out)  # the guard is on, and sees when it is cool
        self.assertTrue(120 <= pf.clock() < 135, pf.clock())  # a minute after each refusal
        for warm, rc, n in ((True, 0, 2), (False, 1, 1)):  # review 46, 398: as the controller itself says
            self.units, answers = [], [pf.EXIT_REFUSED, 0]
            calls = self.switch()
            pf._resume = lambda hw: calls.append(("resume",)) or answers.pop(0)
            pf.write_json_atomic(pf.EVERYDAY_RUN, {"reason": "the permanent watcher is not there, or still waits for something", "warm": warm})
            self.assertEqual((self.run_fan("boot")[0], calls.count(("resume",))), (rc, n))

        def off(calls):  # review 48, 404: from another shell, while it waits for the CPU to cool
            pf.write_json_atomic(fan.boot_off(), {"mono": pf.clock()})

        def no(calls):
            pf.write_json_atomic(pf.CONF, dict(pf.load_config(pf.CONF), always=False))
        for says, why in ((off, "`fan off` was asked for"), (no, "`fan always on` first")):
            self.units, calls = [], self.switch(resume=pf.NotYet("CPU at 90C"))
            wait = pf.sleep
            pf.sleep = lambda s: (wait(s), s == 60 and says(calls))
            rc, out = self.run_fan("boot")
            self.assertEqual((rc, calls.count(("resume",))), (1, 1), out)
            self.assertIn(why, out)
            pf.sleep = wait
            pf.remove(fan.boot_off())
        self.units = []
        self.assertEqual(self.run_fan("always", "on")[0], 0)
        self.switch()
        pf.write_json_atomic(fan.boot_off(), {"mono": pf.clock() - 1})  # an earlier one is no reason
        self.assertEqual(self.run_fan("boot")[0], 0)
        self.units = []
        calls = self.switch(why=["kernel"])
        self.assertEqual(self.run_fan("boot")[0], 1)
        self.assertEqual(calls, [])
        with open(pf.INHIBIT, "w") as f:
            f.write("T x\n")
        self.assertIn("blocked until reviewed", self.run_fan("boot")[1])

    def test_a_reason_beside_the_inhibit_blocks_as_well(self):
        with open(pf.INHIBIT + ".late-1-1", "w") as f:
            f.write("T alone\n")
        self.switch()
        self.assertIn("BLOCKED", self.status())
        self.assertIn("T alone", self.status())
        self.refused("blocked until reviewed", "on")
        os.remove(pf.INHIBIT + ".late-1-1")
        with open(pf.INHIBIT, "w"):
            pass
        self.assertIn("no reason given", self.status())
        self.refused("blocked until reviewed", "on")

    def test_on_guard_starts_no_curve(self):
        calls = self.switch()
        rc, out = self.run_fan("on", "guard")
        self.assertEqual((rc, calls), (0, [("reset-failed", "prox-fan-guard.service"), ("start", "prox-fan-guard.service")]), out)
        saved = pf.load_config(pf.CONF)
        self.assertEqual(saved, pf.everyday(saved))
        self.assertEqual(self.run_fan("on", "x")[0], 2)
        self.assertEqual(self.run_fan("on")[0], 0)
        self.assertEqual(calls[2:], [("resume",)])

    def test_on_again_after_heat_uses_the_running_guard(self):
        pf.write_json_atomic(pf.CONF, pf.everyday(pf.load_config(pf.CONF)))
        end = {"invocation": "INV", "end": 8, "reason": "critical 96C", "time": "T"}
        pf.write_json_atomic(pf.EVERYDAY_RUN, end)
        self.units = ["prox-fan-guard.service"]
        self.assertNotIn("since heat", self.status())  # its recovery was not confirmed
        pf.write_json_atomic(pf.EVERYDAY_RUN, dict(end, confirmed=True))
        self.assertIn("since heat at T UTC (critical 96C); `fan on`", self.status())
        calls = self.switch()
        self.assertEqual(self.run_fan("on")[0], 0)
        self.assertEqual(calls, [("resume",)])

    def test_on_refuses(self):
        with open(pf.INHIBIT, "w") as f:
            f.write("T x\n")
        calls = self.switch(resume=pf.Refuse("CPU at 70C; wait"))
        self.refused("blocked until reviewed", "on")
        os.remove(pf.INHIBIT)
        self.units = ["prox-fan-guard.service"]  # a guard with the test configuration
        self.refused("running: prox-fan-guard.service", "on")
        self.answers = False
        self.refused("systemd did not answer", "on")
        self.assertEqual(calls, [])
        self.answers, self.units = True, []
        rc, out = self.run_fan("on")
        self.assertEqual(rc, 1)
        self.assertIn("CPU at 70C; wait", out)

    def test_on_never_starts_the_curve_without_a_healthy_guard(self):
        for over in ({"start_rc": 1}, {"healthy": False}):
            with self.subTest(over):
                self.units = []
                calls = self.switch(**over)
                self.assertEqual(self.run_fan("on")[0], 1)
                self.assertNotIn(("resume",), calls)

    def test_a_guard_that_is_not_healthy_for_heat_is_waited_for(self):
        """Review 45, 382: the guard starts on a warm machine, so that it can see when that is cool. Review 46, 398: by its own record, and by nothing else."""
        class Hot(FakeHw):
            def temp(self):
                return 99.0
        real = pf.load_config
        self.addCleanup(setattr, pf, "load_config", real)
        pf.load_config = lambda path=None: real(pf.CONF)
        good = {"everyday": True, "policy": pf.policy(pf.everyday(real(pf.CONF))), "invocation": "INV", "pid": 1, "healthy": False, "emergency": None, "pending": False, "owes": {}, "full_since": 1.0, "full_at": 1.0, "rpm": 5600, "temp_c": 99.0}
        for bad in ({}, {"rpm": 3000}, {"emergency": "x"}, {"pending": True}, {"owes": {"heat": 1.0}}, {"owes": None}, {"full_since": None}, {"temp_c": 60.0}, {"temp_c": None}, {"invocation": "OTHER"}, {"mono": 1.0 - 1e6}, {"policy": "x"}, {"everyday": False}):
            with self.subTest(bad):
                self.units, calls = [], self.switch(hw=Hot, healthy=False)
                pf.write_json_atomic(pf.GUARD_STATUS, dict({"mono": time.monotonic()}, **good, **{}) | bad)
                with mock.patch.object(pf, "fresh", lambda g, now=None: g["mono"] > 0), self.assertRaises(pf.Refuse) as cm:
                    fan.turn_on(Hot())
                self.assertIs(isinstance(cm.exception, pf.NotYet), not bad)
                self.assertEqual(calls[-1], ("start", "prox-fan-guard.service"))

    @unittest.skipIf(os.name == "nt", "flock is POSIX only")
    def test_boot_does_not_wait_for_heat_that_something_else_goes_with(self):
        """Review 63, 448: a guard that is hot, and a reserve that is there or not."""
        self.assertEqual(self.run_fan("always", "on")[0], 0)
        for gone in (False, True):
            with self.subTest(gone=gone):
                self.units, calls, wait = [], self.switch(healthy=False), pf.sleep
                pf.write_json_atomic(pf.GUARD_STATUS, {"everyday": True, "policy": pf.policy(pf.load_config(pf.CONF)), "invocation": "INV", "pid": 1, "mono": 1.0, "healthy": False, "healthy_since": None, "cool": False,
                                                       "emergency": None, "pending": False, "owes": {}, "full_since": 1.0, "full_at": 1.0, "rpm": 5600, "temp_c": 99.0})

                def nap(s):
                    wait(s)
                    if s == 60:
                        pf.guard_healthy = lambda inv=None: True
                with mock.patch.multiple(pf, sleep=nap, fresh=lambda g, now=None: True, watcher_ready=lambda *a: True, timely=lambda g, at: at > -pf.math.inf,
                                         watcher_rests=lambda: (-pf.math.inf, -pf.math.inf) if gone else (pf.clock(), pf.clock())):
                    rc, out = self.run_fan("boot")
                self.assertEqual((rc, calls.count(("resume",)), "for the heat alone" in out, "permanent watcher" in out), (1, 0, False, True) if gone else (0, 1, True, False), out)

    def test_on_checks_everything_before_it_changes_anything(self):
        class Slow(FakeHw):
            def rpm(self):
                return 1900

        class Off(FakeHw):
            ovr = False
        for text, over in (("no calibration of this boot", {"why": ["no calibration of this boot"]}),
                           ("does not hold", {"hw": Slow}), ("does not hold", {"hw": Off})):
            with self.subTest(over):
                calls = self.switch(**over)
                self.refused(text, "on")  # the config is unchanged
                self.assertEqual(calls, [])

    def test_already_on_only_for_the_verified_everyday_curve(self):
        self.units = ["prox-fan.service", "prox-fan-guard.service"]
        calls = self.switch()
        self.refused("not as the verified everyday curve", "on")  # the test configuration runs
        everyday = pf.everyday(pf.load_config(pf.CONF))
        pf.write_json_atomic(pf.CONF, everyday)
        policy = pf.policy(pf.load_config(pf.CONF))

        def put(path=pf.STATUS, **kw):
            rec = {"mode": "curve", "valid": True, "policy": policy, "everyday": True, "ovr": False, "invocation": "INV", "pid": 1, "mono": time.monotonic()}
            pf.write_json_atomic(path, dict(rec, **kw))
        put(pf.GUARD_STATUS)
        put()
        rc, out = self.run_fan("on")
        self.assertEqual((rc, calls), (0, []), out)
        self.assertIn("already on", out)
        put(mode="boost", ovr=True)
        self.assertIn("rests at full speed after heat", self.run_fan("on")[1])
        for bad in ({"policy": "other"}, {"mode": "ending"}, {"mode": "verifying"}, {"mode": "boost"}, {"ovr": True}, {"mode": "recovering"}, {"valid": False}, {"mono": time.monotonic() - 9}):
            with self.subTest(bad):
                put(**bad)
                self.assertEqual(self.run_fan("on")[0], 1)
        put()
        self.jobs = ["prox-fan.service"]  # a stop is queued
        self.assertEqual(self.run_fan("on")[0], 1)
        self.jobs, self.state = [], "deactivating"
        self.assertEqual(self.run_fan("on")[0], 1)
        self.state = "active"
        put(pf.GUARD_STATUS, policy="other")
        self.assertEqual(self.run_fan("on")[0], 1)
        put(pf.GUARD_STATUS)
        self.assertEqual(self.run_fan("on")[0], 0)
        self.switch(healthy=False)
        self.assertEqual(self.run_fan("on")[0], 1)
        self.units, self.jobs = [], ["prox-fan.service"]
        self.assertEqual(self.run_fan("on")[0], 1)
        self.assertEqual(calls, [])

    def test_off_with_nothing_running_still_verifies_full_speed(self):
        calls = self.switch()
        rc, out = self.run_fan("off")
        self.assertEqual((rc, calls), (0, [("stop", "prox-fan-boot.service"), ("recover",)]), out)
        self.assertTrue(os.path.exists(fan.boot_off()))
        self.boot = "deactivating"  # it does not end: that is said, after everything else was done
        rc, out = self.run_fan("off")
        self.assertEqual((rc, calls[2:]), (1, [("stop", "prox-fan-boot.service"), ("recover",)]))
        self.assertIn("the start at boot did not end", out)
        self.boot = "inactive"
        for over in ({"recover": False}, {"quiet": False}):
            with self.subTest(over):
                self.switch(**over)
                rc, out = self.run_fan("off")
                self.assertEqual(rc, 1)
                self.assertIn("NOT verified", out)

    @unittest.skipIf(os.name == "nt", "flock is POSIX only")
    def test_on_and_off_exclude_each_other_from_the_first_look(self):
        calls = self.switch()
        with pf.admission():
            self.refused("another start or stop", "on")
            self.refused("another start or stop", "off")
        self.assertEqual(calls, [])

    def test_status_while_it_ends(self):
        self.units = ["prox-fan.service"]
        rec = {"mode": "ending", "reason": "critical 96C", "invocation": "INV", "pid": 1, "mono": time.monotonic() - 20}
        pf.write_json_atomic(pf.STATUS, rec)  # written once, 20 s ago
        self.assertIn("ending, going to full speed (critical 96C)", self.status())
        pf.pid_alive = lambda pid: False
        self.assertIn("STALE", self.status())
        for by, text in (("INV", "its stop hook checks"), ("OLD", "STALE")):  # review 34, 284: the recovery is over, the unit still deactivates
            pf.write_json_atomic(pf.STATUS, {"mode": "stopped", "by": by, "recovered": True})
            self.assertIn(text, self.status())

    def test_status_after_heat(self):
        self.units = ["prox-fan.service"]
        for mode, age, text in (("recovering", 20, "heat, going to full speed (critical 96C); it comes back"), ("boost", 1, "resting at full speed after heat (critical 96C)"), ("boost", 20, "STALE")):
            full = {"mode": mode, "reason": "critical 96C", "invocation": "INV", "pid": 1, "mono": time.monotonic() - age, "valid": True, "ovr": True, "rpm": 5600}
            pf.write_json_atomic(pf.STATUS, full)
            self.assertIn(text, self.status())
        pf.write_json_atomic(pf.STATUS, dict(full, mono=time.monotonic(), waits="it returned as often as is allowed", not_before=pf.clock() + 600))
        self.assertRegex(self.status(), r"it returned as often as is allowed: not before [0-9]+ \w+ [0-9]+:[0-9]+ UTC")
        for bad in ({"valid": False}, {"ovr": None}, {"ovr": False}, {"rpm": 3000}, {"rpm": None}):  # review 46, 381
            pf.write_json_atomic(pf.STATUS, dict(full, mono=time.monotonic(), **bad))
            self.assertIn("full speed is NOT verified", self.status())
            self.assertNotIn("resting at full speed", self.status())

    def test_a_guard_that_declines_leaves_the_curve_off(self):
        self.units = ["prox-fan-guard.service"]
        self.switch(disarm=pf.Refuse("the guard goes on"))
        rc, out = self.run_fan("off")
        self.assertEqual(rc, 1)
        self.assertIn("the curve is off, but the guard stays on", out)

    def test_a_start_that_yields_at_once_says_why(self):
        self.switch(resume=pf.EXIT_YIELD)
        pf.write_json_atomic(pf.EVERYDAY_RUN, {"reason": "critical 96C"})
        rc, out = self.run_fan("on")
        self.assertEqual(rc, 1)
        self.assertIn("off again, the fan at full speed: critical 96C", out)

    def test_off_stops_the_curve_then_the_guard(self):
        self.units = ["prox-fan.service", "prox-fan-guard.service"]
        calls = self.switch()
        rc, out = self.run_fan("off")
        self.assertEqual((rc, calls), (0, [("stop", "prox-fan-boot.service"), ("stop", "prox-fan.service"), ("disarm",)]), out)
        self.assertIn("full speed", out)

    def test_off_keeps_the_guard_when_the_curve_does_not_stop(self):
        self.units = ["prox-fan.service", "prox-fan-guard.service"]
        calls = self.switch(stop_rc=1)
        rc, out = self.run_fan("off")
        self.assertEqual((rc, calls), (1, [("stop", "prox-fan-boot.service"), ("stop", "prox-fan.service")]))
        self.assertIn("guard stays on", out)

    def test_settings_and_usage(self):
        rc, out = self.run_fan("settings")
        self.assertEqual(rc, 0, out)
        for key in fan.tunable():
            self.assertIn(key, out)
        self.assertEqual(self.run_fan("help")[0], 0)
        for args in (("bogus",), ("set", "ema_tau_s"), ("status", "x")):
            self.assertEqual(self.run_fan(*args)[0], 2)


if __name__ == "__main__":
    unittest.main()
