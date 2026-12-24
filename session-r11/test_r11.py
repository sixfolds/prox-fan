"""Offline tests for r11.py (python3 -m unittest test_r11.py, from any folder). Fixtures in fixtures/ are copies of
prox's own records: the T2b RAPL record, the 30 W capped record of 2026-12-24 and T9-1b2.txt."""
import json, os, shutil, struct, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import r11  # noqa: E402

FX = os.path.join(HERE, "fixtures")
T2B, CAPPED = os.path.join(FX, "T2b-rapl-pre-write.json"), os.path.join(FX, "caps-30-rapl.json")


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)

    def path(self, name, obj=None, text=None):
        p = os.path.join(self.d, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text if text is not None else json.dumps(obj))
        return p

    def proc(self, pid, *units):
        self.path(f"proc/{pid}/cgroup", text="0::/system.slice/" + " ".join(units) + "\n")
        return os.path.join(self.d, "proc")


class TestRapl(Base):
    def test_capped_record_matches_t2b_except_the_limits(self):
        self.assertTrue(r11.rapl_cmp(T2B, CAPPED, "30"))
        self.assertTrue(r11.rapl_cmp(T2B, T2B))

    def test_capped_record_is_not_the_restored_record(self):
        self.assertFalse(r11.rapl_cmp(T2B, CAPPED))
        self.assertFalse(r11.rapl_cmp(T2B, T2B, "30"))
        self.assertFalse(r11.rapl_cmp(T2B, CAPPED, "35"))

    def test_any_other_field_change_is_caught(self):
        for key, change in (("window", lambda c: c["pl1"].update(window_s=28.0)),
                            ("clamp", lambda c: c["pl2"].update(clamp=True)),
                            ("lock", lambda c: c.update(locked=True)),
                            ("mmio", lambda c: c["zones"]["intel-rapl-mmio:0"].update(enabled="1")),
                            ("pl4", lambda c: c["zones"]["intel-rapl:0"]["peak_power"].update(power_limit_uw=1)),
                            ("turbo", lambda c: c.update(no_turbo="1")),
                            ("msr enable bit", lambda c: c.update(msr_0x610=hex(int(c["msr_0x610"], 16) ^ (1 << 15)))),
                            ("msr pl1", lambda c: c.update(msr_0x610=hex(int(c["msr_0x610"], 16) + 1)))):
            with self.subTest(key):
                c = json.load(open(CAPPED))
                change(c)
                self.assertFalse(r11.rapl_cmp(T2B, self.path("c.json", c), "30"))


class Test1B2(Base):
    def test_recorded_value_in_the_saved_format(self):
        self.assertTrue(r11.rec_1b2(os.path.join(FX, "T9-1b2.txt")))
        self.assertFalse(r11.rec_1b2(self.path("x.txt", text="nothing here\n")))
        self.assertFalse(r11.rec_1b2(self.path("y.txt", text="0x1B2=0x1\n0x1B2=0x2\n")))

    def test_msr_read(self):
        p = os.path.join(self.d, "msr")
        with open(p, "wb") as f:
            f.write(b"\0" * 0x1B2 + struct.pack("<Q", 0x2000003))
        self.assertTrue(r11.msr_1b2(p))
        with open(p, "wb") as f:
            f.write(b"\0" * 0x1B0)
        self.assertFalse(r11.msr_1b2(p))


