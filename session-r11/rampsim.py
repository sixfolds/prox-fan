"""Revision 12 controller (the real class) at the session settings against two fan models: the four-command response
fitted to T6's records ("recorded", valid at 1,950-3,530 RPM) and a plain ramp with a lag, each with variations; judged with the T6r11 limits: worst rolling 5-min tracking 15 %, 30 s fan peak-to-peak median 300 and p95 600 RPM.
Fixed targets come from fixed temperatures; "loop" closes an assumed heat loop at 30 W (T6: 2,577 RPM held 66.9 C; full
speed about 47 C; "cool loop": 5 C less, as at the close of T6r11; assumed 60 s time constant) with 1.7 C of reading noise, as measured around T6's trend.
Run from the prox-fan folder: py -3 session-r11/rampsim.py"""
import json, math, os, random, statistics as st, sys
sys.path.insert(0, "tests")
import test_prox_fan as T

pf = T.pf
LEVELS = [[1, 1188], [2, 4017]]
SESSION = dict(levels=LEVELS, ec_auto_rpm=1910, curve=[[45, 2200], [70, 4017]], ema_tau_s=30, shortfall_ratio=0.75, thermal_high_c=70, thermal_enter_n=2,
               thermal_release_c=67, thermal_release_s=5, hot_c=70, hot_hold_s=10, crit_c=80, start_max_c=65)
FANS = {"identified": {}, "25 % slower": {"up": 250, "down": 250}, "25 % faster": {"up": 420, "down": 420},
        "up 23 % over down": {"up": 370, "down": 300}, "down 23 % over up": {"up": 300, "down": 370},
        "lag 2 s": {"lag": 2}, "lag 5 s": {"lag": 5}, "rate jitter 15 % per tick": {"jit": 0.15}, "drifts up 40 RPM/s under 2,000": {"low": 40}}
TEMPS = (44, 48, 52, 58, 64, 65, 66, 67, 68, 69, "62-68 wave", "T6 r12 replay", "60, 70 for 5 s (exploratory)", "loop", "cool loop")
WAVES = [f"62-68 wave of {p} s, phase {ph}/3 (exploratory)" for p in (105, 110, 115, 120) for ph in range(3)]  # review 28, 217: known to exceed the median
REPLAY = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures/t6r12-temps.json")))  # every reading of T6, 2026-12-25: eight 1 s blips to 70-74 C
assert len(REPLAY) == 1806 and sum(t >= 70 for t in REPLAY) == 8 and not any(min(p) >= 70 for p in zip(REPLAY, REPLAY[1:])), "replay fixture"
RECORDED = {"recorded": {}, "recorded, end drift 30": {"drift": 30}, "recorded, end drift 20": {"drift": 20}, "recorded, 10 % slower": {"scale": 0.9},
            "recorded, 10 % faster": {"scale": 1.1}, "recorded, 20 % faster": {"scale": 1.2}}


class JitterFan(T.RampFan):
    def __init__(self, *a, jit=0.0, low=0.0, **kw):
        super().__init__(*a, **kw)
        self.jit, self.low, self.rng, self.base = jit, low, random.Random(1), (self.up, self.down)

    def run(self, dt, state):
        k = 1 + self.rng.uniform(-self.jit, self.jit)
        self.up, self.down = (x * k for x in self.base)
        if self.pos < 2000:  # seen in T6 while alternating at low speed: 5-37 RPM/s
            self.pos += self.low * dt
        return super().run(dt, state)


class S(T.Base):
    def runTest(self):
        pass


def run(temp, fan, secs=1800, cls=JitterFan, **over):
    s = S()
    s.setUp()
    try:
        pf.write_json_atomic(pf.CALIB, dict(pf.read_json(pf.CALIB), levels=LEVELS, ec_auto_rpm=1910))
        pf.write_json_atomic(pf.PROBE, dict(pf.read_json(pf.PROBE), ec_auto_rpm=1910))
        s.hw.state_rpm = {1: 1188, 2: 4017}
        f = s.hw.fan = cls(s.hw, s.clock, lo=1070.0, hi=4017.0, start=4017.0, **fan)
        rng, heat = random.Random(5), [48.0]
        s.hw.temp_c = lambda: float(round(heat[0] + rng.gauss(0, 1.7)))
        c, rec = s.started(**dict(SESSION, **over)), []
        while len(rec) <= secs:
            n = len(rec)
            if not isinstance(temp, str):
                s.hw.temp_c = min(temp, 55 + n // 5)  # from the 55 C gate up to a plateau, 1 C every 5 s
            elif temp == "62-68 wave":  # across the start and end of the high band, 5 min period
                s.hw.temp_c = float(round(65 + 3 * math.sin(n * math.tau / 300)))
            elif temp in WAVES:
                p, ph = int(temp.split()[3]), int(temp.split()[6][0])
                s.hw.temp_c = float(min(65, 55 + n // 5) if n < 50 else round(65 + 3 * math.sin(math.tau * ((n - 50) / p + ph / 3))))
            elif temp == "T6 r12 replay":  # as recorded, whatever the fan does
                s.hw.temp_c = float(REPLAY[n])
            elif temp == "60, 70 for 5 s (exploratory)":  # thermal priority every 2 min: it must surge, so no T6 pass is expected
                s.hw.temp_c = 70.0 if n % 120 >= 115 else 60.0
            try:
                s.tick(c)
            except pf.Fault as e:
                return f"FAULT {e}"
            eq = (42 if temp == "cool loop" else 47) + 20 * ((1 / max(1000, f.r) - 1 / 5600) / (1 / 2577 - 1 / 5600)) ** 0.8
            heat[0] += (eq - heat[0]) / 60
            if c.verified:
                assert not c.th_high or (c.cur_state, c.demand) == (2, 4017), "thermal priority without the top state"
                rec.append((s.hw.firmware_rpm(), c.target, c.th_high, c.temp))
        y, g = [r[0] for r in rec], [r[1] for r in rec]
        worst = max(abs(sum(y[i - 300:i]) - sum(g[i - 300:i])) / sum(g[i - 300:i]) for i in range(300, len(rec) + 1))
        sw = sorted(max(y[i:i + 30]) - min(y[i:i + 30]) for i in range(300, len(rec) - 29, 30))
        med, p95 = st.median(sw), sw[math.ceil(0.95 * len(sw)) - 1]
        ok = worst <= 0.15 and med <= 300 and p95 <= 600
        return (f"{st.mean(g[300:]):.0f} | {st.mean(y[300:]):.0f} | {worst:.1%} | {med:.0f} | {p95} | "
                f"{sum(r[2] for r in rec)} | {max(r[3] for r in rec[300:]):.0f} | {'PASS' if ok else 'over'}")
    finally:
        s.tearDown()


if __name__ == "__main__":
    print("temperature | fan | mean target | mean fan | worst 5-min | 30 s p2p median | p95 | thermal-priority s | max C | limits")
    for temp in (*TEMPS, *WAVES):
        for cls, fans in ((T.RecordedFan, RECORDED), (JitterFan, FANS))[:1 if temp in WAVES else 2]:
            for name, fan in fans.items():
                print(f"{temp} | {name} | {run(temp, fan, cls=cls)}", flush=True)
