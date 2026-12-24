"""Revision 11 controller against the T6-based fan model (2 s dead time, tau 6 s, slew 220/210 RPM/s), with prox's
calibrated levels (1188/4017), the r12 session curve and thermal priority 70/67/5 s. Judged as t6r11.sh judges:
every complete rolling 5-min window against the original target; non-overlapping 30 s windows after a 5-min
warm-up, nearest-rank p95. Run from the prox-fan folder: py -3 session-r11/slewsim2.py"""
import math, random, statistics as st, sys
sys.path.insert(0, "tests")
import test_prox_fan as T

pf = T.pf
LEVELS = [[1, 1188], [2, 4017]]
CURVE = [[45, 1200], [60, 2000], [65, 2600], [70, 4017]]


class Fan:
    def __init__(s, hw, clock, jitter, seed):
        s.hw, s.clock, s.r, s.t, s.q = hw, clock, 4017.0, clock.t, [4017.0] * 2
        s.rng, s.jit = random.Random(seed), jitter

    def __call__(s):
        dt, s.t = s.clock.t - s.t, s.clock.t
        if dt > 0:
            s.q.append(s.hw.model_rpm())
            goal = s.q.pop(0)
            k = 1 + s.rng.uniform(-s.jit, s.jit)
            rate = min((220.0 if goal > s.r else 210.0) * k, abs(goal - s.r) / 6.0)
            s.r += rate * dt * (1 if goal > s.r else -1)
        return int(s.r)


class S(T.Base):
    def runTest(self):
        pass


def run(temp, secs=1800, jitter=0.0, seed=1, hot_c=70, **kw):
    s = S()
    s.setUp()
    try:
        pf.write_json_atomic(pf.CALIB, dict(pf.read_json(pf.CALIB), levels=LEVELS, ec_auto_rpm=1910))
        s.hw.state_rpm = {1: 1188, 2: 4017}
        pf.write_json_atomic(pf.PROBE, dict(pf.read_json(pf.PROBE), ec_auto_rpm=1910))
        clk = s.clock
        f = temp if callable(temp) else (lambda t: temp)
        t_start = clk.t
        s.hw.temp_c = lambda: min(f(clk.t), 60) if clk.t - t_start < 30 else f(clk.t)  # start at the session's start_max_c 65 or under
        s.hw.fan = Fan(s.hw, clk, jitter, seed)
        c = s.started(levels=LEVELS, ec_auto_rpm=1910, curve=CURVE, thermal_high_c=70, thermal_release_c=67,
                      thermal_release_s=5, hot_c=hot_c, hot_hold_s=10, crit_c=80 if hot_c <= 80 else 95,
                      start_max_c=65, **kw)
        rec, trip, n = [], None, 0
        while len(rec) <= secs:  # T6 counts only verified curve operation: 1,801 records span 1,800 s
            n += 1
            try:
                s.tick(c)
            except pf.Fault as e:
                trip = f"{e} at {n} s"
                break
            if c.verified:
                rec.append((clk.t, s.hw.firmware_rpm(), c.target, c.th_high))
        if trip:
            return dict(trip=trip)
        m = [r[0] for r in rec]
        worst = 0.0
        for i in range(len(rec)):
            if m[i] - m[0] < 300:
                continue
            win = [r for r in rec if m[i] - 300 < r[0] <= m[i]]
            mr, mt = st.mean(r[1] for r in win), st.mean(r[2] for r in win)
            worst = max(worst, abs(mr - mt) / mt)
        sw, t = [], m[0] + 300
        while t + 30 <= m[-1]:
            w = [r[1] for r in rec if t <= r[0] < t + 30]
            sw.append(max(w) - min(w))
            t += 30
        sw.sort()
        p95 = sw[math.ceil(0.95 * len(sw)) - 1]
        return dict(worst=round(worst * 100, 1), med=st.median(sw), p95=p95, tr=c.transitions, nsw=len(sw),
                    hi=sum(r[3] for r in rec), tgt=round(st.mean(r[2] for r in rec[300:])), trip="none")
    finally:
        s.tearDown()


def wander(lo, hi, period):
    return lambda t: lo + (hi - lo) * (0.5 + 0.5 * math.sin(2 * math.pi * t / period))


# Session settings (hot_c 70 for 10 s, crit_c 80); the 64-71 C wander runs twice: as the session would (a hot
# trip ends it) and, labelled a modulation-only counterfactual, with hot_c 88.
SCEN = [("52 C", 52, 70), ("60 C", 60, 70), ("63 C", 63, 70), ("67 C", 67, 70), ("69 C", 69, 70),
        ("wander 58-66 C / 240 s", wander(58, 66, 240), 70), ("wander 64-71 C / 180 s", wander(64, 71, 180), 70),
        ("wander 64-71 C / 180 s, counterfactual hot_c 88", wander(64, 71, 180), 88)]
VARIANTS = [("no feedback (fb_gain 0; thermal priority still on)", {"fb_gain": 0}), ("P only", {"fb_int_s": 0}),
            ("P + I 30 s", {})]
if __name__ == "__main__":
    print("scenario | variant | jitter | mean target | worst 5-min % | 30 s p2p median | p95 | 30 s windows | "
          "transitions | thermal-priority s | hot trip")
    for name, temp, hot in SCEN:
        for vname, kw in VARIANTS:
            for j in (0.0, 0.15):
                r = run(temp, jitter=j, hot_c=hot, **kw)
                if r["trip"] != "none":
                    print(f"{name} | {vname} | {j} | - | - | - | - | - | - | - | {r['trip']}")
                else:
                    print(f"{name} | {vname} | {j} | {r['tgt']} | {r['worst']} | {r['med']} | {r['p95']} | {r['nsw']} | "
                          f"{r['tr']} | {r['hi']} | none")
