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
        self.dir, self.units, self.jobs, self.answers = tmp.name, [], [], True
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
        elif args[0] == "list-jobs":
            out = "".join(f"7 {u} start waiting\n" for u in self.jobs)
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