class TestGuardAndStatus(Base):
    def guard(self, **kw):
        g = dict(pid=4242, invocation="g" * 32, mono=time.monotonic(), ready=True, healthy=True, emergency=None,
                 guard_max_w=35, watts=20.0, energy_age_s=0.5)
        g.update(kw)
        return self.path("guard.json", g)

    def test_guard(self):
        proc, inv = self.proc(4242, "prox-fan-guard.service"), "g" * 32
        self.assertTrue(r11.guard_ok(self.guard(), proc, inv, inv, "4242", "35"))
        bad = [({"mono": time.monotonic() - 10}, inv, "4242"), ({"healthy": False}, inv, "4242"),
               ({"emergency": "x"}, inv, "4242"), ({"guard_max_w": 70}, inv, "4242"), ({"watts": None}, inv, "4242"),
               ({"energy_age_s": 3}, inv, "4242"), ({}, "h" * 32, "4242"), ({}, inv, "4243"), ({}, "", "4242")]
        for kw, rec, pid in bad:
            with self.subTest(kw=kw, rec=rec, pid=pid):
                self.assertFalse(r11.guard_ok(self.guard(**kw), proc, rec, inv, pid, "35"))
        self.assertFalse(r11.guard_ok(self.guard(), self.proc(4242, "other.service"), inv, inv, "4242", "35"))

    def test_status_boundary_and_recovered(self):
        proc, inv = self.proc(77, "prox-fan.service"), "c" * 32
        s = dict(invocation=inv, mode="curve", valid=True, pid=77, mono=time.monotonic(), cycle_seq=10,
                 cycle_dropped=0, cycle_errors=0)
        self.assertTrue(r11.status_ok(self.path("s.json", s), proc, inv))
        for kw in ({"cycle_dropped": 1}, {"cycle_errors": 1}, {"valid": False}, {"mono": 0}, {"cycle_log_unavailable": True},
                   {"cycle_seq": None}):
            with self.subTest(kw=kw):
                self.assertFalse(r11.status_ok(self.path("s.json", dict(s, **kw)), proc, inv))
        stopped = self.path("r.json", {"mode": "stopped", "recovered": True, "by": inv})
        self.assertTrue(r11.recovered(stopped, inv))
        self.assertFalse(r11.recovered(stopped, "d" * 32))
        self.assertFalse(r11.recovered(self.path("r.json", {"mode": "stopped", "recovered": False, "by": inv}), inv))


class TestInhibitAndLoad(Base):
    def test_inhibit_exact_set(self):
        p = self.path("i", text="T1 abort: a\nT2 abort: b (84C)\n")
        self.assertTrue(r11.inhibit_review(p, ["abort: a", r"abort: b \(84C\)"]))
        self.assertFalse(r11.inhibit_review(p, ["abort: a"]))
        self.assertFalse(r11.inhibit_review(p, ["abort: a", r"abort: b \(84C\)", "abort: c"]))
        self.assertFalse(r11.inhibit_review(p, ["abort: a", "abort: a"]))

    def test_load_done(self):
        recs = [{"MESSAGE": "x", "__MONOTONIC_TIMESTAMP": "1000000"},
                {"MESSAGE": "load complete", "__MONOTONIC_TIMESTAMP": str(1000000 + 289_500_000)}]
        p = self.path("j", text="\n".join(json.dumps(r) for r in recs) + "\n")
        self.assertTrue(r11.load_done(p, "1000000"))
        self.assertFalse(r11.load_done(p, "2000000"))  # 288.5 s
        self.assertFalse(r11.load_done(p, "0"))
        self.assertFalse(r11.load_done(self.path("k", text=json.dumps(recs[0]) + "\n"), "1000000"))


