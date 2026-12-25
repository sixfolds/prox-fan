"""CI: every one of these deliberate faults in session-r14 must fail a test. Works on copies; needs POSIX for the last ones."""
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P, S = "protect.py", "steps.py"
M = [(P, "now - self.valid_at >= 5:", "False:"), (P, "0 <= now - e[\"at\"] < 30", "True"), (P, "e.get(\"invocation\") == self.inv and pf", "pf"),
 (P, 'A.owe("full", "lost", self.valid_at + 5, ANSWER_S, "no valid controller cycle for 5 s")', "pass"),
 (P, "self.zeros >= 2", "self.zeros >= 9"), (P, "now - self.low >= 3", "False"), (P, "now - self.under >= 5", "False"), (P, "now - self.short >= 20", "now - self.short >= 2"),
 (P, "now - self.short >= 20", "False"), (P, "now - self.hot >= 15", "False"), (P, "if t >= HOT_C and self.est_at is None:", "if t >= HOT_C:"),
 (P, "self.pbad >= 2 and state in", "self.pbad >= 1 and state in"), (P, "        elif self.pbad >= 2:", "        elif False:"), (P, "if now - self.pow_at >= BEAT_S:", "if False:"),
 (P, 'if mode == "moving" and now - since > MOVING_S:', "if False:"), (P, "on and now - self.guard_at >= 5", "on and now - self.guard_at >= 15"),
 (P, 'self.gstate == "active" and now - self.guard_at >= 15', "False"), (P, "if g.get(\"emergency\") is not None:", "if False:"),
 (P, "now - self.inhibit_since >= 5", "False"), (P, "if age is not None and age >= BEAT_S:", "if False:"), (P, "elif now - self.stop_since >= 15:", "elif False:"),
 (P, "attend_age is None or attend_age > ATTEND_S", "attend_age is None"), (P, "if now - self.vm_at > VM_S:", "if False:"), (P, "self.squeezed >= 3", "False"),
 (P, "self.ovr_at, 3 if on else 10", "self.ovr_at, 10"), (P, "self.est_at < self.dis_at <= t0", "self.est_at < self.dis_at"),
 (P, "at <= d[\"by\"] or capped):\n                meet(d, f\"{self.me}: full", "True):\n                meet(d, f\"{self.me}: full"), (P, 'self.proof.at(d["since"]) if', "self.proof.at(0) if"),
 (P, "due = [d for d in left if now >= d[\"by\"]]", "due = left"), (P, "due = [d for d in left if now >= d[\"by\"]]", "due = left[:1] if left and now >= left[-1]['by'] else []"),
 (P, 'elif d["kind"] == "heat" and self.cooler', "elif self.cooler"), (P, "self.at - max(self.since, since) >= 5", "True"),
 (P, 'else {"kind": "power", "name": "unreadable", "since": 0.0, "by": 0.0,', 'else {"kind": "power", "name": "unreadable", "since": 0.0, "by": 1e18,'),
 (P, "if not again or (key in self.LOSSES and", "if not again or (False and"), (P, "clock() - self.abort_at < self.ABORT_S", "True"),
 (P, 'if how == "success exited 0" and retired(name, env("INVOCATION_ID")):', 'if how == "success exited 0":'),
 (P, 'if how == "success exited 0" and retired(name, env("INVOCATION_ID")):', 'if retired(name, env("INVOCATION_ID")):'),
 (P, "min(now, h[\"mono\"] + BEAT_S)", "now"), (P, "elif inv and inv != self.inv:", "elif False:"),
 (S, "(done - start_us) / 1e6 >= 289", "True"), (S, "t > start_us > 0", "True"), (S, "if off >= 2:", "if off >= 1:"), (S, "high = high or hot >= 2", "high = high or hot >= 1"),
 (S, "if at - low >= 5:", "if at - low >= 9:"), (S, "span >= seconds - 2.5", "True"), (S, 'run[-1]["obs_mono"] - r["obs_mono"] > 2.5', "False"),
 (S, 'need(found == x["found"] and', "need("), (S, 'm["late"] is False', "True"), (S, 'if d["since"] < since:', "if False:"),
 (S, 's["unwell"] is None, f"unwell', 'True, f"unwell'), (S, 'need(s["mode"] == mode and', "need("), (S, ' and s["ovr"] is True, "full speed is not', ', "full speed is not'),
 (S, 'and pf.load_ok() == 0', ""), (S, 'or n == "t6" and "FAIL" in verdicts(n)', ""), (S, 'if a[0] in ("load", "fault") and verdicts("listen-surged")', "if False"),
 (S, "    n, end = 0, clock() + 1200", "    n, end = 2, clock() + 1200"), (S, 'n = n + 1 if s["temp"] <= 55 else 0', 'n = n + 1 if s["temp"] <= 55 else n'),
 (S, "        left_by_watcher()\n        return rec\n    try", "        return rec\n    try"), (S, 'raise Kept(f"NOT STARTED: {state()[\'unwell\']}")', "pass"),
 (S, 'not os.path.exists(f"{pr.RUN}/tripped") and not os.path.exists(pf.INHIBIT), f"more', 'True, f"more'),
 # these need the POSIX tests
 (S, '((1, "short_term"), (0, "long_term"))', '((0, "long_term"), (1, "short_term"))'), (S, "            self.caps()\n", ""), (S, "            pr.owe(\"power\", \"restore\"", "            0 and pr.owe(\"power\", \"restore\""),
 (S, "need(self.noted() == self.trips and not pr.duties()", "need(True"), (S, 'need(pr.rpm() >= pr.FULL_RPM and pr.override() is True', "need(True"),
 (P, "> CAP_W * 1_000_000", "!= CAP_W * 1_000_000"), (P, '("long_term", "short_term") and int', '("long_term", "short_term", "peak_power") and int'), (P, "t.join(1)", "t.join()"),
 (P, 'and rd(zone + "/enabled") == "1"', "")]


def run(i):
    f, a, b = M[i]
    d = tempfile.mkdtemp()
    for x in ("bin", "session-r11", "session-r14"):
        shutil.copytree(f"{ROOT}/{x}", f"{d}/{x}", ignore=shutil.ignore_patterns("__pycache__"))
    p = f"{d}/session-r14/{f}"
    s = open(p, encoding="utf-8", newline="").read()
    if s.count(a) != 1:
        return i, f"PATTERN x{s.count(a)}"
    open(p, "w", encoding="utf-8", newline="").write(s.replace(a, b))
    try:
        r = subprocess.run([sys.executable, "-m", "unittest", "test_protect.py", "test_steps.py"], cwd=f"{d}/session-r14", capture_output=True, timeout=90, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1")).returncode
    except subprocess.TimeoutExpired:
        r = "timeout"
    shutil.rmtree(d, ignore_errors=True)
    return i, "SURVIVED" if r == 0 else "caught"


with ThreadPoolExecutor(6) as ex:
    out = list(ex.map(run, range(len(M))))
for i, r in out:
    if r != "caught":
        print(r, i, M[i][:2], "->", M[i][2][:80])
print(sum(r == "caught" for _, r in out), "of", len(M), "caught")
sys.exit(any(r != "caught" for _, r in out))
