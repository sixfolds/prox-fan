"""Offline tests for prox-fan. Nothing here touches hardware or systemd.
Run: python3 -m unittest tests/test_prox_fan.py -v

Most tests drive a FakeHw whose fan follows what the firmware was told, records every hardware write (and,
where patched in, every systemctl call) in order, and can be told to fail or ignore any operation. A fake clock
replaces time. A few tests use the real Hw class against a fake sysfs tree."""
import contextlib
import errno
import importlib.machinery
import importlib.util
import json
import math
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
_loader = importlib.machinery.SourceFileLoader("prox_fan", os.path.join(HERE, "..", "bin", "prox-fan"))
_spec = importlib.util.spec_from_loader("prox_fan", _loader)
pf = importlib.util.module_from_spec(_spec)
_loader.exec_module(pf)
pf.log = lambda msg: None
PID_ALIVE = pf.pid_alive

KERNEL, SRCV, BOOT = "7.0.14-33-pve", "PATCHED123", "00000000-0000-4000-8000-000000000001"
IDENT = {"kernel": KERNEL, "srcversion": SRCV, "fan_control": 2, "boot_id": BOOT}
LEVELS = [[1, 1000], [2, 4000]]
WRITES = ("set_state", "set_manual", "set_auto", "set_ovr")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeHw:
    """Firmware model: FanCtrlOvrd Enabled -> 5600 RPM; manual -> state RPM; EC auto -> 1800 RPM.
    `fan` replaces the model (int or callable). `fail` maps an operation to the exception it raises.
    `freeze_after` makes state and auto writes return success but do nothing after that many state writes."""

    def __init__(self, ovr=False, cap="manual", temp=50.0):
        self.ovr, self.cap, self.temp_c = ovr, cap, temp
        self.mode, self.state, self.max_st = "auto", 2, 2
        self.state_rpm = {1: 1000, 2: 4000}
        self.ec_ignores_auto = self.ovr_sticky = self.rejects_state_in_auto = False
        self.freeze_after = None
        self.fan, self.fail, self.events = None, {}, []
        self.state_writes = 0

    def _op(self, name, *args):
        if name in WRITES:
            self.events.append((name,) + args)
        exc = self.fail.get(name)
        if exc is not None:
            raise exc

    def frozen(self):
        return self.freeze_after is not None and self.state_writes > self.freeze_after

    def model_rpm(self):
        if self.ovr:
            return 5600
        if self.mode == "manual":
            return self.state_rpm[self.state]
        return 1800

    def firmware_rpm(self):
        if self.fan is not None:
            return self.fan() if callable(self.fan) else self.fan
        return self.model_rpm()

    def capability(self):
        return self.cap

    def fan_control(self):
        return 2 if self.cap == "manual" else None

    def max_state(self):
        return self.max_st

    def temp(self):
        self._op("temp")
        return self.temp_c() if callable(self.temp_c) else self.temp_c

    def rpm(self):
        self._op("rpm")
        return self.firmware_rpm()

    looks = staticmethod(lambda what: None)  # while it looks for the file of a command

    def set_state(self, s, last=lambda: None):
        self.looks("state")
        last()
        self._op("set_state", s)
        if type(s) is not int or s not in (1, 2):
            raise ValueError(s)
        if self.rejects_state_in_auto and self.mode == "auto":
            raise OSError("EINVAL")
        self.state_writes += 1
        if not self.frozen():
            self.state = s

    def set_manual(self, last=lambda: None):
        self.looks("manual")
        last()
        self._op("set_manual")
        self.mode = "manual"

    def set_auto(self):
        self._op("set_auto")
        if not self.ec_ignores_auto and not self.frozen():
            self.mode = "auto"

    def get_ovr(self):
        self._op("get_ovr")
        return self.ovr

    def set_ovr(self, on):
        self._op("set_ovr", on)
        if not self.ovr_sticky:
            self.ovr = on

    def srcversion(self):
        return SRCV

    def boot_id(self):
        return BOOT

    def cap_power(self):
        self._op("cap_power")
        self.events.append(("cap_power",))
        return True

    def writes(self):
        return [e for e in self.events if e[0] in WRITES]


def cfg(**kw):
    c = dict(pf.DEFAULTS)
    c.update(levels=[list(l) for l in LEVELS], qualified_kernel=KERNEL, qualified_srcversion=SRCV,
             qualified_fan_control=2, ec_auto_rpm=1800, curve=[[40, 1000], [80, 4000]], require_guard=False)
    c.update(kw)
    return pf.validate(c)


def heavy():
    """session-r14/heavy-1hz.txt: 15 minutes of heavy ordinary work at stock power on 2026-12-26, package temperature by the seconds since its start, as it was recorded; the same with every
    11th reading missing; and with every 10th 0.9 s late."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "../session-r14/heavy-1hz.txt")) as f:
        rec = [(float(a), float(b)) for a, b in map(str.split, f)]
    return {"as recorded": rec, "missing": [(t, None if i % 11 == 5 else c) for i, (t, c) in enumerate(rec)], "late": [(t + 0.9 * (i % 10 == 4), c) for i, (t, c) in enumerate(rec)]}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        pf.set_paths(os.path.join(self.dir, "state"), os.path.join(self.dir, "run"))
        os.makedirs(pf.STATE_DIR)
        os.makedirs(pf.RUN_DIR)
        self.clock = Clock()
        pf.clock, pf.sleep = self.clock, self.clock.sleep
        self._saved_fns = pf.on_signals, pf.unit_invocation, pf.guard_down
        pf.guard_down = lambda: not os.path.exists(pf.GUARD_STATUS)
        pf._stop_asked.clear()
        pf._leased[0] = False
        pf.on_signals = lambda handler: None
        pf.unit_invocation = lambda unit, timeout=None: "GUARDINV" if "guard" in unit else "CTLINV"
        pf._BLIND[0] = -1e9
        pf.CapFallback.threaded = False
        # The passing probe and the calibration made from it (no probe time: calibrate itself needs a real probe)
        pf.write_json_atomic(pf.PROBE, dict(IDENT, ok=True, handback_ok=True, run="PROBERUN", ec_auto_rpm=1800))
        pf.write_json_atomic(pf.CALIB, dict(IDENT, ok=True, handback_ok=True, levels=LEVELS, ec_auto_rpm=1800,
                                            probe_run="PROBERUN"))
        self.hw = FakeHw()

    def tearDown(self):
        pf.set_paths()
        pf.clock, pf.sleep = time.monotonic, time.sleep
        pf.on_signals, pf.unit_invocation, pf.guard_down = self._saved_fns
        shutil.rmtree(self.dir, ignore_errors=True)

    def authorise(self, age=0):
        pf.remove(pf.OPEN)  # the end of an earlier one was confirmed
        pf.write_json_atomic(pf.RESUME_AUTH, {"wall": time.time() - age, "nonce": "n"})

    def ctl(self, ident=IDENT, **kw):
        return pf.Controller(self.hw, cfg(**kw), ident)

    def started(self, **kw):
        c = self.ctl(**kw)
        self.authorise()
        c.start()
        return c

    def tick(self, c, n=1):
        for _ in range(n):
            self.clock.t += 1
            c.step()

    def hold(self):
        pf.set_owner("held", "test")


class TestConfig(unittest.TestCase):
    def test_defaults_valid(self):
        pf.validate(dict(pf.DEFAULTS))

    def test_good_calibrated_config(self):
        self.assertEqual(cfg()["levels"], LEVELS)

    def test_rejects(self):
        bad = [
            dict(levels=[[0, 0], [2, 4000]]),             # state 0
            dict(levels=[[1, 1000], [2, 4000], [3, 5000]]),
            dict(levels=[[1.0, 1000], [2, 4000]]),        # non-integer state
            dict(levels=[[True, 1000], [2, 4000]]),
            dict(levels=[[1, 700], [2, 4000]]),           # under min_safe_rpm
            dict(levels=[[1, 3800], [2, 4000]]),          # too close
            dict(curve=[[40, 500], [80, 4000]]),          # curve below state 1
            dict(curve=[[40, 1000], [80, 4500]]),         # curve above state 2
            dict(curve=[[80, 1000], [40, 4000]]),
            dict(step_hyst_rpm=1500),                     # not under half the separation
            dict(calib_settle_s=20.5),
            dict(calib_settle_s=30, handback_s=90),       # does not fit the unit's 240 s
            dict(calib_abort_c=60),                       # not above calib_max_start_c
            dict(crit_c=88),                              # not above hot_c
            dict(tick_s=True),
            dict(tick_s=float("nan")),
            dict(ec_auto_rpm=100),
            dict(qualified_kernel=7),
            dict(qualified_fan_control=3),
            dict(qualified_fan_control=True),
            dict(require_guard=1),
            dict(modulation="pwm"),
        ]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                cfg(**kw)

    def test_load_config_rejects_unknown_key_and_non_object(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, "c.json")
            for body in ('{"tick": 1}', '{"full_rpm_min": 4000}', "[]"):
                with open(p, "w") as f:
                    f.write(body)
                with self.subTest(body=body), self.assertRaises(ValueError):
                    pf.load_config(p)
            with open(p, "w") as f:
                f.write("{}")
            self.assertIsNone(pf.load_config(p)["levels"])
        finally:
            shutil.rmtree(d)


class TestPure(unittest.TestCase):
    def test_interp(self):
        curve = [[40, 1000], [80, 4000]]
        self.assertEqual(pf.interp(curve, 20), 1000)
        self.assertEqual(pf.interp(curve, 60), 2500)
        self.assertEqual(pf.interp(curve, 99), 4000)

    def test_guard_temp(self):
        c = dict(pf.DEFAULTS)
        self.assertIsNone(pf.guard_reason_temp(c, 10, [(9, 70)], 10))
        self.assertIn("85", pf.guard_reason_temp(c, 10, [(10, 85)], 10))
        self.assertIn("unreadable", pf.guard_reason_temp(c, 10, [(5, 50)], 5))
        rising = [(t, 70 + 3.5 * t) for t in range(5)]  # 3.5 C/s reaching 84 C
        self.assertIn("rising", pf.guard_reason_temp(c, 4, rising, 4))

    def test_guard_rpm(self):
        c = dict(pf.DEFAULTS)
        self.assertIsNone(pf.guard_reason_rpm(c, 10, 1800, None, 10))
        self.assertIn("unreadable", pf.guard_reason_rpm(c, 10, None, None, 4))
        self.assertIsNone(pf.guard_reason_rpm(c, 10, 500, 7, 10))
        self.assertIn("500", pf.guard_reason_rpm(c, 12, 500, 7, 12))


class TestStart(Base):
    def test_qualification_refusals_take_no_control(self):
        cases = [
            ("no levels", lambda: pf.Controller(self.hw, cfg(levels=None, curve=pf.DEFAULTS["curve"]), IDENT)),
            ("kernel", lambda: self.ctl(ident=dict(IDENT, kernel="7.0.15-1-pve"))),
            ("driver", lambda: self.ctl(ident=dict(IDENT, srcversion="OTHER"))),
            ("command pair", lambda: self.ctl(ident=dict(IDENT, fan_control=1))),
            ("levels not calibrated", lambda: self.ctl(levels=[[1, 1100], [2, 4000]], curve=[[40, 1100], [80, 4000]])),
            ("baseline not calibrated", lambda: self.ctl(ec_auto_rpm=1700)),
        ]
        for name, make in cases:
            with self.subTest(name), self.assertRaises(pf.Refuse):
                make()
        calib, probe = pf.read_json(pf.CALIB), pf.read_json(pf.PROBE)
        for setup in (lambda: setattr(self.hw, "cap", "stock"), lambda: setattr(self.hw, "max_st", 3),
                      lambda: pf.write(pf.HB_FAILED, "x"), lambda: pf.remove(pf.CALIB),
                      lambda: pf.remove(pf.PROBE),
                      lambda: pf.write_json_atomic(pf.CALIB, dict(calib, boot_id="BOOT0")),
                      lambda: pf.write_json_atomic(pf.PROBE, dict(probe, run="OTHERRUN")),
                      lambda: pf.write_json_atomic(pf.PROBE, dict(probe, handback_ok=False))):
            self.hw = FakeHw()
            pf.remove(pf.HB_FAILED)
            pf.write_json_atomic(pf.CALIB, calib)
            pf.write_json_atomic(pf.PROBE, probe)
            setup()
            with self.assertRaises(pf.Refuse):
                self.ctl()
            self.assertEqual(self.hw.writes(), [])
        pf.remove(pf.HB_FAILED)

    def test_inhibit_appearing_before_the_transaction_refuses_without_writes(self):
        self.hw = FakeHw(ovr=True)
        c = self.ctl()
        self.authorise()
        self.hw.fan = lambda: (pf.set_inhibit("guard"), self.hw.model_rpm())[1]  # during the start's speed read
        with self.assertRaises(pf.Refuse):
            c.start()
        self.assertEqual(self.hw.writes(), [])

    def test_start_refusals_write_nothing(self):
        cases = [("hot", lambda: setattr(self.hw, "temp_c", 81.0), {}, 0),
                 ("slow fan", lambda: setattr(self.hw, "fan", 600), {}, 0),
                 ("inhibit", lambda: pf.set_inhibit("x"), {}, 0),
                 ("no authorisation", lambda: None, {}, None),
                 ("stale authorisation", lambda: None, {}, 120),
                 ("guard not healthy", lambda: None, {"require_guard": True}, 0)]
        for name, setup, kw, age in cases:
            with self.subTest(name):
                self.hw = FakeHw(ovr=True)
                pf.remove(pf.INHIBIT)
                pf.remove(pf.RESUME_AUTH)
                setup()
                if age is not None:
                    self.authorise(age)
                with self.assertRaises(pf.Refuse):
                    self.ctl(**kw).start()
                self.assertEqual(self.hw.writes(), [])
                self.assertIsNone(pf.owner_state())

    def test_start_disables_override_before_manual(self):
        self.hw = FakeHw(ovr=True)
        c = self.started()
        self.assertEqual(self.hw.writes(), [("set_ovr", False), ("set_manual",), ("set_state", 2)])
        self.assertEqual(pf.owner_state(), "held")
        self.assertFalse(os.path.exists(pf.RESUME_AUTH))  # consumed
        self.assertEqual(c.status()["nonce"], "n")

    def test_start_with_override_already_off(self):
        self.started()
        self.assertEqual(self.hw.writes(), [("set_manual",), ("set_state", 2)])

    def test_override_that_stays_on_is_a_fault_before_manual(self):
        self.hw = FakeHw(ovr=True)
        self.hw.ovr_sticky = True
        c = self.ctl()
        self.authorise()
        with self.assertRaises(pf.Fault):
            c.start()
        self.assertEqual(self.hw.writes(), [("set_ovr", False)])


class TestCurve(Base):
    def run_steady(self, temp, ticks, **kw):
        self.hw.temp_c = temp
        c = self.started(**kw)
        rpms = []
        for _ in range(ticks):
            self.tick(c)
            rpms.append(self.hw.firmware_rpm())
        return c, rpms

    def test_holds_top_until_verified_then_stays_top_for_small_drop(self):
        c, rpms = self.run_steady(79.5, 40)  # target 3962: a small drop
        self.assertTrue(c.verified)
        self.assertEqual(rpms, [4000] * 40)

    def test_verification_needs_consecutive_good_readings(self):
        n = {"i": 0}

        def fan():
            n["i"] += 1
            return 0 if n["i"] == 10 else self.hw.model_rpm()
        self.hw.fan = fan
        c = self.started()
        self.tick(c, 20)
        self.assertFalse(c.verified)
        self.tick(c, 6)
        self.assertTrue(c.verified)

    def test_startup_verification_needs_readings_without_gaps(self):
        c = self.ctl()
        self.authorise()
        c.start()
        self.tick(c, 12)
        self.clock.t += 4  # stalled: the next satisfactory reading comes 4 s later, 15 s after the first
        c.step()
        self.assertFalse(c.verified)

    def test_startup_verification_judges_the_observation_at_its_completion(self):
        for name, stall in (("gap over 3 s", 4), ("past the startup deadline", 40)):
            with self.subTest(name):
                self.hw = FakeHw()
                c = self.ctl()
                self.authorise()
                c.start()
                self.tick(c, 15)  # 14 s of good readings since the first: the next one would verify
                real, n = self.hw.rpm, {"i": 0}

                def slow_rpm(real=real, n=n, stall=stall):
                    n["i"] += 1
                    if n["i"] == 1:
                        self.clock.t += stall  # the decisive reading completes late
                    return real()
                self.hw.rpm = slow_rpm
                try:
                    self.tick(c)
                except pf.Fault:
                    pass  # a stale reading is also a fault: full speed
                self.assertFalse(c.verified)

    def test_startup_rejects_a_speed_inside_the_ec_auto_band(self):
        levels = [[1, 2000], [2, 3000]]
        pf.write_json_atomic(pf.CALIB, dict(pf.read_json(pf.CALIB), levels=levels))
        for rpm, ok in ((1800, False), (3000, True)):  # threshold max(high_min 2540, midpoint 2500)
            with self.subTest(rpm=rpm):
                self.hw = FakeHw()
                self.hw.fan = rpm
                c = self.ctl(levels=levels, ec_auto_rpm=1800, curve=[[40, 2000], [80, 3000]])
                self.authorise()
                c.start()
                self.tick(c, 20)
                self.assertEqual(c.verified, ok)

    def test_steady_average(self):
        c, rpms = self.run_steady(60, 400)  # target 2500 between 1000 and 4000
        self.assertAlmostEqual(sum(rpms[-200:]) / 200, 2500, delta=80)
        self.assertEqual(c.target, 2500)

    def test_step_mode_hysteresis(self):
        c, rpms = self.run_steady(60.5, 200, modulation="step", step_hyst_rpm=100)  # target 2537, mid 2500
        self.assertEqual(set(rpms[-50:]), {4000})
        self.hw.temp_c = 57  # target 2275, under mid - hyst
        self.tick(c, 60)
        self.assertEqual(self.hw.firmware_rpm(), 1000)

    def test_never_requests_state_zero(self):
        temps = iter([45 + (i % 40) for i in range(1000)])
        self.hw.temp_c = lambda: next(temps)
        c = self.started()
        self.tick(c, 600)
        self.assertTrue(all(e[1] in (1, 2) for e in self.hw.writes() if e[0] == "set_state"))

    def test_emergency_between_read_and_write_stops_the_write(self):
        """The guard's abort (inhibit, then protect) lands after the controller's read and before its write."""
        c, _ = self.run_steady(60, 100)  # alternating states: a write almost every tick
        real_get_ovr, fired = self.hw.get_ovr, {"n": 0}

        def get_ovr():
            fired["n"] += 1
            v = real_get_ovr()
            if fired["n"] == 1:  # the cycle's own read has seen Disabled; the guard acts before the write
                pf.set_inhibit("guard")
                pf.protect(self.hw)
            return v
        self.hw.get_ovr = get_ovr
        self.hw.events.clear()
        with self.assertRaises(pf.Fault) as cm:
            self.tick(c)
        self.assertIn("inhibit", str(cm.exception))
        self.assertEqual(self.hw.writes(), [("set_state", 2), ("set_auto",), ("set_ovr", True)])
        self.assertEqual(pf.owner_state(), "released")

    def failing_write_time_check(self):
        calls = []

        def gw(hw, fn, skip_unreadable=False, pre=None):
            calls.append(skip_unreadable)
            return False  # FanCtrlOvrd unreadable under the lock
        saved = pf.guarded_write
        pf.guarded_write = gw
        self.addCleanup(setattr, pf, "guarded_write", saved)
        return calls

    def test_failed_recheck_at_reassert_invalidates_the_cycle(self):
        c, _ = self.run_steady(60, 100)
        self.assertTrue(c.status()["valid"])
        calls = self.failing_write_time_check()
        c.manual_at = -1e9  # reassert due this cycle
        st = c.cur_state
        self.hw.events.clear()
        self.tick(c)
        self.assertEqual(len(calls), 1)  # no state change attempted after the failed reassert
        self.assertEqual((c.status()["valid"], c.status()["ovr"], c.cur_state), (False, None, st))
        self.assertEqual(self.hw.writes(), [])

    def test_failed_recheck_on_upward_transition_invalidates_and_then_faults(self):
        c, _ = self.run_steady(60, 100)  # alternating states
        calls = self.failing_write_time_check()
        for _ in range(4):
            c.manual_at = self.clock.t + 1  # no reassert: only the state change writes
            st = c.cur_state
            self.tick(c)
            if calls:
                break
        self.assertTrue(calls)
        self.assertEqual((c.status()["valid"], c.cur_state), (False, st))
        with self.assertRaises(pf.Fault) as cm:
            for _ in range(int(pf.DEFAULTS["ovr_timeout_s"]) + 5):
                c.manual_at = self.clock.t + 1
                self.tick(c)
        self.assertIn("write time", str(cm.exception))

    def test_slow_write_with_stale_observations_faults(self):
        c, _ = self.run_steady(60, 100)
        saved = pf.guarded_write

        def slow(hw, fn, skip_unreadable=False, pre=None):
            self.clock.t += 4  # the locked FanCtrlOvrd check blocks for 4 s
            return saved(hw, fn, skip_unreadable=skip_unreadable, pre=pre)
        pf.guarded_write = slow
        self.addCleanup(setattr, pf, "guarded_write", saved)
        c.manual_at = -1e9  # reassert due this cycle
        with self.assertRaises(pf.Fault) as cm:
            self.tick(c)
        self.assertIn("unreadable", str(cm.exception))
        self.assertIsNotNone(c.status()["obs_mono"])

    def test_reasserts_manual(self):
        c = self.started()
        self.tick(c, 70)
        self.assertGreaterEqual(sum(1 for e in self.hw.writes() if e == ("set_manual",)), 3)

    def test_no_writes_without_current_evidence(self):
        c, _ = self.run_steady(60, 100)  # alternating states: a write almost every tick
        for op, exc in (("get_ovr", ValueError("odd")), ("temp", OSError("gone")), ("rpm", OSError("gone"))):
            with self.subTest(op):
                n = len(self.hw.writes())
                self.hw.fail[op] = exc
                self.tick(c, 2)
                self.assertEqual(len(self.hw.writes()), n)
                del self.hw.fail[op]
                self.tick(c, 3)


# T6r11, 2026-12-24: measured RPM and commanded state each second, from the start of curve control to its fault
T6R11 = (
    "5529:2 5323:2 5071:2 4850:2 4676:2 4538:2 4398:2 4304:2 4231:2 4192:2 4129:2 4087:2 4051:2 4051:2 4000:2 "
    "4000:2 3997:2 3997:2 3997:2 3997:2 3994:2 3994:1 3944:2 3843:2 3875:2 3911:2 3970:1 3970:2 3984:2 3984:1 "
    "3934:2 3836:1 3814:2 3722:2 3780:1 3833:1 3618:2 3468:1 3468:2 3412:1 3456:2 3407:1 3452:1 3217:2 3089:1 "
    "3126:1 2890:2 2748:1 2785:1 2553:1 2235:1 1951:2 1750:1 1816:1 1746:1 1615:2 1561:1 1650:1 1592:1 1478:1 "
    "1388:1 1327:2 1307:1 1354:1 1334:1 1300:1 1262:1 1228:1 1195:1 1182:1 1160:1 1145:1 1134:1 1122:1 1112:2 "
    "1112:1 1130:1 1138:1 1130:1 1121:1 1109:1 1101:1 1091:2 1091:1 1081:1 1081:1 1072:1 1072:2 1072:1 1077:1 "
    "1100:1 1096:1 1088:2 1088:1 1078:1 1078:1 1066:2 1066:1 1061:1 1061:2 1062:1 1067:1 1089:2 1089:1 1084:1 "
    "1084:2 1084:1 1089:1 1114:2 1121:1 1142:1 1152:2 1156:1 1177:1 1189:2 1195:1 1236:2 1244:1 1292:1 1276:2 "
    "1266:1 "
)


class RampFan:
    """The fan as identified from T6 and T6r11: a position ramps up in state 2 and down in state 1 between the
    calibrated ends, and the speed follows it with a lag. `state` overrides the hardware model's (replay)."""
    def __init__(self, hw=None, clock=None, up=335.0, down=335.0, lag=3.0, lo=1100.0, hi=4000.0, start=4000.0):
        self.hw, self.clock, self.up, self.down, self.lag = hw, clock, up, down, lag
        self.lo, self.hi, self.pos, self.r = lo, hi, start, start
        self.t = clock.t if clock else 0.0

    def run(self, dt, state):
        for _ in range(round(dt / 0.05)):
            step = self.up if state == 2 else -self.down
            self.pos = max(self.lo, min(self.hi, self.pos + step * 0.05))
            self.r += (self.pos - self.r) * (1 - math.exp(-0.05 / self.lag))
        return int(self.r)

    def __call__(self):
        dt, self.t = self.clock.t - self.t, self.clock.t
        return self.run(dt, 2 if self.hw.ovr or self.hw.mode != "manual" else self.hw.state)


class RecordedFan(RampFan):
    """The response fitted to T6's uninterrupted records at 1,950-3,530 RPM (review 26): the speed change in a second
    depends on the last four commands, +1 for state 2 and -1 for state 1. Alternation ripples 55 RPM, a held state
    moves 345 RPM/s. `drift` is the slow change seen near the ends (RPM/s, up under 2,000, down over 3,500)."""
    FIR = (91, 191, 54, 9)

    def __init__(self, *a, drift=0.0, scale=1.0, **kw):
        super().__init__(*a, **kw)
        self.drift, self.scale, self.u = drift, scale, [1] * 4

    def run(self, dt, state):
        if dt > 0:
            self.u = [1 if state == 2 else -1] + self.u[:3]
            d = self.scale * sum(a * b for a, b in zip(self.FIR, self.u))
            d += self.drift if self.r < 2000 else -self.drift if self.r > 3500 else 0
            self.r = max(self.lo, min(self.hi, self.r + d * dt))
        return int(self.r)


class TestRevision12(Base):
    def ramp_run(self, temp, ticks=900, fan=None, cls=RampFan, before=None, **kw):
        """A fresh fixture; `before`: (temperature, ticks) to come from. Returns the controller and [(rpm, target)]."""
        self.tearDown()
        self.setUp()
        self.hw.temp_c = before[0] if before else temp
        self.hw.fan = cls(self.hw, self.clock, **(fan or {}))
        c = self.started(**kw)
        if before:
            self.tick(c, before[1])
            self.hw.temp_c = temp
        rec = []
        for _ in range(ticks):
            self.tick(c)
            rec.append((self.hw.firmware_rpm(), c.target))
        return c, rec

    @staticmethod
    def judge(rec):
        """T6's measures after a 300 s warm-up: worst rolling 5-min tracking, 30 s peak-to-peak median and p95."""
        y, g = [r[0] for r in rec], [r[1] for r in rec]
        worst = max(abs(sum(y[i - 300:i]) - sum(g[i - 300:i])) / sum(g[i - 300:i]) for i in range(300, len(rec) + 1))
        sw = sorted(max(y[i:i + 30]) - min(y[i:i + 30]) for i in range(300, len(rec) - 29, 30))
        return worst, (sw[(len(sw) - 1) // 2] + sw[len(sw) // 2]) / 2, sw[math.ceil(0.95 * len(sw)) - 1]

    def test_ramp_model_reproduces_the_recorded_run(self):
        rows = [tuple(map(int, x.split(":"))) for x in T6R11.split()]
        fan = RampFan(hi=4017.0, start=float(rows[0][0]), lo=1070.0)
        avg, sq, sq_avg = float(rows[0][0]), 0.0, 0.0
        for (_, state), (rpm, _) in zip(rows, rows[1:]):
            sq += (fan.run(1.0, state) - rpm) ** 2
            goal = {1: 1188, 2: 4017}[state]  # the averaging model revision 11 was designed on, without its delay
            avg += math.copysign(min(220.0 if goal > avg else 210.0, abs(goal - avg) / 6.0), goal - avg)
            sq_avg += (avg - rpm) ** 2
        rms, rms_avg = (math.sqrt(x / (len(rows) - 1)) for x in (sq, sq_avg))
        self.assertLess(rms, 150)
        self.assertGreater(rms_avg, 2 * rms)

    FANS = [(RecordedFan, f) for f in ({}, {"scale": 0.8}, {"scale": 1.2}, {"drift": 30.0})] + [
        (RampFan, f) for f in ({}, {"up": 250.0, "down": 250.0}, {"up": 420.0, "down": 420.0}, {"up": 370.0, "down": 300.0},
                               {"up": 300.0, "down": 370.0}, {"lag": 2.0}, {"lag": 5.0})]
    NO_PRIORITY = dict(thermal_high_c=80, thermal_release_c=78)

    def test_meets_the_t6_limits(self):
        for temp, target in ((55, 2125), (60, 2500), (66.7, 3003), (74, 3550)):
            for cls, fan in self.FANS:
                with self.subTest(temp=temp, cls=cls.__name__, fan=fan):
                    c, rec = self.ramp_run(temp, fan=fan, cls=cls, **self.NO_PRIORITY)
                    self.assertAlmostEqual(c.target, target, delta=1)
                    worst, med, p95 = self.judge(rec)
                    self.assertLessEqual(worst, 0.15)
                    self.assertLessEqual(med, 300)
                    self.assertLessEqual(p95, 600)

    def test_low_speed_error_is_bounded(self):
        """Characterisation, not a T6 pass: at 1,450 RPM the hold band alone is 15 % of the target."""
        for cls, fan in self.FANS:
            with self.subTest(cls=cls.__name__, fan=fan):
                _, rec = self.ramp_run(46, fan=fan, cls=cls)
                self.assertLess(abs(sum(r[0] - r[1] for r in rec[300:]) / 600), 260)

    def test_no_sustained_swing_at_a_constant_target(self):
        """Review 26 finding 202: an estimate that mistimes the response can repeat a 400 RPM cycle for ever."""
        for start in (50, 58, 62, 65, 68, 71, 76):
            for ticks in (60, 61, 90, 91):
                with self.subTest(start=start, ticks=ticks):
                    _, rec = self.ramp_run(66.7, 150, cls=RecordedFan, before=(start, ticks), **self.NO_PRIORITY)
                    y = [r[0] for r in rec[90:]]
                    self.assertLessEqual(max(y) - min(y), 60)

    def test_a_wrong_configured_rate_still_tracks(self):
        for rate in (200, 345, 600):
            with self.subTest(rate=rate):
                _, rec = self.ramp_run(60, cls=RecordedFan, ramp_rpm_s=rate)
                self.assertLessEqual(self.judge(rec)[0], 0.15)

    def test_a_small_target_change_makes_no_step(self):
        c, _ = self.ramp_run(60, cls=RecordedFan)
        n = c.transitions
        self.hw.temp_c = 61  # 75 RPM more
        self.tick(c, 60)
        self.assertEqual(c.transitions - n, 60)  # still alternating every tick: the held speed is kept

    def test_holds_the_ends(self):
        c, rec = self.ramp_run(79.9, thermal_high_c=85, thermal_release_c=80, curve=[[40, 1000], [75, 4000]])
        self.assertEqual((c.cur_state, {r[0] for r in rec[300:]}), (2, {4000}))
        c, rec = self.ramp_run(30, fan={"lo": 1000.0})
        self.assertEqual((c.cur_state, c.target), (1, 1000))
        self.assertLess(max(r[0] for r in rec[300:]), 1005)

    def test_high_targets_settle_despite_the_sinking_fan(self):
        """Review 27 finding 210: 55 C, then 1 C more every 5 s to a plateau, on the session curve."""
        for drift in (20.0, 30.0):
            for plateau in (63, 64, 65, 66, 67, 68, 69):
                with self.subTest(drift=drift, plateau=plateau):
                    self.tearDown()
                    self.setUp()
                    self.hw.fan = RecordedFan(self.hw, self.clock, drift=drift)
                    self.hw.temp_c = 55
                    c, rec = self.started(curve=[[45, 2200], [70, 4000]], ema_tau_s=30, shortfall_ratio=0.75), []
                    for i in range(1200):
                        self.tick(c)
                        if c.verified:
                            rec.append((self.hw.firmware_rpm(), c.target))
                            self.hw.temp_c = min(plateau, 55 + len(rec) // 5)
                    worst, med, p95 = self.judge(rec)
                    self.assertLessEqual(worst, 0.15)
                    self.assertLessEqual(med, 60)

    def test_high_band_has_hysteresis_and_is_what_is_expected(self):
        c, _ = self.ramp_run(60, 100, cls=RecordedFan, curve=[[40, 1000], [80, 4000]])
        seen = []
        for want in (3640, 3655, 3560, 3545):
            c.target = want
            c.cfg["slew_up_rpm_s"] = c.cfg["slew_down_rpm_s"] = 0
            self.tick(c)
            seen.append((c.high_band, c.demand))
        self.assertEqual(seen, [(False, 3640), (True, 4000), (True, 4000), (False, 3545)])

    def test_pending_counts_the_time_each_state_really_held(self):
        c, _ = self.ramp_run(60, 100, cls=RecordedFan)
        a, b, d = pf.RAMP_PENDING
        c.writes = [(-math.inf, 1)]
        self.assertAlmostEqual(c._pending(100.0), 345 * (a + b + d))
        c.writes = [(-math.inf, 1), (98.0, -1), (99.9, 1)]  # a late write: +1 only for the last 0.1 s
        self.assertAlmostEqual(c._pending(100.0), 345 * (a * (0.1 - 0.9) - b + d))
        self.assertAlmostEqual(c._pending(100.5), 345 * (a * (0.6 - 0.4) - b + d * (0.5 - 0.5)))

    def test_a_late_write_is_dated_when_it_landed_and_the_state_then_held(self):
        c, _ = self.ramp_run(60, 100, cls=RecordedFan)
        real = self.hw.set_state

        def slow(*a):
            self.clock.t += 0.9
            real(*a)
        self.hw.set_state, n = slow, c.transitions
        self.tick(c)
        self.hw.set_state = real
        self.assertEqual((c.transitions - n, c.writes[-1][0]), (1, self.clock.t))
        self.clock.t += 0.1  # the next slot
        c.step()
        self.assertEqual(c.transitions - n, 1)  # not reversed after 0.1 s
        self.tick(c)
        self.assertEqual(c.transitions - n, 2)

    def test_a_write_that_was_not_made_is_not_counted(self):
        c, _ = self.ramp_run(60, 100, cls=RecordedFan)
        before, reads, real = list(c.writes), [0], self.hw.get_ovr

        def second_read_fails():
            reads[0] += 1
            if reads[0] == 2:
                raise OSError("blip")
            return real()
        self.hw.get_ovr = second_read_fails
        self.tick(c)
        self.assertEqual((c.writes, c.valid), (before, False))

    def test_a_late_success_does_not_clear_an_expired_deadline(self):
        c, _ = self.ramp_run(60, 100, cls=RecordedFan)
        for i in range(4):
            self.hw.fail.clear()
            self.hw.fail["temp" if i % 2 else "rpm"] = OSError("blip")
            self.tick(c)
        self.hw.fail.clear()
        self.hw.events.clear()
        self.clock.t += 0.5  # 5.5 s after the last valid cycle
        with self.assertRaises(pf.Fault) as cm:
            self.tick(c)
        self.assertIn("no complete valid cycle", str(cm.exception))
        self.assertEqual(self.hw.events, [])

    def test_different_readings_failing_in_turn_are_a_fault(self):
        c, _ = self.ramp_run(60, 100, cls=RecordedFan)
        with self.assertRaises(pf.Fault) as cm:
            for i in range(8):
                self.hw.fail.clear()
                self.hw.fail["temp" if i % 2 else "rpm"] = OSError("blip")
                self.tick(c)
        self.assertIn("no complete valid cycle", str(cm.exception))
        self.assertLessEqual(i, 5)

    def test_frozen_fan_faults_at_the_session_limit(self):
        for temp, rpm in ((49.4, 1070), (66.7, 1910)):  # 1,705 RPM asked of the low end; 3,003 asked of the firmware's speed
            with self.subTest(temp=temp):
                c, _ = self.ramp_run(temp, 200, cls=RecordedFan, shortfall_ratio=0.75, **self.NO_PRIORITY)
                self.hw.fan = rpm
                with self.assertRaises(pf.Fault) as cm:
                    self.tick(c, 60)
                self.assertIn("expected", str(cm.exception))

    def test_ignored_state_writes_are_a_fault(self):
        c, _ = self.ramp_run(46, 200, cls=RecordedFan, shortfall_ratio=0.75)
        fan = self.hw.fan
        self.hw.fan = lambda: fan.run(1.0, 1)  # readings stay valid, but the fan only ever follows state 1
        self.hw.temp_c = 62
        with self.assertRaises(pf.Fault) as cm:
            self.tick(c, 90)
        self.assertIn("expected", str(cm.exception))

    def test_fast_falling_target_then_rising_is_not_a_shortfall(self):
        """The T6r11 fault: the target fell to about 1,500 RPM, then rose past 1,800 while the fan stayed near 1,100."""
        self.hw.fan = RampFan(self.hw, self.clock)
        self.hw.temp_c = 47
        c = self.started()
        self.tick(c, 100)
        for t in range(47, 62):
            self.hw.temp_c = t
            self.tick(c, 8)
        self.tick(c, 30)
        self.assertGreater(c.meas_ema, 0.9 * c.target)

    def test_a_fan_that_does_not_follow_is_still_a_shortfall(self):
        self.hw.fan = RampFan(self.hw, self.clock)
        self.hw.temp_c = 40
        c = self.started()
        self.tick(c, 100)  # at the low end
        self.hw.fan = 1300
        self.hw.temp_c = 60  # target 2,500
        with self.assertRaises(pf.Fault) as cm:
            self.tick(c, 90)
        self.assertIn("expected", str(cm.exception))

    def test_status_reports_the_estimate(self):
        c, _ = self.ramp_run(60)
        st = c.status()
        self.assertEqual((st["target_rpm"], st["demand_rpm"]), (2500, 2500))
        self.assertAlmostEqual(st["exp_rpm"], 2500, delta=5)
        self.assertAlmostEqual(st["ramp_pos_rpm"], 2500, delta=400)
        self.assertGreater(st["transitions"], 0)


class TestRevision11(Base):
    def test_thermal_entry_during_reassertion_writes_the_top_state_directly(self):
        c, _ = TestCurve.run_steady(self, 40, 100, thermal_enter_n=1)  # target at the low level: state 1
        self.assertEqual(c.cur_state, 1)
        self.hw.temp_c = 71
        c.manual_at = -1e9  # reassertion due this cycle
        self.hw.events.clear()
        self.tick(c)
        self.assertEqual(self.hw.writes(), [("set_manual",), ("set_state", 2)])
        self.assertEqual((c.cur_state, c.th_high), (2, True))

    def test_thermal_state_is_kept_on_invalid_cycles(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        self.hw.temp_c, self.hw.fail["rpm"] = 71, OSError("blip")  # hot readings in invalid cycles
        self.tick(c, 2)
        self.assertFalse(c.valid)
        self.assertTrue(c.th_high)
        del self.hw.fail["rpm"]
        self.hw.temp_c = 66
        self.tick(c, 3)
        self.hw.fail["temp"] = OSError("blip")  # an unreadable temperature breaks the release run
        self.tick(c)
        del self.hw.fail["temp"]
        self.tick(c, 4)
        self.assertTrue(c.th_high)
        self.tick(c, 2)
        self.assertFalse(c.th_high)

    def test_release_starts_without_modulation_debt(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        self.hw.temp_c = 71
        self.tick(c, 3)
        self.assertEqual((c.demand, c.cur_state), (4000, 2))
        self.hw.temp_c = 60
        self.tick(c, 5)
        self.assertTrue(c.th_high)
        self.tick(c)
        self.assertFalse(c.th_high)
        self.assertGreater(c.pos, 3000)  # measured, not accumulated: nothing to repay after the forced-high time
        self.assertEqual(c.cur_state, 1)

    def test_stalled_manual_write_never_reaches_the_state_write(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        real = self.hw.set_manual

        def slow_manual(*a):
            real(*a)
            self.clock.t += 4  # longer than every observation deadline
        self.hw.set_manual = slow_manual
        c.manual_at = -1e9
        self.hw.events.clear()
        with self.assertRaises(pf.Fault) as cm:
            self.tick(c)
        self.assertIn("unreadable", str(cm.exception))
        w = self.hw.writes()
        self.assertEqual(w, [("set_manual",)])

    def test_inhibit_between_manual_and_state_write_stops_it(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        real = self.hw.set_manual

        def manual_then_inhibit(*a):
            real(*a)
            pf.set_inhibit("test: set by another component")
        self.hw.set_manual = manual_then_inhibit
        c.manual_at = -1e9
        self.hw.events.clear()
        with self.assertRaises(pf.Fault):
            self.tick(c)
        self.assertEqual(self.hw.writes(), [("set_manual",)])

    def test_inhibit_during_the_locked_override_read_stops_the_write(self):
        import contextlib
        c, _ = TestCurve.run_steady(self, 60, 100)
        real, real_lock, locked = self.hw.get_ovr, pf.hw_lock, {"in": False}

        @contextlib.contextmanager
        def lock(*a, **kw):
            with real_lock(*a, **kw):
                locked["in"] = True
                try:
                    yield
                finally:
                    locked["in"] = False
        pf.hw_lock = lock
        self.addCleanup(setattr, pf, "hw_lock", real_lock)

        def read_then_inhibit():  # only the read inside the locked operating write
            v = real()
            if locked["in"]:
                pf.set_inhibit("test: published while the override read was blocked")
            return v
        self.hw.get_ovr = read_then_inhibit
        self.hw.events.clear()
        self.hw.temp_c = 52  # a lower target: the next operating write would lower the fan
        with self.assertRaises(pf.Fault) as cm:
            for _ in range(10):
                self.tick(c)
        self.assertIn("inhibit", str(cm.exception))
        self.assertEqual(self.hw.writes(), [])

    def acquisition_stall(self, op, call, action):
        """Start with hardware operation `op` doing `action` on its `call`-th use; returns the Refuse."""
        real, n = getattr(self.hw, op), {"i": 0}

        def hooked(*a):
            n["i"] += 1
            if n["i"] == call:
                action()
            return real(*a)
        setattr(self.hw, op, hooked)
        self.hw.ovr = True  # protection on: start must turn it off, and must not
        c = self.ctl()
        self.authorise()
        with self.assertRaises(pf.Refuse) as cm:
            c.start()
        self.assertNotIn(("set_ovr", False), self.hw.writes())
        self.assertEqual(self.hw.writes(), [])
        return cm.exception

    def test_acquisition_refuses_after_a_delayed_second_rpm_read(self):
        e = self.acquisition_stall("rpm", 2, lambda: setattr(self.clock, "t", self.clock.t + 4))
        self.assertIn("stale", str(e))

    def test_acquisition_refuses_after_a_delayed_override_read(self):
        e = self.acquisition_stall("get_ovr", 1, lambda: setattr(self.clock, "t", self.clock.t + 4))
        self.assertIn("stale", str(e))

    def test_acquisition_refuses_an_inhibit_set_during_it(self):
        e = self.acquisition_stall("get_ovr", 1, lambda: pf.set_inhibit("test: set during acquisition"))
        self.assertIn("inhibited", str(e))

    def test_acquisition_refuses_a_stale_guard_record(self):
        real_inv = pf.unit_invocation
        pf.unit_invocation = lambda unit, timeout=None: "GUARDINV"
        self.addCleanup(setattr, pf, "unit_invocation", real_inv)
        c = self.guarded_start()  # healthy and fresh before the lock and at the first locked check

        def old():
            pf.write_json_atomic(pf.GUARD_STATUS, {"pid": os.getpid(), "invocation": "GUARDINV", "healthy": True,
                                                   "emergency": None, "mono": time.monotonic() - 10, "wall": 0})
        real_get = self.hw.get_ovr
        self.hw.get_ovr = lambda: (old(), real_get())[1]
        with self.assertRaises(pf.Refuse) as cm:
            c.start()
        self.assertIn("guard record", str(cm.exception))
        self.assertEqual(self.hw.writes(), [])

    def guarded_start(self):
        """A controller with require_guard, a healthy guard record GUARDINV, protection on and authorised."""
        real = pf.pid_alive
        pf.pid_alive = lambda pid: pid == os.getpid()  # /proc is not there on the workstation
        self.addCleanup(setattr, pf, "pid_alive", real)
        pf.write_json_atomic(pf.GUARD_STATUS, {"pid": os.getpid(), "invocation": "GUARDINV", "healthy": True,
                                               "emergency": None, "mono": time.monotonic(), "wall": time.time()})
        self.hw.ovr = True
        c = self.ctl(require_guard=True)
        self.authorise()
        return c

    def test_failed_guard_lookup_is_not_replaced_by_a_second_one(self):
        answers = iter([None, "GUARDINV"])  # the first lookup fails, a second would succeed
        real = pf.unit_invocation
        pf.unit_invocation = lambda unit, timeout=None: next(answers)
        self.addCleanup(setattr, pf, "unit_invocation", real)
        c = self.guarded_start()
        with self.assertRaises(pf.Refuse):
            c.start()
        self.assertEqual(self.hw.writes(), [])

    def owner_write_stall(self, action):
        real_inv, real_owner = pf.unit_invocation, pf.set_owner
        pf.unit_invocation = lambda unit, timeout=None: "GUARDINV"
        self.addCleanup(setattr, pf, "unit_invocation", real_inv)

        def stalled(state, who):
            real_owner(state, who)
            action()
        pf.set_owner = stalled
        self.addCleanup(setattr, pf, "set_owner", real_owner)
        c = self.guarded_start()
        with self.assertRaises(pf.Fault) as cm:
            c.start()
        self.assertFalse(any(w[0] in ("set_manual", "set_state") for w in self.hw.writes()))
        return cm.exception

    def test_stalled_ownership_write_never_reaches_manual_control(self):
        e = self.owner_write_stall(lambda: setattr(self.clock, "t", self.clock.t + 4))
        self.assertIn("stale", str(e))

    def test_inhibit_during_ownership_write_stops_manual_control(self):
        e = self.owner_write_stall(lambda: pf.set_inhibit("test: set during the ownership write"))
        self.assertIn("inhibited", str(e))

    def test_thermal_release_is_timed_on_the_temperature_reading(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        self.hw.temp_c = 71
        self.tick(c, 2)
        self.hw.temp_c = 66
        self.tick(c, 4)  # low readings at 0..3 s
        real = self.hw.rpm

        def slow_rpm():
            self.clock.t += 2.1  # the fan read after the temperature is delayed
            return real()
        self.hw.rpm = slow_rpm
        self.tick(c)  # temperature read at 4 s, observation complete at 6.1 s
        self.hw.rpm = real
        self.assertTrue(c.th_high)
        self.tick(c, 6)  # the 3.1 s gap the delay caused restarts the release run
        self.assertFalse(c.th_high)

    def test_thermal_release_restarts_after_a_missed_cycle(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        self.hw.temp_c = 71
        self.tick(c, 2)
        self.hw.temp_c = 66
        self.tick(c, 2)
        self.clock.t += 3  # a stalled loop: no observation for 4 s
        self.tick(c)
        self.assertTrue(c.th_high)
        self.tick(c, 4)
        self.assertTrue(c.th_high)
        self.tick(c)
        self.assertFalse(c.th_high)

    def test_thermal_entry_on_an_invalid_cycle(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        self.hw.temp_c, self.hw.fail["rpm"] = 71, OSError("blip")
        self.tick(c, 2)
        self.assertEqual((c.th_high, c.valid), (True, False))

    def test_start_rechecks_readings_under_the_lock(self):
        temps = iter([50.0, 99.0])
        self.hw.temp_c = lambda: next(temps)
        c = self.ctl()
        self.authorise()
        with self.assertRaises(pf.Refuse) as cm:
            c.start()
        self.assertIn("start_max_c", str(cm.exception))
        self.assertEqual(self.hw.writes(), [])
        self.assertTrue(os.path.exists(pf.RESUME_AUTH))  # nothing consumed

    def test_thermal_priority_holds_top_then_releases(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        self.hw.temp_c = 71
        self.tick(c, 2)
        self.assertTrue(c.th_high)
        self.assertEqual(c.cur_state, 2)
        self.hw.temp_c = 68  # under high, above release: stays high
        self.tick(c, 10)
        self.assertEqual({self.hw.firmware_rpm()}, {4000})
        self.assertTrue(c.th_high)
        self.hw.temp_c = 66
        self.tick(c, 4)
        self.assertTrue(c.th_high)
        self.tick(c, 2)
        self.assertFalse(c.th_high)
        states = set()
        for _ in range(60):
            self.tick(c)
            states.add(c.cur_state)
        self.assertEqual(states, {1, 2})  # modulation again

    def test_thermal_priority_restarts_its_release_timer(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        self.hw.temp_c = 70
        self.tick(c, 2)
        self.hw.temp_c = 66
        self.tick(c, 4)
        self.hw.temp_c = 69
        self.tick(c)
        self.hw.temp_c = 66
        self.tick(c, 4)
        self.assertTrue(c.th_high)

    def test_observation_ages_are_checked_inside_the_lock(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        real, n = self.hw.get_ovr, {"i": 0}

        def get_ovr():
            n["i"] += 1
            if n["i"] == 2:  # the locked check before the write blocks for 4 s
                self.clock.t += 4
            return real()
        self.hw.get_ovr = get_ovr
        c.manual_at = -1e9  # reassert due: a write this cycle
        self.hw.events.clear()
        with self.assertRaises(pf.Fault) as cm:
            self.tick(c)
        self.assertIn("unreadable", str(cm.exception))
        self.assertNotIn(("set_manual",), self.hw.writes())

    def wait_lines(self, path, n):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                with open(path) as f:
                    lines = f.read().splitlines()
                if len(lines) >= n:
                    return lines
            except OSError:
                pass
            time.sleep(0.01)
        self.fail(f"{path}: fewer than {n} lines")

    def test_cycle_log_appends_and_rotates(self):
        cl = pf.CycleLog(pf.CYCLES)
        cl.put({"a": 1})
        cl.put({"a": 2})
        self.assertEqual([json.loads(x)["seq"] for x in self.wait_lines(pf.CYCLES, 2)], [1, 2])
        saved = pf.CYCLE_LOG_MAX
        pf.CYCLE_LOG_MAX = 5
        self.addCleanup(setattr, pf, "CYCLE_LOG_MAX", saved)
        cl.put({"a": 3})
        end = time.monotonic() + 5
        while not os.path.exists(pf.CYCLES + ".1") and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(self.wait_lines(pf.CYCLES, 1), ['{"a": 3, "seq": 3}'])
        self.assertEqual((cl.dropped, cl.errors), (0, 0))

    def test_cycle_log_never_blocks_and_counts_losses(self):
        import threading
        gate = threading.Event()
        self.addCleanup(gate.set)

        class Stuck(pf.CycleLog):
            def _writer(self):
                gate.wait()  # a writer stuck in the filesystem
        cl = Stuck(pf.CYCLES, maxlen=2)
        t0 = time.monotonic()
        for i in range(5):
            cl.put({"i": i})
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual((cl.seq, cl.dropped), (5, 3))
        bad = pf.CycleLog(os.path.join(self.dir, "missing", "cycles.jsonl"))
        bad.put({"i": 0})
        end = time.monotonic() + 5
        while bad.errors == 0 and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(bad.errors, 1)

    def run_loop(self, ctl, statuses, **patches):
        patches = dict(dict(in_unit=lambda u: True, load_config=lambda: cfg(cycle_log=False), Hw=lambda: self.hw,
                            on_signals=lambda f: None, acquire_lock=lambda: None, identity=lambda hw: {},
                            Controller=ctl, notify=lambda m: None, write_status=statuses.append,
                            end_of_control=lambda hw, reason, failed: True), **patches)
        for k, v in patches.items():
            self.addCleanup(setattr, pf, k, getattr(pf, k))
            setattr(pf, k, v)
        self.assertEqual(pf.run(), pf.EXIT_STOPPED)

    def test_run_skips_missed_slots(self):
        starts, took, t0 = [], [0.1, 1.9, 0.1, 7.3, 0.1, 0.1], self.clock()

        class Ctl:
            verified, nonce = True, None

            def __init__(self, *a):
                pass

            def start(self):
                pass

            def step(ctl):
                if len(starts) == len(took):
                    return pf._stop(None, None)
                starts.append(round(self.clock() - t0, 3))
                self.clock.t += took[len(starts) - 1]

            def status(self):
                return {"mode": "curve", "valid": True}
        self.run_loop(Ctl, [])
        self.assertEqual(starts, [1, 2, 4, 5, 13, 14])

    def test_run_continues_when_the_cycle_log_cannot_be_created(self):
        statuses, steps = [], {"n": 0}

        class Ctl:
            verified, nonce = True, None

            def __init__(self, *a):
                pass

            def start(self):
                pass

            def step(self):
                steps["n"] += 1
                if steps["n"] == 3:
                    pf._stop(None, None)

            def status(self):
                return {"mode": "curve", "valid": True}

        class NoLog:
            def __init__(self, *a, **kw):
                raise RuntimeError("can't start new thread")
        self.run_loop(Ctl, statuses, load_config=lambda: cfg(cycle_log=True), CycleLog=NoLog, sleep=lambda s: None)
        self.assertEqual(steps["n"], 3)
        self.assertEqual(len(statuses), 3)
        self.assertTrue(all(s.get("cycle_log_unavailable") is True for s in statuses))

    def test_config_checks(self):
        for kw in ({"thermal_release_c": 70, "thermal_high_c": 70}, {"cycle_log": 1}, {"ramp_rpm_s": 100},
                   {"modulation": "sigma_delta"}, {"tick_s": 0.5}, {"thermal_enter_n": 0}, {"thermal_enter_n": 1.5}):
            with self.subTest(kw=kw):
                with self.assertRaises(ValueError):
                    cfg(**kw)


class TestRevision13(Base):
    """T6 of revision 12: eight single 1 s readings of 70-74 C each surged the fan by about 1,000 RPM."""

    def test_one_hot_reading_is_not_thermal_priority(self):
        c, _ = TestCurve.run_steady(self, 55, 100)
        for _ in range(10):  # alternating: never two in a row
            for t in (74, 55):
                self.hw.temp_c = t
                self.tick(c)
                self.assertFalse(c.th_high)

    def test_two_in_a_row_are(self):
        c, _ = TestCurve.run_steady(self, 55, 100)
        self.hw.temp_c = 70
        self.tick(c)
        self.assertFalse(c.th_high)
        self.tick(c)
        self.assertEqual((c.th_high, c.cur_state), (True, 2))

    def test_a_gap_or_an_unreadable_temperature_restarts_the_count(self):
        for how in ("gap", "unreadable"):
            with self.subTest(how=how):
                self.tearDown()
                self.setUp()
                c, _ = TestCurve.run_steady(self, 55, 100)
                self.hw.temp_c = 71
                self.tick(c)
                if how == "gap":
                    self.clock.t += 2
                else:
                    self.hw.fail["temp"] = OSError("blip")
                    self.tick(c)
                    self.hw.fail.clear()
                self.tick(c)
                self.assertFalse(c.th_high)
                self.tick(c)
                self.assertTrue(c.th_high)

    def test_one_critical_reading_still_faults_at_once(self):
        c, _ = TestCurve.run_steady(self, 55, 100)
        self.hw.temp_c = c.cfg["crit_c"]
        with self.assertRaises(pf.Fault):
            self.tick(c)

    def test_a_stall_after_verification_publishes_no_valid_record(self):
        """Review 28, 219: the log written on success blocks past the observation deadlines."""
        c, real = self.started(), pf.log

        def slow_log(msg):
            real(msg)
            if "verified" in msg:
                self.clock.t += 6
        with mock.patch.object(pf, "log", slow_log), self.assertRaises(pf.Fault):
            self.tick(c, 60)
        self.assertTrue(c.verified)

    def test_a_stall_in_a_failed_reassertion_recheck_is_a_fault(self):
        c, _ = TestCurve.run_steady(self, 60, 100)
        c.manual_at = -1e9  # reassertion due

        def write(fn):
            self.clock.t += 6
            c.valid = False
            return False
        with mock.patch.object(c, "_write", write), self.assertRaises(pf.Fault):
            self.tick(c)


class TestRevision14(Base):
    """Known limits of the control law, kept as they are (reviews 28 and 30): these tests describe, not approve."""
    CAL = dict(levels=[[1, 1188], [2, 4017]], ec_auto_rpm=1910)  # the host's calibration, and the session settings of start-r11.sh
    SESSION = dict(CAL, curve=[[45, 2200], [70, 4017]], ema_tau_s=30, shortfall_ratio=0.75, thermal_high_c=70, thermal_enter_n=2,
                   thermal_release_c=67, thermal_release_s=5, hot_c=70, hot_hold_s=10, crit_c=80, start_max_c=65)

    def drive(self, temps, fan=None, cls=RecordedFan, **kw):
        """temps(n): the temperature of the n-th verified second. Returns the controller and [(rpm, target, thermal priority, high band, state)]."""
        pf.write_json_atomic(pf.PROBE, dict(pf.read_json(pf.PROBE), ec_auto_rpm=1910))
        pf.write_json_atomic(pf.CALIB, dict(pf.read_json(pf.CALIB), **self.CAL))
        self.hw.temp_c, self.hw.state_rpm = 55, {1: 1188, 2: 4017}
        self.hw.fan = cls(self.hw, self.clock, **dict(dict(lo=1070, hi=4017, start=4017), **(fan or {})))
        c, rec = self.started(**dict(self.SESSION, **kw)), []
        while len(rec) < 1801:
            self.hw.temp_c = temps(len(rec))
            self.tick(c)
            if c.verified:
                rec.append((self.hw.firmware_rpm(), c.target, c.th_high, c.high_band, c.cur_state))
        return c, rec

    def test_heat_alternating_around_the_limit_is_answered_by_the_curve(self):
        """222: 70 and 69 (or 74) in turn never take thermal priority; the curve reaches the top state in under a minute."""
        for hot, cool, entry in ((70, 69, 35), (74, 69, 28)):
            with self.subTest(hot=hot):
                self.tearDown()
                self.setUp()
                _, rec = self.drive(lambda n: 55 if n < 200 else (hot, cool)[n % 2])
                self.assertFalse(any(r[2] for r in rec))
                before = [r[1] for r in rec[199:240]]
                self.assertTrue(all(b > a for a, b in zip(before, before[1:])))  # the target rises at each of the first 40 readings
                self.assertEqual(next(i for i, r in enumerate(rec[200:], 1) if r[3]), entry)
                self.assertTrue(all(r[3] and r[4] == 2 for r in rec[200 + entry:]))

    def test_a_fast_wave_across_the_high_band_exceeds_the_median(self):
        """217: 62-68 C in 105 s: the high band is entered and left each time. Tracking holds, no fault."""
        _, rec = self.drive(lambda n: min(65, 55 + n // 5) if n < 50 else round(65 + 3 * math.sin(math.tau * (n - 50) / 105)),
                            fan=dict(drift=30))
        worst, med, _ = TestRevision12.judge([r[:2] for r in rec])
        self.assertFalse(any(r[2] for r in rec))
        self.assertLess(worst, 0.15)
        self.assertGreater(med, 300)
        self.assertLess(med, 620)

    def test_the_exact_orbit_under_the_high_band_is_bounded(self):
        """218: one extra step up, undone by eleven seconds of drift, for ever; only at this exact rate, drift and top level."""
        for drift, lo, hi in ((35.8, 390, 410), (35.79, 0, 300)):
            with self.subTest(drift=drift):
                self.tearDown()
                self.setUp()
                _, rec = self.drive(lambda n: min(65, 55 + n // 5) if n < 50 else 64 if n % 13 == 0 else 65,
                                    fan=dict(drift=drift, scale=393.8 / 345))
                worst, med, _ = TestRevision12.judge([r[:2] for r in rec])
                self.assertLess(worst, 0.15)
                self.assertTrue(lo <= med <= hi, med)


def everyday_cfg(**kw):
    c = dict(cfg(), levels=[[1, 1000], [2, 4000]])
    return dict(pf.validate(pf.everyday(c)), **kw)  # kw: only to break it


def watch_beat(t, held={}, **kw):
    """The permanent watcher at rest, and `held` of the answer of its reserve."""
    pf.write_json_atomic(pf.WATCH_RUN + "/reserve.json", dict({"invocation": "W", "pid": os.getpid(), "at": t, "rev": 7, "owed": []}, **held))
    pf.write_json_atomic(pf.WATCH_RUN + "/watch.hb", dict({"invocation": "W", "mono": t, "pid": os.getpid(), "owed": 0, "writers": 0, "aborting": False, "stock": True, "stock_at": t, "reserve": True,
                                                           "rev": 7, "judged": t}, **kw))


class FakeTime(Base):
    """Base with CLOCK_MONOTONIC faked too, so that records age with the simulated time."""
    def setUp(self):
        super().setUp()
        self.mono = mock.patch.object(time, "monotonic", self.clock)
        self.mono.start()
        self.alive = mock.patch.object(pf, "pid_alive", lambda pid: pid == os.getpid())
        self.alive.start()

    def tearDown(self):
        self.mono.stop()
        self.alive.stop()
        super().tearDown()


class TestEveryday(FakeTime):
    """Revision 14: heat yields to full speed without the inhibit; no fault may hide behind it."""

    def setUp(self):
        super().setUp()
        self.c0 = everyday_cfg(auto_return=False)  # a yield ends the run; TestBoost has the other
        self.guard()

    def guard(self, **kw):
        g = {"invocation": "GUARDINV", "pid": os.getpid(), "mono": time.monotonic(), "healthy": True, "emergency": None,
             "everyday": True, "policy": pf.policy(self.c0), "yield_request": False, "healthy_since": 0.0, "temp_c": 50.0, "rpm": 5600}
        pf.write_json_atomic(pf.GUARD_STATUS, dict(g, **kw))

    def begun(self, verified=True):
        self.hw.temp_c, self.hw.fan = 50, RampFan(self.hw, self.clock)
        c = pf.Controller(self.hw, dict(self.c0), IDENT)
        self.authorise()
        c.start()
        while verified and not (c.verified and c.valid):
            self.sec(c)
        return c

    def sec(self, c, n=1, **guard):
        for _ in range(n):
            if guard is not None and guard.get("silent"):
                self.tick(c)
                continue
            self.clock.t += 1
            self.guard(**guard)
            c.step()

    def ends(self, exc, text, c, n=1, **guard):
        with self.assertRaises(exc) as cm:
            self.sec(c, n, **guard)
        self.assertIn(text, str(cm.exception))

    def test_config_is_exactly_the_qualified_one(self):
        self.assertEqual(pf.validate(dict(self.c0)), self.c0)
        for k, v in (("ema_tau_s", 10), ("crit_c", 94), ("guard_max_w", 35), ("require_guard", False), ("curve", [[60, 1000], [80, 2000]]), ("crit_hold_s", 4), ("start_max_c", 65)):
            with self.subTest(k=k), self.assertRaisesRegex(ValueError, "everyday"):
                pf.validate(dict(self.c0, **{k: v}))
        with self.assertRaisesRegex(ValueError, "levels"):
            pf.validate(dict(pf.DEFAULTS, heat_yields=True))
        for k, v in (("auto_return", True), ("crit_hold_s", 1), ("crit_hold_s", 5)):  # review 44, 375: not for a test configuration
            with self.subTest(k=k), self.assertRaisesRegex(ValueError, "everyday use only"):
                pf.validate(dict(pf.DEFAULTS, **{k: v}))

    def test_the_curve_is_the_operators_but_never_slower_than_the_floor(self):
        floor = [[60, 1000], [75, 2000], [86, 4000]]
        self.assertEqual((self.c0["curve"], pf.everyday_floor(LEVELS)), ([[55, 1500], [65, 2000], [77, 3650], [80, 4000]], floor))
        for curve in (floor, [[60, 1000], [86, 4000]], [[30, 4000], [40, 4000]], [[50, 1000], [74, 2000], [85, 4000]], [[60, 1000], [75, 2000.5], [86, 4000]]):
            c = pf.validate(dict(self.c0, curve=curve))
            self.assertEqual((c["curve"], pf.everyday(c)), (curve, c))
        for curve in ([[61, 1000], [75, 2000], [86, 4000]], [[60, 1000], [75, 1999], [86, 4000]], [[60, 1000], [75, 1999.5], [86, 4000]], [[60, 1000], [75, 2000], [86, 3999]],
                      [[60, 1000], [75, 2000], [87, 4000]], [[60, 1000], [70, 1500], [75, 2000], [86, 4000]]):  # by one RPM, by half of one, at a point between those of the floor
            with self.subTest(curve), self.assertRaisesRegex(ValueError, "must not be slower"):
                pf.validate(dict(self.c0, curve=curve))
        with self.assertRaisesRegex(ValueError, "calibrated levels"):
            pf.validate(dict(self.c0, curve=[[45, 3000], [60, 4100]]))
        self.assertEqual(pf.everyday(dict(self.c0, heat_yields=False, curve=floor))["curve"], self.c0["curve"])  # that of a test is not taken over

    def test_critical_heat_yields_after_five_seconds(self):
        c = self.begun()
        for t in (95, 99, 100, 97, 95, 94, 100, 100, 60, 95, 95, 95, 95, 95):  # what is shorter is a spike
            self.hw.temp_c = t
            self.sec(c)
        self.ends(pf.Yield, "critical 95C", c)

    def test_critical_readings_that_do_not_follow_each_other_do_not_count_together(self):
        c = self.begun()
        self.hw.temp_c = 96
        self.sec(c, 3)
        self.hw.fail["temp"] = OSError("blip")
        self.sec(c)
        self.hw.fail.clear()
        self.sec(c, 5)
        self.ends(pf.Yield, "critical 96C", c)
        self.tearDown()
        self.setUp()
        c = self.begun()
        self.hw.temp_c = 96
        self.sec(c, 2)
        self.clock.t += 1.75  # one 2.75 s after the last
        self.sec(c, 5)
        self.ends(pf.Yield, "critical 96C", c)

    def test_hot_for_ten_seconds_yields(self):
        c = self.begun()
        self.hw.temp_c = 90
        self.sec(c, 10)
        self.ends(pf.Yield, "hot_c", c)

    def test_heat_during_verification_is_a_fault(self):
        c = self.begun(verified=False)
        self.hw.temp_c = 95
        self.sec(c, 5)
        self.ends(pf.Fault, "critical", c)

    def test_heat_without_a_complete_observation_is_a_fault(self):
        c = self.begun()
        self.hw.temp_c = 95
        self.sec(c, 5)
        self.hw.fail["rpm"] = OSError("x")
        self.ends(pf.Fault, "critical", c)

    def test_a_fan_fault_wins_over_heat(self):
        cases = {"stopped": (0, "fan stopped", 2), "floor": (700, "min_safe_rpm", 4), "slow": (1500, "below expected", 60)}
        for name, (rpm, text, n) in cases.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                c = self.begun()
                self.hw.temp_c, self.hw.fan = 69, rpm
                for _ in range(n):
                    try:
                        self.sec(c)
                    except pf.Fault:
                        break
                    snap = (c.zero_reads, c.floor_since, c.short_since)
                else:
                    self.fail("no fault")
                # the same run again, the last of its five critical seconds exactly on the observation that completes the fan fault
                ticks = _ + 1
                self.tearDown()
                self.setUp()
                c = self.begun()
                self.hw.temp_c = 95
                self.sec(c, max(0, 6 - ticks))
                self.hw.fan = rpm
                for left in range(ticks, 1, -1):
                    self.hw.temp_c = 95 if left <= 6 else 69
                    self.sec(c)
                self.assertTrue(any(snap))
                self.hw.temp_c = 95
                self.ends(pf.Fault, text, c)

    def test_thermal_priority_for_30_s_yields_only_while_it_is_hot(self):
        c = self.begun()
        self.hw.temp_c = 86
        self.sec(c, 4)
        self.assertFalse(c.th_high)
        self.sec(c)
        self.assertTrue(c.th_high)
        self.hw.temp_c = 82  # priority held (over 81), but no longer hot
        self.sec(c, 60)
        self.assertTrue(c.th_high)
        self.hw.temp_c = 86
        self.sec(c, 30)
        self.ends(pf.Yield, "thermal_high_c", c)

    def test_from_a_low_speed_to_thermal_priority_and_back(self):
        """Review 44: the low end is new. From the slowest curve and from the default one."""
        lo, hi = 1000, 4000
        for curve in (pf.everyday_floor([[1, lo], [2, hi]]), self.c0["curve"]):
            with self.subTest(curve):
                self.tearDown()
                self.setUp()
                self.c0 = dict(self.c0, curve=curve)
                self.guard()
                c = self.begun()
                self.hw.temp_c = 45
                self.sec(c, 200)
                self.assertLessEqual(abs(self.hw.rpm() - max(curve[0][1], 1100)), 300)  # RampFan ends at 1,100
                self.hw.temp_c = 86
                self.sec(c, 5)
                self.assertTrue(c.th_high)
                self.sec(c, 15)
                self.assertGreaterEqual(self.hw.rpm(), 3700)
                self.hw.temp_c = 83  # held
                self.sec(c, 300)
                self.assertTrue(c.th_high and self.hw.rpm() >= 3700)
                self.hw.temp_c = 74
                self.sec(c, 300)
                self.assertFalse(c.th_high)
                self.assertLessEqual(abs(self.hw.rpm() - pf.interp(curve, 74)), 400)

    def test_after_thermal_priority_the_target_comes_down_from_the_top_at_its_usual_rate(self):
        """2026-12-27: it had gone on falling under the top state that was held, and the speed then dropped by up to 1,900 RPM in one go."""
        c = self.begun()
        self.hw.temp_c = 50
        self.sec(c, 200)
        self.assertEqual(c.target, 1500)
        self.hw.temp_c, seen = 86, []
        for t in range(60):
            if t == 6:
                self.hw.temp_c = 50
            self.sec(c)
            seen.append((c.th_high, c.target))
        held = [x for high, x in seen if high]
        after = [x for high, x in seen[5:] if not high]
        self.assertTrue(len(held) >= 5 and set(held) == {4000}, seen)
        self.assertEqual(after[:3], [3950, 3900, 3850])
        self.assertLessEqual(max(a - b for a, b in zip(after, after[1:])), 50)

    def test_temperatures_around_the_limits_of_thermal_priority(self):
        for every in (1, 3, 5, 8, 20):
            with self.subTest(every):
                self.tearDown()
                self.setUp()
                c, low = self.begun(), []
                for t in range(900):
                    self.hw.temp_c = 86 if t // every % 2 else 80
                    self.sec(c)
                    if t > 120:
                        low.append(self.hw.rpm())
                self.assertGreaterEqual(min(low), 2700)

    def test_a_recorded_minute_of_heavy_work(self):
        """From the watched run of 2026-12-26 (package temperature, once a second): its end, two readings of 99 C, was a yield under the limits of then."""
        seen = (72, 69, 58, 78, 63, 66, 59, 61, 67, 61, 76, 61, 61, 62, 62, 63, 65, 62, 64, 64, 63, 80, 64, 70, 66, 79, 71, 64, 70, 66, 80, 68, 66, 66, 63, 65, 64, 72, 68, 67, 74, 70, 73, 67, 86, 88, 88,
                68, 74, 66, 68, 67, 72, 70, 68, 66, 68, 66, 84, 73, 72, 69, 72, 69, 68, 77, 88, 72, 69, 99, 99)
        c = self.begun()
        self.hw.temp_c = 55
        self.sec(c, 120)
        high = 0
        for i, t in enumerate(seen * 5):
            self.clock.t += (0.0, -0.01, 0.01)[i % 3]
            self.hw.temp_c = t
            self.sec(c)
            high += c.th_high
        self.assertEqual(high, 0)  # no burst in it has five readings; two were enough until watched run 8
        self.hw.temp_c = 99  # after these two it goes on
        self.clock.t += 0.01
        self.sec(c, 3)
        self.ends(pf.Yield, "critical", c)

    def test_the_recorded_quarter_of_an_hour(self):
        """Reviews 46, 394, and 49, 412: control ends after 5 s at 95 C or 10 s at 90 C, both by readings that follow each other, at that very reading, and never else: not at all as it
        was, and several times had it been 8 C warmer. Each end is answered at once by full speed; the last one is not, and its caps come in time."""
        for name, rec in [(f"{name} +{up}", [(t, None if c is None else min(100, c + up)) for t, c in rec]) for name, rec in heavy().items() for up in (0, 8)]:
            with self.subTest(name):
                want, got, since, prev, hot = [], [], None, None, None
                for t, c in rec:  # what must happen, by the readings alone
                    since = None if c is None or c < 95 else t if since is None or t - prev > 2.5 else since
                    hot = None if c is None or c < 90 else t if hot is None or t - prev > 2.5 else hot
                    prev = t
                    if since is not None and t - since >= 5 or hot is not None and t - hot >= 10:
                        want.append(t)
                        since = hot = None
                last, ctl = -1.0, None
                for t, c in rec:
                    if ctl is None:
                        self.tearDown()
                        self.setUp()
                        ctl = self.begun()
                    self.clock.t += t - last - 1  # sec() adds the one second
                    last = t
                    self.hw.fail.clear()
                    if c is None:
                        self.hw.fail["temp"] = OSError("x")
                    else:
                        self.hw.temp_c = c
                    try:
                        self.sec(ctl)
                    except pf.Yield as e:
                        got.append(t)
                        ctl, answered, end, caps = None, len(got) < len(want), self.clock.t, []
                        self.hw.fan, self.hw.cap_power = 5600 if answered else 1900, lambda: caps.append(self.clock.t) or True
                        with mock.patch.multiple(pf, kill_units=lambda *a, **k: True, busy_cgroups=lambda **k: []):
                            self.assertIs(pf.end_of_control(self.hw, str(e), False), answered)
                        self.assertEqual((self.hw.ovr, len(caps), answered and pf.owner_state()), (True, 0 if answered else 1, answered and "released"))
                        self.assertTrue(answered or 29 <= caps[0] - end <= 31, caps)
                self.assertEqual(got, want)
                self.assertEqual(bool(want), name.endswith("8"))

    def test_a_missing_reading_restarts_the_10_s(self):
        """Reviews 49 and 50, 412: as the evidence of a session counts them."""
        for how in ("temp", "rpm", "a gap"):
            with self.subTest(how):
                self.tearDown()
                self.setUp()
                c = self.begun()
                self.hw.temp_c = 91
                self.sec(c, 5)
                if how != "a gap":
                    self.hw.fail[how] = OSError("x")
                    self.sec(c)
                    self.hw.fail.clear()
                else:
                    self.clock.t += 1.75
                self.sec(c, 10)
                self.ends(pf.Yield, "hot_c", c)

    def test_the_10_s_are_those_of_the_temperatures(self):
        """Review 50, 412: a fan reading that takes long makes no heat longer, and one that takes too long begins it anew."""
        for slow, more in ((1.25, 0), (1.75, 10)):
            with self.subTest(slow):
                self.tearDown()
                self.setUp()
                c, real = self.begun(), self.hw.rpm
                self.hw.temp_c = 91
                self.sec(c, 9)
                self.hw.rpm = lambda: self.clock.sleep(slow) or real()
                self.sec(c)  # 9 s by the temperatures
                self.hw.rpm = real
                self.sec(c, more)
                self.ends(pf.Yield, "hot_c", c)

    def test_a_lower_or_missing_reading_restarts_the_30_s(self):
        for how in ("lower", "missing"):
            with self.subTest(how):
                self.tearDown()
                self.setUp()
                c = self.begun()
                self.hw.temp_c = 86
                self.sec(c, 25)
                if how == "lower":
                    self.hw.temp_c = 84
                else:
                    self.hw.fail["temp"] = OSError("x")
                self.sec(c)
                self.hw.temp_c = 86
                self.hw.fail.clear()
                self.sec(c, 30)
                self.ends(pf.Yield, "thermal_high_c", c)

    def test_the_guard_can_ask_for_a_yield(self):
        c = self.begun()
        self.ends(pf.Yield, "guard saw heat", c, yield_request=True)

    def test_a_request_of_another_guard_or_policy_is_not_followed_and_ends_control(self):
        for bad in ({"invocation": "OTHER"}, {"policy": "other"}, {"everyday": False}, {"mono": 1.0}):
            with self.subTest(bad):
                self.tearDown()
                self.setUp()
                c = self.begun()
                self.sec(c, 4, yield_request=True, **bad)
                self.ends(pf.Fault, "record of the guard", c, yield_request=True, **bad)

    def test_a_silent_guard_is_noticed_by_the_age_of_its_record(self):
        c = self.begun()
        self.sec(c, 4, silent=True)  # the last record is read again and again: it does not count again
        self.ends(pf.Fault, "record of the guard", c, silent=True)

    def test_a_guard_that_was_silent_and_came_back_is_a_fault(self):
        c = self.begun()
        self.sec(c, 4, silent=True)
        self.clock.t += 0.5
        self.ends(pf.Fault, "the guard was silent", c)

    def test_the_acquisition_does_not_renew_the_guard_record(self):
        """Review 33, 266: published at 0, accepted 2.5 s later, next at 6 s."""
        self.hw.temp_c, self.hw.fan = 50, RampFan(self.hw, self.clock)
        c = pf.Controller(self.hw, dict(self.c0), IDENT)
        self.authorise()
        t0 = self.clock.t
        self.clock.t += 2.5
        c.start()
        self.assertEqual(c.guard_mono, t0)
        self.clock.t = t0 + 4
        c.step()
        self.clock.t = t0 + 6
        self.guard()
        with self.assertRaisesRegex(pf.Fault, "the guard was silent"):
            c.step()

    def test_a_guard_silent_during_the_acquisition_is_noticed(self):
        """Review 34, 276: a stall between two checks, the guard publishes again just before the second."""
        for late, ok in ((2.0, True), (2.6, False)):
            with self.subTest(late):
                self.tearDown()
                self.setUp()
                self.hw.temp_c, self.hw.fan = 50, RampFan(self.hw, self.clock)
                self.hw.ovr = True
                c = pf.Controller(self.hw, dict(self.c0), IDENT)
                self.authorise()
                self.clock.t += 2.5

                def stall(state, who):
                    self.clock.t += late
                    self.guard(mono=self.clock.t)
                with mock.patch.object(pf, "set_owner", stall):
                    if ok:
                        c.start()
                    else:
                        with self.assertRaisesRegex(pf.Fault, "silent"):
                            c.start()

    def test_a_guard_silent_before_the_lock_is_noticed_too(self):
        """Review 35, 287: accepted 2.45 s old, then 2.6 s for the first readings, and a new record just before the first check."""
        self.hw.temp_c, self.hw.ovr = 50, True
        c = pf.Controller(self.hw, dict(self.c0), IDENT)
        self.authorise()
        self.clock.t += 2.45
        real, slow = self.hw.temp, [2.6]

        def temp():
            if slow:
                self.clock.t += slow.pop()
                self.guard(mono=self.clock.t)
            return real()
        with mock.patch.object(self.hw, "temp", temp), self.assertRaisesRegex(pf.Refuse, "silent"):
            c.start()
        self.assertEqual(self.hw.writes(), [])

    def test_a_guard_emergency_at_the_manual_acquisition_is_seen_at_once(self):
        self.hw.temp_c, self.hw.ovr = 50, True
        c = pf.Controller(self.hw, dict(self.c0), IDENT)
        self.authorise()
        real = self.hw.set_state
        self.hw.set_state = lambda *a: real(*a) or self.guard(emergency="x")
        with self.assertRaisesRegex(pf.Fault, "record not healthy"):
            c.start()

    def test_a_stop_during_the_start_takes_no_further_control(self):
        """Review 34, 283."""
        for where, exc, writes in (("record_run", pf.Refuse, []), ("set_owner", pf.Stopped, [("set_ovr", False)])):
            with self.subTest(where):
                self.tearDown()
                self.setUp()
                self.hw.temp_c, self.hw.ovr = 50, True
                self.hw.events.clear()
                c = pf.Controller(self.hw, dict(self.c0), IDENT)
                self.authorise()
                with mock.patch.object(pf, where, lambda *a, **k: pf._stop(None, None)), self.assertRaises(exc):
                    c.start()
                self.assertEqual(self.hw.writes(), writes)

    def test_a_stop_between_manual_mode_and_its_state(self):
        """Review 39, 293: the last operating write of the start is not made."""
        self.hw.temp_c, self.hw.ovr, real = 50, True, self.hw.set_manual
        self.hw.set_manual = lambda *a: real(*a) or pf._stop(None, None)
        c = pf.Controller(self.hw, dict(self.c0), IDENT)
        self.authorise()
        with self.assertRaises(pf.Stopped):
            c.start()
        self.assertEqual(self.hw.writes(), [("set_ovr", False), ("set_manual",)])

    def test_a_stall_of_the_manual_command_is_a_fault_before_a_stop(self):
        """Review 45, 293: the readings of the start are too old by then."""
        self.hw.temp_c, self.hw.ovr, real = 50, True, self.hw.set_manual

        def stall(*a):
            real(*a)
            self.clock.t += 4
            self.guard()
            pf._stop(None, None)
        self.hw.set_manual = stall
        c = pf.Controller(self.hw, dict(self.c0), IDENT)
        self.authorise()
        with self.assertRaisesRegex(pf.Fault, "stale"):
            c.start()
        self.assertEqual(self.hw.writes(), [("set_ovr", False), ("set_manual",)])

    def test_no_operating_write_after_a_stop(self):
        """Review 45, 385: a stop that comes inside a cycle, before its write and between manual mode and the state."""
        for where, writes in (("get_ovr", []), ("set_manual", [("set_manual",)])):
            with self.subTest(where):
                self.tearDown()
                self.setUp()
                c = self.begun()
                self.hw.events.clear()
                real = getattr(self.hw, where)
                setattr(self.hw, where, lambda *a: (real(*a), pf._stop(None, None))[0])
                c.manual_at = -1e9  # the manual command is due again
                with self.assertRaises(pf.Stopped):
                    self.sec(c)
                self.assertEqual(self.hw.writes(), writes)

    def test_a_stop_while_the_file_of_a_command_is_looked_for(self):
        """Review 46, 385: that search may take long; nothing is written after it."""
        for where, begun, writes in (("manual", False, [("set_ovr", False)]), ("state", False, [("set_ovr", False), ("set_manual",)]), ("manual", True, []), ("state", True, [("set_manual",)]), ("state", None, [])):
            with self.subTest(where, begun=begun):
                self.tearDown()
                self.setUp()
                self.hw.temp_c, self.hw.ovr = 50, True
                c = pf.Controller(self.hw, dict(self.c0), IDENT) if begun is False else self.begun()
                self.authorise()
                self.hw.events.clear()
                self.hw.looks = lambda what: pf._stop(None, None) if what == where else None
                c.manual_at = -1e9 if begun else 1e9  # the manual command is due again, or only the next state is
                with self.assertRaises(pf.Stopped):
                    c.start() if begun is False else self.sec(c, 60)
                self.assertEqual(self.hw.writes(), writes)

    def test_a_fault_of_the_start_wins_over_a_stop(self):
        self.hw.temp_c, self.hw.ovr = 50, True

        def both(state, who):
            pf._stop(None, None)
            self.guard(emergency="x")
        c = pf.Controller(self.hw, dict(self.c0), IDENT)
        self.authorise()
        with mock.patch.object(pf, "set_owner", both), self.assertRaisesRegex(pf.Fault, "record not healthy"):
            c.start()

    def test_a_write_that_makes_the_cycle_invalid_restarts_the_30_s(self):
        """Review 33, 267: the override cannot be read under the lock, at the manual reassertion. Review 52, 419: nor do the 10 s go on."""
        c = self.begun()
        self.hw.temp_c = 91
        self.sec(c, 5)
        c.manual_at = -1e9
        with mock.patch.object(pf, "guarded_write", lambda *a, **k: False):
            self.sec(c)
        self.assertEqual((c.valid, c.hot_since), (False, None))
        self.sec(c, 10)
        self.ends(pf.Yield, "hot_c", c)
        self.tearDown()
        self.setUp()
        c = self.begun()
        self.hw.temp_c = 86
        self.sec(c, 10)
        self.assertIsNotNone(c.th_run_since)
        c.manual_at = -1e9
        with mock.patch.object(pf, "guarded_write", lambda *a, **k: False):
            self.sec(c)
        self.assertEqual((c.valid, c.th_run_since), (False, None))

    def test_critical_heat_does_not_hide_a_lost_guard(self):
        for how in ({"silent": True}, {"emergency": "guard: x"}):
            with self.subTest(how):
                self.tearDown()
                self.setUp()
                c = self.begun()
                self.hw.temp_c = 96  # its five seconds are over at the very reading that finds the guard gone
                self.sec(c, 1 if "silent" in how else 5)
                if "silent" in how:
                    self.sec(c, 4, silent=True)
                self.ends(pf.Fault, "guard", c, **how)

    def test_a_guard_request_on_an_incomplete_observation_is_a_fault(self):
        c = self.begun()
        self.hw.fail["rpm"] = OSError("x")
        self.ends(pf.Fault, "guard saw heat", c, yield_request=True)

    def test_the_30_s_count_only_complete_observations_in_the_top_state(self):
        c = self.begun()
        self.hw.temp_c = 50
        while c.cur_state != 1:
            self.sec(c)
        self.hw.temp_c, self.hw.fail["rpm"] = 86, OSError("x")
        c.th_hot_n, c.th_hot_at = 3, c.temp_ok_at  # as after three hot readings: five seconds without a speed are a fault of their own
        self.sec(c, 2)  # thermal priority on, but nothing written: still state 1
        self.assertEqual((c.th_high, c.cur_state, c.th_run_since), (True, 1, None))
        self.hw.fail.clear()
        self.sec(c)  # writes state 2
        self.assertEqual((c.cur_state, c.th_run_since), (2, None))
        self.sec(c, 20)
        self.assertIsNotNone(c.th_run_since)
        self.hw.fail["rpm"] = OSError("x")
        self.sec(c)
        self.hw.fail.clear()
        self.sec(c, 30)
        self.ends(pf.Yield, "thermal_high_c", c)

    def test_a_guard_emergency_ends_control(self):
        self.ends(pf.Fault, "guard emergency", self.begun(), emergency="guard: x")

    def test_a_guard_emergency_ends_control_whatever_its_policy(self):
        """Review 56, 431: by the first look."""
        self.ends(pf.Fault, "guard emergency", self.begun(), emergency="guard: x", policy="x")

    def test_start_needs_a_guard_with_the_same_policy(self):
        self.guard(policy="other")
        with self.assertRaisesRegex(pf.Refuse, "another configuration"):
            c = pf.Controller(self.hw, dict(self.c0), IDENT)
            self.authorise()
            c.start()
        self.assertEqual(self.hw.writes(), [])

    def test_the_start_is_published_before_the_override_goes_off(self):
        self.hw.ovr, seen, real = True, [], self.hw.set_ovr

        def set_ovr(on):
            seen.append(pf.read_json(pf.STATUS)["mode"])
            real(on)
        self.hw.set_ovr = set_ovr
        self.begun(verified=False)
        self.assertEqual(seen, ["verifying"])

    def test_a_start_that_cannot_be_published_never_turns_the_override_off(self):
        for name in ("STATUS", "EVERYDAY_RUN"):
            with self.subTest(name):
                self.hw.ovr, real = True, pf.write_json_atomic

                def write(path, obj, *a, _bad=getattr(pf, name)):
                    if path == _bad:
                        raise OSError("disk full")
                    return real(path, obj, *a)
                with mock.patch.object(pf, "write_json_atomic", write), self.assertRaisesRegex(pf.Refuse, "publish"):
                    self.begun(verified=False)
                self.assertEqual((self.hw.ovr, self.hw.writes()), (True, []))

    def test_modes_do_not_mix(self):
        """A test controller refuses an everyday guard as well: that guard would not know it."""
        self.guard()
        c = pf.Controller(self.hw, cfg(require_guard=True), IDENT)
        self.authorise()
        with self.assertRaisesRegex(pf.Refuse, "another configuration"):
            c.start()
        c = pf.Controller(self.hw, cfg(require_guard=False), IDENT)
        self.authorise()
        with self.assertRaisesRegex(pf.Refuse, "another configuration"):  # guardless, and that guard is there
            c.start()
        with self.assertRaisesRegex(pf.Refuse, "another configuration"):
            pf._experiment_pre(self.hw, cfg(require_guard=False), IDENT)
        with mock.patch.object(pf, "other_guard", lambda *a: False), self.assertRaisesRegex(pf.Refuse, "not running healthy"):
            c = pf.Controller(self.hw, cfg(require_guard=True), IDENT)  # and again under the lock
            c.start()
        self.guard(everyday=False, policy="any other test configuration")
        c = pf.Controller(self.hw, cfg(require_guard=True), IDENT)
        self.authorise()
        c.start()

    def test_probe_and_calibrate_refuse_and_keep_the_results_of_this_boot(self):
        for fn, out in ((pf.probe, pf.PROBE), (pf.calibrate, pf.CALIB)):
            before = pf.read(out)
            with self.assertRaisesRegex(pf.Refuse, "everyday"):
                fn(self.hw, self.c0, IDENT)
            with mock.patch.multiple(pf, load_config=lambda: dict(self.c0), in_unit=lambda u: True, acquire_lock=lambda: None,
                                     Hw=lambda: self.hw, identity=lambda hw: IDENT):
                self.assertEqual(pf.main(["prox-fan", fn.__name__]), pf.EXIT_REFUSED)
            self.assertEqual(pf.read(out), before)
        self.assertEqual(self.hw.writes(), [])

    def run_to_the_end(self, temp, spun=True, stop_at=None, kill=lambda *a, **k: True):
        """pf.run() with the real loop, starting verified; returns the exit code."""
        with open(self.dir + "/conf", "w") as f:
            json.dump(self.c0, f)
        self.hw.ovr, self.hw.temp_c = True, 50
        self.hw.fan = lambda: (5600 if spun else 1910) if self.hw.ovr else 4000
        self.authorise()
        n = [0]

        def nap(s):
            self.clock.t += s
            self.guard()
            n[0] += 1
            if n[0] == 30:
                self.hw.temp_c = temp
            if n[0] > 300 or n[0] == stop_at:
                pf._stop(None, None)
        with mock.patch.multiple(pf, CONF=self.dir + "/conf", Hw=lambda: self.hw, in_unit=lambda u: True, acquire_lock=lambda: None,
                                 identity=lambda hw: IDENT, sleep=nap, kill_units=kill, busy_cgroups=lambda **k: [],
                                 load_config=lambda: dict(self.c0)), mock.patch.dict(os.environ, INVOCATION_ID="CTLINV"):
            return pf.run()

    def hook(self, result, code, status):
        """ExecStopPost of prox-fan.service."""
        env = dict(INVOCATION_ID="CTLINV", SERVICE_RESULT=result, EXIT_CODE=code, EXIT_STATUS=str(status))
        with mock.patch.dict(os.environ, env):
            return pf.run_ended(self.hw)

    def test_a_stop_ends_the_run_between_two_cycles(self):
        self.assertEqual(self.run_to_the_end(50, stop_at=20), pf.EXIT_STOPPED)
        self.assertEqual((pf.read_json(pf.EVERYDAY_RUN)["end"], self.hw.ovr, os.path.exists(pf.INHIBIT)), (0, True, False))

    def test_a_stop_during_the_start_ends_as_a_stop(self):
        with mock.patch.object(pf, "set_owner", lambda *a: pf._stop(None, None)):
            self.assertEqual(self.run_to_the_end(50), pf.EXIT_STOPPED)
        self.assertEqual((pf.read_json(pf.EVERYDAY_RUN)["end"], self.hw.ovr, os.path.exists(pf.INHIBIT)), (0, True, False))
        self.assertNotIn(("set_manual",), self.hw.writes())

    def test_a_stop_does_not_replace_a_fault(self):
        """Review 33, 263: the stop signal arrives while the hardware lock lets a fault out."""
        real, armed = pf.hw_lock, []

        @contextlib.contextmanager
        def lock(*a, **kw):
            try:
                with real(*a, **kw) as held:
                    yield held
            except pf.Fault:
                armed.append(True)
                pf._stop(None, None)
                raise

        def turned_on():  # the override goes on just before an operating write
            self.hw.ovr = True
            raise pf.Fault("FanCtrlOvrd turned on outside prox-fan")
        with mock.patch.object(pf, "hw_lock", lock), mock.patch.object(pf.Controller, "_reassert", lambda ctl, st: turned_on()):
            self.assertEqual(self.run_to_the_end(50), pf.EXIT_FAULT)
        self.assertEqual(armed, [True])
        self.assertIn("turned on outside", pf.read(pf.INHIBIT))

    def test_a_refused_start_is_recorded_with_its_nonce(self):
        self.hw.temp_c = 76
        with mock.patch.multiple(pf, Hw=lambda: self.hw, in_unit=lambda u: True, acquire_lock=lambda: None, identity=lambda hw: IDENT,
                                 load_config=lambda: dict(self.c0)), mock.patch.dict(os.environ, INVOCATION_ID="CTLINV"):
            self.authorise()
            self.hw.ovr = True
            self.assertEqual(pf.run(), pf.EXIT_REFUSED)
        rec = pf.read_json(pf.EVERYDAY_RUN)
        self.assertEqual((rec["nonce"], rec["end"], rec["warm"], self.hw.writes()), ("n", pf.EXIT_REFUSED, True, []))  # the one refusal that `fan boot` waits for
        self.assertEqual(self.hook("exit-code", "exited", pf.EXIT_REFUSED), 0)
        self.assertEqual((pf.read_json(pf.EVERYDAY_RUN)["confirmed"], os.path.exists(pf.INHIBIT)), (True, False))

    def test_a_refusal_for_anything_but_the_heat_says_so(self):
        """Review 46, 398."""
        pf.set_inhibit("x")
        self.assertEqual(self.run_to_the_end(50), pf.EXIT_REFUSED)
        self.assertIs(pf.read_json(pf.EVERYDAY_RUN)["warm"], False)

    def test_a_run_is_open_on_the_disk_until_its_end_is_confirmed(self):
        """Review 46, 400: from before the override goes off; what a reset leaves of it blocks the next start until it was reviewed."""
        real, before = pf.write_json_atomic, []

        def write(path, obj):
            if path == pf.OPEN:
                before.append((self.hw.ovr, list(self.hw.writes())))
            real(path, obj)
        with mock.patch.object(pf, "write_json_atomic", write):
            self.assertEqual(self.run_to_the_end(96), pf.EXIT_YIELD)
        self.assertEqual((before, pf.read_json(pf.OPEN)["invocation"]), ([(True, [])], "CTLINV"))
        good = pf.read(pf.OPEN)
        self.assertEqual(self.hook("signal", "killed", "KILL"), 0)
        self.assertEqual((pf.blocked(), os.path.exists(pf.OPEN)), (True, True))
        pf.remove(pf.INHIBIT)
        pf.write_json_atomic(pf.OPEN, {"invocation": "OTHER"})
        self.assertEqual(self.hook("success", "exited", 8), 0)
        self.assertTrue(os.path.exists(pf.OPEN))  # that of another run
        for f in (pf.OPEN, pf.CLAIMED):
            with self.subTest(f):
                pf.remove(pf.OPEN)
                self.authorise()
                pf.write(f, good)
                self.hw.events.clear()
                with self.assertRaisesRegex(pf.Refuse, "clear-inhibit"):
                    pf.Controller(self.hw, dict(self.c0), IDENT).start()
                self.assertEqual(self.hw.writes(), [])
        pf.remove(pf.CLAIMED)
        pf.write(pf.OPEN, good)
        for running, there in ((True, True), (False, False)):
            with mock.patch.object(pf, "owner_running", lambda: running):
                self.assertEqual((pf.main(["prox-fan", "clear-inhibit"]), os.path.exists(pf.OPEN)), (0, there))
        self.guard()  # a fresh record: the commands above took their time
        self.assertEqual(self.run_to_the_end(96), pf.EXIT_YIELD, pf.read(pf.EVERYDAY_RUN))
        self.assertEqual((self.hook("success", "exited", 8), os.path.exists(pf.OPEN)), (0, False))

    def test_a_failed_restore_keeps_a_yield_unconfirmed_without_an_inhibit(self):
        pf.write_json_atomic(pf.EVERYDAY_RUN, {"invocation": "CTLINV", "end": 8})
        with mock.patch.object(pf, "restore_cmd", lambda hw: pf.EXIT_UNVERIFIED):  # and the disk took no inhibit
            self.assertEqual(self.hook("success", "exited", 8), pf.EXIT_UNVERIFIED)
        self.assertNotIn("confirmed", pf.read_json(pf.EVERYDAY_RUN))

    def test_an_inhibit_from_elsewhere_keeps_a_yield_unconfirmed(self):
        pf.write_json_atomic(pf.EVERYDAY_RUN, {"invocation": "CTLINV", "end": 8})
        pf.set_inhibit("another")
        self.assertEqual(self.hook("success", "exited", 8), 0)
        self.assertNotIn("confirmed", pf.read_json(pf.EVERYDAY_RUN))

    def test_ended_well_only_for_a_confirmed_own_refusal_or_yield(self):
        good = {"nonce": "N", "end": 8, "ending": 8, "confirmed": True, "reason": "r", "invocation": "I"}
        self.hw.ovr = True
        with mock.patch.object(pf, "writers_quiet", lambda timeout: True):
            for rec, ok in ((good, True), (dict(good, end=5, ending=5), True), (dict(good, nonce="M"), False), (dict(good, end=3, ending=3), False),
                            (dict(good, end=0, ending=0), True), (dict(good, end=4), False), (dict(good, invocation=None), False), (dict(good, confirmed=None), False),
                            ({"nonce": "N", "end": None}, False), (dict(good, end=None, confirmed=None), False)):
                with self.subTest(rec):
                    pf.write_json_atomic(pf.EVERYDAY_RUN, rec)
                    self.assertEqual(pf.ended_well(self.hw, "N") is not None, ok)
            pf.write_json_atomic(pf.EVERYDAY_RUN, good)
            self.hw.fan = 1900
            self.assertIsNone(pf.ended_well(self.hw, "N"))
            self.hw.fan = None
            pf.set_inhibit("x")
            self.assertIsNone(pf.ended_well(self.hw, "N"))
            pf.remove(pf.INHIBIT)
        with mock.patch.object(pf, "writers_quiet", lambda timeout: False):
            self.assertIsNone(pf.ended_well(self.hw, "N"))

    def test_ended_well_waits_for_the_stop_hook_to_leave(self):
        """Review 34, 275: confirmed, and the unit still deactivates."""
        self.hw.ovr, good = True, {"nonce": "N", "end": 8, "ending": 8, "confirmed": True, "invocation": "I"}
        for later, ok in (({}, True), ({"invocation": "J"}, False), ({"nonce": "M"}, False)):
            with self.subTest(later):
                pf.write_json_atomic(pf.EVERYDAY_RUN, good)
                answers = [False, False, True]

                def quiet(timeout):
                    pf.write_json_atomic(pf.EVERYDAY_RUN, dict(good, **later))
                    return answers.pop(0)
                with mock.patch.object(pf, "writers_quiet", quiet):
                    self.assertEqual(pf.ended_well(self.hw, "N") is not None, ok)
                self.assertEqual(len(answers), 0 if ok else 2)

    def test_the_hook_confirms_a_yield_and_only_then_is_it_shown(self):
        self.assertEqual(self.run_to_the_end(96), pf.EXIT_YIELD)
        self.assertNotIn("confirmed", pf.read_json(pf.EVERYDAY_RUN))
        self.assertEqual(self.hook("success", "exited", 8), 0)
        self.assertIs(pf.read_json(pf.EVERYDAY_RUN)["confirmed"], True)
        self.assertFalse(os.path.exists(pf.INHIBIT))

    def test_the_hook_inhibits_every_end_the_controller_did_not_record(self):
        run = {"invocation": "CTLINV", "end": None}
        cases = [(run, ("signal", "killed", "KILL"), True), (run, ("watchdog", "dumped", "ABRT"), True),
                 (run, ("success", "exited", 0), True),  # a stop signal that overtook a fault
                 (dict(run, end=8), ("signal", "killed", "KILL"), True), (dict(run, end=8), ("success", "exited", 0), True),
                 (dict(run, end=0), ("timeout", "exited", 0), True), (dict(run, end=0), ("success", "exited", 0), False),
                 (dict(run, end=8), ("success", "exited", 8), False),
                 (run, ("exit-code", "exited", pf.EXIT_REFUSED), True), (dict(run, end=pf.EXIT_REFUSED), ("exit-code", "exited", pf.EXIT_REFUSED), False),
                 (dict(run, invocation="OTHER"), ("signal", "killed", "KILL"), False),  # a test run: as in revision 13
                 (None, ("signal", "killed", "KILL"), False), ("broken", ("success", "exited", 0), True)]
        for rec, how, inhibited in cases:
            with self.subTest(rec=rec, how=how):
                for f in (pf.INHIBIT, pf.EVERYDAY_RUN):
                    pf.remove(f)
                if rec is not None:
                    pf.write_json_atomic(pf.EVERYDAY_RUN, rec)
                self.assertEqual(self.hook(*how), 0)
                self.assertEqual(os.path.exists(pf.INHIBIT), inhibited)
                self.assertTrue(self.hw.ovr)

    def test_the_hook_does_not_confirm_a_yield_without_full_speed(self):
        pf.write_json_atomic(pf.EVERYDAY_RUN, {"invocation": "CTLINV", "end": 8})
        self.hw.fan = 1900
        self.assertEqual(self.hook("success", "exited", 8), pf.EXIT_UNVERIFIED)
        self.assertNotIn("confirmed", pf.read_json(pf.EVERYDAY_RUN))

    def test_the_ending_record_is_complete_and_readable(self):
        seen, real = [], pf.end_of_control

        def end(*a):
            seen.append(pf.read_json(pf.STATUS))
            rec = pf.read_json(pf.EVERYDAY_RUN)  # `resume` waits for this end instead of aborting it
            self.assertEqual((rec["end"], rec["ending"], rec["nonce"]), (None, pf.EXIT_YIELD, "n"))
            self.clock.t += 20  # the recovery takes longer than a record stays fresh
            with mock.patch("builtins.print") as p:
                pf.show_status()
            seen.append(json.loads(p.call_args[0][0]))
            return real(*a)
        with mock.patch.object(pf, "end_of_control", end):
            self.run_to_the_end(96)
        self.assertEqual({k: seen[0][k] for k in ("mode", "invocation", "pid", "policy", "nonce")},
                         {"mode": "ending", "invocation": "CTLINV", "pid": os.getpid(), "policy": pf.policy(self.c0), "nonce": "n"})
        self.assertIn("critical 96C", seen[0]["reason"])
        self.assertEqual(seen[1]["mode"], "ending")

    def test_run_yields_without_inhibit_and_with_verified_full_speed(self):
        self.assertEqual(self.run_to_the_end(96), pf.EXIT_YIELD)
        self.assertFalse(os.path.exists(pf.INHIBIT))
        self.assertTrue(self.hw.ovr)
        self.assertEqual(pf.owner_state(), "released")
        rec = pf.read_json(pf.EVERYDAY_RUN)
        self.assertIn("critical 96C", rec["reason"])
        self.assertEqual({k: rec["last"][k] for k in ("temp_c", "valid", "mode", "nonce", "invocation")},
                         {"temp_c": 96, "valid": True, "mode": "curve", "nonce": "n", "invocation": "CTLINV"})  # the reading that decided
        self.assertNotIn(("cap_power",), self.hw.events)  # heat alone never lowers power

    def test_the_final_record_says_what_the_evidence_needs(self):
        """The log's losses as they stand after the recovery, and who was in the test load before it was killed."""
        there = {"from": 1.0, "to": 1.1, "by": {"prox-fan-load@4.service": ["1:2"]}}

        class Log:
            seq, dropped, errors = 0, 0, 0

            def __init__(self, path):
                pass

            def put(self, st):
                self.seq += 1
        killed = []

        def kill(units):
            killed.append(1)
            Log.errors = 1  # reported late
        with mock.patch.multiple(pf, CycleLog=Log, load_alive=lambda: {} if killed else there):
            self.assertEqual(self.run_to_the_end(96, kill=kill), pf.EXIT_YIELD)
        rec = pf.read_json(pf.EVERYDAY_RUN)
        self.assertEqual((rec["load"], rec["cycle_log"]), (there, {"seq": rec["last"]["cycle_seq"] - 1, "dropped": 0, "errors": 1}))

    def test_the_kill_does_not_wait_for_evidence(self):
        gate, killed, real = threading.Event(), [], pf.read
        self.addCleanup(gate.set)

        def read(path):
            if path.endswith("cgroup.procs"):
                gate.wait(20)
                raise FileNotFoundError(path)
            return real(path)

        def kill(units):
            killed.append(gate.is_set())
        with mock.patch.object(pf, "read", read):
            self.assertEqual(self.run_to_the_end(96, kill=kill), pf.EXIT_YIELD)
        self.assertEqual((killed[0], pf.read_json(pf.EVERYDAY_RUN)["load"]), (False, {}))

    def test_nothing_joins_the_collector_before_the_kill(self):
        """Every wait for a thread is recorded from the moment the collector is in its blocked read."""
        gate, inside, did, real, join = threading.Event(), threading.Event(), [], pf.read, threading.Thread.join
        self.addCleanup(gate.set)

        def read(path):
            if path.endswith("cgroup.procs"):
                inside.set()
                gate.wait(20)
                raise FileNotFoundError(path)
            return real(path)

        def joined(thread, timeout=None):
            did.append("join")
            return join(thread, timeout)

        def kill(units):
            if not did.count("kill"):
                self.assertTrue(inside.wait(10))  # the collector is there, and hangs
            did.append("kill")
        with mock.patch.object(pf, "read", read), mock.patch.object(threading.Thread, "join", joined):
            self.assertEqual(self.run_to_the_end(96, kill=kill), pf.EXIT_YIELD)
        self.assertEqual((did[0], pf.read_json(pf.EVERYDAY_RUN)["load"]), ("kill", {}))

    def test_when_the_override_was_seen_on(self):
        """By the time at which that reading began."""
        def on():
            self.clock.t += 0.25
            return True
        self.hw.get_ovr = on
        t = self.clock()
        with self.assertRaises(pf.Fault) as e:
            pf.guarded_write(self.hw, lambda: None)
        self.assertEqual((str(e.exception), e.exception.at), ("FanCtrlOvrd turned on outside prox-fan", t))

    def test_the_recovery_does_not_depend_on_the_last_observation(self):
        real = pf.Controller.status

        def status(ctl):
            if os.path.exists(pf.STATUS) and pf.read_json(pf.STATUS)["mode"] == "ending":
                raise RuntimeError
            return real(ctl)
        with mock.patch.object(pf.Controller, "status", status):
            self.assertEqual(self.run_to_the_end(96), pf.EXIT_YIELD)
        self.assertEqual((self.hw.ovr, pf.owner_state(), pf.read_json(pf.EVERYDAY_RUN)["last"]), (True, "released", None))

    def test_a_yield_without_full_speed_inhibits_and_caps(self):
        self.assertEqual(self.run_to_the_end(96, spun=False), pf.EXIT_UNVERIFIED)
        self.assertIn("recovery unresolved", pf.read(pf.INHIBIT))
        self.assertIn(("cap_power",), self.hw.events)


def is_cool(kw):
    """What a guard that has seen full speed for long enough says at the temperature of `kw`."""
    t = kw.get("temp_c", 50.0)
    return t is not None and t < 75


class TestAlways(FakeTime):
    """`always`: nobody is there, so nothing runs without the permanent watcher, over a boot or a shutdown either."""
    begun, sec, ends = TestEveryday.begun, TestEveryday.sec, TestEveryday.ends

    def guard(self, **kw):
        TestEveryday.guard(self, **dict({"pending": False, "owes": {}, "temp_c": 50.0, "cool": is_cool(kw), "rpm": 5600, "mean_c": 50.0, "full_since": 0.0, "full_at": kw.get("mono", time.monotonic()), "rest": [0.0, kw.get("mono", time.monotonic())]}, **kw))

    def setUp(self):
        super().setUp()
        self.c0 = everyday_cfg(auto_return=False, always=True)
        os.makedirs(pf.WATCH_RUN)
        self.guard()
        self.beat()

    def beat(self, **kw):
        watch_beat(self.clock.t, **kw)

    def test_the_setting(self):
        self.assertEqual(pf.validate(dict(self.c0)), self.c0)
        self.assertNotEqual(pf.policy(self.c0), pf.policy(dict(self.c0, always=False)))
        self.assertIs(pf.everyday(self.c0)["always"], True)
        for bad in (dict(cfg(), always=True), dict(self.c0, always=1)):
            with self.assertRaisesRegex(ValueError, "always"):
                pf.validate(bad)

    def test_no_start_without_a_watcher_at_rest(self):
        for name, make in (("none", lambda: pf.remove(pf.WATCH_RUN + "/watch.hb")), ("old", lambda: self.beat(mono=self.clock.t - 4)), ("of another time", lambda: self.beat(mono=self.clock.t + 9)),
                           ("dead", lambda: self.beat(pid=-5)), ("owes", lambda: self.beat(owed=1)), ("caps", lambda: self.beat(writers=1)), ("aborts", lambda: self.beat(aborting=True)), ("other power limits", lambda: self.beat(stock=False)), ("limits of a while ago", lambda: self.beat(stock_at=self.clock.t - 4)),
                           ("limits never read", lambda: self.beat(stock_at=None)),
                           ("limits read after its own report", lambda: self.beat(mono=self.clock.t - 1, judged=self.clock.t - 1, stock_at=self.clock.t - 0.5)),  # review 63, 450
                           ("limits read at another time", lambda: self.beat(stock_at=self.clock.t + 9)), ("no reserve", lambda: self.beat(reserve=False)),
                           *[("the reserve: " + k, lambda v=v: self.beat(held=v)) for k, v in {"has heard of more": {"rev": 8}, "holds a duty": {"owed": ["f"]}, "is of another watcher": {"invocation": "X"},  # review 61, 444
                                                                                              "is dead": {"pid": -5}, "answered long ago": {"at": self.clock.t - 6}, "answered at another time": {"at": self.clock.t + 9}}.items()],
                           ("no answer of the reserve", lambda: self.beat() or pf.remove(pf.WATCH_RUN + "/reserve.json")), ("nothing judged", lambda: self.beat(judged=None)),
                           ("not judged since the guard is well", lambda: self.beat() or self.guard(healthy_since=self.clock.t + 0.1)),
                           ("judged after its own report", lambda: self.beat(mono=self.clock.t - 1, judged=self.clock.t - 0.5)), ("judged before time", lambda: self.beat(judged=-1.0)),  # review 62, 447
                           *[(f"the guard is well since {x!r}", lambda x=x: self.beat() or self.guard(healthy_since=x)) for x in (None, -1.0, "x")],
                           ("no such field", lambda: pf.write_json_atomic(pf.WATCH_RUN + "/watch.hb", {"mono": self.clock.t, "pid": os.getpid()})),
                           ("capped before", lambda: self.beat() or pf.write_json_atomic(pf.WATCH_RUN + "/power.json", {}))):
            with self.subTest(name):
                make()
                self.assertFalse(pf.watcher_ready(pf.read_guard()))
                self.hw = FakeHw(ovr=True)
                c = pf.Controller(self.hw, dict(self.c0), IDENT)
                self.authorise()
                with self.assertRaisesRegex(pf.Refuse, "permanent watcher"):
                    c.start()
                self.assertEqual(self.hw.writes(), [])
                self.guard()
        pf.remove(pf.WATCH_RUN + "/power.json")
        self.beat(held={"at": self.clock.t - 5.9})
        self.assertEqual((pf.watcher_ready(pf.read_guard()), pf.watcher_ready(), pf.watcher_ready({})), (True, True, False))  # before there is a guard, too; and with one that does not say since when
        self.beat()
        self.guard()
        self.hw = FakeHw(ovr=True)
        self.authorise()
        with mock.patch.object(pf, "RESTORING", self.dir + "/restoring"):  # review 48, 399: begun since the start was asked for
            pf.write(pf.RESTORING, "{}")
            with self.assertRaisesRegex(pf.Refuse, "power limits back"):
                pf.Controller(self.hw, dict(self.c0), IDENT).start()
        self.assertEqual(self.hw.writes(), [])

    def test_only_the_heat_is_worth_another_try(self):
        """Review 63, 448: before anything is submitted, by one record of the guard, and only with a watcher and a reserve at rest.
        Review 64 as well: the record says itself whether the machine is cool, contradicts itself nowhere, and is not too old when everything was read."""
        hot, warm = dict(healthy=False, healthy_since=None, pending=False, owes={}, temp_c=92.0, full_since=1.0, full_at=self.clock.t - 4, cool=False), dict(pending=False, owes={}, cool=False, full_since=1.0, full_at=self.clock.t - 4)
        t = self.clock.t
        for name, guard, beat, temp, kind in (
                ("hot", hot, {}, 92, pf.NotYet), ("warm", warm, {}, 70, pf.NotYet), ("hot, no reserve", hot, {"reserve": False}, 92, pf.Refuse), ("warm, no reserve", warm, {"reserve": False}, 70, pf.Refuse),
                ("cold, no reserve", warm, {"reserve": False}, 50, pf.Refuse), ("hot, a dead reserve", hot, {"held": {"pid": -5}}, 92, pf.Refuse), ("hot, a duty there", hot, {"held": {"owed": ["f"]}}, 92, pf.Refuse),
                ("hot, other limits", hot, {"stock": False}, 92, pf.Refuse), ("hot, old limits", hot, {"stock_at": t - 4}, 92, pf.Refuse), ("warm, not judged since", dict(warm, healthy_since=t + 0.1), {}, 70, pf.Refuse),
                ("hot, an emergency", dict(hot, emergency="x"), {}, 92, pf.Refuse), ("hot and waits", dict(hot, pending=True), {}, 92, pf.Refuse), ("hot and owes", dict(hot, owes={"heat": 1.0}), {}, 92, pf.Refuse),
                ("warm and waits", dict(warm, pending=True), {}, 70, pf.Refuse), ("hot, other settings", dict(hot, policy="x"), {}, 92, pf.Refuse), ("hot, another one", dict(hot, invocation="X"), {}, 92, pf.Refuse),
                ("hot, an old record", dict(hot, mono=t - 4), {}, 92, pf.Refuse), ("one that could not be read, then hot", hot, {}, 92, pf.Refuse),
                ("warm, no word on that", dict(pending=False, owes={}), {}, 70, pf.Refuse), ("warm, null", dict(warm, cool=None), {}, 70, pf.Refuse), ("warm, a number", dict(warm, cool=0), {}, 70, pf.Refuse),
                ("hot, no word on that", {k: v for k, v in hot.items() if k != "cool"}, {}, 92, pf.Refuse), ("hot, null", dict(hot, cool=None), {}, 92, pf.Refuse), ("hot, a number", dict(hot, cool=0), {}, 92, pf.Refuse),
                ("cold, no word on that", dict(pending=False, owes={}), {}, 50, pf.Refuse), ("cold and waits", dict(warm, pending=True), {}, 50, pf.Refuse), ("cold and owes", dict(warm, owes={"heat": 1.0}), {}, 50, pf.Refuse),
                ("cold, other settings", dict(warm, policy="x"), {}, 50, pf.Refuse), ("cold, a slow reading", dict(warm, mono=t - 2.9), {}, 50, pf.Refuse), ("cold, a slow reading, old limits", warm, {"stock_at": t - 2.9}, 50, pf.Refuse),
                ("hot and healthy, gone after the first look", dict(hot, healthy=True, healthy_since=0.0, pid=-9), {}, 92, pf.Refuse),
                ("hot and healthy, not at full speed", dict(hot, healthy=True, healthy_since=0.0, full_since=None), {}, 70, pf.Refuse),
                ("hot, and says cool without a word on full speed", dict(hot, cool=True, full_at=None), {}, 92, pf.Refuse), ("hot, the fan slow", dict(hot, rpm=3000), {}, 92, pf.Refuse),  # review 74, 466
                ("hot, just at full speed", dict(hot, rpm=4500), {}, 92, pf.NotYet), ("hot, no fan speed", dict(hot, rpm=None), {}, 92, pf.Refuse), ("hot, full speed at another time", dict(hot, full_at=0.5), {}, 92, pf.Refuse),
                ("warm, healthy by no full speed", dict(warm, full_since=None, rpm=3000), {}, 70, pf.Refuse), ("warm, no word on full speed", dict(pending=False, owes={}, cool=False), {}, 70, pf.Refuse),  # review 75, 467
                *[(f"{name}, {k} {v!r}", dict(rec, **{k: v}), {}, temp, pf.Refuse) for name, rec, temp in (("hot", hot, 92), ("warm", warm, 70), ("cold", warm, 50))  # review 76, 468
                  for k, v in (("temp_c", 125.1), ("temp_c", 4.9), ("temp_c", "x"), ("rpm", 20001), ("rpm", True), ("mean_c", 4.9), ("mean_c", 126), ("mean_c", "x"))],
                ("hot, the most that can be read", dict(hot, temp_c=125, mean_c=125, rpm=20000), {}, 92, pf.NotYet), ("warm, the least that can be read", dict(warm, temp_c=5, mean_c=5, rpm=4500), {}, 70, pf.NotYet),
                ("cold, healthy by no full speed", dict(warm, full_since=None, rpm=3000), {}, 50, pf.Refuse),
                ("warm, healthy without a temperature", dict(warm, temp_c=None), {}, 70, pf.Refuse), ("warm, healthy without a fan speed", dict(warm, rpm=None), {}, 70, pf.Refuse), ("warm, the same", dict(warm, cool=True, full_since=1.0), {}, 76, pf.Refuse),  # review 72, 463
                ("warm, too long ago", dict(warm, cool=True, full_since=1.0, full_at=t - 5, temp_c=70.0, rpm=5600, mean_c=70.0), {}, 76, pf.NotYet),
                ("warm, not for long enough", dict(warm, cool=True, full_since=t - 299.9, full_at=t, temp_c=70.0, rpm=5600, mean_c=70.0), {}, 74, pf.Refuse),  # review 73, 465
                ("hot and healthy", dict(hot, healthy=True, healthy_since=0.0), {}, 92, pf.Refuse), ("hot, just in time", dict(hot, mono=t - 2.9), {}, 92, pf.NotYet),
                ("hot, a slow lookup", dict(hot, mono=t - 2.9, pid=-7), {}, 92, pf.Refuse), ("warm, just in time", dict(warm, mono=t - 2.9), {"stock_at": t - 2.9}, 70, pf.NotYet),
                ("warm, a slow reading", dict(warm, mono=t - 2.9), {}, 70, pf.Refuse), ("warm, a slow reading, old limits", warm, {"stock_at": t - 2.9}, 70, pf.Refuse)):
            with self.subTest(name):
                self.clock.t, hw = t, FakeHw(ovr=True, temp=temp)
                if "slow reading" in name:
                    hw.temp = lambda: self.clock.sleep(0.2) or temp
                TestEveryday.guard(self, **guard)  # what a case does not name is not there
                self.beat(**beat)
                real, first, there = pf.read_json, ["then" in name], [True]

                def read(path):
                    if path == pf.GUARD_STATUS and first.pop() if first else False:
                        raise OSError("x")
                    return real(path)
                with mock.patch.multiple(pf, read_json=read, load_config=lambda *a: dict(self.c0), qualify=lambda *a: [], identity=lambda hw: IDENT, session_left=lambda: None, other_guard=lambda *a: False,
                                         pid_alive=lambda pid: pid == os.getpid() or pid == -7 and self.clock.sleep(0.2) is None or pid == -9 and there != [] and there.pop()), self.assertRaises(pf.Refuse) as cm:
                    pf._resume(hw)
                self.assertIs(type(cm.exception), kind, cm.exception)
                self.assertFalse(os.path.exists(pf.RESUME_AUTH))

    @unittest.skipIf(os.name == "nt", "there is no /proc")
    def test_a_process_that_has_ended_is_not_there(self):
        """Review 62, 444: although its parent has not taken note yet, and /proc still has it."""
        p = subprocess.Popen([sys.executable, "-c", ""])
        self.addCleanup(p.wait)
        os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)
        self.assertTrue(os.path.isdir(f"/proc/{p.pid}"))
        with mock.patch.object(pf, "pid_alive", PID_ALIVE):
            for held, kw in (({"pid": p.pid}, {}), ({}, {"pid": p.pid})):
                self.guard()
                self.beat(held=held, **kw)
                self.hw = FakeHw(ovr=True)
                self.authorise()
                with self.assertRaisesRegex(pf.Refuse, "permanent watcher"):
                    pf.Controller(self.hw, dict(self.c0), IDENT).start()
                self.assertEqual(self.hw.writes(), [])
            self.beat()
            self.assertTrue(pf.watcher_ready(pf.read_guard()))
            for bad in ("x", None, 0, -5):
                self.assertFalse(pf.pid_alive(bad))

    def test_every_age_is_judged_at_the_end(self):
        """Review 49, 406: what grew old, or changed, while the disk was slow admits nothing; and only heat that nothing else goes with is worth another try (413)."""
        good = lambda: (self.guard(mono=self.clock.t), self.beat())
        hot = dict(healthy=False, pending=False, owes={}, temp_c=95, full_since=1.0)
        old = lambda s, **k: lambda: (good(), self.guard(mono=self.clock.t - s), self.beat(stock_at=self.clock.t - s, **k))
        cases = (("quick", old(1.7), 0, pf.Refuse, None, None), ("slow", good, 1.2, pf.Refuse, None, None),
                 ("old limits", lambda: (good(), self.beat(stock_at=self.clock.t - 2)), 1.2, pf.Refuse, pf.Refuse, "permanent watcher"),
                 ("an old beat", lambda: (good(), self.beat(mono=self.clock.t - 2)), 1.2, pf.Fault, pf.Fault, "permanent watcher"),
                 ("an old guard", lambda: (good(), self.guard(mono=self.clock.t - 2)), 1.2, pf.Refuse, pf.Refuse, "guard record"),
                 ("an old answer of the reserve", lambda: (good(), self.beat(held={"at": self.clock.t - 5})), 1.2, pf.Refuse, pf.Refuse, "permanent watcher"),
                 ("one that is just in time", lambda: (good(), self.beat(held={"at": self.clock.t - 4.5})), 1.2, pf.Refuse, None, None),
                 ("a duty in the reserve meanwhile", good, lambda: self.beat(held={"rev": 8, "owed": ["f"]}), pf.Refuse, pf.Refuse, "permanent watcher"),
                 ("old readings", good, 3.1, pf.Refuse, pf.Refuse, "stale"),
                 ("other limits meanwhile", good, lambda: self.beat(stock=False), pf.Refuse, pf.Refuse, "permanent watcher"),
                 ("which control survives", good, lambda: self.beat(stock=False), pf.Fault, None, None),
                 ("hot meanwhile", good, lambda: self.guard(**hot), pf.Refuse, pf.NotYet, "guard record"),
                 ("hot and more", good, lambda: self.guard(**dict(hot, pending=True)), pf.Refuse, pf.Refuse, "guard record"),
                 ("hot and a duty", good, lambda: self.guard(**dict(hot, owes={"heat": 1.0})), pf.Refuse, pf.Refuse, "guard record"),
                 ("hot, no word on cool", good, lambda: self.guard(**dict(hot, cool=None)), pf.Refuse, pf.Refuse, "guard record"),  # review 67, 457
                 ("well, and pending", good, lambda: self.guard(pending=True), pf.Refuse, pf.Refuse, "guard record"), ("well, and a duty", good, lambda: self.guard(owes={"heat": 1.0}), pf.Refuse, pf.Refuse, "guard record"),
                 ("well, no word on cool", good, lambda: self.guard(cool=None), pf.Refuse, pf.Refuse, "guard record"), ("well, and not cool", good, lambda: self.guard(cool=False), pf.Refuse, None, None),
                 ("pending under control", good, lambda: self.guard(pending=True, owes={"heat": 1.0}), pf.Fault, None, None),
                 ("hot and other limits", good, lambda: (self.guard(**hot), self.beat(stock=False)), pf.Refuse, pf.Refuse, "permanent watcher"),  # review 50, 413
                 ("hot and no reserve", good, lambda: (self.guard(**hot), self.beat(reserve=False)), pf.Refuse, pf.Refuse, "permanent watcher"),
                 ("hot and old readings", good, lambda: (self.clock.sleep(3.1), self.beat(), self.guard(**hot)), pf.Refuse, pf.Refuse, "stale"),
                 ("hot under control", good, lambda: self.guard(**hot), pf.Fault, pf.Fault, "guard record"),
                 ("hot, already published", good, lambda: self.guard(**hot), pf.Refuse, pf.Refuse, "guard record"))
        for name, make, slow, exc, kind, why in cases:
            with self.subTest(name):
                c = pf.Controller(FakeHw(ovr=True), dict(self.c0), IDENT)
                c.nonce = "n" if "published" in name else None
                make()

                def blocked():
                    if callable(slow):
                        slow()
                    else:
                        self.clock.t += slow
                        if slow > 3:
                            good()
                    return False
                since = self.clock.t
                with mock.patch.object(pf, "blocked", blocked):
                    if kind is None:
                        c._acquire_check(since, "GUARDINV", exc)
                    else:
                        with self.assertRaisesRegex(Exception, why) as cm:
                            c._acquire_check(since, "GUARDINV", exc)
                        self.assertIs(type(cm.exception), kind)

    def test_heat_hides_no_other_refusal(self):
        """Review 50, 413: only a start that nothing but the heat stands against is worth another try, wherever the heat is seen first."""
        hot = dict(healthy=False, pending=False, owes={}, temp_c=95, full_since=1.0)
        rest = dict(pending=False, owes={}, cool=False)
        for name, guard, beat, temp, kw, kind, why in (
                ("hot", hot, {}, 95, {}, pf.NotYet, "guard record"), ("warm", {}, {}, 80, {}, pf.NotYet, "start_max_c"), ("not cool", rest, {}, 50, {"guard": "GUARDINV"}, pf.NotYet, "cool for long"),
                ("hot, no reserve", hot, {"reserve": False}, 95, {}, pf.Refuse, "permanent watcher"), ("warm, other limits", {}, {"stock": False}, 80, {}, pf.Refuse, "permanent watcher"),
                ("hot, another guard", hot, {}, 95, {"guard": "OTHER"}, pf.Refuse, "began with"), ("hot, a duty", dict(hot, owes={"heat": 1.0}), {}, 95, {}, pf.Refuse, "not running healthy"),
                ("a session restores", hot, {}, 95, {}, pf.Refuse, "power limits back"), ("stopped", hot, {}, 95, {}, pf.Refuse, "stopped")):
            with self.subTest(name):
                self.guard(**guard)
                self.beat(**beat)
                self.hw = FakeHw(ovr=True, temp=temp)
                self.authorise()
                if name == "stopped":
                    pf._stop_asked.append(True)
                with mock.patch.object(pf, "RESTORING", self.dir if "restores" in name else self.dir + "/none"), self.assertRaisesRegex(pf.Refuse, why) as cm:
                    pf.Controller(self.hw, dict(self.c0), IDENT).start(**dict(kw, again=lambda: self.fail("asked")) if kw else {})
                self.assertIs(type(cm.exception), kind)
                self.assertEqual((self.hw.writes(), os.path.exists(pf.RESUME_AUTH)), ([], True))
        pf._stop_asked.clear()
        self.guard(**rest)
        self.beat()
        real = pf.guard_admits  # and what goes wrong after the first look under the lock
        self.hw = FakeHw(ovr=True)
        with mock.patch.object(pf, "guard_admits", lambda *a: (real(*a), self.beat(reserve=False))[0]), self.assertRaisesRegex(pf.Refuse, "permanent watcher"):
            pf.Controller(self.hw, dict(self.c0), IDENT).start(again=lambda: self.fail("asked"), guard="GUARDINV")
        self.assertEqual(self.hw.writes(), [])
        self.guard(**dict(rest, cool=True, temp_c=50.0, full_since=0.0, full_at=self.clock.t))  # and after the reservation (435)
        self.beat()

        def again():
            self.guard(**rest)
            self.beat(reserve=False)
            return "n"
        with self.assertRaisesRegex(pf.Refuse, "permanent watcher") as cm:
            pf.Controller(self.hw, dict(self.c0), IDENT, 2).start(again=again, guard="GUARDINV")
        self.assertEqual((type(cm.exception), self.hw.writes()), (pf.Refuse, []))

    def test_a_record_of_the_guard_that_cannot_be_read_is_no_heat(self):
        """Reviews 51 and 52, 413: whatever the next one says, and one of other settings is no guard of this start either."""
        ok = {"healthy": True, "temp_c": 60}
        for back in (False, True):
            for bad, kind, why in ((OSError("x"), pf.Refuse, "not running healthy"), ({}, pf.Refuse, "not running healthy"), ([], pf.Refuse, "not running healthy"), (dict(ok, policy="x"), pf.Refuse, "not running healthy"), (dict(ok, policy=None), pf.Refuse, "not running healthy"),
                                   (dict(ok, everyday=False), pf.Refuse, "not running healthy"), ({"emergency": "x"}, pf.Fault if back else pf.Refuse, "emergency: x" if back else "not running healthy")):
                with self.subTest(bad, back=back):
                    self.guard(healthy=False, pending=False, owes={}, temp_c=95, full_since=1.0)
                    self.beat()
                    self.hw = FakeHw(ovr=True, temp=95)
                    self.authorise()
                    real, first = pf.read_json, [bad]

                    def once(path):
                        if path == pf.GUARD_STATUS and first:
                            v = first.pop()
                            if isinstance(v, OSError):
                                raise v
                            return dict(real(path), **v) if v else v
                        return real(path)
                    kw = {"again": lambda: self.fail("asked"), "guard": "GUARDINV"} if back else {}
                    with mock.patch.multiple(pf, read_json=once, other_guard=lambda *a: False), self.assertRaisesRegex(pf.Refuse if kind is pf.Refuse else pf.Fault, why) as cm:
                        pf.Controller(self.hw, dict(self.c0), IDENT).start(**kw)
                    self.assertEqual((type(cm.exception), first, self.hw.writes(), os.path.exists(pf.RESUME_AUTH)), (kind, [], [], True))

    def test_control_ends_when_the_watcher_is_silent(self):
        real = self.clock.sleep

        def sleep(s):
            real(s)
            self.beat()
        with mock.patch.multiple(pf, sleep=sleep, full_now=lambda hw: self.clock.t, FULL_RPM_MIN=3900):  # this fan knows no full speed
            c = self.begun(verified=False)
        while not (c.verified and c.valid):
            self.beat()
            self.sec(c)
        for _ in range(20):
            self.beat(owed=1)  # it waits for something: that is its own business now
            self.sec(c)
        t0 = pf.read_json(pf.WATCH_RUN + "/watch.hb")["mono"]
        self.ends(pf.Fault, "the permanent watcher is silent", c, 20)
        self.assertTrue(pf.WATCH_LOST_S <= self.clock.t - t0 < pf.WATCH_LOST_S + 1, self.clock.t - t0)

    def test_a_calibration_carried_over_a_boot(self):
        """Only by the operator, and only while everything it was made on is the same."""
        dmi = {"product_name": "P", "board_name": "B", "bios_version": "1", "bios_date": "D"}
        later = dict(IDENT, boot_id="BOOT2")
        why = lambda ident=later: pf.qualify(self.hw, dict(self.c0), ident)
        with mock.patch.multiple(pf, machine=lambda: dict(dmi), load_config=lambda: dict(self.c0), identity=lambda hw: now[0]):
            now = [later]
            self.assertTrue(why())
            with self.assertRaises(pf.Refuse):
                pf.carry(self.hw)  # not on another boot than its own
            self.assertFalse(os.path.exists(pf.CARRY))
            now[0] = IDENT
            self.assertEqual((pf.carry(self.hw), why(), why(IDENT)), (0, [], []))
            for k, v in (("kernel", "7.0.15-1-pve"), ("srcversion", "OTHER"), ("fan_control", 1)):
                self.assertTrue(why(dict(later, **{k: v})), k)
            dmi["bios_version"] = "2"
            self.assertTrue(why())
            self.assertEqual(why(IDENT), [])
            dmi["bios_version"] = "1"
            for f in (pf.CALIB, pf.PROBE):
                old = pf.read_json(f)
                pf.write_json_atomic(f, dict(old, x=1))
                self.assertTrue(why(), f)
                pf.write_json_atomic(f, old)
                self.assertEqual(why(), [])
            pf.write(pf.CARRY, "{")
            self.assertTrue(why())
        self.assertEqual(self.hw.writes(), [])

    def test_settle(self):
        """What the watcher's start does first, at boot above all."""
        with mock.patch.object(pf, "writers_quiet", lambda: False):
            self.hold()
            with self.assertRaisesRegex(pf.Refuse, "running"):
                pf.settle(self.hw)
            self.assertEqual((self.hw.writes(), os.path.exists(pf.INHIBIT)), ([], False))
        self.hw.ovr = False
        self.hw.fail.update({k: AssertionError("the driver may hang") for k in ("temp", "rpm", "set_state", "set_manual", "set_auto")})  # review 46, 401
        asked, self.hw.capability = [], lambda: asked.append(1) or "manual"  # nor may it look for the driver (review 48)
        with mock.patch.object(pf, "writers_quiet", lambda: True):
            self.assertEqual((pf.settle(self.hw), self.hw.writes(), pf.owner_state()), (0, [("set_ovr", True)], "held"))
            self.assertEqual(asked, [])
            self.assertIn("manual control was never released", pf.read(pf.INHIBIT))
            pf.set_owner("released", "test")
            for f, why in ((pf.OPEN, "no confirmed end"), (pf.CLAIMED, "a review of earlier reasons was not finished")):  # 400, 399
                pf.remove(pf.INHIBIT)
                pf.write(f, "{}")
                self.assertEqual(pf.settle(self.hw), 0)
                self.assertIn(why, pf.read(pf.INHIBIT))
                pf.remove(f)
            pf.remove(pf.INHIBIT)
            self.assertEqual((pf.settle(self.hw), os.path.exists(pf.INHIBIT)), (0, False))
            self.hw.fail["get_ovr"] = OSError("no interface")
            self.assertEqual((pf.settle(self.hw), os.path.exists(pf.INHIBIT)), (pf.EXIT_UNVERIFIED, True))

    @unittest.skipIf(os.name == "nt", "flock is POSIX only")
    def test_the_guard_ends_cleanly_only_when_the_machine_goes_down(self):
        says, takes, healthy = ["running"], [0], [True]

        def nap(s):
            self.clock.t += s
            if os.path.exists(pf.DISARM) and self.clock.t >= takes[0]:
                os.replace(pf.DISARM, pf.DISARM_USED)
        with mock.patch.multiple(pf, systemctl=lambda *a, **k: subprocess.CompletedProcess(a, 1, says[0] + "\n", ""), writers_quiet=lambda: True, guard_healthy=lambda inv=None: healthy[0] and inv == "GUARDINV",
                                 sleep=nap), mock.patch.dict(os.environ, INVOCATION_ID="GUARDINV"):
            self.assertEqual((pf.guard_bye(self.hw), self.hw.writes(), os.path.exists(pf.DISARM_USED)), (0, [], False))
            says[0], takes[0] = "stopping", self.clock.t + 25  # too hot at first
            self.assertEqual(pf.guard_bye(self.hw), 0)
            self.assertEqual((pf.read_json(pf.DISARM_USED)["invocation"], self.hw.ovr), ("GUARDINV", True))
            pf.remove(pf.DISARM_USED)
            takes[0], t = math.inf, self.clock.t
            with self.assertRaisesRegex(pf.Refuse, "the guard goes on"):
                pf.guard_bye(self.hw)
            self.assertTrue(60 <= self.clock.t - t <= 100)  # inside TimeoutStopSec
            healthy[0] = False
            with self.assertRaisesRegex(pf.Refuse, "not at rest"):
                pf.guard_bye(self.hw)
        self.assertFalse(os.path.exists(pf.DISARM))


class TestLetGo(Base):
    def test_a_stop_command_waits_for_the_process_that_ends(self):
        """Found by the system test: retired, but still on its way out when systemd sent the signal."""
        there = [1] * 5
        with mock.patch.object(os.path, "exists", lambda p: p == "/proc/77" and bool(there and there.pop())):
            for env, left in (({"MAINPID": "77"}, 0), ({}, 5)):
                there[:] = [1] * 5
                with mock.patch.dict(os.environ, env):
                    if not env:
                        os.environ.pop("MAINPID", None)
                    pf.let_go()
                self.assertEqual(len(there), left)
        with mock.patch.object(os.path, "exists", lambda p: True), mock.patch.dict(os.environ, MAINPID="77"):
            t0 = self.clock.t
            pf.let_go()
            self.assertTrue(10 <= self.clock.t - t0 < 11)


class Fan7(RecordedFan):
    """The response fitted to watched run 7 (session-r14/quiet-1hz.txt, its second start: temperature, state and speed of every second, the 15 s or so of its verification first).
    `resid`: what the fit leaves over is played back, from there; `wob` and `jit`: a slow wandering and a second's noise instead, RPM/s."""
    FIR = (69, 199, 64, 11)
    with open(os.path.join(HERE, "../session-r14/quiet-1hz.txt")) as f:
        ROWS = [tuple(map(int, x.split())) for x in f]
    VERIFIED = len(ROWS) - 1027

    def __init__(self, *a, resid=None, wob=0, jit=0, **kw):
        super().__init__(*a, **kw)
        self.i, self.wob, self.jit, self.w, self.rng = resid, wob, jit, 0.0, random.Random(7)
        rows = self.ROWS[self.VERIFIED:]
        u = [1 if s == 2 else -1 for _, s, _ in rows]
        self.left = [rows[i + 1][2] - rows[i][2] - sum(a * u[i - k] for k, a in enumerate(self.FIR)) for i in range(60, len(rows) - 1)]

    def run(self, dt, state):
        super().run(dt, state)
        if dt > 0:
            self.w += self.rng.gauss(0, self.wob * math.sqrt(2 / 30)) - self.w / 30
            more = self.w + self.rng.gauss(0, self.jit)
            if self.i is not None:
                self.i += 1
                more += self.left[self.i % len(self.left)]
            self.r = max(self.lo, min(self.hi, self.r + more))
        return int(self.r)


class TestHoldBand(FakeTime):
    """Watched run 7: the median swing in 30 s was 368 RPM of 300 allowed. The everyday controller with the calibrated levels, over 30 minutes of each pattern."""
    guard, sec = TestEveryday.guard, TestEveryday.sec
    ROWS = [t for t, _, _ in Fan7.ROWS[Fan7.VERIFIED:]]
    REPLAYS = {"replay": lambda n, g, R=ROWS: R[n % len(R)], "from the middle": lambda n, g, R=ROWS: R[(n + 500) % len(R)], "+2": lambda n, g, R=ROWS: R[n % len(R)] + 2 * (R[n % len(R)] < 80),
               "-4": lambda n, g, R=ROWS: R[n % len(R)] - 4, "+5": lambda n, g, R=ROWS: R[n % len(R)] + 5 * (R[n % len(R)] < 78)}

    @staticmethod
    def noise(mid, amp=0):
        return lambda n, g: round(mid + amp * math.sin(math.tau * n / 120) + g.gauss(0, 1.5))

    @staticmethod
    def bursts(mid, top, every, secs):
        return lambda n, g: round(top + g.gauss(0, 2)) if n % every < secs else round(mid + g.gauss(0, 1.5))

    def begun(self, cls, fan, gen=1, temp=55.0):
        self.tearDown()
        self.setUp()
        levels = [[1, 1188], [2, 4017]]
        pf.write_json_atomic(pf.CALIB, dict(pf.read_json(pf.CALIB), levels=levels, ec_auto_rpm=1910))
        pf.write_json_atomic(pf.PROBE, dict(pf.read_json(pf.PROBE), ec_auto_rpm=1910))
        self.c0 = pf.validate(pf.everyday(dict(cfg(), levels=levels, ec_auto_rpm=1910)))
        self.guard()
        self.hw.state_rpm, self.hw.temp_c = {1: 1188, 2: 4017}, temp
        self.hw.fan = cls(self.hw, self.clock, **dict(dict(lo=1070.0, hi=4017.0, start=4017.0), **fan))
        c = pf.Controller(self.hw, dict(self.c0), IDENT)
        self.authorise()
        c.start()
        c.gen = gen  # 2: its first reading begins as that of a return does
        return c

    def drive(self, temps, cls, fan, secs=1801, **kw):
        """`temps(n, rng)`: by the seconds since the top state was verified. Thermal priority is checked at every second by the readings alone. Returns the controller and [(rpm, target)]."""
        c, g, rec, hot, low, high, before = self.begun(cls, fan, **kw), random.Random(5), [], 0, 0, False, None
        while len(rec) < secs:
            t = self.hw.temp_c = float(min(100, temps(len(rec), g)))
            self.sec(c)
            hot = hot + 1 if t >= 85 else 0
            low = low + 1 if high and t <= 81 else 0
            high = (high or hot >= self.c0["thermal_enter_n"]) and low < 6  # six readings: five seconds
            self.assertEqual(c.th_high, high, (len(rec), t))
            if c.verified:
                rec.append((self.hw.firmware_rpm(), c.target))
                if high:
                    self.assertEqual((c.target, c.demand, c.cur_state), (4017, 4017, 2))
                elif before is not None:
                    self.assertGreaterEqual(c.target, before - 50.001)
                before = c.target
        self.assertIsNone(c.heat)
        return c, rec

    def test_quiet_work_meets_the_three_limits(self):
        for name, temps in {"replay": self.REPLAYS["replay"], "steady 55": lambda n, g: 55, **{f"noise at {m}": self.noise(m) for m in (64, 66, 72, 76)}, "66+-3": self.noise(66, 3), "72+-3": self.noise(72, 3)}.items():
            for cls, fan in ((Fan7, {}), (Fan7, {"scale": 0.85}), (Fan7, {"scale": 1.15}), (RecordedFan, {}), (RampFan, {}), (RampFan, {"lag": 5.0})):
                with self.subTest(name, cls=cls.__name__, fan=fan):
                    worst, med, p95 = TestRevision12.judge(self.drive(temps, cls, fan)[1])
                    self.assertTrue(worst <= 0.15 and med <= 300 and p95 <= 600, (worst, med, p95))

    def test_the_recorded_leftovers_meet_tracking_and_median(self):
        """The ten cases of the trial that the limits were chosen on, its single readings over 94 C cut as they were there. The same not cut: tracking, and the swing as characterisation (the first is 302 RPM)."""
        for cut in (94, 100):
            got = {(name, at): TestRevision12.judge(self.drive(lambda n, g, f=temps: min(cut, f(n, g)), Fan7, {"resid": at})[1]) for name, temps in self.REPLAYS.items() for at in (1, 400)}
            for k, (worst, med, p95) in got.items():
                print(f"hold band, recorded leftovers up to {cut} C {k}: {worst:.1%} / {med:.1f} / {p95}{'' if med <= 300 and p95 <= 600 else ' over'}")
            for k, (worst, med, _) in got.items():
                with self.subTest(k, cut=cut):
                    self.assertLessEqual(worst, 0.15)
                    if cut == 94:
                        self.assertLessEqual(med, 300)
            if cut == 94:
                self.assertGreaterEqual(sum(p95 <= 600 for _, _, p95 in got.values()), 6, got)

    def test_the_recorded_bursts_leave_the_fan_calm(self):
        """Watched run 8 (session-r14/bursts-1hz.txt): 88 minutes on the curve on a quiet machine, a busy core now and then. With two readings thermal priority sent the fan to the top 28 times and the
        swing missed its limits in every half hour looked at. All but the first half hour, when the machine had just been in use, now meet all three limits with a fan that follows the fit."""
        got = {}
        with open(os.path.join(HERE, "../session-r14/bursts-1hz.txt")) as f:
            seen = [int(x) for x in f]
        for at in (0, 700, 1400, 2100, 2800, 3460):
            for cls, fan in ((Fan7, {}), (Fan7, {"resid": 1}), (RecordedFan, {})):
                c, rec = self.drive(lambda n, g: seen[at + n], cls, fan)
                worst, med, p95 = TestRevision12.judge(rec)
                tops = sum(b[1] == 4017 and a[1] < 4017 for a, b in zip(rec, rec[1:]))
                print(f"hold band, recorded bursts from {at} {cls.__name__} {fan}: {worst:.1%} / {med:.1f} / {p95}, top asked for {tops} times")
                got[at, cls.__name__, *fan] = p95
                with self.subTest(at, cls=cls.__name__, fan=fan):
                    self.assertTrue(worst <= 0.15 and med <= 300, (worst, med, p95))
                    if at and not fan:
                        self.assertLessEqual(p95, 600)
        self.assertGreaterEqual(sum(x <= 600 for x in got.values()), 14, got)  # as it was when five readings were chosen

    def test_harder_fans_and_bursts_still_track(self):
        """Characterisation, not a pass of the swing limits: a fan that wanders all the time, one that drifts up at low speed, and bursts, where thermal priority surges it on purpose."""
        burst = {f"{m} to {t}, {s} of {e} s": self.bursts(m, t, e, s) for m, t, e, s in ((62, 84, 20, 2), (62, 84, 45, 4), (65, 83, 30, 3), (60, 80, 60, 8))}
        for name, temps, cls, fan, limit in [("replay", self.REPLAYS["replay"], Fan7, f, 0.15) for f in ({"wob": 8}, {"wob": 15}, {"jit": 20})] + [
                (f"noise at {m}", self.noise(m), RecordedFan, {"drift": 30.0}, 0.15) for m in (56, 60)] + [
                (n, t, cls, f, None) for n, t in burst.items() for cls, f in ((Fan7, {}), (Fan7, {"scale": 1.15}), (RecordedFan, {"drift": 30.0}))]:
            with self.subTest(name, fan=fan):
                worst, med, p95 = TestRevision12.judge(self.drive(temps, cls, fan)[1])
                print(f"hold band, characterised {name} {cls.__name__} {fan}: {worst:.1%} / {med:.0f} / {p95}")
                if limit:
                    self.assertLessEqual(worst, limit)

    def test_the_recorded_return_begins_warm(self):
        """As it was, the readings of its verification included and its single readings up to 100 C not cut."""
        rows = [t for t, _, _ in Fan7.ROWS]
        c = self.begun(Fan7, {}, gen=2, temp=float(rows[0]))
        self.sec(c)
        self.assertEqual(c.ema, 86)
        each = iter(rows)
        c, rec = self.drive(lambda n, g: next(each, rows[-1]), Fan7, {}, secs=1027, gen=2, temp=float(rows[0]))
        self.assertGreaterEqual(rec[0][0], 3900)
        self.assertLessEqual(max(a[1] - b[1] for a, b in zip(rec, rec[1:])), 50.001)
        self.assertLess(rec[-1][1], 3000)

    def test_a_correction_is_made_only_outside_the_band_of_its_target(self):
        c = self.begun(Fan7, {})
        while not c.verified:
            self.sec(c)
        c.cfg.update(slew_up_rpm_s=0, slew_down_rpm_s=0)
        for everyday, bands in ((True, {1999: 220, 2000: 275, 2500: 275, 2999: 275, 3000: 220}), (False, {1999: 220, 2500: 220, 3000: 220})):
            c.cfg["heat_yields"] = everyday
            for tgt, band in bands.items():
                for off in (-band - 1, -band, -band + 1, 0, band - 1, band, band + 1):  # the held speed less the target
                    for state in (1, 2):
                        with self.subTest(everyday=everyday, target=tgt, off=off, state=state):
                            c.writes = [(-math.inf, 1)]  # the last write is long ago
                            c.target, c.cur_state, c.high_band, c.th_high = tgt, state, False, False
                            c.pos = tgt + off + (172.5 if state == 2 else -172.5)
                            c._modulate(1.0)
                            kept = state == 2 and off < -band or state == 1 and off > band  # a second more of the state that corrects it
                            self.assertEqual(c.cur_state, state if kept else 3 - state)

    def test_crossing_the_ends_of_the_band_leaves_no_swing(self):
        """Targets around 2,000 and 3,000 RPM, again and again, from both ends of the speed, a write late now and then; afterwards the fan is still."""
        for mid in (65.0, 72.27):
            for start in (1100.0, 4017.0):
                for late in (0, 0.3):
                    with self.subTest(mid=mid, start=start, late=late):
                        c, real, n = self.begun(RampFan if late else Fan7, {"start": start}), self.hw.set_state, [0]

                        def set_state(*a):
                            n[0] += 1
                            self.clock.t += late * (n[0] % 7 == 0)
                            real(*a)
                        self.hw.set_state, rec = set_state, []
                        while len(rec) < 1200:
                            self.hw.temp_c = mid + (3 if len(rec) % 80 < 40 else -3) * (len(rec) < 800)
                            self.sec(c)
                            if c.verified:
                                rec.append((self.hw.firmware_rpm(), c.target))
                        self.assertLessEqual(TestRevision12.judge(rec)[0], 0.15)
                        y = [r for r, _ in rec[1000:]]
                        if not late:
                            self.assertLessEqual(max(y) - min(y), 100)

    def test_the_answer_to_heat(self):
        c = self.begun(Fan7, {})
        self.hw.temp_c = 65
        self.sec(c, 900)
        self.assertAlmostEqual(c.target, 2000, delta=1)
        self.hw.temp_c, n = 80, 0
        while not c.high_band and n < 200:
            self.sec(c)
            n += 1
        self.assertTrue(72 <= n <= 74, n)  # 45 s of smoothing: 77 C of 65 to 80 after 72.4 s
        self.hw.temp_c = 65
        self.sec(c, 400)
        self.hw.temp_c = 85
        self.sec(c, 4)
        self.assertFalse(c.th_high)
        self.sec(c)
        self.assertEqual((c.th_high, c.target, c.cur_state), (True, 4017, 2))


class TestBoost(FakeTime):
    """auto_return: after heat the same process rests at full speed and takes control again when it is cool."""

    def setUp(self):
        super().setUp()
        self.c0 = everyday_cfg()
        self.assertIs(self.c0["auto_return"], True)
        self.modes, self.offs, self.t0 = [], [], self.clock.t

    def guard(self, **kw):
        g = {"invocation": "GUARDINV", "pid": os.getpid(), "mono": time.monotonic(), "healthy": True, "emergency": None, "everyday": True,
             "policy": pf.policy(self.c0), "yield_request": False, "pending": False, "owes": {}, "steady": 0.0, "cool": is_cool(kw), "rpm": 5600, "mean_c": 50.0, "temp_c": 50.0, "full_since": 0.0, "healthy_since": 0.0,
             "full_at": kw.get("mono", time.monotonic()), "rest": [0.0, kw.get("mono", time.monotonic())]}
        pf.write_json_atomic(pf.GUARD_STATUS, {k: v for k, v in dict(g, **kw).items() if v is not ...})  # `...`: not there

    def go(self, temp, until=3000, each=lambda t: None, fan=None, guard=lambda t: {}, returns=True):
        """pf.run() with the real loop. `temp(t)`, `guard(t)`: by the seconds since the curve was first verified, of which `each` is told as well."""
        with open(self.dir + "/conf", "w") as f:
            json.dump(self.c0, f)
        self.hw.ovr, self.hw.temp_c = True, 50
        self.hw.fan = fan or (lambda: 5600 if self.hw.ovr else 4000)
        real_ovr, real_status, begun = self.hw.set_ovr, pf.write_status, []

        def set_ovr(on):
            real_ovr(on)
            (self.offs if not on else self.modes).append(self.clock.t if not on else ("on", self.clock.t))

        def write_status(st):
            real_status(st)
            if self.names()[-1:] != [st["mode"]]:
                self.modes.append((st["mode"], self.clock.t))
            if st["mode"] == "curve" and not begun:
                begun.append(self.clock.t)

        def nap(s):
            self.clock.t += s
            t = self.clock.t - begun[0] if begun else 0
            self.hw.temp_c = temp(t) if begun else 50
            self.guard(**(guard(t) if begun else {}))
            each(t)
            if t > until:
                pf._stop(None, None)
        self.hw.set_ovr = set_ovr
        self.guard()
        self.authorise()
        if returns:
            pf.write_json_atomic(pf.RETURNED, {"begun": "T", "returns": []})
        with mock.patch.multiple(pf, CONF=self.dir + "/conf", Hw=lambda: self.hw, in_unit=lambda u: True, acquire_lock=lambda: None, identity=lambda hw: IDENT,
                                 sleep=nap, kill_units=lambda *a, **k: True, busy_cgroups=lambda **k: [], write_status=write_status,
                                 load_config=lambda p=self.dir + "/conf": pf.validate(pf.read_json(p))), mock.patch.dict(os.environ, INVOCATION_ID="CTLINV"):
            rc = pf.run()
        self.assertTrue(self.hw.ovr)
        return rc, pf.read_json(pf.EVERYDAY_RUN)

    @staticmethod
    def heat(t):
        return 96 if 20 <= t < 40 else 50

    def names(self):
        return [m for m, _ in self.modes if m != "on"]

    def test_the_curve_comes_back_by_itself(self):
        said = []
        with mock.patch.object(pf, "notify", said.append):
            rc, rec = self.go(self.heat, until=900)
        self.assertEqual((rc, rec["end"], rec["gen"], os.path.exists(pf.INHIBIT)), (pf.EXIT_STOPPED, 0, 2, False))
        self.assertEqual(self.names(), ["verifying", "curve", "recovering", "boost", "verifying", "curve", "ending", "stopped"])
        full = rec["rests"][0]["mono"]  # when full speed was verified
        self.assertEqual(len(self.offs), 2)
        self.assertTrue(300 <= self.offs[1] - full <= 310, self.offs[1] - full)
        self.assertEqual((len(rec["rests"]), rec["rests"][0]["gen"], rec["rests"][0]["reason"]), (1, 1, "critical 96C"))
        self.assertIsNotNone(rec["rests"][0]["returned"])
        self.assertEqual(len(pf.read_json(pf.RETURNED)["returns"]), 1)
        self.assertEqual((said.count("READY=1"), said.count("STOPPING=1")), (1, 1))
        self.assertGreater(said.count("WATCHDOG=1"), 800)
        self.assertNotIn(("cap_power",), self.hw.events)

    def test_it_comes_back_warm(self):
        """2026-12-27: the first start by the temperature it finds; a return as if it were hot, although the CPU is cool then. And what it was admitted by is on record."""
        first, last = {}, []

        def each(t):
            st = pf.read_json(pf.STATUS)
            if st["mode"] == "curve" and st["ema_c"] is not None:
                first.setdefault(st["gen"], st["ema_c"])
                last[:] = [st["gen"], st["target_rpm"]]
        rc, rec = self.go(self.heat, until=900, each=each)
        self.assertEqual((rc, sorted(first)), (pf.EXIT_STOPPED, [1, 2]))
        self.assertLessEqual(first[1], 51)
        self.assertGreater(first[2], 60)
        self.assertEqual(last, [2, 1500])
        a = rec["rests"][0]["admitted"]
        self.assertEqual((a["temp_c"], a["rpm"], a["guard"]["cool"], a["guard"]["invocation"]), (50, 5600, True, "GUARDINV"))
        self.assertEqual((a["allowed"]["cool"], a["allowed"]["invocation"]), (True, "GUARDINV"))
        self.assertTrue(a["held"] <= a["compared_at"] <= a["full_at"])
        self.assertTrue(0 <= a["full_at"] - a["held"] < 5 and 0 <= self.offs[1] - a["read_at"] < 3, a)

    def test_a_return_to_work_that_goes_on_keeps_the_top_speed(self):
        """The dips to 2,300-2,600 RPM after each return of the run of 2026-12-26: 65 W go on, 74 C at full speed, and 83 C by the curve."""
        low = []

        def each(t):
            st = pf.read_json(pf.STATUS)
            if st["mode"] == "curve" and st["gen"] == 2:
                low.append(st["target_rpm"])
        self.go(lambda t: 96 if 20 <= t < 40 else 74 if self.hw.ovr else 83, until=900, each=each)
        self.assertGreater(len(low), 100)
        self.assertGreaterEqual(min(low), 3650)

    def test_the_end_says_which_start_it_was(self):
        """Review 47, 294 and 403."""
        rc, rec = self.go(self.heat, until=900)
        st = pf.read_json(pf.STATUS)
        self.assertEqual((rc, [st.get(k) for k in ("mode", "by", "nonce", "gen", "policy")]), (pf.EXIT_STOPPED, ["stopped", "CTLINV", "n", 2, pf.policy(self.c0)]))
        self.assertEqual((rec["rests"][0]["last"]["temp_c"], rec["rests"][0]["last"]["mode"]), (96, "curve"))
        with open(pf.CYCLES) as f:  # `rests` keeps the last ten only (review 48, 403)
            log = [x for x in map(json.loads, f) if x["mode"] == "yield"]
        self.assertEqual([(x["temp_c"], x["gen"], x["reason"]) for x in log], [(96, 1, "critical 96C")])
        for inv, there in (("CTLINV", True), ("OTHER", False), (None, False)):  # its stop hook, and whoever else restores
            self.assertEqual(pf._start_of(inv).get("gen"), 2 if there else None)

    def test_every_yield_is_in_the_log_once(self):
        """Review 49, 403: also one that a stop cuts short. A session's own yield is the `last` of its run, right after the last cycle."""
        for auto, n in ((True, 1), (False, 0)):
            with self.subTest(auto):
                self.tearDown()
                self.setUp()
                self.c0 = everyday_cfg(auto_return=auto)
                with mock.patch.object(pf, "load_alive", lambda: pf._stop(None, None) or {}):  # it comes with the yield
                    rc, rec = self.go(self.heat, until=900)
                with open(pf.CYCLES) as f:
                    log = [json.loads(x) for x in f]
                self.assertEqual((rc, rec["reason"], rec["last"]["temp_c"], len(self.offs)), (pf.EXIT_YIELD, "critical 96C", 96, 1))
                self.assertEqual([(x["temp_c"], x["reason"], x["seq"]) for x in log if x["mode"] == "yield"], [(96, "critical 96C", rec["last"]["cycle_seq"])] * n)
                self.assertEqual(log[-1]["seq"] + 1 - n, rec["last"]["cycle_seq"])

    def test_the_last_word_of_the_guard_on_a_return(self):
        """Review 49, 413: only its own good record of a machine that is not cool enough is worth another try."""
        hot, t = {"healthy": False, "temp_c": 96, "full_since": 1.0}, self.clock.t
        for kw, kind in (({"full_at": t - 4.9}, None), ({"full_at": t - 5}, pf.NotYet), ({"full_at": None}, pf.Refuse), ({"full_since": None}, pf.Refuse), ({"full_since": t, "full_at": t - 1}, pf.Refuse),  # review 71, 463
                         ({"full_since": ...}, pf.Refuse), (dict(hot, full_at=None, cool=True), pf.Refuse), (dict(hot, full_at=None), pf.Refuse), (dict(hot, rpm=3000), pf.Refuse), (dict(hot, rpm=4500), pf.NotYet), ({"cool": False, "rpm": 3000}, pf.Refuse),  # review 74, 466
                         ({"cool": False, "temp_c": None}, pf.Refuse), ({"cool": False, "full_since": None}, pf.Refuse),
                         ({"full_since": t - 300}, None), ({"full_since": t - 299.9}, pf.Refuse), (dict(hot, cool=True), pf.Refuse), ({"temp_c": 75.0, "cool": True}, pf.Refuse), ({"temp_c": None, "cool": True}, pf.Refuse),  # review 73, 465
                         ({"rpm": 65535}, pf.Refuse), ({"rpm": 20000}, None), ({"temp_c": 4.9}, pf.Refuse), ({"temp_c": 5.0, "mean_c": 5.0}, None), ({"mean_c": 4.9}, pf.Refuse), (dict(hot, temp_c=126), pf.Refuse), (dict(hot, temp_c=125), pf.NotYet),  # review 76, 468
                         ({"mean_c": 78.0}, None), ({"mean_c": 78.1}, pf.Refuse), ({"mean_c": None}, pf.Refuse), ({"rpm": 4400}, pf.Refuse), ({"full_at": t + 1}, pf.Refuse), ({"full_at": t - 5, "cool": None}, pf.Refuse), ({}, None), ({"cool": False}, pf.NotYet), (hot, pf.NotYet), (dict(hot, pending=True), pf.Refuse), (dict(hot, owes={"heat": 1.0}), pf.Refuse), ({"owes": None}, pf.Refuse), ({"cool": None}, pf.Refuse), ({"pending": True}, pf.Refuse), ({"pending": True, "cool": False}, pf.Refuse),
                         ({"owes": {"loss": 1.0}}, pf.Refuse), ({"mono": 1.0}, pf.Refuse), ({"policy": "x"}, pf.Refuse), ({"invocation": "OTHER"}, pf.Refuse), ({"invocation": "OTHER", "emergency": "x"}, pf.Refuse),
                         ({"healthy": False}, pf.Refuse), ({"emergency": "x"}, pf.Fault), (None, pf.Refuse)):
            with self.subTest(kw):
                pf.remove(pf.GUARD_STATUS)
                if kw is not None:
                    self.guard(**kw)
                if kind in (None, pf.NotYet):
                    self.assertIs(type(pf.guard_admits("GUARDINV", self.c0)), type(None) if kind is None else str)
                else:
                    with self.assertRaises(Exception) as cm:
                        pf.guard_admits("GUARDINV", self.c0)
                    self.assertIs(type(cm.exception), kind)

    def test_a_guard_record_that_is_gone_at_the_last_moment_refuses_the_return(self):
        """Review 49, 413: it is no heat that passes."""
        real = pf.Controller._still_full
        for name, meanwhile, rc_, offs in (("gone", lambda: pf.remove(pf.GUARD_STATUS), pf.EXIT_YIELD, 1), ("not cool", lambda: self.guard(cool=False), pf.EXIT_STOPPED, 2)):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                did = []

                def still(ctl):
                    real(ctl)
                    if not did:
                        did.append(1)
                        meanwhile()
                with mock.patch.object(pf.Controller, "_still_full", still):
                    rc, rec = self.go(self.heat, until=900)
                self.assertEqual((rc, len(self.offs), did, os.path.exists(pf.INHIBIT)), (rc_, offs, [1], False), rec["reason"])

    def test_nothing_is_commanded_in_the_boost(self):
        self.go(self.heat, until=200)
        i = max(k for k, e in enumerate(self.hw.events) if e == ("set_ovr", True))
        first = next(k for k, e in enumerate(self.hw.events) if e == ("set_ovr", True))
        between = [e for e in self.hw.events[first + 1:i] if e[0] in ("set_state", "set_manual") or e == ("set_ovr", False)]
        self.assertEqual((between, len(self.offs)), ([], 1))

    def test_it_waits_for_a_cool_minute(self):
        """Its mean at or under 78 C, and the last two readings below the start limit; heat alone is no fault of a boost."""
        for name, warm, cool, back in (("mean", 84, 70, False), ("a machine at work", 80, 70, True), ("last readings", 76, 76, False), ("hot", 99, 99, False)):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                rc, rec = self.go(lambda t: self.heat(t) if t < 40 else warm if t % 21 < 14 else cool, until=1500)
                self.assertEqual((rc, rec["gen"], os.path.exists(pf.INHIBIT)), (pf.EXIT_STOPPED, 2 if back else 1, False))

    def test_spikes_do_not_hold_it_back_for_ever(self):
        rc, rec = self.go(lambda t: 96 if 20 <= t < 40 or t > 40 and t % 20 < 1 else 50, until=900)
        self.assertGreaterEqual(rec["gen"], 2)

    def test_the_allowance(self):
        """Review 45, 384: four in an hour; the next one ends the run at verified full speed, as an ordinary yield, until somebody turns it on."""
        rc, rec = self.go(lambda t: 50 if not self.offs or self.hw.ovr or self.clock.t - self.offs[-1] < 60 else 96, until=4600)
        self.assertEqual((rc, rec["end"], len(self.offs), os.path.exists(pf.INHIBIT)), (pf.EXIT_YIELD, pf.EXIT_YIELD, 5, False))
        self.assertIn("as often as is allowed", rec["reason"])

    def test_always_waits_for_the_allowance(self):
        """Reviews 46, (a): at the full speed that is there, without a write, until both limits let it return."""
        os.makedirs(pf.WATCH_RUN)
        self.c0, seen = dict(self.c0, always=True), []

        def each(t):
            watch_beat(self.clock.t)
            st = pf.read_json(pf.STATUS) if os.path.exists(pf.STATUS) else {}
            if st.get("waits"):
                seen.append((st["mode"], st["not_before"], len(self.offs), len(self.hw.writes()), len(pf.read_json(pf.RETURNED)["returns"])))
        each(0)
        rc, rec = self.go(lambda t: 50 if not self.offs or self.hw.ovr or self.clock.t - self.offs[-1] < 60 else 96, until=4300, each=each)
        self.assertEqual((rc, len(self.offs), os.path.exists(pf.INHIBIT)), (pf.EXIT_STOPPED, 6, False))
        self.assertTrue(3600 <= self.offs[5] - self.offs[1] < 3610, self.offs)
        self.assertGreater(len(seen), 1000)
        self.assertEqual((len(set(seen)), seen[0][0], seen[0][2], seen[0][4]), (1, "boost", 5, 4))
        with mock.patch.object(pf, "Hw", lambda: self.hw):
            self.clock.t = 2e5
            for ages, left in (([], 0), ([10] * 3, 0), ([600] * 4, 3000), ([10] + [600] * 3, 3000), ([3000] * 4 + [80000] * 20, 6400), ([600] * 4 + [86000] * 20, 3000), ([90000] * 30, 0)):
                with self.subTest(ages):
                    pf.write_json_atomic(pf.RETURNED, {"begun": "T", "returns": [{"boot": BOOT, "mono": 2e5 - a, "wall": 0.0} for a in ages]})
                    self.assertAlmostEqual(pf.return_wait(), left)

    def test_what_counts_as_a_return(self):
        EARLIER = BOOT[:-1] + "0"
        with mock.patch.object(pf, "Hw", lambda: self.hw):
            for kept, up, ok in (([], 1000, True), ([(BOOT, 0)] * 3, 1e5, True), ([(BOOT, 0)] * 4, 1e5, False), ([(BOOT, 3601)] * 4, 1e5, True), ([(BOOT, 3601)] * 24, 1e5, False), ([(BOOT, 86401)] * 24, 1e5, True),
                                 # of an earlier boot: surely as old as this one, whatever any calendar says (review 45, 383)
                                 ([(EARLIER, 0)] * 4, 3599, False), ([(EARLIER, 0)] * 4, 3600, True), ([(EARLIER, 0)] * 24, 86399, False), ([(EARLIER, 0)] * 24, 86400, True)):
                with self.subTest(kept, up=up):
                    self.clock.t = up
                    pf.write_json_atomic(pf.RETURNED, {"begun": "T", "returns": [{"boot": b, "mono": up - a if b == BOOT else 5.0, "wall": 0.0} for b, a in kept]})
                    self.assertIs(pf.take_return(), ok)
            one = lambda **k: json.dumps({"begun": "T", "returns": [dict({"boot": BOOT, "mono": 1.0, "wall": 1}, **k)]})
            pf.write(pf.RETURNED, one())
            self.assertTrue(pf.take_return())
            for bad in ("", "{", "[]", '{"returns": []}', '{"begun": "T", "returns": {}}', '{"begun": "T", "returns": [{"mono": 1}]}', one(mono="1"), one(mono=-1.0), one(boot="B"), one(boot=BOOT[:-1]), one(boot=BOOT.replace("-", "", 1)), one(boot=BOOT.replace("-", "")), one(boot=None)):  # review 46, 383
                with self.subTest(bad), self.assertRaises((ValueError, KeyError, TypeError)):
                    pf.write(pf.RETURNED, bad)
                    pf.take_return()
            pf.remove(pf.RETURNED)
            with self.assertRaises(OSError):
                pf.take_return()

    def test_without_its_record_of_returns_it_stays_at_full_speed(self):
        rc, rec = self.go(self.heat, until=900, each=lambda t: pf.remove(pf.RETURNED) if t > 100 else None)
        self.assertEqual((rc, rec["end"], len(self.offs), os.path.exists(pf.INHIBIT)), (pf.EXIT_YIELD, pf.EXIT_YIELD, 1, False))
        self.assertIn("the curve does not return", rec["reason"])

    def test_a_record_of_returns_that_fails_once_ends_it_although_it_is_hot(self):
        """Review 51, 415: the heat of that moment gives it no second try, by when the record could be read again."""
        for always in (False, True):
            with self.subTest(always=always):
                self.tearDown()
                self.setUp()
                os.makedirs(pf.WATCH_RUN)
                self.c0, real, failed = dict(self.c0, always=always), pf.returns_used, []

                def once(*a):
                    if not failed:
                        failed.append(self.clock.t)
                        self.hw.temp_c = 80
                        raise OSError("x")
                    return real(*a)

                def each(t):
                    watch_beat(self.clock.t)
                each(0)
                with mock.patch.object(pf, "returns_used", once):
                    rc, rec = self.go(self.heat, until=1500, each=each)
                self.assertEqual((rc, rec["end"], len(self.offs), len(failed), pf.read_json(pf.RETURNED)["returns"], os.path.exists(pf.INHIBIT)), (pf.EXIT_YIELD, pf.EXIT_YIELD, 1, 1, [], False))
                self.assertIn("record of earlier returns cannot be used", rec["reason"])

    def test_the_authorization_that_was_used_up_is_that_of_the_run(self):
        """Review 52, 417: although the look at it before the start failed."""
        real, failed, seen = pf.read_json, [], set()

        def once(path):
            if path == pf.RESUME_AUTH and not failed:
                failed.append(1)
                raise OSError("x")
            return real(path)

        def each(t):
            if os.path.exists(pf.STATUS):
                st = real(pf.STATUS)
                seen.add((st["mode"], st["gen"], st["nonce"], real(pf.EVERYDAY_RUN)["nonce"]))
        with mock.patch.object(pf, "read_json", once):
            rc, rec = self.go(self.heat, until=900, each=each)
        self.assertEqual((rc, failed, len(self.offs), rec["nonce"], real(pf.STATUS)["nonce"]), (pf.EXIT_STOPPED, [1], 2, "n", "n"))
        self.assertEqual({x[2:] for x in seen}, {("n", "n")})
        self.assertLessEqual({("curve", 1), ("boost", 1), ("curve", 2)}, {x[:2] for x in seen})

    def test_an_authorization_without_a_nonce_starts_nothing(self):
        for nonce in (None, ""):
            self.hw.ovr = True
            self.guard()
            pf.write_json_atomic(pf.RESUME_AUTH, {"wall": time.time(), "nonce": nonce})
            with self.assertRaisesRegex(pf.Refuse, "no nonce"):
                pf.Controller(self.hw, dict(self.c0), IDENT).start()
            self.assertEqual(self.hw.writes(), [])

    def test_changed_settings_end_it(self):
        other = dict(self.c0, curve=[[40, 2000], [70, 4000]])
        rc, rec = self.go(self.heat, until=900, each=lambda t: pf.write_json_atomic(self.dir + "/conf", other) if t > 100 else None)
        self.assertEqual((rc, len(self.offs), os.path.exists(pf.INHIBIT)), (pf.EXIT_YIELD, 1, False))
        self.assertIn("settings were changed", rec["reason"])

    def test_a_boost_without_its_guard_is_a_fault(self):
        for name, bad in (("another", {"invocation": "OTHER"}), ("silent", {"mono": 1.0}), ("emergency", {"emergency": "x"})):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                rc, rec = self.go(self.heat, until=900, guard=lambda t: bad if t > 100 else {})
                self.assertEqual((rc, len(self.offs), os.path.exists(pf.INHIBIT)), (pf.EXIT_FAULT, 1, True))

    def test_a_guard_that_waits_for_something_holds_it_back(self):
        for bad in ({"healthy": False}, {"pending": True}, {"cool": False}, {"cool": None}):
            with self.subTest(bad):
                self.tearDown()
                self.setUp()
                rc, rec = self.go(self.heat, until=900, guard=lambda t: bad if t > 100 else {})
                self.assertEqual((rc, len(self.offs)), (pf.EXIT_STOPPED, 1))

    def test_its_five_minutes_are_without_a_gap(self):
        """Review 46, 393: a slow or unknown reading, too short for a fault, begins them anew; and review 70, 462, a time without any reading, while the guard went on."""
        for name, slow, op in (("slow", 3000, None), ("override unknown", 5600, "get_ovr"), ("speed unknown", 5600, "rpm"), ("none", 5600, "stall")):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                bad = []

                def each(t):
                    self.hw.fail.clear()
                    if 200 < t < 203 if op == "stall" else 290 < t < 293:
                        for _ in range(11 if op == "stall" else 0):
                            self.clock.t += 1
                            self.guard()
                        bad.append(self.clock.t)
                        if op and op != "stall":
                            self.hw.fail[op] = OSError("x")
                rc, rec = self.go(self.heat, until=1500, each=each, fan=lambda: slow if bad and self.clock.t - bad[0] < 2 else 5600 if self.hw.ovr else 4000)
                self.assertEqual((rc, len(self.offs), os.path.exists(pf.INHIBIT)), (pf.EXIT_STOPPED, 2, False))
                self.assertTrue(300 <= self.offs[1] - bad[-1] <= 312, self.offs[1] - bad[-1])

    def test_they_begin_with_a_reading_of_the_boost(self):
        """Review 71, 462: the recovery hangs after its last reading, while the guard goes on."""
        real, at = pf.end_of_control, []

        def hangs(*a, **k):
            ok = real(*a, **k)
            if not at:
                for _ in range(6):
                    self.clock.t += 1
                    self.guard()
                at.append(self.clock.t)
            return ok
        with mock.patch.object(pf, "end_of_control", hangs):
            rc, rec = self.go(self.heat, until=900)
        self.assertEqual((rc, len(self.offs)), (pf.EXIT_STOPPED, 2))
        self.assertTrue(301 <= self.offs[1] - at[0] <= 312, self.offs[1] - at[0])

    def test_a_guard_that_saw_full_speed_too_long_ago_holds_it_back(self):
        """Review 71, 463: its record is new, its observation is not."""
        last = []

        def guard(t):
            if t < 600:
                last[:] = [self.clock.t]
                return {"full_at": self.clock.t - 5}
            return {"full_at": self.clock.t - 4.9}
        rc, rec = self.go(self.heat, until=900, guard=guard)
        self.assertEqual((rc, len(self.offs)), (pf.EXIT_STOPPED, 2))
        self.assertTrue(0 < self.offs[1] - last[0] <= 5, self.offs[1] - last[0])

    def test_a_return_that_hangs_before_it_takes_control_begins_them_anew(self):
        """Review 70, 462: 4 s are no gap, 6 s are one, and nothing is reserved then."""
        real = pf.return_wait
        for took, again in ((4, False), (6, True)):
            with self.subTest(took=took):
                self.tearDown()
                self.setUp()
                at = []

                def hangs():
                    if not at:
                        at.append(self.clock.t)
                        self.clock.t += took
                        self.guard()
                    return real()
                with mock.patch.object(pf, "return_wait", hangs):
                    rc, rec = self.go(self.heat, until=1500)
                self.assertEqual((rc, len(self.offs), len(pf.read_json(pf.RETURNED)["returns"])), (pf.EXIT_STOPPED, 2, 1))
                self.assertTrue(300 <= self.offs[1] - at[0] <= 372 if again else self.offs[1] - at[0] <= 10, self.offs[1] - at[0])

    def test_lost_full_speed_in_a_boost_is_a_fault(self):
        gone = []

        def lose(t):
            if t > 100 and not gone:
                gone.append(self.clock.t)
                self.hw.ovr = False
        rc, rec = self.go(self.heat, until=900, each=lose)
        self.assertEqual((rc, len(self.offs)), (pf.EXIT_FAULT, 1))
        self.assertIn("FanCtrlOvrd Disabled", pf.read(pf.INHIBIT))
        self.tearDown()
        self.setUp()
        slow = []
        rc, rec = self.go(self.heat, until=900, each=lambda t: slow.append(1) if t > 100 else None, fan=lambda: 3000 if 0 < len(slow) < 20 else 5600 if self.hw.ovr else 4000)
        self.assertEqual((rc, len(self.offs)), (pf.EXIT_FAULT, 1))
        self.assertIn("full speed lost (3000 RPM)", pf.read(pf.INHIBIT))

    def test_unreadable_sensors_in_a_boost_are_a_fault(self):
        for op in ("temp", "rpm", "get_ovr"):
            with self.subTest(op):
                self.tearDown()
                self.setUp()
                fails = []

                def broken(t):
                    if t > 100 and not fails:
                        fails.append(1)
                        self.hw.fail[op] = OSError("x")
                    elif t > 125:
                        self.hw.fail.clear()
                rc, rec = self.go(self.heat, until=900, each=broken)
                self.assertIn(rc, (pf.EXIT_FAULT, pf.EXIT_UNVERIFIED))
                self.assertEqual(len(self.offs), 1)
                self.assertIn("unreadable", pf.read(pf.INHIBIT))

    def test_an_inhibit_ends_the_boost(self):
        rc, rec = self.go(self.heat, until=900, each=lambda t: pf.set_inhibit("other") if t > 100 and not pf.blocked() else None)
        self.assertEqual((rc, len(self.offs)), (pf.EXIT_FAULT, 1))

    def test_no_boost_without_verified_full_speed(self):
        rc, rec = self.go(self.heat, until=900, fan=lambda: 3000 if self.hw.ovr and self.offs else 5600 if self.hw.ovr else 4000)
        self.assertEqual((rc, len(self.offs)), (pf.EXIT_UNVERIFIED, 1))
        self.assertNotIn("boost", self.names())
        self.assertIn("recovery unresolved", pf.read(pf.INHIBIT))

    def test_a_stop_at_every_stage(self):
        for name, at in (("recovering", None), ("boost", 100)):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                rc, rec = self.go(self.heat, until=900, each=lambda t: pf._stop(None, None) if (t > at if at else self.names()[-1:] == ["recovering"]) else None)
                self.assertEqual((rc, rec["end"], len(self.offs), os.path.exists(pf.INHIBIT)), (pf.EXIT_STOPPED, 0, 1, False))
        for name, where in (("the reservation", "take_return"), ("the ownership", "set_owner")):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                real, n = getattr(pf, where), []

                def stop(*a):
                    if self.modes and "boost" in self.names():
                        n.append(1)
                        pf._stop(None, None)
                    return real(*a)
                with mock.patch.object(pf, where, stop):
                    rc, rec = self.go(self.heat, until=900)
                self.assertTrue(n)
                self.assertEqual((rc, os.path.exists(pf.INHIBIT)), (pf.EXIT_STOPPED, False))
                i = [k for k, e in enumerate(self.hw.events) if e == ("set_ovr", False)][-1]
                self.assertNotIn(("set_manual",), self.hw.events[i:] if where == "set_owner" else [])

    def test_a_return_that_fails_is_a_fault(self):
        """The fan does not follow once the override is off again."""
        rc, rec = self.go(self.heat, until=1500, fan=lambda: 5600 if self.hw.ovr else 4000 if len(self.offs) < 2 else 900)
        self.assertEqual((rc, len(self.offs)), (pf.EXIT_FAULT, 2))
        self.assertTrue(os.path.exists(pf.INHIBIT))

    def test_a_return_needs_full_speed_and_its_reservation_first(self):
        self.hw.ovr, self.hw.temp_c = True, 50
        self.guard()
        for name, fan, again, exc in (("slow", 3000, lambda: self.fail("asked"), pf.Fault), ("refused", 5600, mock.Mock(side_effect=pf.NotYet("no")), pf.NotYet)):
            with self.subTest(name):
                self.hw.fan = fan
                with self.assertRaises(exc):
                    pf.Controller(self.hw, dict(self.c0), IDENT, 2).start(again=again, guard="GUARDINV")
        self.guard(cool=False)  # review 46, 393: at the very last look
        with self.assertRaisesRegex(pf.NotYet, "does not see the machine cool"):
            pf.Controller(self.hw, dict(self.c0), IDENT, 2).start(again=lambda: self.fail("asked"), guard="GUARDINV")
        self.guard()
        with self.assertRaisesRegex(pf.Refuse, "began with"):
            pf.Controller(self.hw, dict(self.c0), IDENT, 2).start(again=lambda: "n", guard="OTHER")
        self.assertEqual(self.hw.writes(), [])

    def test_what_the_guard_says_while_the_watcher_is_looked_at_counts(self):
        """Review 62, 445: there is one record of the guard in each decision, read after those of the watcher and of its reserve."""
        self.c0 = dict(self.c0, always=True)
        os.makedirs(pf.WATCH_RUN)
        real = pf.read_json
        for n in range(1, 99):
            self.hw, seen = FakeHw(ovr=True, temp=50), []

            def read(path):
                rec = real(path)
                if path.endswith("reserve.json"):
                    seen.append(1)
                    if len(seen) == n:
                        self.guard(temp_c=84.0, cool=False)  # still healthy, and since as long
                return rec
            self.guard()
            watch_beat(self.clock.t)
            with self.subTest(n), mock.patch.object(pf, "read_json", read):
                try:
                    pf.Controller(self.hw, dict(self.c0), IDENT, 2).start(again=lambda: "n", guard="GUARDINV")
                except pf.Refuse:
                    self.assertEqual(self.hw.writes(), [])
                else:
                    break
        self.assertGreater(len(seen), 1)
        self.assertEqual(n, len(seen) + 1)  # the first that came after all of them

    def test_an_emergency_of_the_guard_during_a_return_is_a_fault(self):
        """Reviews 53 and 54, 422 and 423: whichever look sees it first, by that one alone, and whatever was asked for meanwhile."""
        real, self.hw.ovr, self.hw.temp_c = pf.read_json, True, 50
        self.addCleanup(pf._stop_asked.clear)
        os.makedirs(pf.WATCH_RUN)
        for cancel, always in ((False, False), (True, False), (False, True), (True, True)):  # the permanent watcher adds no look (446)
            self.c0 = dict(self.c0, always=always)
            for n in range(1, 9):  # the first look is other_guard()'s
                with self.subTest(n, cancel=cancel, always=always):
                    pf._stop_asked.clear()
                    self.guard()
                    watch_beat(self.clock.t)
                    reads = []

                    def read(path):
                        if path == pf.GUARD_STATUS:
                            reads.append(path)
                            if len(reads) == n:
                                self.guard(emergency="x", healthy=False)
                                if cancel:
                                    pf._stop_asked.append(True)
                            elif len(reads) > n:
                                raise OSError("x")
                        return real(path)
                    with mock.patch.object(pf, "read_json", read), self.assertRaisesRegex(pf.Fault, "guard emergency: x"):
                        pf.Controller(self.hw, dict(self.c0), IDENT, 2).start(again=lambda: "n", guard="GUARDINV")
                    self.assertEqual((len(reads), self.hw.writes()), (n, []))

    def test_an_emergency_is_seen_in_any_record_of_the_guard(self):
        """Review 56, 431: although the manager does not answer, or something else is missing in the record."""
        self.guard(emergency="x", healthy=False)
        with mock.patch.multiple(pf, guard_down=lambda: False, unit_invocation=lambda u: None):
            with self.assertRaisesRegex(pf.Fault, "guard emergency: x"):
                pf.other_guard(self.c0, "GUARDINV")
            self.assertTrue(pf.other_guard(self.c0))
        g = pf.read_json(pf.GUARD_STATUS)
        del g["cool"]
        pf.write_json_atomic(pf.GUARD_STATUS, g)
        with self.assertRaisesRegex(pf.Fault, "guard emergency: x"):
            pf.guard_admits("GUARDINV", self.c0)

    def test_the_ages_are_judged_after_every_lookup(self):
        """Review 56, 432."""
        c = pf.Controller(self.hw, dict(self.c0), IDENT, 2)
        for takes in (1, pf.FRESH_S + 0.5):
            self.guard()

            def alive(pid):
                self.clock.t += takes
                return True
            with self.subTest(takes), mock.patch.object(pf, "pid_alive", alive):
                if takes == 1:
                    self.assertEqual(c._protected("GUARDINV", pf.Refuse), (self.clock.t, None))
                else:
                    with self.assertRaisesRegex(pf.Refuse, "not fresh any more"):
                        c._protected("GUARDINV", pf.Refuse)

    def test_the_guard_sees_it_warm_again_while_the_return_is_reserved(self):
        """Review 56, 433: it is tried again, and what was reserved stays used."""
        real, did = pf.take_return, []

        def take():
            ok = real()
            if not did:
                self.guard(cool=False, temp_c=84.0)
            did.append(1)
            return ok
        with mock.patch.object(pf, "take_return", take):
            rc, rec = self.go(self.heat, until=900)
        self.assertEqual((rc, rec["gen"], len(did), len(self.offs), len(pf.read_json(pf.RETURNED)["returns"])), (pf.EXIT_STOPPED, 2, 2, 2, 2))

    def test_heat_after_the_reservation_hides_no_other_refusal(self):
        """Review 57, 435."""
        self.addCleanup(pf._stop_asked.clear)
        for name, meanwhile, exc in (("heat", lambda: None, pf.NotYet), ("old readings", lambda: setattr(self.clock, "t", self.clock.t + pf.FRESH_S + 0.5), pf.Refuse), ("stopped", lambda: pf._stop_asked.append(True), pf.Refuse),
                                     ("inhibited", lambda: pf.set_inhibit("test"), pf.Refuse), ("slow", lambda: setattr(self.hw, "fan", 3000), pf.Fault)):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                self.hw.ovr, self.hw.temp_c, self.hw.fan = True, 50, 5600
                self.guard()

                def again():
                    meanwhile()
                    self.guard(cool=False, temp_c=84.0)
                    return "n"
                c = pf.Controller(self.hw, dict(self.c0), IDENT, 2)
                with self.assertRaises(Exception) as cm:
                    c.start(again=again, guard="GUARDINV")
                pf._stop_asked.clear()
                self.assertIs(type(cm.exception), exc, cm.exception)
                self.assertEqual((c.nonce, self.hw.writes()), (None, []))

    def test_the_guard_sees_it_warm_again_after_the_return_was_published(self):
        """Review 56, 433: a guard that has seen this start counts no rest any more, and that is no refusal. Review 72, 463: only a null says so."""
        real = pf.Controller._still_full
        for kw, rc_, offs in (({"rpm": 65535}, pf.EXIT_YIELD, 1), ({"temp_c": 0}, pf.EXIT_YIELD, 1), ({"mean_c": 0}, pf.EXIT_YIELD, 1), ({"full_at": 900.0}, pf.EXIT_YIELD, 1), ({"full_since": 1200.0}, pf.EXIT_YIELD, 1), ({"temp_c": 84.0, "cool": True}, pf.EXIT_YIELD, 1), ({"full_at": None}, pf.EXIT_YIELD, 1), ({"cool": False}, pf.EXIT_YIELD, 1), ({"temp_c": 84.0}, pf.EXIT_YIELD, 1), ({"temp_c": None}, pf.EXIT_YIELD, 1), ({"cool": False, "full_since": None}, pf.EXIT_STOPPED, 2),
                              *[({"cool": False, "full_since": None, "rest": x}, pf.EXIT_YIELD, 1) for x in (None, ..., [0.0], [0.0, None], [0.0, 900.0], [1200.0, 1201.0], 0.0)],  # review 77, 469
                              ({"full_since": ..., "full_at": 1.0}, pf.EXIT_YIELD, 1), ({"full_since": ..., "cool": False}, pf.EXIT_YIELD, 1), ({"full_since": None}, pf.EXIT_YIELD, 1)):
            with self.subTest(kw):
                self.tearDown()
                self.setUp()
                did = []

                def still(ctl):
                    real(ctl)
                    did.append(1)
                    if len(did) == 2:  # the last one before the override goes off
                        self.guard(**kw)
                with mock.patch.object(pf.Controller, "_still_full", still):
                    rc, rec = self.go(self.heat, until=900)
                self.assertEqual((rc, len(self.offs), len(did), os.path.exists(pf.INHIBIT)), (rc_, offs, 2, False), rec["reason"])
                self.assertEqual(len(pf.read_json(pf.RETURNED)["returns"]), 1)  # it stays used

    def test_a_break_that_the_real_guard_saw_is_not_hidden_by_the_start(self):
        """Review 77, 469: between its word that allows the return and the last look before the override goes off, the guard misses a reading of the fan or reads it slow; by the control that it sees
        then it is healthy again. Review 78, 470: or it sees one that it cannot publish, and its word before that is still there."""
        self.addCleanup(self.__dict__.pop, "guard", None)
        real_record, real_still = pf.record_run, pf.Controller._still_full
        missed, slow, warm = ("rpm", {"side_effect": OSError("x")}), ("rpm", {"return_value": 3000}), ("temp", {"return_value": 75})
        for name, first, last, lost in (("no break", None, None, None), ("missed", missed, None, None), ("slow", slow, None, None), ("slow when it saw the start", None, slow, None),
                                        ("warm, and told nobody", None, None, warm), ("missed, and told nobody", None, None, missed)):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                g, told, did = pf.Guard(dict(self.c0), self.hw, lambda why: self.fail(why)), [], []

                def look(what=None, **kw):
                    with mock.patch.object(self.hw, what[0], **what[1]) if what else contextlib.nullcontext():
                        told[:] = [pf.guard_record(g, "GUARDINV", *g.tick())]
                    with contextlib.suppress(OSError):  # as the guard does
                        pf.renew(pf.GUARD_STATUS, told[0])
                self.guard = look
                self.hw.ovr, self.hw.temp_c, self.hw.fan = True, 50, 5600
                for _ in range(4):
                    self.clock.t += 1
                    look()

                def record(**kw):
                    real_record(**kw)
                    if kw.get("gen") == 2 and "end" in kw and "rests" not in kw and not did:  # allowed, and about to be published
                        did.append((told[0]["healthy"], told[0]["cool"]))
                        if first:
                            self.clock.t += 0.05
                            look(first)

                def still(ctl):
                    real_still(ctl)
                    if len(did) == 1:  # published; the last one before the override goes off
                        self.clock.t += 1.05
                        look(last)
                        did.append((told[0]["healthy"], told[0]["cool"], told[0]["full_since"], told[0]["emergency"]))
                        if lost:
                            self.clock.t += 1
                            with mock.patch.object(pf.os, "fsync", side_effect=OSError(errno.ENOSPC, "full")):
                                look(lost)
                            self.assertEqual((told[0]["rest"], told[0]["emergency"], pf.read_json(pf.GUARD_STATUS)["healthy"]), (None, None, True))
                with mock.patch.object(pf, "record_run", record), mock.patch.object(pf.Controller, "_still_full", still):
                    rc, rec = self.go(self.heat, until=900)
                self.assertEqual(did, [(True, True), (True, False, None, None)])
                self.assertEqual((rc, len(self.offs), len(pf.read_json(pf.RETURNED)["returns"]), os.path.exists(pf.INHIBIT)),
                                 (pf.EXIT_YIELD, 1, 1, False) if first or last or lost else (pf.EXIT_STOPPED, 2, 1, False), rec["reason"])
                if first or last or lost:
                    self.assertIn("not healthy and fresh" if lost else "the rest was interrupted for the guard", rec["reason"])

    def test_a_word_of_the_guard_that_could_not_be_renewed_starts_nothing(self):
        """Review 78, 470: until the next one is there. What protects still reads it, and control goes on by its own deadline."""
        for kw, kind in (({}, type(None)), ({"healthy": False, "temp_c": 96.0}, str)):
            with self.subTest(kw):
                self.guard(**kw)
                self.assertIs(type(pf.guard_admits("GUARDINV", self.c0)), kind)
                rec = pf.read_json(pf.GUARD_STATUS)
                with mock.patch.object(pf.os, "fsync", side_effect=OSError(errno.ENOSPC, "full")), self.assertRaises(OSError):
                    pf.renew(pf.GUARD_STATUS, {"never": "there"})
                self.assertEqual([f for f in os.listdir(os.path.dirname(pf.GUARD_STATUS)) if f.endswith(".tmp")], [])
                self.assertEqual(pf.read_guard(), dict(rec, withdrawn=True))
                self.assertFalse(pf.guard_calm("GUARDINV", self.c0))
                with self.assertRaisesRegex(pf.Refuse, "not at rest"):
                    pf.guard_admits("GUARDINV", self.c0)
                self.assertFalse(pf.at_rest(pf.read_guard()))
                pf.renew(pf.GUARD_STATUS, rec)
                self.assertIs(type(pf.guard_admits("GUARDINV", self.c0)), kind)
        pf.remove(pf.GUARD_STATUS)
        with mock.patch.object(pf.os, "fsync", side_effect=OSError(errno.ENOSPC, "full")), self.assertRaisesRegex(OSError, "full"):  # nor is there anything to take back
            pf.renew(pf.GUARD_STATUS, {})
        self.assertFalse(os.path.exists(pf.GUARD_STATUS))
        watch_beat(self.clock.t)  # the same of the permanent watcher, which stays there
        self.assertTrue(pf.watcher_ready())
        with mock.patch.object(pf.os, "fsync", side_effect=OSError(errno.ENOSPC, "full")), self.assertRaises(OSError):
            pf.renew(pf.WATCH_RUN + "/watch.hb", {})
        self.assertEqual((pf.watcher_ready(), pf.watcher()), (False, self.clock.t))

    def test_a_guard_that_counts_no_full_speed_is_no_matter_of_heat(self):
        """Review 75, 467: healthy, the fan slow, and the first reading of a return is too warm. With full speed in the record the return only waits."""
        real = pf.Controller._start_readings
        for kw, rc_, offs in (({"full_since": None, "rpm": 3000}, pf.EXIT_YIELD, 1), ({}, pf.EXIT_STOPPED, 2)):
            with self.subTest(kw):
                self.tearDown()
                self.setUp()
                did = []

                def readings(ctl, back=False):
                    warm = real(ctl, back)
                    if back and not did:
                        did.append(1)
                        self.guard(cool=False, temp_c=70.0, **kw)
                        warm = "CPU at 76C, not under start_max_c"
                    return warm
                with mock.patch.object(pf.Controller, "_start_readings", readings):
                    rc, rec = self.go(self.heat, until=900)
                self.assertEqual((rc, len(self.offs), did, len(pf.read_json(pf.RETURNED)["returns"]), os.path.exists(pf.INHIBIT)), (rc_, offs, [1], offs - 1, False), rec["reason"])

    def test_a_guard_that_says_cool_without_showing_it_is_a_refusal(self):
        """Review 73, 465: 5 minutes that are none, or heat, in the record itself, before the reservation and after it. Review 74, 466: so is heat at a full speed that is none. Review 76, 468: and what no sensor can have read."""
        real = pf.guard_admits
        for nth in (1, 2):
            for kw in ({"full_since": 1200.0}, {"cool": True, "healthy": False, "temp_c": 96.0}, {"healthy": False, "temp_c": 96.0, "rpm": 3000}, {"rpm": 65535}, {"temp_c": 0}, {"mean_c": 0}, {"healthy": False, "temp_c": 126}):
                with self.subTest(nth, **kw):
                    self.tearDown()
                    self.setUp()
                    looks = []

                    def admits(*a):
                        looks.append(1)
                        if len(looks) == nth:
                            self.guard(**kw)
                        return real(*a)
                    with mock.patch.object(pf, "guard_admits", admits):
                        rc, rec = self.go(self.heat, until=900)
                    self.assertEqual((rc, len(self.offs), len(looks), len(pf.read_json(pf.RETURNED)["returns"])), (pf.EXIT_YIELD, 1, nth, nth - 1), rec["reason"])
                    self.assertIn("the guard is not at rest", rec["reason"])

    def test_a_record_of_the_guard_that_grows_old_meanwhile_is_a_refusal(self):
        """Review 72, 464: the look for its process takes 0.2 s, and a new record is there right after it. That is no matter of heat, before the reservation and after it."""
        real = pf.guard_admits
        for nth, kw in ((1, {}), (2, {}), (1, {"cool": False}), (2, {"cool": False}), (1, {"healthy": False, "temp_c": 96.0, "cool": False})):
            with self.subTest(nth, **kw):
                self.tearDown()
                self.setUp()
                looks = []

                def admits(*a):
                    looks.append(1)
                    if len(looks) != nth:
                        return real(*a)
                    self.guard(**dict({"mono": self.clock.t - 2.9, "full_at": self.clock.t - 4.9}, **kw))

                    def alive(pid):
                        self.clock.t += 0.2
                        self.guard()
                        return True
                    with mock.patch.object(pf, "pid_alive", alive):
                        return real(*a)
                with mock.patch.object(pf, "guard_admits", admits):
                    rc, rec = self.go(self.heat, until=900)
                self.assertEqual((rc, len(self.offs), len(looks), len(pf.read_json(pf.RETURNED)["returns"])), (pf.EXIT_YIELD, 1, nth, nth - 1), rec["reason"])
                self.assertIn("the record of the guard is too old", rec["reason"])

    def test_an_emergency_and_a_stop_during_a_return_end_the_run_as_a_fault(self):
        """Review 53, 422."""
        def both(*a):
            self.guard(emergency="x", healthy=False)
            pf._stop(None, None)
        with mock.patch.object(pf, "guard_admits", both):
            rc, rec = self.go(self.heat, until=900)
        self.assertEqual((rc, len(self.offs)), (pf.EXIT_FAULT, 1))
        self.assertIn("guard emergency: x", rec["reason"])

    def test_an_emergency_that_the_boost_sees_and_a_stop_end_the_run_as_a_fault(self):
        """Review 55, 426: at its question whether the guard is calm, the last one before a return, and the record cannot be read again."""
        for always in (False, True):
            with self.subTest(always=always):
                self.tearDown()
                self.setUp()
                os.makedirs(pf.WATCH_RUN)
                self.c0 = dict(self.c0, always=always)
                real, read, asked = pf.guard_calm, pf.read_json, []

                def calm(*a):
                    self.guard(emergency="x", healthy=False)
                    pf._stop(None, None)
                    pf.write_json_atomic(pf.WATCH_RUN + "/reserve.json", {})  # and its watcher is not ready (446)
                    asked.append(1)
                    return real(*a)

                def once(path):
                    if path == pf.GUARD_STATUS and asked:
                        asked.append(1)
                        if len(asked) > 2:
                            raise OSError("x")
                    return read(path)
                watch_beat(self.clock.t)
                with mock.patch.multiple(pf, guard_calm=calm, read_json=once):
                    rc, rec = self.go(self.heat, until=900, each=lambda t: watch_beat(self.clock.t))
                self.assertEqual((rc, len(self.offs)), (pf.EXIT_FAULT, 1))
                self.assertIn("guard emergency: x", rec["reason"])

    def test_a_return_never_goes_on_from_lost_full_speed(self):
        """Review 45, 379: the override is off, by somebody else, after the reservation."""
        self.hw.ovr, self.hw.temp_c = True, 50
        self.guard()

        def lost():
            self.hw.ovr = False
            return "n"
        with self.assertRaisesRegex(pf.Fault, "full speed was not there"):
            pf.Controller(self.hw, dict(self.c0), IDENT, 2).start(again=lost, guard="GUARDINV")
        self.assertEqual(self.hw.writes(), [])

    def test_the_first_start_in_permanent_use_never_goes_on_from_lost_full_speed_either(self):
        """Review 63, 449: the override goes off, or the fan slows down, once this start is published, and the reserve ends."""
        for how in ("ovr", "fan"):
            with self.subTest(how):
                self.tearDown()
                self.setUp()
                os.makedirs(pf.WATCH_RUN)
                watch_beat(self.clock.t)
                self.c0, real, did = dict(self.c0, always=True), pf.record_run, []

                def record(**kw):
                    real(**kw)
                    if not did and "rests" not in kw:  # the publication of the start itself
                        watch_beat(self.clock.t, reserve=False)
                        did.append(len(self.hw.events))
                        if how == "ovr":
                            self.hw.ovr = False
                        else:
                            t = self.clock.t
                            self.hw.fan = lambda: 5600 if self.clock.t > t else 3000  # for a moment
                with mock.patch.object(pf, "record_run", record):
                    rc, rec = self.go(self.heat, until=60)
                self.assertEqual((rc, self.offs, os.path.exists(pf.INHIBIT)), (pf.EXIT_FAULT, [], True), rec)
                self.assertIn("full speed was not there", rec["reason"])
                self.assertNotIn(("set_ovr", False), self.hw.events)
                self.assertNotIn(("set_manual",), self.hw.events)
                self.assertNotIn(self.hw.events[did[0]:][:1], ([("set_state", 1)], [("set_state", 2)]))

    def test_a_guard_that_contradicts_itself_admits_nothing(self):
        """Review 66, 454: healthy at 92 C, at any moment of a start or a return; and review 67, 457: healthy, and something is owed or not told, in permanent use."""
        def begin(when, gen=1, bad=None):
            self.tearDown()
            self.setUp()
            if bad:
                os.makedirs(pf.WATCH_RUN)
                self.c0 = dict(self.c0, always=True)
                watch_beat(self.clock.t)
            self.hw.ovr, self.hw.temp_c, self.hw.fan = True, 50, lambda: 5600 if self.hw.ovr else 4000
            self.guard()
            if gen == 1:
                self.authorise()
            real, off, seen, torn = pf.Controller._start_readings, self.hw.set_ovr, [], lambda: self.guard(**bad or {"temp_c": 92.0, "cool": False})

            def readings(ctl, back=False):
                seen.append(1)
                if when == "lock" and len(seen) == 2:
                    torn()
                return real(ctl, back)

            def set_ovr(on):
                off(on)
                if when == "off" and not on:
                    torn()

            def record(record=pf.record_run, **kw):
                record(**kw)
                if when == "published":
                    torn()
            if when == "before":
                torn()
            self.hw.set_ovr = set_ovr
            c = pf.Controller(self.hw, dict(self.c0), IDENT, gen)
            with mock.patch.object(pf.Controller, "_start_readings", readings), mock.patch.object(pf, "record_run", record), self.assertRaises((pf.Refuse, pf.Fault)) as cm:
                c.start(**({"again": lambda: when == "reserved" and torn() or "n", "guard": "GUARDINV"} if gen > 1 else {}))
            return cm.exception
        moments = [("before", 1), ("lock", 1), ("published", 1), ("off", 1), ("before", 2), ("lock", 2), ("reserved", 2), ("published", 2), ("off", 2)]
        owing = [{"temp_c": 70.0, "pending": True, "owes": {"heat": 1.0}}, {"owes": {"heat": 1.0}}, {"pending": True}, {"cool": None}]
        for when, gen, bad in [(*m, None) for m in moments] + [(*m, b) for m in moments if m[0] != "off" for b in owing]:
            with self.subTest(when=when, gen=gen, bad=bad):
                e = begin(when, gen, bad)
                self.assertIs(type(e), pf.Fault if when == "off" else pf.Refuse, e)
                self.assertEqual([x for x in self.hw.events if x[0] in ("set_manual", "set_state")], [])
                self.assertIs(self.hw.ovr, when != "off")

    def test_heat_does_not_hide_that_the_first_start_saw_no_full_speed(self):
        """Review 64, 451: 80 C and 3,000 RPM in one and the same observation, before or under the lock, and full speed again a moment later."""
        real = pf.Controller._start_readings
        for n in (1, 2):
            with self.subTest(n):
                self.tearDown()
                self.setUp()
                os.makedirs(pf.WATCH_RUN)
                watch_beat(self.clock.t)
                self.c0, seen = dict(self.c0, always=True), []

                def readings(ctl, back=False):
                    seen.append(back)
                    if len(seen) == n:
                        t, self.hw.temp_c = self.clock.t, 80
                        self.hw.fan = lambda: 5600 if self.clock.t > t else 3000
                    return real(ctl, back)
                with mock.patch.object(pf.Controller, "_start_readings", readings):
                    rc, rec = self.go(self.heat, until=60)
                self.assertEqual((rc, seen, self.offs, os.path.exists(pf.INHIBIT)), (pf.EXIT_FAULT, [False] * n, [], True), rec)
                self.assertIn("full speed lost (3000 RPM)", rec["reason"])
                self.assertIsNot(rec.get("warm"), True)
                self.assertNotIn(("set_manual",), self.hw.events)

    def test_a_return_starts_under_its_limit_only(self):
        self.hw.ovr, self.hw.temp_c = True, 75
        self.guard()
        with self.assertRaises(pf.NotYet):
            pf.Controller(self.hw, dict(self.c0), IDENT, 2).start(again=lambda: self.fail("asked"), guard="GUARDINV")
        self.hw.temp_c = 74
        pf.Controller(self.hw, dict(self.c0), IDENT, 2).start(again=lambda: "n", guard="GUARDINV")
        self.assertIn(("set_manual",), self.hw.writes())

    def test_the_guard_is_followed_over_a_recovery(self):
        """Review 45, 380: a gap is this process's own only if the guard says that it published all the time."""
        c = pf.Controller(self.hw, dict(self.c0), IDENT)
        c.guard_mono = 100.0
        for steady, ok in ((90.0, True), (100.0, True), (100.5, False), (None, False), ("1", False)):
            with self.subTest(steady):
                c.guard_mono = 100.0
                g = {"mono": 110.0, "steady": steady}
                if ok:
                    c._follow(g, pf.Fault)
                    self.assertEqual(c.guard_mono, 110.0)
                else:
                    with self.assertRaisesRegex(pf.Fault, "silent"):
                        c._follow(g, pf.Fault)
        c.guard_mono = 100.0
        c._follow({"mono": 104.9}, pf.Fault)

    def test_the_boost_reports_what_it_read(self):
        """Review 45, 381."""
        seen = []

        def look(t):
            if self.names()[-1:] == ["boost"]:
                seen.append((t, pf.read_json(pf.STATUS)))
                self.hw.fail.clear()
                if 100 < t < 102:
                    self.hw.fail["get_ovr"] = OSError("x")
        self.go(self.heat, until=200, each=look)
        blind = [s for t, s in seen if s["ovr"] is None]
        self.assertTrue(1 <= len(blind) <= 2, len(blind))
        self.assertEqual({s["valid"] for s in blind}, {False})
        self.assertEqual({(s["ovr"], s["valid"]) for _, s in seen if s["ovr"] is not None}, {(True, True)})

    def lease(self, until):
        pf.write_json_atomic(pf.LEASE, {"until": until})

    def test_an_attended_run_ends_with_its_lease(self):
        """Review 45, 387 and 391: over, taken back, gone or unreadable, in control and in the boost; nothing returns afterwards."""
        for name, how in (("over", None), ("taken back", pf.end_lease), ("gone", lambda: pf.remove(pf.LEASE)), ("unreadable", lambda: pf.write(pf.LEASE, "{"))):
            for at, starts in ((10, 1), (100, 1), (800, 2)):
                with self.subTest(name, at=at):
                    self.tearDown()
                    self.setUp()
                    self.lease(1e9)
                    done = []

                    def each(t):
                        if t > at and not done:
                            done.append(self.clock.t)
                            how() if how else self.lease(self.clock.t)
                    rc, rec = self.go(self.heat, until=1500, each=each)
                    self.assertEqual((rc, rec["end"], rec["reason"], len(self.offs), os.path.exists(pf.INHIBIT)), (pf.EXIT_STOPPED, 0, "stopped", starts, False))
                    self.assertLess(self.clock.t - done[0], 60)

    def test_a_lease_that_ends_during_a_return(self):
        """Just before the override would go off."""
        self.lease(1e9)
        real = pf.take_return

        def take():
            pf.end_lease()
            return real()
        with mock.patch.object(pf, "take_return", take):
            rc, rec = self.go(self.heat, until=900)
        self.assertEqual((rc, len(self.offs), os.path.exists(pf.INHIBIT)), (pf.EXIT_STOPPED, 1, False))

    def test_a_lease_that_ends_while_it_is_read(self):
        """Review 46, 387."""
        self.lease(self.clock.t + 5)
        pf._leased[0], real = True, pf.read_json
        self.assertFalse(pf.stop_asked())

        def slow(path):
            v = real(path)
            self.clock.t += 10
            return v
        with mock.patch.object(pf, "read_json", slow):
            self.assertTrue(pf.stop_asked())

    def test_an_attended_start_whose_lease_is_gone_before_it_runs(self):
        """Review 46, 387: how it was submitted decides."""
        self.authorise = lambda: pf.write_json_atomic(pf.RESUME_AUTH, {"wall": time.time(), "nonce": "n", "leased": True})
        rc, rec = self.go(self.heat, until=900)
        self.assertEqual((rc, self.offs, os.path.exists(pf.INHIBIT)), (pf.EXIT_REFUSED, [], False))

    def test_the_attendance_that_a_lease_names(self):
        """Review 46, 391: the controller judges it itself, in control and in the boost."""
        for name, how in (("silent", None), ("gone", pf.remove), ("unreadable", lambda f: pf.write(f, "{"))):
            for at, starts in ((10, 1), (100, 1)):
                with self.subTest(name, at=at):
                    self.tearDown()
                    self.setUp()
                    f, done = self.dir + "/attend", []
                    pf.write_json_atomic(pf.LEASE, {"until": 1e9, "attend": f, "attend_s": 15})
                    pf.write_json_atomic(f, {"mono": self.clock.t})

                    def each(t):
                        if t <= at:
                            pf.write_json_atomic(f, {"mono": self.clock.t})
                        elif not done:
                            done.append(self.clock.t)
                            how and how(f)
                    rc, rec = self.go(self.heat, until=1500, each=each)
                    self.assertEqual((rc, rec["reason"], len(self.offs), os.path.exists(pf.INHIBIT)), (pf.EXIT_STOPPED, "stopped", starts, False))
                    self.assertLess(self.clock.t - done[0], 60)

    def test_a_run_without_a_lease_needs_none(self):
        pf.end_lease()
        self.assertFalse(os.path.exists(pf.LEASE))
        rc, rec = self.go(self.heat, until=900, each=lambda t: self.lease(0) if t > 5 else None)
        self.assertEqual((rc, len(self.offs)), (pf.EXIT_STOPPED, 2))

    def test_the_record_of_returns_begins_only_by_hand(self):
        """Review 45, 383."""
        with mock.patch.object(pf, "Hw", lambda: self.hw):
            show, begin = lambda: pf.main(["prox-fan", "returns"]), lambda: pf.main(["prox-fan", "returns", "begin"])
            kept = lambda: pf.read_json(pf.RETURNED)["returns"]
            self.assertEqual((show(), os.path.exists(pf.RETURNED)), (pf.EXIT_REFUSED, False))  # review 46, 383: looking at it never begins it
            self.assertEqual((begin(), kept(), show()), (0, [], 0))
            self.assertTrue(pf.take_return())
            self.assertEqual((begin(), len(kept())), (0, 1))
            pf.write(pf.RETURNED, "{")
            self.assertEqual((show(), pf.read(pf.RETURNED)), (pf.EXIT_REFUSED, "{"))
            self.assertEqual((begin(), kept(), pf.read(pf.RETURNED + ".unusable")), (0, [], "{"))
        pf.remove(pf.RETURNED)
        rc, rec = self.go(self.heat, until=900, returns=False)
        self.assertEqual((rc, len(self.offs), os.path.exists(pf.RETURNED)), (pf.EXIT_YIELD, 1, False))


class TestCooling(unittest.TestCase):
    """Review 45, 382: the one rule for giving the curve a machine at work."""

    def cooling(self, temps, since=0.0, step=1.0):
        c = pf.Cooling(75, since)
        for i, t in enumerate(temps):
            c.add(t, i * step)
        return c

    def test_its_limits(self):
        for name, temps, ok in (("too short", [60] * 300, False), ("5 min", [60] * 301, True), ("mean at the limit", [79] * 299 + [39] * 2, True), ("mean", [79] * 299 + [40, 39], False), ("last at the limit", [60] * 300 + [75], False),
                                ("the one before", [60] * 299 + [75, 60], False), ("spikes before", [60] * 280 + [99] * 5 + [60] * 16, True), ("hot minute", [60] * 241 + [80] * 58 + [60] * 2, False)):
            with self.subTest(name):
                self.assertIs(self.cooling(temps).done(), ok)
        self.assertIs(self.cooling([60] * 400, since=None).done(), False)
        self.assertIs(pf.Cooling(75, 0.0).done(), False)
        c = pf.Cooling(75, 0.0)  # review 70, 462
        got = []
        for full, at in ((True, 4), (True, 9), (True, 13), (False, 15), (True, 16), (True, 17)):
            c.hold(full, at, 5)
            got.append(c.since)
        self.assertEqual(got, [0.0, 9, 9, None, 16, 16])
        c = self.cooling([60] * 301)
        c.add(None, 301.0)
        self.assertEqual((c.done(), c.mean()), (False, None))

    def test_its_mean(self):
        c = pf.Cooling(75, 0.0)
        for at, t in [(0, 100)] + [(x, 60) for x in range(2, 61, 2)]:
            c.add(t, at)
        self.assertAlmostEqual(c.mean(), (80 * 2 + 60 * 58) / 60)
        c.add(60, 61)  # the minute begins in the middle of the first interval, at 80 C
        self.assertAlmostEqual(c.mean(), (70 * 1 + 60 * 59) / 60)
        c.add(60, 63.6)
        self.assertIsNone(c.mean())


class TestCoolStart(FakeTime):
    """`fan on`: a cold machine at once, one at work by the same rule as a return, as the running guard has seen it."""

    def test_when(self):
        c0 = everyday_cfg()
        for name, t, g, ok in (("cold", 65, None, True), ("no guard", 66, None, None), ("cool", 74, {}, True), ("at the limit", 75, {}, False), ("not cool for long", 66, {"cool": False}, False),
                               ("an older guard", 66, {"cool": None}, None), ("an old record", 66, {"cool": False, "mono": self.clock.t - 3}, None), ("other settings", 66, {"policy": "x"}, None), ("one that waits", 66, {"cool": False, "pending": True}, None),
                               ("one that owes", 66, {"cool": False, "owes": {"heat": 1.0}}, None),
                               ("full speed just in time", 74, {"full_at": self.clock.t - 4.9}, True), ("full speed long ago", 74, {"full_at": self.clock.t - 5}, False),  # review 71, 463
                               ("no word on full speed", 74, {"full_at": None}, None), ("one that contradicts itself", 74, {"full_since": self.clock.t + 1}, None),
                               ("no word on full speed, and warm", 76, {"full_at": None}, None), ("one that contradicts itself at the limit", 75, {"full_since": self.clock.t + 1}, None),  # review 72, 463
                               ("full speed long ago, and warm", 76, {"full_at": self.clock.t - 5}, False)):
            with self.subTest(name):
                self.hw.temp_c = t
                rec = None if g is None else dict({"everyday": True, "policy": pf.policy(c0), "cool": True, "temp_c": 70.0, "rpm": 5600, "mean_c": 70.0, "pending": False, "owes": {}, "mono": self.clock.t, "full_since": 0.0, "full_at": self.clock.t}, **g)
                if ok:
                    pf.cool_start(self.hw, c0, rec)
                else:
                    with self.assertRaisesRegex(pf.Refuse, "not running healthy" if ok is None else f"^CPU at {t}C; wait until it is under 65C\n") as cm:
                        pf.cool_start(self.hw, c0, rec)
                    self.assertIs(type(cm.exception), pf.Refuse if ok is None else pf.NotYet)
        test = cfg()  # the test configuration knows only the cold start
        self.hw.temp_c = test["start_max_c"] - 9
        with self.assertRaises(pf.NotYet):
            pf.cool_start(self.hw, test, None)


class TestEverydayGuard(FakeTime):
    def missed(self, nonce, gen=1, run=None):
        """The next observation finds the end of a control that it never saw."""
        self.clock.t += 1
        pf.write_json_atomic(pf.EVERYDAY_RUN, dict({"invocation": "I", "gen": gen, "nonce": nonce}, **(run or {})))
        pf.write_json_atomic(pf.STATUS, {"mode": "ending", "policy": self.g.policy, "pid": os.getpid(), "mono": time.monotonic(), "invocation": "I", "gen": gen, "nonce": nonce})
        self.g.tick()

    def test_the_end_of_a_control_it_never_saw(self):
        """Review 45, 294: earlier readings prove nothing for it, what was owed stays owed by its own time, and each start is one of its own."""
        for other in ({"nonce": "x"}, {"gen": 2}, {"invocation": "J"}):  # review 46, 294: not the start that was authorized
            self.missed("a", run=other)
            self.assertTrue(self.g.answered)
        self.missed(None)
        self.assertTrue(self.g.answered)
        self.missed("a")
        t0 = self.clock.t
        self.assertEqual((self.g.answered, self.g.absent_since, self.g.full_n), (False, t0, 0))
        self.run_g(2)
        self.assertFalse(self.g.answered)
        self.run_g(1)
        self.assertTrue(self.g.answered)
        self.missed("a")
        self.assertTrue(self.g.answered)  # known
        self.hw.fan = 3000
        self.missed("b")
        t0 = self.clock.t
        self.assertEqual((self.g.answered, self.g.absent_since), (False, t0))
        self.run_g(10)
        self.missed("c")
        self.assertEqual((self.g.answered, self.g.absent_since), (False, t0))
        self.run_g(18)
        self.assertIsNone(self.g.emergency)
        self.run_g(1)
        self.assertIn("full speed not verified", self.g.emergency)

    def test_its_rest_goes_on_until_an_observation_does_not_fit(self):
        """Review 77, 469."""
        for name, what, value in (("no fan speed", "rpm", OSError("x")), ("slow", "rpm", 4499), ("no override", "get_ovr", OSError("x")), ("override off", "get_ovr", False), ("warm", "temp", 75), ("no temperature", "temp", OSError("x"))):
            with self.subTest(name):
                self.hw.temp_c = 70
                self.run_g(100)
                since = self.g.rest[0]
                self.run_g(3)
                self.assertEqual(self.g.rest, [since, self.clock.t])
                self.g.emergency = None
                with mock.patch.object(self.hw, what, **({"side_effect": value} if isinstance(value, OSError) else {"return_value": value})):
                    self.run_g(1)
                self.assertIsNone(self.g.rest)
                self.g.emergency = None
                self.run_g(100)
                self.assertGreater(self.g.rest[0], since)
                since = self.g.rest[0]
                self.clock.t += 5
                self.run_g(1)
                self.assertIsNone(self.g.rest)  # nor does it bridge a gap

    def test_it_says_when_the_machine_is_cool_enough(self):
        """Review 45, 382: by its own readings since full speed was verified; from anew after every control."""
        self.hw.temp_c = 70
        self.run_g(310)
        g = pf.guard_record(self.g, "GUARDINV", 70, 5600)
        self.assertEqual((g["cool"], g["mean_c"]), (True, 70))
        self.assertIsNotNone(g["full_since"])
        self.curve()
        self.assertEqual((self.g.cooling.done(), self.g.cooling.since), (False, None))
        self.ctl_mode, self.hw.ovr, self.hw.fan = None, True, 5600
        self.run_g(290)
        self.assertFalse(self.g.cooling.done())
        self.run_g(20)
        self.assertTrue(self.g.cooling.done())
        since = self.g.cooling.since
        for more, anew in ((3, False), (5, True)):  # review 70, 462: a pause of its own
            self.clock.t += more
            self.run_g(1)
            self.assertIs(self.g.cooling.since > since, anew)

    def setUp(self):
        super().setUp()
        self.aborts = []

        def fake_abort(reason):
            self.aborts.append((self.clock.t, reason, self.g.due()))
            return 4
        self.c0 = everyday_cfg()
        self.g = pf.Guard(self.c0, self.hw, fake_abort)
        self.hw.ovr, self.ctl_mode = True, None
        self.run_g(4)
        self.assertTrue(self.g.healthy and self.g.answered)

    who = {}

    def run_g(self, n=1):
        for _ in range(n):
            self.clock.t += 1
            if self.ctl_mode:
                pf.write_json_atomic(pf.STATUS, dict({"mode": self.ctl_mode, "policy": self.g.policy, "pid": os.getpid(), "mono": time.monotonic()}, **self.who))
            elif os.path.exists(pf.STATUS):
                os.remove(pf.STATUS)
            self.g.tick()

    def curve(self):
        """Control starts: its record first, then the override goes off."""
        self.ctl_mode = "verifying"
        self.hw.ovr, self.hw.fan = False, 3000
        self.run_g(3)
        self.ctl_mode = "curve"
        self.run_g(3)
        self.assertEqual((self.g.emergency, self.g.healthy), (None, True))

    def test_not_ready_before_full_speed_is_verified(self):
        g = pf.Guard(self.c0, self.hw, lambda r: 4)
        g.tick()
        self.assertFalse(g.ready)

    def test_any_heat_at_full_speed_is_no_emergency(self):
        self.hw.temp_c = 99
        self.run_g(300)
        self.assertEqual((self.g.emergency, self.aborts), (None, []))
        self.hw.temp_c = 50
        self.run_g(6)
        self.assertTrue(self.g.healthy)

    def test_short_spikes_on_the_curve_ask_for_nothing(self):
        self.curve()
        for _ in range(20):
            self.hw.temp_c = 98
            self.run_g(3)
            self.hw.temp_c = 60
            self.run_g(7)
            self.assertEqual((self.g.ask, self.g.heat_since, self.g.emergency), (False, None, None))
        for t in (98, 60, 60, 60, 98, 60, 60, 60, 98, 60):  # one after the other, never 3 s cooler: that is heat
            self.hw.temp_c = t
            self.run_g()
            self.assertFalse(self.g.ask)
        self.run_g()
        self.hw.temp_c = 98
        self.run_g()
        self.assertTrue(self.g.ask)
        self.hw.temp_c = 60
        self.run_g(6)
        self.assertEqual((self.g.ask, self.g.heat_since), (False, None))

    def test_heat_on_the_curve_asks_for_a_yield_then_is_an_emergency(self):
        self.curve()
        self.hw.temp_c = 90
        self.run_g()
        t0 = self.clock.t
        self.run_g(9)
        self.assertFalse(self.g.ask)
        self.run_g()
        self.assertTrue(self.g.ask)  # 10 s
        self.run_g(19)
        self.assertIsNone(self.g.emergency)
        self.run_g()
        self.assertIn("not answered by full speed", self.g.emergency)
        self.assertEqual((self.aborts[0][0] - t0, self.aborts[0][2]), (30, t0 + 30))  # the abort caps at once: its 30 s are over

    def test_alternating_heat_is_not_forgotten(self):
        """Review 31, 228: 90 and 84 in turn."""
        self.curve()
        for i in range(31):
            self.hw.temp_c = 84 if i % 2 else 90
            self.run_g()
        self.assertIn("not answered", self.g.emergency)

    def test_three_seconds_of_cooler_readings_clear_heat_a_gap_does_not(self):
        for gap in (False, True):
            with self.subTest(gap=gap):
                self.tearDown()
                self.setUp()
                self.curve()
                self.hw.temp_c = 91
                self.run_g(2)
                self.hw.temp_c = 60
                self.run_g(2)
                self.assertIsNotNone(self.g.heat_since)
                if gap:
                    self.hw.fail["temp"] = OSError("x")
                    self.run_g()
                    self.hw.fail.clear()
                self.run_g(2)
                self.assertEqual(self.g.heat_since is None, not gap)
                self.assertEqual(self.g.healthy, not gap)

    def test_a_pause_between_cool_readings_does_not_clear_heat(self):
        self.curve()
        self.hw.temp_c = 91
        self.run_g(2)
        self.hw.temp_c = 60
        self.run_g()
        self.clock.t += 5
        self.run_g()
        self.assertIsNotNone(self.g.heat_since)

    def test_the_override_alone_does_not_answer_heat(self):
        self.curve()
        self.hw.ovr, self.hw.fan, self.hw.temp_c = True, 3000, 90
        self.run_g(31)
        self.assertIn("not answered by full speed", self.g.emergency)

    def test_a_yield_that_hangs_is_caught_although_it_cooled(self):
        """Review 31, 229: control ended, the package cools, the fan never comes."""
        self.curve()
        self.ctl_mode = None
        self.hw.temp_c, self.hw.fan = 45, 1900
        self.run_g(30)
        self.assertIsNone(self.g.emergency)
        self.run_g()
        self.assertIn("full speed not verified", self.g.emergency)
        self.assertEqual(self.aborts[0][2], self.clock.t)

    def test_an_answer_counts_only_within_its_30_s(self):
        """Review 32, 240: the third full-speed reading, or the end of three cooler seconds, at 30 s and just after."""
        for kind in ("full", "cool"):
            for extra in (-0.1, 0, 0.1):
                with self.subTest(kind=kind, extra=extra):
                    self.tearDown()
                    self.setUp()
                    self.curve()
                    if kind == "full":
                        self.ctl_mode, self.hw.fan = None, 1900
                        self.run_g(28)
                        self.hw.ovr, self.hw.fan = True, 5600
                        self.run_g(2)
                    else:
                        self.hw.temp_c = 91
                        self.run_g(27)
                        self.hw.temp_c = 60
                        self.clock.t -= 0.2
                        self.run_g(3)
                        self.clock.t += 0.2
                    self.assertIsNone(self.g.emergency)
                    self.clock.t += extra
                    self.run_g()
                    self.assertEqual(self.g.emergency is not None, extra > 0, self.g.emergency)
                    if extra > 0:  # late, but answered: the abort verifies cooling before it takes power away
                        self.assertIsNone(self.aborts[0][2])

    def test_another_emergency_keeps_the_30_s_of_an_open_obligation(self):
        self.curve()
        self.ctl_mode, self.hw.fan = None, 1900
        self.run_g()
        t0 = self.clock.t
        self.run_g(5)
        self.hw.fail["temp"] = OSError("x")
        self.run_g(4)
        self.assertIn("temperature unreadable", self.g.emergency)
        self.assertEqual(self.aborts[0][2], t0 + 30)

    def test_health_is_the_full_speed_of_now(self):
        """Review 32, 247: with nobody in control, one reading without verified full speed ends admission at once."""
        def spoil(**kw):
            for k, v in kw.items():
                setattr(self.hw, k, v)
        for name, fn in {"slow": lambda: spoil(fan=1900), "no rpm": lambda: spoil(fail={"rpm": OSError("x")}),
                         "no override read": lambda: spoil(fail={"get_ovr": OSError("x")})}.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                self.assertTrue(self.disarm())
                fn()
                self.run_g()
                rec = pf.guard_record(self.g, "ME", 50, 1900)
                self.assertEqual((self.g.emergency, rec["healthy"], rec["full_at"] < self.clock.t, self.disarm()), (None, False, True, False))

    def disarm(self, held="N", **kw):
        pf.write_json_atomic(pf.DISARM, dict({"invocation": "ME", "nonce": "N"}, **kw))
        with mock.patch.object(pf, "lock_held", lambda path, unknown=True: unknown or path == pf.ticket_lock(held)):
            taken = pf.take_disarm(self.g, "ME")
        self.assertEqual((os.path.exists(pf.DISARM), os.path.exists(pf.DISARM_USED)), (not taken, taken))
        pf.remove(pf.DISARM_USED)
        return taken

    def test_a_disarm_is_judged_by_what_was_taken(self):
        """Review 39, 292: another request, or one whose writer has gone, in the place of the one that was read."""
        real = os.replace
        for name, now, held in (("replaced", {"invocation": "ME", "nonce": "M"}, "N"), ("writer gone", {"invocation": "ME", "nonce": "N"}, None)):
            with self.subTest(name):
                pf.write_json_atomic(pf.DISARM, {"invocation": "ME", "nonce": "N"})
                holds = ["N"]

                def replace(a, b):
                    if a == pf.DISARM:
                        with open(a, "w") as f:
                            json.dump(now, f)
                        holds[0] = held
                    real(a, b)
                with mock.patch.object(os, "replace", replace), mock.patch.object(pf, "lock_held", lambda path, unknown=True: unknown or path == pf.ticket_lock(holds[0])):
                    self.assertFalse(pf.take_disarm(self.g, "ME"))
                self.assertEqual([os.path.exists(f) for f in (pf.DISARM, pf.DISARM_TAKEN, pf.DISARM_USED)], [False] * 3)

    def test_disarm_needs_a_live_request_and_no_control(self):
        self.assertTrue(self.disarm())
        self.assertFalse(self.disarm(invocation="OTHER"))
        self.assertFalse(self.disarm(held=None))  # its writer died
        self.assertFalse(self.disarm(held="M"))  # and another one waits (review 34, 281)
        self.curve()
        self.assertTrue(self.g.healthy)
        self.assertFalse(self.disarm())

    def test_one_observation_without_a_controller_is_not_handed_on(self):
        """The next one may take it back; whoever took it over could not, and would cap the power under a healthy curve."""
        owes = lambda: pf.guard_record(self.g, "ME", 50, 1900)["owes"]
        self.run_g(3)
        self.curve()
        self.assertEqual(owes(), {})
        mode, self.ctl_mode = self.ctl_mode, None
        self.run_g()
        self.assertEqual((owes(), list(self.g.owes())), ({}, ["absent"]))
        self.ctl_mode = mode
        self.run_g()
        self.assertEqual(self.g.owes(), {})
        self.ctl_mode = None
        self.run_g(2)
        self.assertEqual(owes(), {"absent": self.clock.t - 1 + 30})

    def test_a_hot_guard_at_full_speed_declines_and_goes_on(self):
        """Review 33, 264."""
        self.hw.temp_c = 91
        self.run_g()
        self.assertFalse(self.disarm())
        self.hw.temp_c = 60
        self.run_g(3)
        self.assertEqual((self.g.emergency, self.disarm()), (None, True))

    def test_the_guard_watches_itself(self):
        """Review 33, 258: when its own caps are due, whatever tick() is doing."""
        t = self.clock.t
        self.assertEqual((self.g.due(), self.g.self_due()), (None, t + 15))  # a hung observation
        self.run_g()
        self.assertEqual(self.g.self_due(), t + 16)
        self.hw.fan = 1900
        self.run_g()
        lost = self.clock.t
        self.assertEqual((self.g.due(), pf.guard_record(self.g, "ME", 50, 1900)["caps_due"]), (lost + 30, lost + 30))
        self.run_g(4)
        self.assertEqual(self.g.self_due(), self.clock.t + 15)
        self.g.heat_since = self.clock.t - 20
        self.assertEqual(self.g.owes(), {"heat": self.clock.t + 10, "low": lost + 30})
        self.assertEqual(self.g.self_due(), self.clock.t + 12)  # not acted on 2 s after it was due
        self.g.acting = True
        self.assertEqual(self.g.self_due(), float("inf"))  # the abort has its own

    def test_the_stop_hook_of_a_dead_guard_keeps_its_time(self):
        self.hw.fan = 1900
        self.run_g(2)
        pf.write_json_atomic(pf.GUARD_STATUS, pf.guard_record(self.g, "ME", 50, 1900))
        for inv, by in (("ME", self.clock.t + 29), ("OTHER", None)):
            with mock.patch.dict(os.environ, INVOCATION_ID=inv):
                self.assertEqual(pf.guard_left_due(), by)

    def heat_emergency(self, *results):
        """Aborts that end with each (rc, by, cool) in turn, then again with the last; the first after 30 s of 90 C on the curve."""
        results = list(results)

        def abort_fn(reason):
            self.aborts.append((self.clock.t, reason, self.g.due()))
            rc, self.g.carry, self.g.cool = results.pop(0) if len(results) > 1 else results[0]
            if self.g.cool:
                self.hw.ovr, self.hw.fan = True, 5600
            return rc
        self.g.abort_fn = abort_fn
        self.curve()
        self.hw.temp_c = 90
        self.run_g(31)
        self.assertIsNotNone(self.g.emergency)
        self.assertEqual(len(self.aborts), 1)

    def test_what_an_abort_did_not_achieve_stays_due(self):
        """Review 34, 278."""
        for name, result, due in (("neither", (4, 5.0, False), 5.0), ("capped", (4, None, False), None), ("cooled, units hang", (4, None, True), None)):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                self.heat_emergency(result)
                self.assertEqual((self.g.resolved, self.g.due()), (False, due))
                self.assertEqual(self.g.self_due(), self.clock.t + 15)  # the aborts retry, not the watch
                self.run_g(29)
                self.assertEqual(len(self.aborts), 1)
                self.run_g(2)
                self.assertEqual((len(self.aborts), self.aborts[1][2]), (2, due))

    def test_cooling_that_came_back_after_a_failed_abort_ends_what_is_due(self):
        self.heat_emergency((4, 5.0, False))
        self.hw.ovr, self.hw.fan = True, 5600
        self.run_g(2)
        self.assertEqual((self.g.cool, self.g.due()), (False, 5.0))  # two readings are not enough
        self.run_g()
        self.assertEqual((self.g.cool, self.g.due(), self.g.full_at), (True, None, self.clock.t))

    def test_cooling_is_watched_although_the_abort_could_not_confirm_the_units(self):
        """Review 34, 278: lost again a second later, or no longer verifiable."""
        self.heat_emergency((4, None, True))
        self.hw.ovr = False
        self.run_g()
        self.assertEqual(len(self.aborts), 2)
        self.assertIn("after abort: FanCtrlOvrd Disabled", self.g.emergency)
        self.tearDown()
        self.setUp()
        self.heat_emergency((0, None, True))
        self.run_g(5)
        self.hw.fail["get_ovr"] = OSError("x")
        self.run_g(9)
        self.assertTrue(self.g.resolved)
        self.run_g()
        self.assertIn("after abort: FanCtrlOvrd unreadable", self.g.emergency)

    def test_the_length_of_an_abort_is_no_blind_time(self):
        self.heat_emergency((0, None, True))
        ended = self.g.abort_fn
        self.g.abort_fn = lambda reason: self.clock.sleep(60) or self.hw.fail.update(get_ovr=OSError("x")) or ended(reason)
        self.hw.ovr = False
        self.run_g()  # lost: a second abort, of 60 s; then the override cannot be read for 9 s
        self.run_g(9)
        self.assertEqual((len(self.aborts), self.g.resolved), (2, True))

    def test_a_low_fan_after_an_abort_counts_from_its_first_reading(self):
        self.heat_emergency((0, None, True))
        self.hw.fan = 1900
        self.run_g()
        t0 = self.clock.t
        self.assertEqual(self.g.due(), t0 + 30)
        self.run_g(5)
        self.assertEqual((len(self.aborts), self.aborts[1][2]), (2, t0 + 30))

    def test_a_watch_that_fired_is_an_emergency_and_is_set_again(self):
        """Review 34, 279."""
        fb = pf.CapFallback(self.hw, due=self.g.self_due)
        self.assertIs(self.g.watched(fb), fb)
        self.assertIsNone(self.g.emergency)
        self.clock.t += 16
        fb.poll()
        self.assertIn(("cap_power",), self.hw.events)
        fb.busy = True  # its attempt hangs: the next observation is watched all the same (288)
        new = self.g.watched(fb)
        self.assertIn("took too long; power caps applied", self.g.emergency)
        self.assertFalse(self.g.healthy)
        self.assertEqual((new is fb, new.tried, new.busy, new.own == self.g.self_due), (False, False, False, True))
        self.assertIs(self.g.watched(new), new)

    def test_a_second_stall_is_answered_like_the_first(self):
        """Review 35, 288: also after the emergency of the first one was resolved."""
        fb = pf.CapFallback(self.hw, due=self.g.self_due)
        self.g.abort_fn = lambda reason: self.aborts.append(reason) or 0
        for n in (1, 2):
            self.clock.t += 16
            fb.poll()
            fb = self.g.watched(fb)
            self.assertEqual((self.g.resolved, self.g.healthy, self.hw.events.count(("cap_power",))), (False, False, n))
            self.run_g(4)
            self.assertEqual((self.g.resolved, len(self.aborts)), (True, n))
        self.assertIn("; again: guard: an observation took too long", self.g.emergency)

    def test_a_deadline_that_is_carried_brings_the_next_abort_forward(self):
        """Review 35, 289."""
        self.heat_emergency((4, self.clock.t + 50, False))
        t0 = self.aborts[0][0]
        by = self.g.carry
        self.assertTrue(t0 < by < t0 + 30, (t0, by))
        self.run_g(int(by - self.clock.t) + 1)
        self.assertEqual([(round(t - by), due) for t, _, due in self.aborts[1:2]], [(0, by)])

    def test_the_recorded_quarter_of_an_hour(self):
        """Review 46, 394: heat is asked about after 10 s and owed an answer after 30 s, from its first reading; 3 s under it without a gap end it; the same had it been 8 C warmer. Each request is answered here by
        a rest at full speed; in the second round by nobody; in the third control ends, but the fan does not follow. The end of control is owed full speed by its own time (review 48)."""
        for name, rec, up in [(name, [(t, None if c is None else min(100, c + up)) for t, c in rec], up) for name, rec in heavy().items() for up in (0, 8)]:
            for answers in (True, False, None):
                with self.subTest(name, up=up, answers=answers):
                    self.tearDown()
                    self.setUp()
                    self.who = {"invocation": "I", "gen": 1, "nonce": "n"}
                    self.curve()
                    since = cool = at = None
                    asked, last = 0, -1.0
                    for t, c in rec:
                        self.clock.t += t - last - 1
                        last = t
                        self.hw.fail.clear()
                        late = since is not None and t - since >= 30  # judged before what this reading may answer
                        if c is None:
                            self.hw.fail["temp"], cool = OSError("x"), None
                        else:
                            self.hw.temp_c = c
                            if c >= 90:
                                since, cool = t if since is None else since, None
                            elif since is not None:
                                cool, at = t if cool is None or t - at > 2.5 else cool, t
                                since = None if t - cool >= 3 else since
                        self.run_g()
                        self.assertEqual(self.g.emergency is not None, late, (t, self.g.emergency))
                        if late:
                            self.assertFalse(answers)
                            break
                        self.assertEqual(self.g.heat_since is not None, since is not None, t)
                        if since is None or t - since < 10:
                            self.assertFalse(self.g.ask, t)
                        elif c is not None and c >= 90:
                            self.assertTrue(self.g.ask, t)
                        if since is not None:
                            self.assertAlmostEqual(self.g.owes()["heat"], self.clock.t - (t - since) + 30)
                        if answers is not False and self.g.ask:
                            asked += 1
                            heat = self.g.owes()["heat"]
                            self.assertEqual((self.g.run, self.g.answered), (("I", asked, "n"), False))
                            self.ctl_mode, self.hw.ovr, self.hw.fan = "recovering", True, 3000
                            self.run_g()
                            owes = {"heat": heat, "absent": self.clock.t + 30}
                            self.assertEqual((self.g.owes(), self.g.run, self.g.missed), (owes, ("I", asked, "n"), None))
                            if answers is None:
                                self.run_g(math.ceil(heat - self.clock.t) - 1)
                                self.assertEqual((self.g.owes(), self.g.emergency), (owes, None))
                                self.run_g(2)
                                self.assertIn("not answered by full speed", self.g.emergency)
                                self.assertEqual([due for _, _, due in self.aborts], [heat])
                                break
                            self.hw.fan = 5600
                            self.run_g(2)
                            self.assertEqual(self.g.owes(), owes)  # two readings are no answer
                            self.run_g(2)
                            self.assertEqual((self.g.ask, self.g.owes(), self.g.answered, self.g.emergency), (False, {}, True, None))
                            self.who = dict(self.who, gen=asked + 1)
                            self.hw.temp_c = 60
                            self.run_g(4)
                            self.curve()
                            since = cool = None
                    self.assertEqual((asked > 0, late), (answers is not False, answers is False and up > 0))
                    if answers and not up:
                        self.assertEqual(asked, 1)  # as it was: only the one that lasted, not the spikes a few seconds apart

    def test_a_deadline_that_is_carried_is_kept_although_an_observation_hangs(self):
        """Review 46, 395."""
        self.heat_emergency((4, 5.0, False))
        by = self.g.carry = self.clock.t + 8  # before a hung observation is one by itself
        self.assertEqual(self.g.self_due(), by)
        fb = pf.CapFallback(self.hw, due=self.g.self_due)
        for at, tried in ((by - 0.1, False), (by, True)):
            self.clock.t = at
            fb.poll()
            self.assertIs(fb.tried, tried)
        self.clock.t += 1
        self.g.watched(fb)
        self.assertEqual(self.g.self_due(), self.g.done_at + 15)  # tried: then with the spacing of the aborts

    def test_a_deadline_that_passes_unseen_is_still_due(self):
        """Review 48, 395: the process stood still between the last look of an attempt and its end."""
        t = self.clock.t
        self.g.emergency = "x"

        def paused(reason):
            self.g.carry, self.clock.t = self.clock.t + 2, self.clock.t + 5
            return 4
        self.g.abort_fn = paused
        self.g._act()
        self.assertEqual((self.g.carry, self.g.self_due(), self.clock.t), (t + 2, t + 2, t + 5))
        fb = pf.CapFallback(self.hw, due=lambda: 0)
        fb.poll()  # for another reason, before the next deadline
        self.g.carry = self.clock.t + 1
        self.clock.t += 2
        self.g.watched(fb)
        self.assertEqual(self.g.self_due(), self.g.carry)

    def test_the_guard_ends_when_nobody_can_watch_over_it_any_more(self):
        """Review 46, 397: before the next observation; its stop hook then protects."""
        n, real = [], pf.Guard.tick
        gone = types.SimpleNamespace(threaded=True, thread=None)
        with mock.patch.multiple(pf, in_unit=lambda u: True, load_config=lambda: self.c0, Hw=lambda: self.hw), mock.patch.object(pf.Guard, "tick", lambda g: n.append(1) or real(g)), \
                mock.patch.object(pf.Guard, "watched", lambda g, fb: gone if len(n) == 3 else fb), mock.patch.object(pf.time, "sleep", lambda s: self.assertLess(len(n), 3)):
            self.assertEqual(pf.guard(), pf.EXIT_ERROR)
        self.assertEqual(len(n), 3)

    def test_the_guard_ends_when_its_record_can_be_neither_renewed_nor_taken_back(self):
        """Review 79, 470: its record counts only while it lives. Not when it could be taken back, and never in an emergency."""
        full, stuck = OSError(errno.ENOSPC, "full"), OSError(errno.EROFS, "read-only")
        for name, taken_back, emergency, looks in (("stuck", stuck, None, 3), ("taken back", None, None, 6), ("emergency", stuck, "x", 6)):
            with self.subTest(name):
                pf.remove(pf.GUARD_STATUS)
                n, real, utime = [], pf.Guard.tick, os.utime

                def tick(g):
                    n.append(1)
                    g.emergency = None
                    r = real(g)
                    g.emergency = emergency
                    return r

                def sync(fd):
                    if len(n) >= 3:
                        raise full

                def back(*a):
                    if taken_back:
                        raise taken_back
                    utime(*a)

                def nap(s):
                    if len(n) == 6:
                        raise KeyboardInterrupt
                with mock.patch.multiple(pf, in_unit=lambda u: True, load_config=lambda: self.c0, Hw=lambda: self.hw), mock.patch.multiple(pf.Guard, tick=tick, watched=lambda g, fb: fb), \
                        mock.patch.multiple(pf.os, fsync=sync, utime=back), mock.patch.object(pf.time, "sleep", nap):
                    if looks == 3:
                        self.assertEqual(pf.guard(), pf.EXIT_ERROR)
                    else:
                        with self.assertRaises(KeyboardInterrupt):
                            pf.guard()
                self.assertEqual((len(n), pf.read_guard().get("withdrawn", False)), (looks, taken_back is None))

    def test_the_guard_does_not_start_without_its_thread(self):
        """Review 35, 291: before the first reading, which may hang; its stop hook then protects."""
        self.hw.fail["temp"], before = AssertionError("read before that was known"), list(self.hw.events)
        with mock.patch.multiple(pf, in_unit=lambda u: True, load_config=lambda: self.c0, Hw=lambda: self.hw), mock.patch.object(pf.CapFallback, "threaded", True), \
                mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("x")):
            self.assertEqual(pf.guard(), pf.EXIT_ERROR)
            self.assertEqual(pf.guard_ack(self.hw), 1)
        self.assertEqual(self.hw.events, before)

    def test_control_that_goes_on_without_the_permanent_watcher(self):
        self.g.cfg = dict(self.g.cfg, always=True)
        os.makedirs(pf.WATCH_RUN)
        beat = lambda: pf.write_json_atomic(pf.WATCH_RUN + "/watch.hb", {"mono": self.clock.t, "pid": os.getpid(), "owed": 0, "writers": 0, "aborting": False})
        self.run_g(20)
        self.assertIsNone(self.g.emergency)  # no control, nothing to watch
        beat()
        self.curve()
        beat()
        self.run_g(11)
        self.assertIsNone(self.g.emergency)
        self.run_g(2)
        self.assertIn("the permanent watcher is silent and control goes on", self.g.emergency)

    def test_a_guard_without_a_thread_to_watch_it_does_not_serve(self):
        with mock.patch.object(pf.CapFallback, "threaded", True), mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("x")):
            self.g.watched(pf.CapFallback(self.hw, due=self.g.self_due))
        self.assertIn("no thread", self.g.emergency)
        self.assertFalse(self.g.healthy)

    def test_an_override_unreadable_for_long_is_an_emergency(self):
        self.hw.fail["get_ovr"] = OSError("x")
        self.run_g(9)
        self.assertIsNone(self.g.emergency)
        self.run_g()
        self.assertIn("FanCtrlOvrd unreadable", self.g.emergency)

    def test_a_guard_started_in_the_heat_is_ready_but_does_not_admit(self):
        self.hw.temp_c = 95
        g = pf.Guard(self.c0, self.hw, lambda r: 4)
        for _ in range(3):
            self.assertFalse(g.ready)
            self.clock.t += 1
            g.tick()
        self.assertEqual((g.ready, g.healthy, g.emergency), (True, False, None))

    def test_control_that_comes_back_does_not_clear_the_obligation(self):
        self.curve()
        self.ctl_mode = None
        self.run_g(5)
        self.ctl_mode = "curve"
        self.run_g(26)
        self.assertIn("full speed not verified", self.g.emergency)

    def test_a_start_that_was_over_when_first_seen_is_owed_full_speed(self):
        """Review 39, 294: once; an end already seen, or of the start that was watched, is no other."""
        def record(mode, inv, gen):
            self.clock.t += 1
            pf.write_json_atomic(pf.EVERYDAY_RUN, {"invocation": inv, "gen": gen, "nonce": "n"})
            pf.write_json_atomic(pf.STATUS, {"mode": mode, "invocation": inv, "gen": gen, "nonce": "n", "policy": self.g.policy, "pid": os.getpid(), "mono": time.monotonic(), **({"by": inv, "invocation": None} if mode == "stopped" else {})})
            self.g.tick()
        for mode, gen in (("ending", 1), ("recovering", 2), ("stopped", 3)):  # a start, a return, and one of which only the last word is seen (review 47)
            self.assertTrue(self.g.answered)
            self.hw.fan = 1900
            record(mode, "I", gen)
            t0 = self.clock.t
            self.assertEqual((self.g.answered, self.g.owes().get("absent")), (False, t0 + 30))
            self.hw.fan = 5600
            for _ in range(5):
                record(mode, "I", gen)
            self.assertEqual((self.g.answered, self.g.emergency), (True, None))
        self.hw.fan = 1900
        record("ending", "J", 1)
        for _ in range(31):
            record("ending", "J", 1)
        self.assertIn("full speed not verified", self.g.emergency)

    def test_one_late_record_is_not_the_end_of_control(self):
        self.curve()
        self.ctl_mode = None
        self.run_g()
        self.ctl_mode = "curve"
        self.run_g(60)
        self.assertIsNone(self.g.emergency)

    def test_a_yield_and_a_new_start(self):
        self.curve()
        self.ctl_mode = "ending"
        self.run_g(3)
        self.assertFalse(self.g.healthy)
        self.hw.ovr, self.hw.fan = True, 5600
        self.run_g(3)
        self.assertTrue(self.g.healthy and self.g.answered)
        self.curve()

    def test_full_speed_needs_the_override_not_only_the_speed(self):
        self.curve()
        self.ctl_mode, self.hw.fan = None, 5600
        self.run_g(31)
        self.assertIn("full speed not verified", self.g.emergency)

    def test_lost_full_speed_after_a_yield(self):
        """Review 31, 233: the override goes off, or the fan slows, with nobody in control and no heat."""
        self.hw.ovr, self.hw.fan = False, 5600
        self.run_g()
        self.assertIn("FanCtrlOvrd Disabled", self.g.emergency)
        self.tearDown()
        self.setUp()
        self.hw.fan = 3000
        self.run_g(5)
        self.assertIsNone(self.g.emergency)
        self.run_g()
        self.assertIn("under full speed for 5 s", self.g.emergency)

    def test_foreign_or_old_records_are_not_control(self):
        for bad in ({"policy": "other"}, {"mono": self.clock.t - 60}, {"mode": "ending"}, {"pid": None}):
            with self.subTest(bad):
                pf.write_json_atomic(pf.STATUS, dict({"mode": "curve", "policy": self.g.policy, "pid": os.getpid(), "mono": time.monotonic()}, **bad))
                self.assertFalse(self.g._controlled())

    def test_the_test_guard_keeps_its_temperature_rules(self):
        g = pf.Guard(dict(pf.DEFAULTS), self.hw, lambda r: 4)
        self.hw.temp_c = 86
        g.tick()
        self.assertIn("86C", g.emergency)


class TestEverydayTogether(FakeTime):
    """Review 32, 255: the real guard and the real controller, joined only by the hardware and their record files."""

    def together(self, request=True):
        c0, aborts = everyday_cfg(), []
        g = pf.Guard(c0, self.hw, lambda why: aborts.append(why) or 0)
        self.hw.ovr = True

        def guard_second():
            self.clock.t += 1
            t, r = g.tick()
            rec = pf.guard_record(g, "GUARDINV", t, r)
            pf.write_json_atomic(pf.GUARD_STATUS, rec if request else dict(rec, yield_request=False))
        for _ in range(4):
            guard_second()
        self.hw.fan = RampFan(self.hw, self.clock)
        c = pf.Controller(self.hw, c0, IDENT)
        self.authorise()
        c.start()
        n, first, end, at = 0, None, None, None
        while end is None and n < 200:
            n += 1
            if n > 40:
                self.hw.temp_c = 80 if n % 2 else 91
                first = first or (self.clock.t + 1 if self.hw.temp_c == 91 else None)
            guard_second()
            try:
                c.step()
                pf.write_status(c.status())
            except (pf.Yield, pf.Fault) as e:
                end, at = e, self.clock.t
        self.hw.fan = None
        self.assertTrue(pf.recover(self.hw))
        for _ in range(60):
            guard_second()
        return end, at and at - first, g, aborts

    def test_alternating_heat_yields_after_ten_seconds(self):
        end, after, g, aborts = self.together()
        self.assertIsInstance(end, pf.Yield)
        self.assertEqual(after, 10)  # hot, cooler, hot, and never 3 s cooler
        self.assertIn("guard saw heat", str(end))
        self.assertEqual((g.emergency, g.healthy, aborts), (None, False, []))  # 91 C stays; full speed answers it
        self.assertFalse(g.pending())
        self.assertFalse(os.path.exists(pf.INHIBIT))
        self.assertNotIn(("cap_power",), self.hw.events)

    def test_without_the_request_the_guard_acts_itself(self):
        end, _, g, aborts = self.together(request=False)
        self.assertIsInstance(end, pf.Fault)
        self.assertIn("not answered", g.emergency)
        self.assertEqual(len(aborts), 1)


class TestCapFallback(Base):
    QUIET = dict(kill_units=lambda *a, **k: True, writers_active=lambda **k: [], writer_jobs=lambda **k: [], busy_cgroups=lambda **k: [])

    @contextlib.contextmanager
    def real(self, *release):
        """Real time and threads. Every thread ends before tearDown gives the paths of the installed prox-fan back (review 34, 271)."""
        made, spawn = [], pf.CapFallback._spawn

        def kept(fb, fn):
            t = spawn(fb, fn)
            made.append((fb, t))
            return t
        pf.clock, pf.sleep = time.monotonic, lambda s: time.sleep(0.01)
        try:
            with mock.patch.multiple(pf.CapFallback, threaded=True, _spawn=kept):
                yield made
        finally:
            for e in release:
                e.set()
            for fb, t in made:
                fb.off.set()
                t.join(10)
            self.assertFalse([t for _, t in made if t.is_alive()])

    def test_a_blocked_fan_driver_does_not_hold_up_the_caps(self):
        """Review 32, 243: the fan-speed read returns only once the caps were written."""
        done, during = threading.Event(), []
        self.hw.ovr, self.hw.cap_power = True, lambda: done.set() or True

        def blocked():
            during.append(done.wait(5))
            return 5600
        self.hw.fan = blocked
        with self.real(), mock.patch.multiple(pf, FULL_VERIFY_S=0.3, **self.QUIET):
            self.assertEqual(pf.abort("x", hw=self.hw), pf.EXIT_UNVERIFIED)
        self.assertTrue(during[0])
        self.assertIn("30 W power limits applied", pf.read(pf.INHIBIT))

    def test_blocked_caps_do_not_hold_up_the_recovery(self):
        """Review 33, 261: due at once, and the power limit write does not return."""
        never = threading.Event()
        self.hw.cap_power = lambda: never.wait(20)
        with self.real(never), mock.patch.multiple(pf, **self.QUIET):
            t0 = time.monotonic()
            self.assertEqual(pf.abort("x", hw=self.hw, by=t0), pf.EXIT_UNVERIFIED)
            self.assertTrue(self.hw.ovr)
            self.assertLess(time.monotonic() - t0, 5)

    def test_an_attempt_decided_before_the_cooling_does_not_begin_after_it(self):
        """Review 34, 272: the worker is held between its look at the deadline and its claim."""
        for how in ("cooled", "settle"):
            with self.subTest(how):
                self.hw.events.clear()
                looked, go = threading.Event(), threading.Event()

                class Held(pf.CapFallback):
                    def _attempt(fb, forced=False):
                        looked.set()
                        go.wait(5)
                        super()._attempt(forced)
                with self.real(go):
                    fb = Held(self.hw, by=time.monotonic())
                    self.assertTrue(looked.wait(5))
                    if how == "cooled":
                        fb.cooled()
                    else:
                        self.assertTrue(fb.settle(True))
                    go.set()
                    time.sleep(0.1)
                    self.assertFalse(fb.tried)
                self.assertNotIn(("cap_power",), self.hw.events)

    def test_a_cap_that_hangs_and_then_fails_is_tried_again(self):
        """Review 34, 280: the recovery ends while the first attempt hangs."""
        go, calls, ticks = threading.Event(), [], []

        def cap():
            calls.append(1)
            if len(calls) == 1:
                go.wait(20)
                return False
            return True
        self.hw.cap_power, join = cap, threading.Thread.join
        with self.real(go), mock.patch.object(threading.Thread, "join", lambda t, s=None: join(t, 0.1 if s == 5 else s)):
            fb = pf.CapFallback(self.hw, by=time.monotonic())
            while not fb.busy:
                time.sleep(0.01)
            self.assertFalse(fb.settle(False, lambda: ticks.append(1)))
            self.assertEqual((len(calls), len(ticks)), (1, 2))
        self.assertEqual((len(calls), fb.ok, fb.busy), (2, True, False))

    def test_without_a_thread_protection_and_caps_still_happen(self):
        self.hw.fan = 1900
        with mock.patch.object(pf.CapFallback, "threaded", True), \
                mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            self.assertFalse(pf.recover(self.hw))
        self.assertTrue(self.hw.ovr)
        self.assertEqual(self.hw.events.count(("cap_power",)), 1)

    def test_full_speed_seen_by_the_guard_moves_the_caps_on(self):
        """Review 33, 260 and review 34, 274: the guard has three readings at 29.5 s and misses the next one; the recovery is one short at its 30 s."""
        t0 = self.clock.t
        self.hw.fan = lambda: 5600 if self.clock.t >= t0 + 29 else 1900
        for at, caps in ((t0 + 29.5, 0), (None, 1), (t0 - 5, 1), (t0 + 900, 1)):
            with self.subTest(at):
                self.clock.t = t0
                self.hw.events.clear()
                pf.write_json_atomic(pf.GUARD_STATUS, {"full_at": at, "emergency": "x"})
                with mock.patch.object(pf, "protect", lambda hw: self.clock.sleep(2) or hw.set_ovr(True) or {"release_ok": True}):
                    self.assertEqual(pf.recover(self.hw), not caps)
                self.assertEqual(self.hw.events.count(("cap_power",)), caps)

    def test_a_deadline_that_passes_during_the_look_at_it_still_asks_the_guard(self):
        """Review 35, 286: 29.99999 s at the first look at the clock, 30.00005 s right after."""
        t0 = self.clock.t
        fb = pf.CapFallback(self.hw)
        pf.write_json_atomic(pf.GUARD_STATUS, {"full_at": t0 + 29.5})
        times = [t0 + 29.99999]
        with mock.patch.object(pf, "clock", lambda: times.pop(0) if times else t0 + 30.00005):
            fb.poll()
            self.assertFalse(fb.tried)
            fb.poll()
        self.assertEqual((fb.tried, fb.by), (False, t0 + 59.5))
        fb.cooled(t0 + 10)  # older evidence, late
        self.assertEqual(fb.by, t0 + 59.5)

    def test_full_speed_verified_inside_the_abort_of_the_guard_counts_for_others(self):
        """Review 35, 285: the guard's abort waits for the units; the recovery of the stop hook is held up for 31 s."""
        self.hw.ovr, other, seen = True, pf.CapFallback(self.hw), []
        g = pf.Guard(everyday_cfg(), self.hw, None)
        g.acting = True

        def note(by, cool=False, at=None):
            g.noted(by, cool, at)
            pf.write_json_atomic(pf.GUARD_STATUS, pf.guard_record(g, "ME", None, None))
            other.poll()
            seen.append(self.clock.t)
        t0 = self.clock.t
        with mock.patch.multiple(pf, **dict(self.QUIET, writers_active=lambda **k: ["prox-fan.service"])):
            self.assertEqual(pf.abort("x", hw=self.hw, note=note), pf.EXIT_UNVERIFIED)
        self.assertGreater(seen[-1], t0 + 60)
        self.assertEqual((other.tried, g.cool, g.carry), (False, True, None))
        self.assertGreater(g.full_at, seen[-2])  # the last verification counts too
        self.clock.t = g.full_at + 30
        other.poll()
        self.assertTrue(other.tried)

    def test_unverified_caps_are_tried_again(self):
        results = [False, True]
        self.hw.fan, self.hw.cap_power = 1900, lambda: results.pop(0)
        with mock.patch.object(pf, "protect", lambda hw: self.clock.sleep(2) or {"release_ok": True}):
            self.assertFalse(pf.recover(self.hw))
        self.assertEqual(results, [])
        self.assertIn("NOT VERIFIED", pf.read(pf.INHIBIT))
        self.assertIn("limits applied", pf.read(pf.INHIBIT))


@unittest.skipIf(os.name == "nt", "zone names hold a colon")
class TestPowerCap(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.z = self.root + "/sys/class/powercap/"
        for zone, name, on, limits in (("intel-rapl:0", "package-0", "1", (65, 175)), ("intel-rapl:0:0", "core", "1", (99, 99)),
                                       ("intel-rapl-mmio:0", "package-0", "0", (0, 0))):
            os.makedirs(self.z + zone)
            for f, v in (("name", name), ("enabled", on), ("constraint_0_name", "long_term"), ("constraint_1_name", "short_term"),
                         ("constraint_2_name", "peak_power"), ("constraint_2_power_limit_uw", "260000000")):
                self.put(zone, f, v)
            for i, w in enumerate(limits):
                self.put(zone, f"constraint_{i}_power_limit_uw", str(w * 1_000_000))
        self.msr(30, 30)

    def msr(self, pl1, pl2):
        """What the MSR shows afterwards (the fake files do not reach it): units of 1/8 W, both limits enabled."""
        os.makedirs(self.root + "/dev/cpu/0", exist_ok=True)
        with open(self.root + "/dev/cpu/0/msr", "wb") as f:
            for reg, v in ((0x606, 0xA0E03), (0x610, (pl1 * 8 | 1 << 15) | (pl2 * 8 | 1 << 15) << 32)):
                f.seek(reg)
                f.write(v.to_bytes(8, "little"))

    def cap(self, unreadable=()):
        """cap_power() with the files whose path ends so unreadable the first time (or, given a number, that often)."""
        left, real = {k: 1 for k in unreadable} if not isinstance(unreadable, dict) else dict(unreadable), pf.read

        def read(path):
            for k in left:
                if path.endswith(k) and left[k] > 0:
                    left[k] -= 1
                    raise OSError(5, "EIO")
            return real(path)
        with mock.patch.object(pf, "read", read):
            return pf.Hw(self.root).cap_power()

    def put(self, zone, f, v):
        with open(self.z + zone + "/" + f, "w") as h:
            h.write(v + "\n")

    def limits(self, zone="intel-rapl:0"):
        return [int(pf.read(f"{self.z}{zone}/constraint_{i}_power_limit_uw")) // 1_000_000 for i in range(3)]

    def test_both_package_limits_and_nothing_else(self):
        self.assertTrue(pf.Hw(self.root).cap_power())
        self.assertEqual((self.limits(), self.limits("intel-rapl:0:0"), self.limits("intel-rapl-mmio:0")),
                         ([30, 30, 260], [99, 99, 260], [0, 0, 260]))

    def test_never_raises_a_lower_limit(self):
        self.put("intel-rapl:0", "constraint_0_power_limit_uw", "15000000")
        self.assertTrue(pf.Hw(self.root).cap_power())
        self.assertEqual(self.limits()[:2], [15, 30])

    def test_an_unreadable_limit_is_never_raised(self):
        """Review 32, 245: 15 W, unreadable once: guessing would have doubled it."""
        self.put("intel-rapl:0", "constraint_0_power_limit_uw", "15000000")
        self.assertFalse(self.cap(["intel-rapl:0/constraint_0_power_limit_uw"]))
        self.assertEqual(self.limits()[:2], [15, 30])

    def test_a_zone_of_unknown_state_is_left_alone_and_reported(self):
        self.put("intel-rapl-mmio:0", "constraint_0_power_limit_uw", "90000000")
        self.assertFalse(self.cap(["intel-rapl-mmio:0/enabled"]))
        self.assertEqual((self.limits()[:2], self.limits("intel-rapl-mmio:0")[0]), ([30, 30], 90))

    def test_a_bad_zone_does_not_keep_the_package_zone_from_its_caps(self):
        """Review 32, 246: the name of the disabled interface cannot be read."""
        self.assertFalse(self.cap({"intel-rapl-mmio:0/name": 99}))
        self.assertEqual(self.limits()[:2], [30, 30])

    def test_verified_means_both_limits_in_sysfs_and_in_the_msr(self):
        self.msr(65, 30)
        self.assertFalse(self.cap())
        self.msr(30, 30)
        self.assertTrue(self.cap())
        self.put("intel-rapl:0", "constraint_1_name", "long_term")  # no short_term limit there
        self.assertFalse(self.cap())
        self.put("intel-rapl:0", "constraint_1_name", "short_term")
        self.put("intel-rapl:0", "constraint_1_power_limit_uw", "0")
        self.assertFalse(self.cap())
        os.remove(self.root + "/dev/cpu/0/msr")
        self.assertFalse(self.cap())

    def test_a_missing_optional_limit_is_no_error(self):
        os.remove(self.z + "intel-rapl:0/constraint_2_name")
        self.assertTrue(self.cap())

    def test_a_failed_write_is_reported_and_the_other_still_made(self):
        real = pf.write

        def write(path, v):
            if "constraint_0" in path:
                raise OSError("x")
            real(path, v)
        with mock.patch.object(pf, "write", write):
            self.assertFalse(pf.Hw(self.root).cap_power())
        self.assertEqual(self.limits()[:2], [65, 30])

    def test_no_zone_is_not_verified(self):
        self.assertFalse(pf.Hw(self.root + "/none").cap_power())


class TestFaults(Base):
    def assert_fault(self, c, ticks, text):
        with self.assertRaises(pf.Fault) as cm:
            self.tick(c, ticks)
        self.assertIn(text, str(cm.exception))

    def test_external_override_ends_control_before_any_write(self):
        c = self.started()
        self.tick(c, 20)
        self.hw.ovr = True
        n = len(self.hw.writes())
        self.assert_fault(c, 1, "outside")
        self.assertEqual(len(self.hw.writes()), n)

    def test_hot_then_recovery_releases_manual_before_override(self):
        c = self.started()
        self.tick(c, 20)
        self.hw.temp_c = 89
        self.assert_fault(c, 12, "hot_c")
        self.assertTrue(pf.recover(self.hw))
        self.assertEqual(self.hw.writes()[-3:], [("set_state", 2), ("set_auto",), ("set_ovr", True)])
        self.assertEqual(pf.owner_state(), "released")

    def test_critical_is_immediate(self):
        c = self.started()
        self.tick(c, 20)
        self.hw.temp_c = 95
        self.assert_fault(c, 1, "critical")

    def test_temperature_unreadable(self):
        c = self.started()
        self.tick(c, 20)
        self.hw.fail["temp"] = OSError("gone")
        self.assert_fault(c, 3, "temperature unreadable")

    def test_fan_speed_unreadable(self):
        c = self.started()
        self.tick(c, 20)
        self.hw.fail["rpm"] = OSError("gone")
        self.assert_fault(c, 5, "fan speed unreadable")

    def test_override_unreadable(self):
        c = self.started()
        self.tick(c, 20)
        self.hw.fail["get_ovr"] = ValueError("odd")
        self.assert_fault(c, 3, "FanCtrlOvrd unreadable")

    def test_fan_stopped(self):
        c = self.started()
        self.tick(c, 20)
        self.hw.fan = 0
        self.tick(c)  # one zero reading counts once, however many checks the cycle makes (r10 finding 132)
        self.assertEqual(c.zero_reads, 1)
        with self.assertRaises(pf.Fault) as cm:
            self.tick(c)
        self.assertIn("stopped", str(cm.exception))

    def test_intermittent_low_speed_still_faults(self):
        c = self.started()
        self.tick(c, 20)
        reads = iter(range(10 ** 6))

        def flaky():
            if next(reads) % 2:
                raise OSError("blip")
            return 600
        self.hw.fan = flaky
        self.assert_fault(c, 6, "min_safe_rpm")

    def test_shortfall(self):
        self.hw.temp_c = 80
        c = self.started()
        self.tick(c, 20)
        self.hw.fan = 1500  # above the floor, far below the 4000 expected
        self.assert_fault(c, 30, "expected")

    def test_top_state_not_verified(self):
        self.hw.state_rpm[2] = 1200
        c = self.started()
        self.assert_fault(c, 31, "not verified")

    def test_inhibit_file_stops_control(self):
        c = self.started()
        self.tick(c, 20)
        pf.set_inhibit("test")
        self.assert_fault(c, 1, "inhibit")


class TestRecover(Base):
    def test_before_any_manual_session_only_the_override_is_written(self):
        self.assertTrue(pf.recover(self.hw))
        self.assertEqual(self.hw.writes(), [("set_ovr", True)])

    def test_held_manual_is_released_first(self):
        self.hold()
        self.hw.mode, self.hw.state = "manual", 1
        self.assertTrue(pf.recover(self.hw))
        self.assertEqual(self.hw.writes(), [("set_state", 2), ("set_auto",), ("set_ovr", True)])
        self.assertEqual(pf.owner_state(), "released")
        self.assertFalse(os.path.exists(pf.INHIBIT))

    def test_held_is_released_by_acknowledged_auto_even_if_state_is_rejected(self):
        self.hold()
        self.hw.fail["set_state"] = OSError("EINVAL")
        self.assertTrue(pf.recover(self.hw))
        self.assertEqual(pf.owner_state(), "released")

    @unittest.skipUnless(os.name == "posix", "needs fcntl")
    def test_busy_hardware_lock_never_counts_as_released(self):
        import fcntl
        self.hold()
        fd = os.open(pf.HW_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # a hung holder
            r = pf.protect(self.hw)
        finally:
            os.close(fd)
        self.assertFalse(r["locked"] or r["release_ok"])
        self.assertEqual(pf.owner_state(), "held")
        self.assertEqual(self.hw.writes(), [("set_ovr", True)])  # the override only: no SMM call that may block
        self.assertTrue(pf.protect(self.hw)["release_ok"])  # once the holder is gone
        self.assertEqual(pf.owner_state(), "released")

    @unittest.skipUnless(os.name == "posix", "needs fcntl")
    def test_unlocked_protection_with_unreadable_override_reads_no_fan_speed(self):
        import fcntl
        self.hold()
        self.hw.fail["get_ovr"] = ValueError("odd")
        reads = []
        self.hw.rpm = lambda: reads.append(1) or 1000
        fd = os.open(pf.HW_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.hw.events.clear()
            pf.protect(self.hw)
        finally:
            os.close(fd)
        self.assertEqual(self.hw.writes(), [("set_ovr", True)])  # one spaced blind write, nothing else
        self.assertEqual(reads, [])  # no fan-speed read through the driver either

    @unittest.skipUnless(os.name == "posix", "needs fcntl")
    def test_unlocked_experiment_cleanup_sends_no_smm_command(self):
        import fcntl
        self.hold()
        result = {}
        fd = os.open(pf.HW_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.hw.events.clear()
            pf._release(self.hw, "probe", result)
        finally:
            os.close(fd)
        self.assertEqual(result.get("cleanup_skipped"), "hardware lock busy")
        self.assertEqual(self.hw.writes(), [("set_ovr", True)])
        self.assertEqual(pf.owner_state(), "held")

    def test_owner_ok(self):
        self.assertEqual(pf.owner_ok(), 0)
        for text in ("", "{", '{"state": "held"}', '{"x": "\\"state\\": \\"released\\""}'):
            with self.subTest(text=text):
                pf.write(pf.OWNER, text)
                self.assertEqual(pf.owner_ok(), 1)
        pf.set_owner("released", "test")
        self.assertEqual(pf.owner_ok(), 0)

    @unittest.skipUnless(os.name == "posix", "needs fcntl")
    def test_operating_write_refused_while_lock_busy(self):
        import fcntl
        fd = os.open(pf.HW_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(pf.LockBusy):
                pf.guarded_write(self.hw, lambda: self.hw.set_state(1))
        finally:
            os.close(fd)
        self.assertEqual(self.hw.writes(), [])

    def test_restore_while_an_owner_runs_inhibits_first(self):
        saved = pf.owner_running
        pf.owner_running = lambda: True
        try:
            self.assertEqual(pf.restore_cmd(self.hw), 0)
        finally:
            pf.owner_running = saved
        self.assertIn("owner was running", pf.read(pf.INHIBIT))

    def test_inhibit_keeps_earlier_reasons(self):
        pf.set_inhibit("first")
        pf.set_inhibit("second")
        lines = pf.read(pf.INHIBIT).splitlines()
        self.assertTrue(lines[0].endswith("second") and lines[1].endswith("first"))
        for i in range(20):
            pf.set_inhibit(f"again {i}")
        lines = pf.read(pf.INHIBIT).splitlines()
        self.assertEqual(len(lines), 10)
        self.assertTrue(lines[-1].endswith("first"))

    def test_a_missed_deadline_stays_until_somebody_reads_it(self):
        """Review 68, 459: a trip before it, many reasons after it, and tried more than once, also beside an attempt that hangs with the lock (review 69)."""
        missed = [f"watcher: {pf.MISSED}: {x}" for x in ("full start since 1.0", "heat hot since 2.0")]
        pf.set_inhibit("fan under 800 RPM")
        for m in missed:
            pf.set_inhibit(m, "T1")
            for i in range(12):
                pf.set_inhibit(f"trip {i}")
            self.assertTrue(pf.set_inhibit(m, "T1"))
        got = [x.split(" ", 1)[1] for x in pf.read(pf.INHIBIT).splitlines()]
        self.assertEqual(got, [f"trip {i}" for i in range(11, 2, -1)] + missed[::-1] + ["fan under 800 RPM"])
        self.assertEqual(pf.main(["prox-fan", "clear-inhibit"]), 0)
        self.assertFalse(pf.blocked())
        real, again = pf.sync_dir, []

        def slow(path):
            if not again:
                again.append(1)
                again.append(pf.set_inhibit(missed[0], "T1"))
            real(path)
        with mock.patch.object(pf, "sync_dir", slow):
            self.assertTrue(pf.set_inhibit(missed[0], "T1"))
        self.assertEqual((again, len(pf.inhibits()), pf.why_blocked()), ([1, True], 2, "T1 " + missed[0]))

    def test_a_history_that_cannot_be_looked_at_is_never_replaced(self):
        """Review 69, 461: the disk fails for one look, or one reading, and is well again."""
        def once(real):
            left = [1]

            def f(path, *a, **k):
                if path == pf.INHIBIT and left:
                    left.pop()
                    raise OSError(5, "I/O")
                return real(path, *a, **k)
            return f
        for name, where, what in (("look", os, "stat"), ("read", pf, "read")):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                pf.set_inhibit("first")
                pf.set_inhibit(f"watcher: {pf.MISSED}", "T1")
                with mock.patch.object(where, what, once(getattr(where, what))):
                    self.assertTrue(pf.set_inhibit("trip"))
                self.assertEqual(sorted(x.split(" ", 1)[1] for x in pf.why_blocked().splitlines()), ["first", "trip", f"watcher: {pf.MISSED}"])

    def test_what_cannot_be_looked_for_may_be_there(self):
        self.assertEqual(pf.unfinished(), [])
        with mock.patch.object(os, "lstat", mock.Mock(side_effect=OSError(5, "I/O"))):
            self.assertEqual(len(pf.unfinished()), 2)
            with self.assertRaisesRegex((pf.Refuse, OSError), "handback|No such file"):
                pf._experiment_pre(self.hw, pf.validate(cfg()), IDENT)

    def test_a_reason_counts_once_its_name_is_on_the_disk(self):
        """Review 66, 455: the file is in its place, and the folder cannot be synchronized; then the next way is tried."""
        real = pf.sync_dir
        for fails, ok in ((0, True), (1, True), (2, True), (3, False)):
            with self.subTest(fails=fails):
                self.tearDown()
                self.setUp()
                left = [1] * fails

                def sync(path):
                    if left:
                        left.pop()
                        raise OSError(5, "I/O")
                    real(path)
                with mock.patch.object(pf, "sync_dir", sync):
                    self.assertIs(pf.set_inhibit("why"), ok)
                self.assertEqual((pf.blocked(), len(pf.inhibits())), (True, min(3, fails + 1)))
                self.assertTrue(all(pf.read(f).strip().endswith(" why") for f in pf.inhibits()))

    def test_a_reason_without_the_lock_replaces_nothing(self):
        """It has a file of its own, which blocks as well."""
        with mock.patch.object(pf, "file_lock", lambda *a: contextlib.nullcontext(False)):
            self.assertTrue(pf.set_inhibit("first"))
            self.assertTrue(pf.set_inhibit("second"))
        self.assertFalse(os.path.exists(pf.INHIBIT))
        self.assertEqual([pf.read(f).split(" ", 1)[1] for f in pf.inhibits()], ["first", "second"])

    def test_the_last_resort_replaces_nothing_either(self):
        """Review 44, 366: another writer, with the lock, puts the inhibit there while this one, without it, has nowhere else to write."""
        real, sync = open, pf.write_sync

        def first(path, mode="r", *a, **k):
            if mode == "x":
                sync(pf.INHIBIT, "T the other\n")
            return real(path, mode, *a, **k)
        with mock.patch.object(pf, "file_lock", lambda *a: contextlib.nullcontext(False)), mock.patch.object(pf, "write_sync", mock.Mock(side_effect=OSError("no space"))), \
                mock.patch.object(pf, "open", first, create=True):
            self.assertTrue(pf.set_inhibit("mine"))
        self.assertEqual(pf.read(pf.INHIBIT).strip(), "T the other")
        sync(pf.INHIBIT, "T the other, replaced\n")  # and the other one once more, afterwards
        self.assertTrue(pf.why_blocked().endswith(" mine"))
        self.assertEqual((len(pf.inhibits()), len(pf.inhibits(raw=False))), (2, 1))

    def test_an_inhibit_without_a_reason_does_not_disappear_among_others(self):
        """Review 44, 372."""
        pf.write(pf.INHIBIT, " \n")
        pf.set_inhibit("second")
        self.assertRegex(pf.read(pf.INHIBIT), r"second\n\S+ no reason given \(inhibit\)$")
        pf.write(pf.INHIBIT, "".join(f"T {i}\n" for i in range(9)) + "T no reason given (inhibit.late-1-1)\nT 10\nT first\n")
        pf.set_inhibit("third")  # review 45, 372: nor in the middle, when the oldest are dropped
        got = pf.read(pf.INHIBIT).splitlines()
        self.assertEqual((len(got), got[-2:]), (11, ["T no reason given (inhibit.late-1-1)", "T first"]))

    def test_what_blocks(self):
        """The inhibit or a reason beside it, whatever is in them; also a folder that cannot be read."""
        self.assertEqual((pf.blocked(), pf.why_blocked()), (False, ""))
        late = pf.INHIBIT + ".late-1-1"
        for f, data, why in ((pf.INHIBIT, b"", r"\S+ no reason given \(inhibit\)"), (pf.INHIBIT, b" \n", r"\S+ no reason given \(inhibit\)"), (late, b"T x\n", "T x"), (late, b"", r"\S+ no reason given \(inhibit.late-1-1\)"),
                             (pf.INHIBIT + ".raw-1-1", b"T ha", "T ha")):
            with self.subTest(f=f, data=data):
                with open(f, "wb") as h:
                    h.write(data)
                self.assertTrue(pf.blocked())
                self.assertRegex(pf.why_blocked().strip(), f"^{why}$")
                with self.assertRaisesRegex(pf.Fault, "inhibit"):
                    pf.guarded_write(self.hw, lambda: self.fail("written"))
                with self.assertRaisesRegex(pf.Refuse, "inhibited"):
                    pf._experiment_pre(self.hw, pf.validate(cfg()), IDENT)
                if data == b"T ha":  # review 45, 386: its writer may not have finished
                    for cmd, old, rc in ((["clear-inhibit"], 0, pf.EXIT_REFUSED), (["clear-inhibit", "cut-off"], 0, pf.EXIT_REFUSED), (["clear-inhibit"], 90, pf.EXIT_REFUSED), (["clear-inhibit", "cut-off"], 90, 0)):
                        os.utime(f, (time.time() - old,) * 2)
                        self.assertTrue(pf.blocked())
                        self.assertEqual(pf.main(["prox-fan", *cmd]), rc)
                else:
                    self.assertEqual(pf.main(["prox-fan", "clear-inhibit"]), 0)
                self.assertFalse(pf.blocked())
        with open(pf.INHIBIT + ".late-1-1.2.ab.tmp", "w"):  # never finished
            self.assertFalse(pf.blocked())
        pf.set_inhibit("x")
        with mock.patch.object(pf, "read", mock.Mock(side_effect=UnicodeDecodeError("utf-8", b"x", 0, 1, "no"))):
            self.assertEqual((pf.blocked(), pf.why_blocked()), (True, "reason unreadable"))
            self.assertTrue(pf.set_inhibit("y"))  # beside a history that cannot be read
        self.assertEqual(len(pf.inhibits()), 2)
        with mock.patch.object(os, "listdir", mock.Mock(side_effect=PermissionError("no"))):
            self.assertTrue(pf.blocked())
            self.assertIn("cannot look", pf.why_blocked())

    def test_what_a_review_had_taken_is_cleared_once_no_session_is_left(self):
        """Review 48, 399."""
        pf.write(pf.CLAIMED, "T taken\n")
        said = []
        for left, rc, there in (("a session", pf.EXIT_REFUSED, True), (None, 0, False)):
            with mock.patch.multiple(pf, session_left=lambda: left, log=said.append):
                self.assertEqual((pf.main(["prox-fan", "clear-inhibit"]), os.path.exists(pf.CLAIMED), any("T taken" in x for x in said)), (rc, there, not there))

    def test_whether_a_session_is_left(self):
        """Reviews 48 to 50, 399: neither a queued job nor a process that outlived its unit is missed, and what cannot be read is not taken for nothing."""
        def answer(units="", jobs="", rc=0):
            return lambda what, *a, **k: subprocess.CompletedProcess(a, rc, {"list-units": units, "list-jobs": jobs}[what], "")
        left, none = "s14-watch.service loaded active running x\n", lambda *a, **k: None
        slice_ = self.dir + "/cg/system.slice"
        for unit, held in (("s14-watch.service", 0), ("prox-fan-watch.service", 1)):
            os.makedirs(f"{slice_}/{unit}")
            pf.write(f"{slice_}/{unit}/cgroup.events", f"populated {held}\nfrozen 0\n")
        events = slice_ + "/s14-watch.service/cgroup.events"
        with mock.patch.multiple(pf, RESTORING=self.dir + "/restoring", CGROUP_ROOT=self.dir + "/cg"):
            for name, says, make, want in (("nothing", answer(), None, False), ("a unit", answer(left), None, True), ("a job", answer(jobs="7 s14-step.service start waiting\n"), None, True),
                                           ("another job", answer(jobs="7 prox-fan-watch.service start running\n"), None, False), ("no answer", answer(rc=1), None, True), ("none at all", none, None, True),
                                           ("a process", answer(), lambda: pf.write(events, "populated 1\nfrozen 0\n"), True), ("unreadable", answer(), lambda: os.remove(events), True),
                                           ("the unit has gone", answer(), lambda: os.rmdir(os.path.dirname(events)), False), ("a restoration", answer(), lambda: pf.write(pf.RESTORING, "{}"), True),
                                           ("nothing more", answer(), lambda: os.remove(pf.RESTORING), False), ("no list of the units", answer(), lambda: os.rename(slice_, slice_ + "-gone"), True)):
                with self.subTest(name):
                    if make:
                        make()
                    with mock.patch.object(pf, "systemctl", says):
                        self.assertEqual(pf.session_left() is not None, want)

    def test_a_reason_finished_while_it_is_cleared_stays(self):
        """Review 46, 386: it was shown as unfinished, and is whole by the time it would go."""
        f = pf.INHIBIT + ".raw-1-1"
        pf.write(f, "")
        said = []

        def log(msg):
            said.append(msg)
            if msg.startswith("clearing"):
                pf.write(f, "T the fan stopped\n")
        with mock.patch.object(pf, "log", log):
            self.assertEqual(pf.main(["prox-fan", "clear-inhibit"]), pf.EXIT_REFUSED)
        self.assertNotIn("the fan stopped", "".join(said))
        self.assertEqual(pf.why_blocked(), "T the fan stopped")
        self.assertEqual((pf.main(["prox-fan", "clear-inhibit"]), pf.blocked()), (0, False))

    def test_a_reason_that_cannot_be_shown_stays(self):
        """Review 47, 386: whether it cannot be read or cannot be understood."""
        for f in (pf.INHIBIT, pf.INHIBIT + ".late-1-1", pf.INHIBIT + ".raw-1-1"):
            for how in ("read", "decoded"):
                with self.subTest(f, how=how):
                    with open(f, "wb") as h:
                        h.write(b"T \xff\n" if how == "decoded" else b"T x\n")
                    os.utime(f, (time.time() - 90,) * 2)
                    with mock.patch.object(pf, "_look", (lambda p: None) if how == "read" else pf._look):
                        for cmd in ("clear-inhibit",), ("clear-inhibit", "cut-off"):
                            self.assertEqual((pf.main(["prox-fan", *cmd]), os.path.exists(f)), (pf.EXIT_REFUSED, True))
                    os.remove(f)

    def test_clearing_takes_only_what_it_showed(self):
        pf.set_inhibit("first")
        real = os.remove

        def late(path):
            if path == pf.INHIBIT:
                with mock.patch.object(pf, "file_lock", lambda *a: contextlib.nullcontext(False)):
                    pf.set_inhibit("second")
            real(path)
        with mock.patch.object(os, "remove", late):
            self.assertEqual(pf.main(["prox-fan", "clear-inhibit"]), 0)
        self.assertTrue(pf.why_blocked().endswith(" second"))
        with mock.patch.object(pf, "file_lock", lambda *a: contextlib.nullcontext(False)):
            self.assertEqual(pf.main(["prox-fan", "clear-inhibit"]), pf.EXIT_REFUSED)
        self.assertTrue(pf.blocked())

    def test_a_history_that_cannot_be_written_loses_nothing(self):
        pf.set_inhibit("first")
        real = pf.write_sync

        def full(path, text):
            if path == pf.INHIBIT:
                raise OSError("no space")
            real(path, text)
        with mock.patch.object(pf, "write_sync", full):
            self.assertTrue(pf.set_inhibit("second"))
        self.assertTrue(pf.read(pf.INHIBIT).endswith(" first"))
        self.assertTrue(pf.read(pf.inhibits()[1]).endswith(" second"))
        full_disk = lambda p, t: full(pf.INHIBIT, t)
        with mock.patch.object(pf, "write_sync", full_disk):  # no whole file can be put beside it: then one that is written in place
            self.assertTrue(pf.set_inhibit("third"))
            self.assertTrue(pf.read(pf.inhibits()[-1]).endswith(" third"))
            with mock.patch.object(pf, "open", mock.Mock(side_effect=OSError("no space")), create=True):  # nothing at all: it blocks as it is
                self.assertFalse(pf.set_inhibit("lost"))
        self.assertTrue(pf.read(pf.INHIBIT).endswith(" first"))
        self.assertEqual(len(pf.inhibits()), 3)

    def test_unknown_ownership_value_counts_as_held(self):
        pf.write_json_atomic(pf.OWNER, {"state": "maybe"})
        self.assertEqual(pf.owner_state(), "held")
        pf.write_json_atomic(pf.OWNER, {"state": None})
        self.assertEqual(pf.owner_state(), "held")

    def test_release_not_recorded_is_not_released(self):
        self.hold()
        saved = pf.set_owner

        def broken(*a):
            raise OSError("disk full")
        pf.set_owner = broken
        try:
            self.assertFalse(pf.protect(self.hw)["release_ok"])
        finally:
            pf.set_owner = saved
        self.assertEqual(pf.owner_state(), "held")

    def test_blind_writes_are_spaced_without_the_stamp(self):
        self.hw.fail["get_ovr"] = ValueError("odd")
        self.hw.fan = 1000
        saved = pf.write

        def write(path, text):
            if path == pf.OVR_STAMP:
                raise OSError("read-only")
            saved(path, text)
        pf.write = write
        try:
            pf.protect(self.hw)
            pf._BLIND[0] = -1e9  # a second process: only the shared /run stamp can suppress its write
            pf.protect(self.hw)
        finally:
            pf.write = saved
        self.assertEqual(self.hw.writes().count(("set_ovr", True)), 1)

    def test_released_tolerates_a_rejected_state_write(self):
        pf.set_owner("released", "test")
        self.hw.fail["set_state"] = OSError("EINVAL in auto")
        self.assertTrue(pf.recover(self.hw))

    def test_failed_auto_is_unresolved_but_full_speed_goes_on(self):
        self.hold()
        self.hw.fail["set_auto"] = OSError("no")
        self.assertFalse(pf.recover(self.hw))
        self.assertIn(("set_ovr", True), self.hw.writes())

    def test_unknown_capability_is_unresolved(self):
        self.hw.cap = "unknown"
        self.assertFalse(pf.recover(self.hw))
        self.assertIn(("set_ovr", True), self.hw.writes())
        self.assertTrue(os.path.exists(pf.INHIBIT))

    def test_stock_driver_with_held_manual_is_unresolved(self):
        self.hold()
        self.hw.cap = "stock"
        self.assertFalse(pf.recover(self.hw))

    def test_stock_driver_never_held_is_fine(self):
        self.hw.cap = "stock"
        self.assertTrue(pf.recover(self.hw))
        self.assertEqual(self.hw.writes(), [("set_ovr", True)])

    def test_no_redundant_override_write(self):
        self.hw.ovr = True
        self.assertTrue(pf.recover(self.hw))
        self.assertEqual(self.hw.writes(), [])

    def test_unreadable_override_at_full_speed_gets_no_blind_write(self):
        self.hw.ovr = True
        self.hw.fail["get_ovr"] = ValueError("odd")
        self.assertFalse(pf.recover(self.hw))  # readback never confirmed
        self.assertEqual(self.hw.writes(), [])

    def test_blind_writes_are_spaced(self):
        self.hw.fail["get_ovr"] = ValueError("odd")
        self.hw.fan = 1000
        pf.protect(self.hw)
        pf.protect(self.hw)
        self.assertEqual(self.hw.writes().count(("set_ovr", True)), 1)

    def test_fan_stuck_slow_is_unresolved(self):
        self.hw.fan = 1000
        self.assertFalse(pf.recover(self.hw))
        self.assertTrue(os.path.exists(pf.INHIBIT))

    def test_override_write_fails(self):
        self.hw.fail["set_ovr"] = OSError("wmi")
        self.assertFalse(pf.recover(self.hw))

    def test_override_lost_during_verification(self):
        reads = {"n": 0}

        def get_ovr_then_lost():
            reads["n"] += 1
            return reads["n"] < 2  # the final re-read sees Disabled
        self.hw.ovr = True
        self.hw.get_ovr = get_ovr_then_lost
        self.assertFalse(pf.recover(self.hw))

    def test_without_coretemp(self):
        self.hw.fail["temp"] = RuntimeError("no coretemp")
        self.assertTrue(pf.recover(self.hw))


class TestAbort(Base):
    def setUp(self):
        super().setUp()
        self.left, self.jobs, self.procs = [["prox-fan.service"], []], [[], []], []
        self._saved = pf.systemctl, pf.writers_active, pf.writer_jobs, pf.busy_cgroups

        def fake_systemctl(*a, **kw):
            self.hw.events.append(("systemctl",) + a)
            return subprocess.CompletedProcess(a, 0, "", "")
        pf.systemctl = fake_systemctl
        pf.writers_active = lambda **kw: self.left.pop(0) if self.left else []
        pf.writer_jobs = lambda **kw: self.jobs.pop(0) if self.jobs else []
        pf.busy_cgroups = lambda owners=True: self.procs.pop(0) if self.procs else []

    def tearDown(self):
        pf.systemctl, pf.writers_active, pf.writer_jobs, pf.busy_cgroups = self._saved
        super().tearDown()

    def test_order_and_success(self):
        self.hold()
        self.hw.mode, self.hw.state = "manual", 1
        self.assertEqual(pf.abort("test", self.hw), 0)
        self.assertTrue(os.path.exists(pf.INHIBIT))
        names = [e[0] if e[0] != "systemctl" else "kill " + e[-1] for e in self.hw.events
                 if e[0] in WRITES or e[0] == "systemctl"]
        load_kill = names.index("kill prox-fan-load@*.service")
        owner_kill = names.index("kill prox-fan.service")
        self.assertLess(load_kill, names.index("set_state"))
        self.assertLess(names.index("set_ovr"), owner_kill)

    def test_units_that_never_stop_fail_the_abort(self):
        self.left = [["prox-fan.service"]] * 100
        self.assertEqual(pf.abort("test", self.hw), pf.EXIT_UNVERIFIED)
        self.assertTrue(self.hw.ovr)

    def test_silent_systemd_fails_the_abort(self):
        self.left = [None] * 100
        self.assertEqual(pf.abort("test", self.hw), pf.EXIT_UNVERIFIED)
        self.assertTrue(self.hw.ovr)

    def test_queued_job_is_waited_for(self):
        self.left, self.jobs = [[]] * 10, [["prox-fan.service"], ["prox-fan.service"], []]
        t0 = self.clock.t
        self.assertEqual(pf.abort("test", self.hw), 0)
        self.assertGreaterEqual(self.clock.t - t0, 2)

    def test_processes_left_in_a_cgroup_are_waited_for_and_fail_at_the_deadline(self):
        self.left = [[]] * 200
        self.procs = [["prox-fan.service"]] * 200
        self.assertEqual(pf.abort("test", self.hw), pf.EXIT_UNVERIFIED)
        self.procs = [None] * 200  # cgroups unreadable
        self.assertEqual(pf.abort("test", self.hw), pf.EXIT_UNVERIFIED)

    def test_an_answer_after_the_deadline_is_not_accepted(self):
        def late(**kw):
            self.clock.t += 70
            return []
        pf.writers_active = late
        self.assertEqual(pf.abort("test", self.hw), pf.EXIT_UNVERIFIED)
        self.assertTrue(self.hw.ovr)  # protection still acted

    def test_no_query_starts_after_the_deadline(self):
        timeouts = []

        def slow(timeout=None):
            timeouts.append(timeout)
            self.clock.t += timeout  # every manager call uses its whole budget
            return ["prox-fan.service"]
        pf.writers_active = slow
        cg = []
        pf.busy_cgroups = lambda owners=True: cg.append(self.clock.t) or []
        t0 = self.clock.t
        self.assertEqual(pf.abort("test", self.hw), pf.EXIT_UNVERIFIED)
        self.assertTrue(all(0 < t <= pf.SYSTEMCTL_TIMEOUT_S for t in timeouts))
        self.assertTrue(cg and all(t < t0 + 60 for t in cg))  # never queried at or after the deadline
        self.assertLessEqual(self.clock.t - t0, 60 + pf.FULL_VERIFY_S + 1)
        self.assertTrue(self.hw.ovr)

    def record_abort_calls(self):
        calls = []
        saved = pf.kill_units

        def kill(units, timeout=None):
            calls.append(("kill", self.clock.t, timeout))
            return True
        pf.kill_units = kill
        self.addCleanup(setattr, pf, "kill_units", saved)
        wa, wj, bc = pf.writers_active, pf.writer_jobs, pf.busy_cgroups
        pf.writers_active = lambda timeout=None: calls.append(("active", self.clock.t, timeout)) or wa()
        pf.writer_jobs = lambda timeout=None: calls.append(("jobs", self.clock.t, timeout)) or wj()
        pf.busy_cgroups = lambda owners=True: calls.append(("cgroups", self.clock.t, None)) or bc()
        return calls

    def test_no_optional_query_after_a_call_that_uses_the_remainder(self):
        calls = self.record_abort_calls()
        t0 = self.clock.t
        inner = pf.writer_jobs

        def jobs(timeout=None):
            inner(timeout=timeout)
            self.clock.t = t0 + 60  # this answer used everything left
            return ["prox-fan.service"]
        pf.writer_jobs = jobs
        self.assertEqual(pf.abort("test", self.hw), pf.EXIT_UNVERIFIED)
        self.assertEqual([c for c in calls if c[0] == "cgroups" and c[1] >= t0 + 60], [])
        self.assertEqual(len([c for c in calls if c[0] == "jobs"]), 1)
        self.assertTrue(self.hw.ovr)  # final protection still ran

    def test_kill_requests_get_at_least_a_second(self):
        calls = self.record_abort_calls()
        t0, saved = self.clock.t, pf.protect

        def slow_protect(hw):
            self.clock.t = max(self.clock.t, t0 + 70)  # the first protection overruns the deadline
            return saved(hw)
        pf.protect = slow_protect
        try:
            self.assertEqual(pf.abort("test", self.hw), pf.EXIT_UNVERIFIED)
        finally:
            pf.protect = saved
        kills = [c for c in calls if c[0] == "kill"]
        self.assertEqual(len(kills), 2)
        self.assertTrue(all(c[2] >= 1.0 for c in kills))
        self.assertEqual([c for c in calls if c[0] in ("active", "jobs", "cgroups")], [])

    def test_progress_is_called_around_every_blocking_step(self):
        calls = []
        self.assertEqual(pf.abort("test", self.hw, progress=lambda: calls.append(self.clock.t)), 0)
        self.assertGreaterEqual(len(calls), 8)


class TestGuard(Base):
    def setUp(self):
        super().setUp()
        self.aborts, self.abort_rc = [], 4

        def fake_abort(reason):
            self.aborts.append((self.clock.t, reason))
            if self.abort_rc == 0:
                self.hw.ovr = True
            return self.abort_rc
        self.g = pf.Guard(dict(pf.DEFAULTS), self.hw, fake_abort)

    def run_g(self, n):
        for _ in range(n):
            self.clock.t += 1
            self.g.tick()

    def test_ready_needs_a_fresh_safe_pair(self):
        self.hw.fan = 500
        self.run_g(1)
        self.assertFalse(self.g.ready)
        self.hw.fan = None
        self.run_g(1)
        self.assertTrue(self.g.ready)

    def test_failed_abort_is_retried_after_the_trigger_is_gone(self):
        self.run_g(2)
        self.hw.temp_c = 86
        self.run_g(1)
        self.hw.temp_c = 50
        self.assertEqual(len(self.aborts), 1)
        self.run_g(35)
        self.assertEqual(len(self.aborts), 2)
        self.assertFalse(self.g.ready is True and self.g.emergency is None)

    def test_never_ready_after_an_emergency(self):
        self.hw.temp_c = 86
        self.run_g(3)
        self.assertFalse(self.g.ready)

    def test_full_speed_loss_timer_starts_at_the_low_reading(self):
        """r10 finding 133: a low reading judged 6 s later already counts its 6 s."""
        self.abort_rc = 0
        self.run_g(2)
        self.hw.temp_c = 86
        self.run_g(1)
        self.hw.temp_c = 50
        self.assertTrue(self.g.resolved)
        self.hw.fan = 3000  # under full speed, above guard_min_rpm
        real = self.hw.get_ovr

        def slow():
            self.clock.t += 6
            return real()
        self.hw.get_ovr = slow
        self.run_g(1)
        self.assertEqual(len(self.aborts), 2)
        self.assertIn("fan under full speed for 5 s", self.aborts[-1][1])

    def test_lost_override_after_abort_re_escalates(self):
        self.abort_rc = 0
        self.run_g(2)
        self.hw.temp_c = 86
        self.run_g(1)
        self.hw.temp_c = 50
        self.assertTrue(self.g.resolved)
        self.hw.ovr = False
        self.run_g(1)
        self.assertEqual(len(self.aborts), 2)
        self.assertIn("after abort: FanCtrlOvrd Disabled", self.aborts[-1][1])

    def test_lost_monitoring_after_abort_re_escalates_with_spacing(self):
        self.abort_rc = 0
        self.run_g(2)
        self.hw.temp_c = 86
        self.run_g(1)
        self.hw.temp_c = 50
        self.hw.fail["temp"] = OSError("gone")
        self.run_g(5)
        self.assertFalse(self.g.resolved)
        self.assertIn("temperature unreadable", self.g.emergency)
        self.assertEqual(len(self.aborts), 1)
        self.run_g(30)
        self.assertEqual(len(self.aborts), 2)

    def test_long_successful_abort_is_not_a_monitoring_loss(self):
        self.abort_rc = 0
        real = self.g.abort_fn

        def slow_abort(reason):
            self.clock.t += 12  # override RPM rising and being verified
            return real(reason)
        self.g.abort_fn = slow_abort
        self.run_g(2)
        self.hw.temp_c = 86
        self.run_g(1)
        self.hw.temp_c = 50
        self.assertTrue(self.g.resolved)
        self.assertNotIn("after abort", self.g.emergency)
        self.run_g(1)  # fresh telemetry after the abort
        self.assertTrue(self.g.resolved)
        self.hw.ovr = False
        self.run_g(1)
        self.assertEqual(len(self.aborts), 2)
        self.assertIn("after abort: FanCtrlOvrd Disabled", self.aborts[-1][1])

    def test_slow_energy_read_after_abort_is_a_monitoring_loss(self):
        self.abort_rc = 0
        self.power_guard([i * 10_000_000 for i in range(40)])
        self.run_g(2)
        self.hw.temp_c = 86
        self.run_g(1)
        self.hw.temp_c = 50
        self.assertTrue(self.g.resolved)
        self.run_g(1)
        real = self.hw.energy

        def slow():
            self.clock.t += 6  # succeeds, leaving temperature and fan speed six seconds old
            return real()
        self.hw.energy = slow
        self.run_g(1)
        self.assertFalse(self.g.resolved)
        self.assertIn("after abort: temperature unreadable", self.g.emergency)
        self.assertEqual(len(self.aborts), 1)  # monitoring loss keeps the 30 s spacing

    def test_abort_does_not_refresh_the_energy_sample_age(self):
        self.abort_rc = 0
        self.power_guard([OSError("EIO")] * 20)
        self.run_g(6)  # no energy sample ever: monitoring-loss emergency, confirmed abort
        self.assertTrue(self.g.resolved)
        self.assertIsNone(self.g.energy_last_at)

    def test_lost_protection_acts_at_once_while_a_monitoring_retry_is_pending(self):
        self.abort_rc = 0
        self.run_g(2)
        self.hw.temp_c = 86
        self.run_g(1)
        self.hw.temp_c = 50
        self.hw.fail["temp"] = OSError("gone")
        self.run_g(5)
        self.assertEqual(len(self.aborts), 1)  # monitoring loss: waits for the 30 s spacing
        self.assertFalse(self.g.resolved)
        self.hw.ovr = False
        self.run_g(1)
        self.assertEqual(len(self.aborts), 2)
        self.assertIn("FanCtrlOvrd Disabled", self.aborts[-1][1])

    def test_power_limit(self):
        self.g = pf.Guard(dict(pf.DEFAULTS, guard_max_w=70), self.hw, self.g.abort_fn)
        e = {"uj": 0}

        def energy():
            e["uj"] += 60_000_000  # 60 W at one sample a second
            return e["uj"], 2 ** 40
        self.hw.energy = energy
        self.run_g(8)
        self.assertIsNone(self.g.emergency)
        self.assertAlmostEqual(self.g.watts, 60.0)
        self.hw.energy = lambda: (e.__setitem__("uj", e["uj"] + 90_000_000) or e["uj"], 2 ** 40)
        self.run_g(8)
        self.assertIn("package power", self.g.emergency)
        self.assertTrue(self.aborts)

    def power_guard(self, energies):
        """energies: one value per tick (an int counter, or an exception to raise)."""
        self.g = pf.Guard(dict(pf.DEFAULTS, guard_max_w=70), self.hw, self.g.abort_fn)
        it = iter(energies)

        def energy():
            v = next(it)
            if isinstance(v, Exception):
                raise v
            return v, 2 ** 32
        self.hw.energy = energy

    def test_one_failed_energy_read_after_a_full_window(self):
        e = [i * 60_000_000 for i in range(8)]
        self.power_guard(e + [OSError("EIO")] + [9 * 60_000_000, 10 * 60_000_000])
        self.run_g(8)
        self.assertAlmostEqual(self.g.watts, 60.0)
        self.run_g(1)  # the failure: no crash, no emergency
        self.assertIsNone(self.g.watts)
        self.assertIsNone(self.g.emergency)
        self.run_g(2)  # recovery
        self.assertAlmostEqual(self.g.watts, 60.0)
        self.assertIsNone(self.g.emergency)

    def test_slow_successful_reads_leave_the_guard_unhealthy(self):
        for slow in ("energy", "rpm"):
            with self.subTest(slow=slow):
                self.hw = FakeHw()
                self.power_guard([i * 60_000_000 for i in range(10)])
                self.run_g(3)
                self.assertTrue(self.g.healthy)
                real = getattr(self.hw, slow)

                def stall(real=real):
                    self.clock.t += 6  # succeeds, but six seconds after the temperature reading
                    return real()
                setattr(self.hw, slow, stall)
                self.run_g(1)
                self.assertFalse(self.g.healthy)
                self.assertIn("temperature unreadable", self.g.emergency)

    def test_power_window_is_recorded_and_cleared(self):
        self.power_guard([i * 60_000_000 for i in range(7)] + [OSError("EIO")])
        self.run_g(7)
        self.assertGreaterEqual(self.g.window, 5)
        self.assertAlmostEqual(self.g.watts, 60.0, places=3)
        self.run_g(1)
        self.assertIsNone(self.g.window)
        self.assertIsNone(self.g.watts)

    def test_slow_failed_energy_read_counts_its_duration(self):
        self.power_guard([0, 60_000_000, 120_000_000])
        self.run_g(3)
        self.assertIsNone(self.g.emergency)

        def slow_fail():
            self.clock.t += 6
            raise OSError("EIO")
        self.hw.energy = slow_fail
        self.run_g(1)
        self.assertIn("energy unreadable", self.g.emergency)

    def test_five_seconds_of_failed_energy_reads(self):
        self.power_guard([0, 60_000_000] + [OSError("EIO")] * 10)
        self.run_g(2)
        self.run_g(4)
        self.assertIsNone(self.g.emergency)
        self.run_g(2)
        self.assertIn("energy unreadable", self.g.emergency)

    def test_energy_counter_wrap(self):
        start = 2 ** 32 - 120_000_000
        self.power_guard([(start + i * 60_000_000) % 2 ** 32 for i in range(10)])
        self.run_g(10)
        self.assertAlmostEqual(self.g.watts, 60.0)
        self.assertIsNone(self.g.emergency)

    def test_health_is_per_cycle(self):
        self.run_g(2)
        self.assertTrue(self.g.ready and self.g.healthy)
        for op in ("temp", "rpm"):
            with self.subTest(op):
                self.hw.fail[op] = OSError("blip")
                self.run_g(1)
                self.assertTrue(self.g.ready)
                self.assertFalse(self.g.healthy)
                self.assertIsNone(self.g.healthy_since)
                del self.hw.fail[op]
                self.run_g(1)
                self.assertTrue(self.g.healthy)
                t = self.g.done_at
                self.run_g(2)
                self.assertEqual(pf.guard_record(self.g, "ME", 50, 1900)["healthy_since"], t)
                self.assertLess(t, self.g.done_at)

    def test_slow_fan_after_abort_re_escalates(self):
        self.abort_rc = 0
        self.run_g(2)
        self.hw.temp_c = 86
        self.run_g(1)
        self.hw.temp_c = 50
        self.hw.fan = 3000
        self.run_g(7)
        self.assertEqual(len(self.aborts), 2)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_guard_healthy(self):
        def put(**kw):
            pf.write_json_atomic(pf.GUARD_STATUS, dict({"pid": os.getpid(), "mono": time.monotonic(),
                                                        "healthy": True, "emergency": None,
                                                        "invocation": "GUARDINV"}, **kw))
        put()
        self.assertTrue(pf.guard_healthy())
        for kw in ({"emergency": "x"}, {"healthy": False}, {"mono": time.monotonic() - 10}, {"pid": 2 ** 30},
                   {"invocation": "OLD"}, {"invocation": None}):
            with self.subTest(kw=kw):
                put(**kw)
                self.assertFalse(pf.guard_healthy())

    def test_load_ok_needs_both_invocations(self):
        for missing in ("guard", "prox-fan.service"):
            with self.subTest(missing=missing):
                pf.unit_invocation = (lambda unit, timeout=None, m=missing:
                                      None if m in unit else ("GUARDINV" if "guard" in unit else "CTLINV"))
                self.assertEqual(pf.load_ok(), 1)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_load_ok(self):
        pf.write_json_atomic(pf.GUARD_STATUS, {"pid": os.getpid(), "mono": time.monotonic(), "healthy": True,
                                               "emergency": None, "invocation": "GUARDINV"})

        def put(**kw):
            pf.write_json_atomic(pf.STATUS, dict({"mode": "curve", "valid": True, "ovr": False, "pid": os.getpid(),
                                                  "mono": time.monotonic(), "invocation": "CTLINV"}, **kw))
        put()
        self.assertEqual(pf.load_ok(), 0)
        os.utime(pf.GUARD_STATUS, (0, 0))  # its writer took it back: that starts none, and ends none (review 79, 471)
        self.assertEqual((pf.load_ok(), pf.load_ok(True)), (1, 0))
        os.utime(pf.GUARD_STATUS)
        self.assertEqual(pf.load_ok(), 0)
        with mock.patch.object(pf, "blocked", lambda: os.utime(pf.GUARD_STATUS, (0, 0))):  # nothing blocks, but meanwhile it is taken back (review 80, 473)
            self.assertEqual((pf.load_ok(), pf.load_ok(True)), (1, 0))
        os.utime(pf.GUARD_STATUS)
        with mock.patch.object(pf, "blocked", lambda: put(mono=time.monotonic() - 3)):  # or it is too old by then
            self.assertEqual(pf.load_ok(), 1)
        put(mono=time.monotonic() - 2.7)
        real = pf.pid_alive
        with mock.patch.object(pf, "pid_alive", lambda pid: time.sleep(0.25) or real(pid)):
            self.assertEqual(pf.load_ok(), 1)
        put()
        self.assertEqual(pf.load_ok(), 0)
        pf.set_inhibit("x")
        self.assertEqual(pf.load_ok(), 1)
        pf.remove(pf.INHIBIT)
        for kw in ({"mode": "verifying"}, {"valid": False}, {"ovr": None}, {"mono": time.monotonic() - 10},
                   {"invocation": "OLD"}):
            with self.subTest(kw=kw):
                put(**kw)
                self.assertEqual(pf.load_ok(), 1)

        def guard(**kw):
            pf.write_json_atomic(pf.GUARD_STATUS, dict({"pid": os.getpid(), "mono": time.monotonic(), "healthy": False, "pending": True, "everyday": True,
                                                        "emergency": None, "invocation": "GUARDINV", "owes": {"heat": 1.0}, "temp_c": 86.0, "rpm": 4000, "policy": "p"}, **kw))
            put(policy="p")
            return pf.load_ok(True)
        self.assertEqual(guard(), 0)  # everyday use: a reading of 86 C that is being answered ends no load
        self.assertEqual(pf.load_ok(), 1)  # but starts none
        for kw in ({"everyday": False}, {"owes": {}}, {"owes": {"heat": 1.0, "absent": 2.0}}, {"owes": {"absent": 1.0}}, {"temp_c": None}, {"rpm": None}, {"rpm": 300}, {"policy": "q"},
                   {"emergency": "x"}, {"invocation": "OLD"}, {"mono": time.monotonic() - 10}):
            with self.subTest(guard=kw):
                self.assertEqual(guard(**kw), 1)


class TestResume(Base):
    def setUp(self):
        super().setUp()
        self.calls, self.aborted = [], []
        self._saved_r = pf.systemctl, pf.abort, pf.load_config, pf.curve_verified, pf.identity
        pf.load_config, pf.identity = (lambda: cfg()), (lambda hw: dict(IDENT))
        pf.abort = lambda reason, hw=None, progress=None: self.aborted.append(reason) or 0
        self.start = lambda: subprocess.CompletedProcess([], 0, "", "")

        def fake(*a, **kw):
            self.calls.append(a)
            if a[0] == "start":
                return self.start()
            return subprocess.CompletedProcess(a, 0, "inactive\n", "")
        pf.systemctl = fake

    def tearDown(self):
        pf.systemctl, pf.abort, pf.load_config, pf.curve_verified, pf.identity = self._saved_r
        super().tearDown()

    def test_interrupt_during_start_aborts(self):
        def start():
            raise KeyboardInterrupt
        self.start = start
        self.assertEqual(pf.resume(self.hw), pf.EXIT_ERROR)
        self.assertEqual(self.aborted, ["resume not verified"])
        self.assertFalse(os.path.exists(pf.RESUME_AUTH))

    def test_an_attended_submission_says_so(self):
        """Review 46, 387: the controller then never runs without the lease."""
        seen, pf.curve_verified = [], lambda nonce, wait_s=5: True
        self.start = lambda: seen.append(pf.read_json(pf.RESUME_AUTH)["leased"]) or subprocess.CompletedProcess((), 0, "", "")
        self.assertEqual(pf.resume(self.hw), 0)
        pf.write_json_atomic(pf.LEASE, {"until": 1e9})
        self.assertEqual(pf.resume(self.hw), 0)
        self.assertEqual(seen, [False, True])

    def test_a_guard_of_another_configuration_refuses_before_the_start(self):
        pf.load_config = lambda: cfg(require_guard=True)
        with mock.patch.multiple(pf, guard_healthy=lambda inv=None: True, pid_alive=lambda pid: True):
            pf.write_json_atomic(pf.GUARD_STATUS, {"everyday": True, "pid": 1, "mono": time.monotonic()})
            with self.assertRaisesRegex(pf.Refuse, "another configuration"):
                pf.resume(self.hw)
            self.assertEqual((self.calls, self.aborted), ([], []))
            pf.write_json_atomic(pf.GUARD_STATUS, {"everyday": False, "invocation": "GUARDINV", "pid": 1, "mono": time.monotonic(), "healthy": True, "emergency": None})
            pf.write_json_atomic(pf.DISARM, {"nonce": "left by a killed guard-disarm"})
            self.hw.temp_c = 50
            pf.curve_verified = lambda nonce, wait_s=5: not os.path.exists(pf.DISARM)
            self.assertEqual(pf.resume(self.hw), 0)

    def test_a_guard_that_may_run_must_show_its_mode(self):
        """Review 34, 282."""
        good = {"everyday": False, "invocation": "GUARDINV", "pid": 1, "mono": time.monotonic()}
        with mock.patch.object(pf, "guard_down", self._saved_fns[2]), mock.patch.object(pf, "pid_alive", lambda pid: True):
            for state, rec, other in (("inactive", dict(good, everyday=True), False), ("failed", None, False), ("active", good, False),
                                      ("active", dict(good, mono=1.0), True), ("active", dict(good, everyday=True), True), ("active", None, True),
                                      ("active", dict(good, invocation="OLD"), True), ("activating", None, True), (None, None, True)):
                with self.subTest(state=state, rec=rec):
                    pf.remove(pf.GUARD_STATUS)
                    if rec:
                        pf.write_json_atomic(pf.GUARD_STATUS, rec)
                    pf.systemctl = lambda *a, **kw: state and subprocess.CompletedProcess(a, 0, state + "\n", "")
                    self.assertEqual(pf.other_guard(cfg()), other)

    def test_a_blocked_last_look_of_the_guard_still_caps(self):
        """Review 34, 277: the caps are armed before the first hardware access, and the abort after it goes on with the same time."""
        self.hw.ovr, t0 = True, self.clock.t
        pf.write_json_atomic(pf.GUARD_STATUS, {"invocation": "GUARDINV", "caps_due": None})
        pf.write_json_atomic(pf.DISARM_USED, {"invocation": "GUARDINV", "nonce": "N"})

        def blocked():
            self.clock.t += 40
            return 5600
        self.hw.fan = blocked
        with mock.patch.dict(os.environ, INVOCATION_ID="GUARDINV"):
            self.assertEqual(pf.guard_ack(self.hw), 1)
            self.assertEqual(pf.guard_left_due(), t0 + 30)
        self.assertIn(("cap_power",), self.hw.events)

    def test_disarm_checks_full_speed_once_nobody_watches(self):
        self.hw.ovr = True
        pf.write_json_atomic(pf.GUARD_STATUS, {"invocation": "GUARDINV"})
        pf.systemctl = lambda *a, **kw: subprocess.CompletedProcess(
            a, 0, "ActiveState=active\nInvocationID=GUARDINV\n" if a[0] == "show" else "inactive\n", "")

        def nap(s):
            self.clock.t += s
            if guard == "takes it" and os.path.exists(pf.DISARM):  # and its stop hook runs
                os.replace(pf.DISARM, pf.DISARM_USED)
                self.hw.fan = after
                with mock.patch.dict(os.environ, INVOCATION_ID="GUARDINV"), mock.patch.object(pf, "sleep", self.clock.sleep):
                    acks.append(pf.guard_ack(self.hw))
        with mock.patch.multiple(pf, writers_quiet=lambda **k: True, guard_healthy=lambda inv=None: True, sleep=nap):
            for guard, after, ack, rc in (("takes it", 5600, [0], 0), ("takes it", 1900, [1], pf.EXIT_ERROR), ("declines", None, [], None)):
                with self.subTest(guard=guard, after=after):
                    self.hw.fan, acks = None, []
                    if rc is None:
                        with self.assertRaisesRegex(pf.Refuse, "the guard goes on"):
                            pf.guard_disarm(self.hw)
                    else:
                        self.assertEqual(pf.guard_disarm(self.hw), rc)
                    self.assertEqual((acks, os.path.exists(pf.DISARM)), (ack, False))

    def test_a_start_that_ended_well_by_itself_is_not_aborted(self):
        """Review 33, 265."""
        self.start = lambda: subprocess.CompletedProcess([], 1, "", "")
        pf.curve_verified = lambda nonce, wait_s=5: False
        pf.load_config = lambda: everyday_cfg()
        with mock.patch.multiple(pf, guard_for_start=lambda cfg: (None, None)):
            for rec, rc, aborts in (({"end": 5, "reason": "CPU at 68C"}, 5, 0), ({"end": 0, "reason": "stopped"}, 5, 0), (None, pf.EXIT_ERROR, 1)):
                self.aborted.clear()
                with mock.patch.object(pf, "ended_well", lambda hw, nonce: rec):
                    self.assertEqual((pf.resume(self.hw), len(self.aborted)), (rc, aborts))

    def test_after_a_confirmed_refusal_a_stop_is_heard_again(self):
        """Review 48, 404: `fan boot` goes on waiting in this very process; only an abort must not be interrupted."""
        def mine(signum, frame):
            pass
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, mine))
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
        during = []
        self.start = lambda: during.append(signal.getsignal(signal.SIGTERM)) or subprocess.CompletedProcess([], 1, "", "")
        pf.load_config, pf.curve_verified, pf.on_signals = (lambda: everyday_cfg()), (lambda nonce, wait_s=5: False), self._saved_fns[0]
        pf.abort = lambda *a, **k: during.append(signal.getsignal(signal.SIGTERM)) or 0
        with mock.patch.multiple(pf, guard_for_start=lambda cfg: (None, None)):
            with mock.patch.object(pf, "ended_well", lambda hw, nonce: {"end": 5, "reason": "CPU at 76C"}):
                self.assertEqual(pf.resume(self.hw), 5)
            self.assertIs(signal.getsignal(signal.SIGTERM), mine)
            with mock.patch.object(pf, "ended_well", mock.Mock(side_effect=pf.Interrupted("x"))):
                self.assertEqual(pf.resume(self.hw), pf.EXIT_ERROR)
        self.assertEqual((callable(during[0]) and during[0] is not mine, during[-1]), (True, signal.SIG_IGN))

    def test_permanent_use_does_not_start_beside_a_session(self):
        pf.load_config = lambda: everyday_cfg(always=True)
        with mock.patch.multiple(pf, session_left=lambda: "a session"):
            with self.assertRaisesRegex(pf.Refuse, "a session"):
                pf.resume(self.hw)
        self.assertEqual((self.calls, self.aborted), ([], []))

    def test_unverified_start_aborts_and_verified_does_not(self):
        pf.curve_verified = lambda nonce, wait_s=5: False
        self.assertEqual(pf.resume(self.hw), pf.EXIT_ERROR)
        self.assertEqual(len(self.aborted), 1)
        pf.curve_verified = lambda nonce, wait_s=5: True
        self.assertEqual(pf.resume(self.hw), 0)
        self.assertEqual(len(self.aborted), 1)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_curve_verified_rejects_answers_after_the_deadline_or_stale_records(self):
        pf.curve_verified = self._saved_r[3]
        pf.write_json_atomic(pf.STATUS, {"mode": "curve", "valid": True, "ovr": False, "nonce": "N",
                                         "pid": os.getpid(), "mono": time.monotonic() - 2.5, "invocation": "CTLINV"})

        def slow(*a, **kw):
            self.clock.t += 6  # beyond the 5 s confirmation deadline
            return subprocess.CompletedProcess(a, 0, "active\n", "")
        pf.systemctl = slow
        self.assertFalse(pf.curve_verified("N"))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_curve_verified_needs_every_condition(self):
        pf.curve_verified = self._saved_r[3]

        def put(**kw):
            pf.write_json_atomic(pf.STATUS, dict({"mode": "curve", "valid": True, "ovr": False, "nonce": "N",
                                                  "pid": os.getpid(), "mono": time.monotonic(),
                                                  "invocation": "CTLINV"}, **kw))
        pf.systemctl = lambda *a, **kw: subprocess.CompletedProcess(a, 0, "active\n", "")
        put()
        self.assertTrue(pf.curve_verified("N", wait_s=1))
        for kw in ({"nonce": "M"}, {"valid": False}, {"ovr": None}, {"mode": "verifying"},
                   {"mono": time.monotonic() - 10}, {"invocation": "OLD"}):
            with self.subTest(kw=kw):
                put(**kw)
                self.assertFalse(pf.curve_verified("N", wait_s=1))
        put()
        pf.set_inhibit("x")
        self.assertFalse(pf.curve_verified("N", wait_s=1))


class TestAdmission(Base):
    @unittest.skipIf(os.name == "nt", "flock is POSIX only")
    def test_resume_and_disarm_exclude_each_other(self):
        with pf.admission():
            for fn in (pf.resume, pf.guard_disarm):
                with self.assertRaisesRegex(pf.Refuse, "another start or stop"):
                    fn(self.hw)
        self.assertEqual(self.hw.writes(), [])


    @unittest.skipIf(os.name == "nt", "flock is POSIX only")
    def test_a_disarm_request_is_good_while_its_own_lock_is_held(self):
        """Review 34, 281, with real locks: the writer died and another process holds the admission lock."""
        path = pf.ticket_lock("N")
        with pf.admission():
            self.assertFalse(pf.lock_held(path, unknown=False))
            with pf.file_lock(path, 0, True, "x"):
                self.assertTrue(pf.lock_held(path, unknown=False))
            self.assertFalse(pf.lock_held(path, unknown=False))
        os.mkdir(path + "d")
        self.assertEqual([pf.lock_held(path + "d", unknown=u) for u in (True, False)], [True, False])  # it cannot be told


class TestAbortCaps(Base):
    def go(self, rpm):
        self.hw.fan = rpm
        with mock.patch.multiple(pf, kill_units=lambda *a, **k: True, writers_active=lambda **k: [], writer_jobs=lambda **k: [], busy_cgroups=lambda **k: []):
            return pf.abort("x", hw=self.hw), self.hw.events.count(("cap_power",))

    def test_caps_only_without_full_speed(self):
        self.assertEqual(self.go(5600), (0, 0))
        self.assertEqual(self.go(3000), (pf.EXIT_UNVERIFIED, 1))
        self.assertIn("30 W power limits applied", pf.read(pf.INHIBIT))

    def test_caps_do_not_wait_for_a_busy_abort(self):
        self.hw.fan, at = 3000, []
        self.hw.cap_power = lambda: at.append(self.clock.t) or True
        t0 = self.clock.t
        with mock.patch.multiple(pf, kill_units=lambda *a, **k: True, writers_active=lambda **k: ["prox-fan.service"], writer_jobs=lambda **k: [],
                                 busy_cgroups=lambda **k: []):
            self.assertEqual(pf.abort("x", hw=self.hw), pf.EXIT_UNVERIFIED)
        self.assertEqual(len(at), 1)
        self.assertLessEqual(at[0] - t0, 31)

    def test_the_caps_do_not_wait_for_a_second_verification(self):
        """Review 32, 244: the units become quiet after 29 s; the final check has 30 s of its own, the caps do not."""
        self.hw.fan, at, t0 = 1900, [], self.clock.t
        self.hw.cap_power = lambda: at.append(self.clock.t) or True
        with mock.patch.multiple(pf, kill_units=lambda *a, **k: True, writer_jobs=lambda **k: [], busy_cgroups=lambda **k: [],
                                 writers_active=lambda **k: ["prox-fan.service"] if self.clock.t < t0 + 29 else []):
            self.assertEqual(pf.abort("x", hw=self.hw), pf.EXIT_UNVERIFIED)
        self.assertEqual(len(at), 1)
        self.assertLessEqual(at[0] - t0, 31)

    def test_cooling_lost_again_during_an_abort(self):
        """Review 33, 257: full speed at first, 1,900 RPM from 4 s on, the units hang all the 60 s."""
        t0, at = self.clock.t, []
        self.hw.ovr, self.hw.fan = True, lambda: 5600 if self.clock.t < t0 + 4 else 1900
        self.hw.cap_power = lambda: at.append(self.clock.t) or True
        with mock.patch.multiple(pf, kill_units=lambda *a, **k: True, writer_jobs=lambda **k: [], busy_cgroups=lambda **k: [],
                                 writers_active=lambda **k: ["prox-fan.service"]):
            self.assertEqual(pf.abort("x", hw=self.hw), pf.EXIT_UNVERIFIED)
        self.assertEqual(len(at), 1)
        self.assertLessEqual(at[0] - t0, 35)

    def test_slow_answers_of_the_manager_do_not_cap_good_cooling(self):
        """Review 34, 274: every call takes 4.9 s, the fan is at full speed all the time."""
        def slow(answer):
            return lambda *a, **k: self.clock.sleep(4.9) or answer
        self.hw.ovr, notes, t0 = True, [], self.clock.t
        with mock.patch.multiple(pf, kill_units=slow(True), writer_jobs=slow([]), busy_cgroups=lambda **k: [], writers_active=slow(["prox-fan.service"])):
            self.assertEqual(pf.abort("x", hw=self.hw, note=lambda by, cool=False, at=None: notes.append((self.clock.t, by, cool))), pf.EXIT_UNVERIFIED)
        self.assertNotIn(("cap_power",), self.hw.events)
        self.assertEqual(notes[0], (t0, t0 + 30, False))  # published before anything can block
        self.assertGreater(notes[-2][1], t0 + 80)  # and moved on with the cooling
        self.assertEqual(notes[-1][1:], (None, True))

    def test_a_slow_reading_counts_from_its_end(self):
        """Review 36, 296: the third fan reading takes 14.5 s, then the second protect as long; the fan is fast all the time."""
        self.hw.ovr, t0, n, notes, protects = True, self.clock.t, [], [], []

        def fan():
            n.append(1)
            if len(n) == 3:
                self.clock.t += 14.5
            return 5600

        def protect(hw):
            protects.append(1)
            if len(protects) == 2:
                self.clock.t += 14.5
            return {"release_ok": True}
        self.hw.fan = fan
        with mock.patch.multiple(pf, kill_units=lambda *a, **k: True, writer_jobs=lambda **k: [], busy_cgroups=lambda **k: [], protect=protect,
                                 writers_active=lambda **k: [] if len(n) >= 3 else ["prox-fan.service"]):
            self.assertEqual(pf.abort("x", hw=self.hw, note=lambda by, cool=False, at=None: notes.append((by, at))), 0)
        self.assertNotIn(("cap_power",), self.hw.events)
        first = next(x for x in notes if x[1] is not None)
        self.assertEqual(first, (t0 + 46.5, t0 + 16.5))

    def test_the_end_of_an_abort_says_what_it_achieved(self):
        self.hw.fan = 1900
        for ok in (True, False):
            with self.subTest(ok):
                self.hw.cap_power, notes, t0 = lambda: ok, [], self.clock.t
                with mock.patch.multiple(pf, kill_units=lambda *a, **k: True, writers_active=lambda **k: [], writer_jobs=lambda **k: [], busy_cgroups=lambda **k: []):
                    pf.abort("x", hw=self.hw, note=lambda by, cool=False, at=None: notes.append((by, cool, at)))
                self.assertEqual(notes[-1], (None if ok else t0 + 30, False, None))
                self.assertEqual({n[2] for n in notes}, {None})  # a slow fan is never reported as verified

    def test_no_caps_when_the_fan_is_fast_and_only_the_units_hang(self):
        self.hw.ovr = True
        with mock.patch.multiple(pf, kill_units=lambda *a, **k: True, writer_jobs=lambda **k: [], busy_cgroups=lambda **k: [],
                                 writers_active=lambda **k: ["prox-fan.service"]):
            self.assertEqual(pf.abort("x", hw=self.hw), pf.EXIT_UNVERIFIED)
        self.assertNotIn(("cap_power",), self.hw.events)


@unittest.skipUnless(os.name == "posix", "runs the unit's own shell script")
class TestLoadScript(Base):
    def outcome(self, load_ok, seconds=3):
        """What the load unit says, line by line, with 4 workers, `load_ok` in place of the check, and `seconds` for 290."""
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "systemd", "prox-fan-load@.service")) as f:
            line = next(x for x in f if x.startswith("ExecStart="))
        script = line.split("/bin/sh -c '", 1)[1].rstrip()[:-1].replace("$$", "$").replace("%%", "%").replace("%i", "4")
        fake = os.path.join(self.dir, "load-ok")
        with open(fake, "w") as f:
            f.write(f"#!/bin/sh\necho x >> {self.dir}/calls; n=$(wc -l < {self.dir}/calls)\n{load_ok}\n")
        os.chmod(fake, 0o755)
        self.assertEqual((script.count("+ 290 "), script.count("/usr/local/sbin/prox-fan load-ok")), (1, 2))
        busy = "(while :; do :; done) &"
        self.assertEqual(script.count(busy), 1)  # `enter` runs this test on the machine itself: living workers, no load
        script = script.replace(busy, "(exec sleep 30) &").replace("+ 290 ", f"+ {seconds} ").replace("/usr/local/sbin/prox-fan load-ok", fake)
        p = subprocess.Popen(["/bin/sh", "-c", script], stdout=subprocess.PIPE, text=True, start_new_session=True)
        try:
            lines = []
            for x in p.stdout:  # not to the end of the pipe: workers of a script that failed may still hold it
                lines.append(x.strip())
                if x.startswith(("load complete", "protection lost", "worker lost", "not safe")):
                    break
            if "workers started 4" in lines:  # as the kernel has them
                for x in lines[0].split()[2:]:
                    pid, start = x.split(":")
                    with contextlib.suppress(FileNotFoundError):
                        with open(f"/proc/{pid}/stat") as f:
                            self.assertEqual(f.read().rsplit(")", 1)[1].split()[19], start)
            return lines, p.wait(5)
        finally:
            with contextlib.suppress(ProcessLookupError):  # "not safe to start": nobody is left
                os.killpg(p.pid, signal.SIGKILL)
            p.stdout.close()

    def after_ids(self, load_ok):
        lines, code = self.outcome(load_ok)
        self.assertTrue(lines[0].startswith("worker ids "))
        return lines[1:], code

    def test_what_the_load_says(self):
        lines, code = self.outcome("exit 0")
        self.assertRegex(lines[0], r"^worker ids( \d+:\d+){4}$")
        self.assertEqual(len(set(lines[0].split()[2:])), 4)
        self.assertEqual((lines[1], set(lines[2:-1]), lines[-1], code), ("workers started 4", {"workers alive 4"}, "load complete", 0))
        self.assertGreaterEqual(len(lines), 5)
        self.assertEqual(self.outcome("exit 1"), (["not safe to start"], 1))

    def test_protection_lost_with_every_worker_there(self):
        self.assertEqual(self.after_ids("[ $n -lt 3 ]"), (["workers started 4"] + ["workers alive 4"] * 3 + ["protection lost; ending load"], 1))

    def test_a_lost_worker_ends_it(self):
        kill = "kill -9 $(ps -o pid= --ppid $PPID | head -n 1); sleep 0.3"
        self.assertEqual(self.after_ids(f"[ $n -ne 2 ] || {kill}; exit 0"), (["workers started 4", "workers alive 4", "worker lost; ending load"], 1))
        os.remove(self.dir + "/calls")
        self.assertEqual(self.after_ids(f"[ $n -ne 2 ] || {{ {kill}; exit 1; }}"), (["workers started 4", "workers alive 4", "worker lost; ending load"], 1))  # no "protection lost" then


class TestLoadAlive(Base):
    def test_who_is_in_the_load(self):
        unit = "prox-fan-load@4.service"
        rest = " ".join(str(x) for x in range(4, 30))
        files = {f"{pf.CGROUP_ROOT}/system.slice/system-prox\\x2dfan\\x2dload.slice/{unit}/cgroup.procs": "11\n12\n13\n",
                 "/proc/11/stat": f"11 (a b) c) R {rest}", "/proc/12/stat": f"12 (sh) Z {rest}"}

        def read(path):
            if path not in files:
                raise FileNotFoundError(path)
            return files[path]
        with mock.patch.object(pf, "read", read):
            got = pf.load_alive()
            end = time.monotonic() + 5
            while not got and time.monotonic() < end:
                time.sleep(0.01)
        self.assertEqual(got["by"], {unit: ["11:22"]})  # not the dead one, nor one that is gone
        self.assertLessEqual(got["from"], got["to"])


class TestLoadsQuiet(Base):
    def setUp(self):
        super().setUp()
        self.units, self.jobs, self.cg = "", [], []
        self._saved_q = pf.systemctl, pf.writer_jobs, pf.busy_cgroups
        pf.systemctl = lambda *a, **kw: (None if self.units is None
                                         else subprocess.CompletedProcess(a, 0, self.units, ""))
        pf.writer_jobs = lambda timeout=None: self.jobs
        pf.busy_cgroups = lambda owners=True: self.cg if not owners else ["prox-fan.service"]

    def tearDown(self):
        pf.systemctl, pf.writer_jobs, pf.busy_cgroups = self._saved_q
        super().tearDown()

    def test_running_controller_without_load_is_quiet(self):
        self.jobs = ["prox-fan.service"]  # the controller's own job does not matter here
        self.assertTrue(pf.loads_quiet())

    def test_load_active_queued_populated_or_unknown_is_not_quiet(self):
        for name, setup in (("active", lambda: setattr(self, "units", "prox-fan-load@4.service loaded active\n")),
                            ("queued", lambda: setattr(self, "jobs", ["prox-fan-load@8.service"])),
                            ("populated", lambda: setattr(self, "cg", ["system-prox\\x2dfan\\x2dload.slice"])),
                            ("no cgroup answer", lambda: setattr(self, "cg", None)),
                            ("no manager answer", lambda: setattr(self, "units", None)),
                            ("no job answer", lambda: setattr(self, "jobs", None))):
            with self.subTest(name):
                self.units, self.jobs, self.cg = "", [], []
                setup()
                self.assertFalse(pf.loads_quiet())


class TestRapl(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        cap = os.path.join(self.root, "powercap")
        for zone, name in (("intel-rapl:0", "package-0"), ("intel-rapl:0:0", "core"),
                           ("intel-rapl-mmio:0", "package-0"), ("intel-rapl:1", "psys")):
            z = os.path.join(cap, zone)
            os.makedirs(z)
            self.put(z, "name", name)
            self.put(z, "enabled", "1")
        z = os.path.join(cap, "intel-rapl:0")
        for i, (cname, uw, tw) in enumerate((("long_term", 45000000, 28000000), ("short_term", 65000000, 2440),
                                             ("peak_power", 280000000, None))):
            self.put(z, f"constraint_{i}_name", cname)
            self.put(z, f"constraint_{i}_power_limit_uw", str(uw))
            self.put(z, f"constraint_{i}_time_window_us", "" if tw is None else str(tw))
        zm = os.path.join(cap, "intel-rapl-mmio:0")
        for i, (cname, uw) in enumerate((("long_term", 45000000), ("short_term", 65000000))):
            self.put(zm, f"constraint_{i}_name", cname)
            self.put(zm, f"constraint_{i}_power_limit_uw", str(uw))
            self.put(zm, f"constraint_{i}_time_window_us", "1000")
        self.cap = cap
        # MSR 0x606: power unit 1/8 W, time unit 1/1024 s. MSR 0x610: PL1 45 W, PL2 65 W, both enabled.
        self.msr = os.path.join(self.root, "msr")
        self.write_msr(units=0x000A0E03, lim=(1 << 15 | 65 * 8) << 32 | (1 << 15 | 45 * 8))
        saved = pf.read

        def read(path):
            if path.endswith("constraint_2_time_window_us"):
                raise OSError(errno.ENODATA, "No data available")
            return saved(path)
        pf.read = read
        self.addCleanup(setattr, pf, "read", saved)

    def put(self, d, f, v):
        with open(os.path.join(d, f), "w") as fh:
            fh.write(v)

    def write_msr(self, units, lim, short=False):
        b = bytearray(0x620)
        b[0x606:0x60E] = units.to_bytes(8, "little")
        b[0x610:0x618] = lim.to_bytes(8, "little")
        with open(self.msr, "wb") as fh:
            fh.write(bytes(b[:0x614] if short else b))

    def info(self):
        nt = os.path.join(self.root, "no_turbo")
        self.put(self.root, "no_turbo", "0")
        return pf.rapl_info(root=self.cap, msr=self.msr, no_turbo=nt)

    @unittest.skipUnless(hasattr(os, "pread"), "needs os.pread")
    def test_package_zones_and_unavailable_pl4_window(self):
        i = self.info()
        self.assertEqual(sorted(i["zones"]), ["intel-rapl-mmio:0", "intel-rapl:0"])  # no subzone, no psys
        self.assertEqual((i["pl1"]["watts"], i["pl1"]["enabled"], i["pl2"]["watts"], i["pl2"]["enabled"]),
                         (45.0, True, 65.0, True))
        pl4 = i["zones"]["intel-rapl:0"]["peak_power"]
        self.assertEqual(pl4["power_limit_uw"], 280000000)
        self.assertIn("unavailable", pl4["time_window_us"])
        self.assertEqual(pf.rapl_caps_ok(i, 45, 65), [])

    @unittest.skipUnless(hasattr(os, "pread"), "needs os.pread")
    def test_caps_missing(self):
        self.write_msr(units=0x000A0E03, lim=(65 * 8) << 32 | (1 << 15 | 45 * 8))  # PL2 not enabled
        self.assertTrue(any("pl2" in r for r in pf.rapl_caps_ok(self.info(), 45, 65)))
        self.write_msr(units=0x000A0E03, lim=(1 << 15 | 65 * 8) << 32 | (1 << 15 | 45 * 8))
        self.put(os.path.join(self.cap, "intel-rapl-mmio:0"), "constraint_1_power_limit_uw", "120000000")
        self.assertTrue(any("mmio" in r for r in pf.rapl_caps_ok(self.info(), 45, 65)))

    @unittest.skipUnless(hasattr(os, "pread"), "needs os.pread")
    def test_cap_boundaries_are_exact(self):
        units, en = 0x000A0E03, 1 << 15
        for pl1, pl2, ok in ((360, 520, True), (300, 400, True), (361, 520, False), (360, 521, False)):
            with self.subTest(pl1=pl1, pl2=pl2):  # MSR units of 1/8 W: 360 = 45 W, 520 = 65 W
                self.write_msr(units=units, lim=(en | pl2) << 32 | (en | pl1))
                self.assertEqual(pf.rapl_caps_ok(self.info(), 45, 65) == [], ok)
        self.write_msr(units=units, lim=(en | 520) << 32 | (en | 360))
        z = os.path.join(self.cap, "intel-rapl:0")
        for f, v, ok in (("constraint_0_power_limit_uw", "45000001", False),
                         ("constraint_0_power_limit_uw", "40000000", True),
                         ("constraint_1_power_limit_uw", "65000001", False)):
            with self.subTest(f=f, v=v):
                self.put(z, "constraint_0_power_limit_uw", "45000000")
                self.put(z, "constraint_1_power_limit_uw", "65000000")
                self.put(z, f, v)
                self.assertEqual(pf.rapl_caps_ok(self.info(), 45, 65) == [], ok)

    @unittest.skipUnless(hasattr(os, "pread"), "needs os.pread")
    def test_disabled_zone_left_as_found(self):
        zm = os.path.join(self.cap, "intel-rapl-mmio:0")
        self.put(zm, "enabled", "0")
        for v0, v1, ok in (("0", "0", True), ("40000000", "0", True), ("50000000", "0", False),
                           ("0", "70000000", False)):
            with self.subTest(v0=v0, v1=v1):
                self.put(zm, "constraint_0_power_limit_uw", v0)
                self.put(zm, "constraint_1_power_limit_uw", v1)
                self.assertEqual(pf.rapl_caps_ok(self.info(), 45, 65) == [], ok)
        self.put(zm, "enabled", "1")  # an enabled zone still needs real limits
        for v0, v1, which in (("0", "65000000", "long_term"), ("45000000", "0", "short_term")):
            with self.subTest(enabled_zero=which):
                self.put(zm, "constraint_0_power_limit_uw", v0)
                self.put(zm, "constraint_1_power_limit_uw", v1)
                bad = pf.rapl_caps_ok(self.info(), 45, 65)
                self.assertEqual(len(bad), 1)
                self.assertIn(f"intel-rapl-mmio:0 {which} 0", bad[0])
        self.put(zm, "constraint_0_power_limit_uw", "45000000")
        self.put(zm, "constraint_1_power_limit_uw", "65000000")
        self.assertEqual(pf.rapl_caps_ok(self.info(), 45, 65), [])
        self.put(zm, "enabled", "x")
        self.assertTrue(any("unreadable" in r for r in pf.rapl_caps_ok(self.info(), 45, 65)))

    @unittest.skipUnless(hasattr(os, "pread"), "needs os.pread")
    def test_short_msr_read_fails(self):
        self.write_msr(units=0x000A0E03, lim=0, short=True)
        with self.assertRaises(OSError):
            self.info()


class TestExperiments(Base):
    def setUp(self):
        super().setUp()
        self._inv = os.environ.get("INVOCATION_ID")
        os.environ["INVOCATION_ID"] = "INV1"

    def tearDown(self):
        if self._inv is None:
            os.environ.pop("INVOCATION_ID", None)
        else:
            os.environ["INVOCATION_ID"] = self._inv
        super().tearDown()

    def probe(self, **kw):
        return pf.probe(self.hw, cfg(**kw), IDENT)

    def calibrate(self, ident=IDENT, **kw):
        return pf.calibrate(self.hw, cfg(**kw), ident)

    def result(self, path):
        return pf.read_json(path)

    def states(self):
        return [e[1] for e in self.hw.writes() if e[0] == "set_state"]

    def test_the_guard_is_judged_again_before_manual_control(self):
        """Review 35, 295: its health changed while the manager was asked."""
        with mock.patch.multiple(pf, unit_invocation=lambda u: "G", other_guard=lambda c: False, guard_fits=mock.Mock(side_effect=[True, False])):
            self.assertEqual(self.probe(require_guard=True), 2)
        self.assertIn("no longer healthy", self.result(pf.PROBE)["reason"])
        self.assertEqual(self.hw.writes(), [])
        self.assertFalse(os.path.exists(pf.HB_FAILED))

    def test_the_guard_and_the_inhibit_are_judged_after_the_last_records(self):
        """Review 45, 295: writing them may take long."""
        real, manual = pf.set_owner, []
        self.hw.set_manual = lambda: manual.append(1)
        for name, guard, late, why in (("guard", [True, True, False], lambda: None, "no longer healthy"), ("inhibit", [True] * 9, lambda: pf.set_inhibit("x"), "inhibit file present")):
            with self.subTest(name):
                def owner(state, who):
                    real(state, who)
                    if state == "held":
                        late()
                with mock.patch.multiple(pf, unit_invocation=lambda u: "G", other_guard=lambda c: False, guard_fits=mock.Mock(side_effect=guard), set_owner=owner):
                    self.assertEqual(self.probe(require_guard=True), 2)
                self.assertIn(why, self.result(pf.PROBE)["reason"])
                self.assertEqual(manual, [])
                pf.remove(pf.HB_FAILED)
                pf.remove(pf.OWNER)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_a_guard_that_took_its_record_back_gives_no_manual_control(self):
        """Review 79, 471: healthy at the first look under the lock; what it sees while the ownership is written it cannot publish."""
        real = pf.set_owner
        for lost in (True, False):
            with self.subTest(lost):
                before = len(self.hw.events)
                tell = lambda: pf.renew(pf.GUARD_STATUS, {"pid": os.getpid(), "mono": time.monotonic(), "healthy": True, "emergency": None, "invocation": "G"})
                tell()

                def owner(state, who):
                    real(state, who)
                    if state == "held" and lost:
                        with mock.patch.object(pf.os, "fsync", side_effect=OSError(errno.ENOSPC, "full")), self.assertRaises(OSError):
                            tell()
                with mock.patch.multiple(pf, unit_invocation=lambda u: "G", other_guard=lambda c: False, set_owner=owner):
                    rc = self.probe(require_guard=True)
                if lost:
                    self.assertEqual(rc, 2)
                    self.assertIn("no longer healthy", self.result(pf.PROBE)["reason"])
                self.assertEqual(("set_manual",) in self.hw.events[before:], not lost)
                pf.remove(pf.HB_FAILED)
                pf.remove(pf.OWNER)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_the_guard_is_judged_after_the_look_for_the_file_of_the_command(self):
        """Review 80, 472."""
        for name, change in (("withdrawn", None), ("unhealthy", {"healthy": False}), ("old", {"mono": time.monotonic() - 10}), ("nothing", {})):
            with self.subTest(name):
                before = len(self.hw.events)

                def tell(**kw):
                    pf.renew(pf.GUARD_STATUS, dict({"pid": os.getpid(), "mono": time.monotonic(), "healthy": True, "emergency": None, "invocation": "G"}, **kw))
                tell()

                def looks(what):
                    if what == "manual" and change is None:
                        with mock.patch.object(pf.os, "fsync", side_effect=OSError(errno.ENOSPC, "full")), self.assertRaises(OSError):
                            tell()
                    elif what == "manual":
                        tell(**change)
                self.hw.looks = looks
                with mock.patch.multiple(pf, unit_invocation=lambda u: "G", other_guard=lambda c: False):
                    rc = self.probe(require_guard=True)
                if name != "nothing":
                    self.assertEqual(rc, 2)
                    self.assertIn("no longer healthy", self.result(pf.PROBE)["reason"])
                self.assertEqual(("set_manual",) in self.hw.events[before:], name == "nothing")
                pf.remove(pf.HB_FAILED)
                pf.remove(pf.OWNER)
        real = pf.pid_alive
        tell(mono=time.monotonic() - 2.7)
        with mock.patch.object(pf, "pid_alive", lambda pid: time.sleep(0.5) or real(pid)):  # the look for its process takes long too
            self.assertFalse(pf.guard_fits("G", cfg()))
        tell()
        self.assertTrue(pf.guard_fits("G", cfg()))

    def test_probe_passes_without_state_1(self):
        self.assertEqual(self.probe(), 0)
        r = self.result(pf.PROBE)
        self.assertTrue(r["ok"] and r["handback_ok"])
        self.assertIs(r["handback_pending"], False)
        self.assertEqual((r["state2_rpm"], r["run"], r["fan_control"], r["boot_id"]), (4000, "INV1", 2, BOOT))
        self.assertNotIn(1, self.states())
        self.assertEqual(self.hw.writes()[:2], [("set_manual",), ("set_state", 2)])
        self.assertEqual(self.hw.writes()[-1], ("set_auto",))
        self.assertEqual(self.hw.mode, "auto")
        self.assertIsNone(pf.owner_state())  # handback proven
        self.assertEqual(pf.result_ok("probe"), 0)

    def test_result_ok_needs_this_invocation(self):
        self.assertEqual(self.probe(), 0)
        os.environ["INVOCATION_ID"] = "INV2"
        self.assertEqual(pf.result_ok("probe"), 1)

    def test_probe_fails_when_ec_keeps_manual(self):
        self.hw.ec_ignores_auto = True
        self.assertEqual(self.probe(), 2)
        self.assertIn("EC did not", self.result(pf.PROBE)["reason"])
        self.assertIn("EC did not", pf.read(pf.HB_FAILED))
        self.assertEqual(pf.owner_state(), "released")  # the cleanup auto was acknowledged; proof was not
        self.assertEqual(pf.result_ok("probe"), 1)
        with self.assertRaises(pf.Refuse):  # no further experiment until the operator resolves it
            self.probe()

    def test_fan_stopping_after_auto_leaves_the_failed_marker(self):
        real_auto, after = self.hw.set_auto, {"auto": False}

        def auto():
            after["auto"] = True
            real_auto()
        self.hw.set_auto = auto
        self.hw.fan = lambda: 0 if after["auto"] else self.hw.model_rpm()
        self.assertEqual(self.probe(), 2)
        self.assertIn("stopped", pf.read(pf.HB_FAILED))

    def test_no_smm_command_when_ownership_cannot_be_recorded(self):
        saved = pf.set_owner

        def broken(*a):
            raise OSError("disk full")
        pf.set_owner = broken
        try:
            self.assertEqual(self.probe(), 2)
        finally:
            pf.set_owner = saved
        self.assertEqual(self.hw.writes(), [])
        self.assertFalse(os.path.exists(pf.HB_FAILED))  # nothing was sent, so nothing is pending

    def test_interrupted_cleanup_then_independent_restore_with_ec_rejecting_states_in_auto(self):
        self.hw.rejects_state_in_auto = True
        n = {"i": 0}

        def fan():
            n["i"] += 1
            if n["i"] == 8:
                raise pf.Interrupted("signal 15")
            return self.hw.model_rpm()
        self.hw.fan = fan
        self.assertEqual(self.probe(), 2)
        self.assertEqual(pf.owner_state(), "released")
        self.hw.fan = None
        self.assertTrue(pf.recover(self.hw))  # the rejected state write does not block release

    def test_probe_fails_when_state_2_is_slow(self):
        self.hw.state_rpm[2] = 2000
        self.assertEqual(self.probe(), 2)
        self.assertEqual(self.hw.writes()[-2:], [("set_state", 2), ("set_auto",)])
        self.assertIn("not clearly faster", pf.read(pf.HB_FAILED))  # cleanup sent, handback never proven
        self.assertIs(self.result(pf.PROBE)["handback_pending"], True)

    def test_proven_handback_clears_the_marker_and_ownership(self):
        self.assertEqual(self.probe(), 0)
        self.assertFalse(os.path.exists(pf.HB_FAILED))
        self.assertIsNone(pf.owner_state())

    def test_slow_sample_after_the_deadline_does_not_count(self):
        n = {"auto": False, "i": 0}
        real_auto = self.hw.set_auto

        def auto():
            n["auto"] = True
            real_auto()

        def fan():
            if n["auto"]:
                n["i"] += 1
                if n["i"] == 5:
                    self.clock.t += 100  # the fifth reading completes long after the handback deadline
            return self.hw.model_rpm()
        self.hw.set_auto, self.hw.fan = auto, fan
        self.assertEqual(self.probe(), 2)
        self.assertTrue(os.path.exists(pf.HB_FAILED))

    def test_interrupted_probe_cleans_up_and_fails(self):
        n = {"i": 0}

        def fan():
            n["i"] += 1
            if n["i"] == 8:
                raise pf.Interrupted("signal 15")
            return self.hw.model_rpm()
        self.hw.fan = fan
        self.assertEqual(self.probe(), 2)
        self.assertIn("signal 15", self.result(pf.PROBE)["reason"])
        self.assertEqual(self.hw.writes()[-2:], [("set_state", 2), ("set_auto",)])
        self.assertEqual(pf.result_ok("probe"), 1)

    def test_refusal_removes_an_old_success(self):
        self.assertEqual(self.probe(), 0)
        self.hw = FakeHw(ovr=True)
        with self.assertRaises(pf.Refuse):
            self.probe()
        self.assertFalse(os.path.exists(pf.PROBE))
        self.assertEqual(self.hw.writes(), [])

    def test_probe_refusals(self):
        for name, setup, kw in [("no baseline", lambda: None, dict(ec_auto_rpm=None)),
                                ("max_state", lambda: setattr(self.hw, "max_st", 3), {}),
                                ("hot", lambda: setattr(self.hw, "temp_c", 61.0), {}),
                                ("stock driver", lambda: setattr(self.hw, "cap", "stock"), {}),
                                ("guard", lambda: None, dict(require_guard=True)),
                                ("failed handback before", lambda: pf.write(pf.HB_FAILED, "x"), {})]:
            with self.subTest(name):
                self.hw = FakeHw()
                pf.remove(pf.HB_FAILED)
                setup()
                with self.assertRaises(pf.Refuse):
                    self.probe(**kw)
                self.assertEqual(self.hw.writes(), [])
        pf.remove(pf.HB_FAILED)

    def test_calibrate_needs_a_matching_probe(self):
        with self.assertRaises(pf.Refuse):
            self.calibrate()
        self.assertEqual(self.probe(), 0)
        for ident in (dict(IDENT, kernel="7.0.15-1-pve"), dict(IDENT, boot_id="BOOT2"), dict(IDENT, fan_control=1)):
            with self.subTest(ident=ident), self.assertRaises(pf.Refuse):
                self.calibrate(ident=ident)
        with self.assertRaises(pf.Refuse):
            self.calibrate(ec_auto_rpm=1700)

    def test_calibrate_passes(self):
        self.assertEqual(self.probe(), 0)
        self.hw.events.clear()
        self.assertEqual(self.calibrate(), 0)
        self.assertEqual(self.result(pf.CALIB)["levels"], LEVELS)
        self.assertEqual(self.states(), [2, 2, 1, 2, 1, 2])
        self.assertEqual(self.hw.writes()[-1], ("set_auto",))
        self.assertEqual(pf.result_ok("calibrate"), 0)

    def test_calibrate_rejects_state_2_unlike_the_probe(self):
        self.assertEqual(self.probe(), 0)
        self.hw.events.clear()
        self.hw.state_rpm[2] = 3000
        self.assertEqual(self.calibrate(), 2)
        self.assertIn("probe measured", self.result(pf.CALIB)["reason"])
        self.assertNotIn(1, self.states())  # rejected before any state-1 command

    def test_ineffective_final_commands_do_not_prove_handback(self):
        self.hw.state_rpm[1] = 1800  # state 1 sits inside the EC-auto band
        self.assertEqual(self.probe(), 0)
        self.hw.events.clear()
        self.hw.state_writes, self.hw.freeze_after = 0, 5  # the handback's state 2 and auto do nothing
        self.assertEqual(self.calibrate(), 2)
        self.assertIn("not confirmed before handback", self.result(pf.CALIB)["reason"])
        self.assertEqual(pf.result_ok("calibrate"), 1)
        self.assertEqual(self.hw.mode, "manual")  # the EC really is still in manual state 1
        self.assertTrue(os.path.exists(pf.HB_FAILED))  # so uninstall.sh's hb_check refuses removal
        pf.recover(self.hw)  # an independent restore establishes full speed
        self.assertTrue(self.hw.ovr)
        self.assertTrue(os.path.exists(pf.HB_FAILED))  # and still cannot clear the marker
        self.assertFalse(os.path.exists(pf.INHIBIT))
        self.hw.ovr = False  # every other admission input valid again
        with self.assertRaises(pf.Refuse) as cm:
            self.calibrate()
        self.assertIn("earlier handback failed", str(cm.exception))
        pf.write_json_atomic(pf.CALIB, dict(IDENT, ok=True, handback_ok=True, levels=LEVELS, ec_auto_rpm=1800,
                                            probe_run=pf.read_json(pf.PROBE)["run"]))
        with self.assertRaises(pf.Refuse) as cm:
            pf.Controller(self.hw, cfg(), IDENT)
        self.assertIn("unresolved experimental handback", str(cm.exception))

    def test_calibrate_aborts_when_fan_stops_in_state_1(self):
        self.assertEqual(self.probe(), 0)
        self.hw.state_rpm[1] = 0
        self.assertEqual(self.calibrate(), 2)
        self.assertIn("stopped", self.result(pf.CALIB)["reason"])
        self.assertEqual(self.hw.writes()[-2:], [("set_state", 2), ("set_auto",)])

    def calibrate_with_trigger(self, trigger):
        self.assertEqual(self.probe(), 0)
        calls = iter(range(10 ** 6))

        def rpm_then_trigger():
            if next(calls) == 30:
                trigger()
            return self.hw.model_rpm()
        self.hw.fan = rpm_then_trigger
        self.assertEqual(self.calibrate(), 2)
        self.assertIn("aborted", self.result(pf.CALIB)["reason"])
        self.assertEqual(self.hw.writes()[-1], ("set_auto",))
        self.assertTrue(os.path.exists(pf.HB_FAILED))  # cleanup sent, handback not proven

    def test_calibrate_aborts_on_override(self):
        self.calibrate_with_trigger(lambda: setattr(self.hw, "ovr", True))

    def test_calibrate_aborts_on_inhibit(self):
        self.calibrate_with_trigger(lambda: pf.set_inhibit("x"))

    def test_calibrate_rejects_unrepeatable_states(self):
        self.assertEqual(self.probe(), 0)
        seen = {"n": 0}

        def drifting():
            seen["n"] += 1
            r = self.hw.model_rpm()
            return r + (800 if self.hw.mode == "manual" and self.hw.state == 1 and seen["n"] > 60 else 0)
        self.hw.fan = drifting
        self.assertEqual(self.calibrate(), 2)
        self.assertIn("repeatable", self.result(pf.CALIB)["reason"])


@unittest.skipUnless(os.name == "posix", "needs POSIX file modes")
class TestHwSysfs(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.put("sys/class/hwmon/hwmon0/name", "coretemp")
        self.put("sys/class/hwmon/hwmon0/temp1_label", "Core 0")
        self.put("sys/class/hwmon/hwmon0/temp1_input", "99000")
        self.put("sys/class/hwmon/hwmon0/temp2_label", "Package id 0")
        self.put("sys/class/hwmon/hwmon0/temp2_input", "55000")
        self.put("sys/class/hwmon/hwmon1/name", "dell_smm")
        self.put("sys/class/hwmon/hwmon1/fan1_input", "1800")
        self.put("sys/class/hwmon/hwmon1/pwm1_enable", "")
        self.put("sys/class/thermal/cooling_device0/type", "dell-smm-fan1")
        self.put("sys/class/thermal/cooling_device0/cur_state", "1")
        self.put("sys/class/thermal/cooling_device0/max_state", "2")
        self.hw = pf.Hw(self.root)
        self.enable = os.path.join(self.root, "sys/class/hwmon/hwmon1/pwm1_enable")
        self.param = os.path.join(self.root, "sys/module/dell_smm_hwmon/parameters/fan_control")

    def tearDown(self):
        shutil.rmtree(self.root)

    def put(self, rel, value):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(value)

    def test_reads(self):
        self.assertEqual(self.hw.temp(), 55.0)
        self.assertEqual(self.hw.rpm(), 1800)
        self.assertEqual(self.hw.max_state(), 2)

    def test_capability(self):
        os.chmod(self.enable, 0o644)
        self.assertEqual(self.hw.capability(), "stock")
        self.put("sys/module/dell_smm_hwmon/parameters/fan_control", "0")
        self.assertEqual(self.hw.capability(), "stock")
        os.chmod(self.enable, 0o200)
        self.assertEqual(self.hw.capability(), "unknown")  # write-only but no command pair
        self.put("sys/module/dell_smm_hwmon/parameters/fan_control", "2")
        self.assertEqual(self.hw.capability(), "manual")
        os.chmod(self.enable, 0o600)
        self.assertEqual(self.hw.capability(), "unknown")
        os.remove(self.enable)
        self.assertEqual(self.hw.capability(), "unknown")

    def test_set_state_refuses_bad_states_without_writing(self):
        for s in (0, 3, 1.0, True):
            with self.subTest(s=s), self.assertRaises(ValueError):
                self.hw.set_state(s)
        with open(os.path.join(self.root, "sys/class/thermal/cooling_device0/cur_state")) as f:
            self.assertEqual(f.read(), "1")


@unittest.skipUnless(os.name == "posix", "needs POSIX file names")
class TestCgroups(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)

    def events(self, rel, text):
        os.makedirs(os.path.join(self.root, rel), exist_ok=True)
        with open(os.path.join(self.root, rel, "cgroup.events"), "w") as f:
            f.write(text)

    def test_populated_writer_cgroups(self):
        self.assertIsNone(pf.busy_cgroups(root=self.root))  # no cgroup v2
        open(os.path.join(self.root, "cgroup.controllers"), "w").close()
        self.assertEqual(pf.busy_cgroups(root=self.root), [])  # none of the cgroups exists
        slice_ = "system.slice/system-prox\\x2dfan\\x2dload.slice"
        for rel, pop in (("system.slice/prox-fan.service", 1), ("system.slice/prox-fan-probe.service", 0),
                         ("system.slice/prox-fan-guard.service", 1), (slice_, 1)):
            self.events(rel, f"populated {pop}\nfrozen 0\n")
        load = "system-prox\\x2dfan\\x2dload.slice"
        self.assertEqual(sorted(pf.busy_cgroups(root=self.root)), sorted([load, "prox-fan.service"]))
        self.assertEqual(pf.busy_cgroups(owners=False, root=self.root), [load])

    def test_malformed_or_missing_events_are_unknown(self):
        open(os.path.join(self.root, "cgroup.controllers"), "w").close()
        self.events("system.slice/prox-fan.service", "frozen 0\n")
        self.assertIsNone(pf.busy_cgroups(root=self.root))
        self.events("system.slice/prox-fan.service", "populated 2\n")
        self.assertIsNone(pf.busy_cgroups(root=self.root))
        os.remove(os.path.join(self.root, "system.slice/prox-fan.service/cgroup.events"))
        self.assertIsNone(pf.busy_cgroups(root=self.root))  # the cgroup exists but cannot be read


@unittest.skipUnless(os.name == "posix", "needs fcntl")
class TestLock(unittest.TestCase):
    def test_second_owner_refused(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "lock")
            pf.acquire_lock(path)
            code = ("import fcntl,os,sys; fd=os.open(sys.argv[1], os.O_RDWR)\n"
                    "try: fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
                    "except BlockingIOError: sys.exit(9)\n")
            self.assertEqual(subprocess.run([sys.executable, "-c", code, path]).returncode, 9)
        finally:
            shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