class TestAdmitted(Base):
    def journal(self, name, *recs):
        return self.path(name, text="".join(json.dumps({"MESSAGE": m, "__MONOTONIC_TIMESTAMP": str(t)}) + "\n"
                                            for m, t in recs))

    def test_admission_then_trip(self):  # the controller's real end message: log(f"ending: {reason}")
        load = self.journal("l", ("x", 1500), ("workers started 8", 2000))
        ctl = self.journal("c", ("ending: 71C >= hot_c: full speed", 1800), ("hot_c reached", 2500),
                           ("ending: 72C >= hot_c: full speed", 3000))
        self.assertTrue(r11.admitted(load, ctl, "1000", "8"))

    def test_no_admission_or_trip_before_it_fails(self):
        trip = self.journal("trip", ("ending: 71C >= hot_c: full speed", 3000))
        ok = self.journal("ok", ("workers started 8", 2000))
        self.assertTrue(r11.admitted(ok, trip, "1000", "8"))  # the valid pair, unchanged by the cases below
        self.assertFalse(r11.admitted(self.journal("l1", ("not safe to start", 2000)), trip, "1000", "8"))
        self.assertFalse(r11.admitted(self.journal("l2", ("workers not started", 2000)), trip, "1000", "8"))
        self.assertFalse(r11.admitted(self.journal("l3", ("workers started 4", 2000)), trip, "1000", "8"))
        self.assertFalse(r11.admitted(self.journal("l4", ("workers started 8", 900)), trip, "1000", "8"))  # before start
        self.assertFalse(r11.admitted(ok, trip, "0", "8"))  # no start time
        self.assertFalse(r11.admitted(ok, self.journal("early", ("ending: 71C >= hot_c: full speed", 1500)), "1000", "8"))
        for i, msg in enumerate(("71C >= hot_c: full speed", "ending: stopped", "ending: 71C >= hot_c: full speed (x)")):
            with self.subTest(msg=msg):
                self.assertFalse(r11.admitted(ok, self.journal(f"m{i}", (msg, 3000)), "1000", "8"))
        self.assertTrue(r11.admitted(ok, trip, "1000", "8"))


def cycles(n, inv="c" * 32, verify=10, rpm=lambda i: 2000, target=2000, mono=lambda i: 1000.0 + i, edits=None):
    out = []
    for i in range(1, n + 1):
        r = dict(invocation=inv, seq=i, mode="verifying" if i <= verify else "curve", valid=True, rpm=rpm(i),
                 target_rpm=target, obs_mono=mono(i), temp_c=60, transitions=i, thermal_high=False, time=str(i))
        r.update((edits or {}).get(i, {}))
        out.append(r)
    return out


class TestT6(Base):
    def run_t6(self, recs, boundary=None, min_s=1800, extra=""):
        p = self.path("cycles.jsonl", text="".join(json.dumps(r) + "\n" for r in recs) + extra)
        return r11.t6(p, "c" * 32, min_s, boundary or len(recs))

    def test_steady_tracking_passes(self):
        self.assertEqual(self.run_t6(cycles(1830, rpm=lambda i: 2000 + (100 if i % 2 else -100))), 0)

    def test_log_behind_the_status_boundary(self):
        self.assertEqual(self.run_t6(cycles(1830), boundary=1835), 4)

    def test_sequence_gap_fails(self):
        recs = cycles(1830)
        del recs[900]
        self.assertEqual(self.run_t6(recs, boundary=1830), 1)

    def test_short_run_fails(self):
        self.assertEqual(self.run_t6(cycles(1500)), 1)

    def test_non_increasing_time_fails(self):
        self.assertEqual(self.run_t6(cycles(1830, mono=lambda i: 1000.0 + i - (2 if i == 900 else 0))), 1)

    def test_observation_gap_fails(self):
        self.assertEqual(self.run_t6(cycles(1830, mono=lambda i: 1000.0 + i + (3 if i > 900 else 0))), 1)

    def test_invalid_curve_record_fails(self):
        self.assertEqual(self.run_t6(cycles(1830, edits={900: {"valid": False}})), 1)

    def test_bad_json_line_fails(self):
        self.assertEqual(self.run_t6(cycles(1830), extra="{broken\n"), 1)

    def test_tracking_and_swing_limits(self):
        self.assertEqual(self.run_t6(cycles(1830, rpm=lambda i: 2400)), 1)          # 20 % off target
        self.assertEqual(self.run_t6(cycles(1830, rpm=lambda i: 2000 + (200 if i % 2 else -200))), 1)  # 400 p2p

    def test_other_invocations_are_ignored(self):
        recs = cycles(50, inv="d" * 32) + cycles(1830)
        self.assertEqual(self.run_t6(recs, boundary=1830), 0)


if __name__ == "__main__":
    unittest.main()
