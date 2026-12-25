"""CI: every one of these deliberate faults in session-r14 must fail an assertion of a test. Works on copies; needs POSIX for some of them.
A run that does not run every test (import error, crash, time out) is a failure of this experiment, not a caught fault."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P, S = "protect.py", "steps.py"
TOTAL = json.load(open(f"{ROOT}/session-r14/totals.json"))["session"]
M = [  # what is judged
 (P, "stuck = quiet is not None and now - quiet >= 5", "stuck = False"), (P, "self.valid_at if self.valid_at is not None else self.dis_at", "self.valid_at"),
 (P, '0 <= now - e["at"] < 30', "True"), (P, 'e.get("invocation") == self.inv and pf', "pf"),
 (P, 'A.owe("full", "lost", quiet + 5, ANSWER_S, "no valid controller cycle for 5 s")', "pass"), (P, "self.zeros >= 2", "self.zeros >= 9"),
 (P, "now - self.low >= 3", "False"), (P, "now - self.under >= 5", "False"), (P, "now - self.short >= 20", "now - self.short >= 2"), (P, "now - self.short >= 20", "False"),
 (P, "now - self.hot >= 15", "False"), (P, "if t >= HOT_C and self.est_at is None:", "if t >= HOT_C:"), (P, 'self.pbad >= 2 and state in ("capped", "low")', "False"),
 (P, 'self.pbad >= 2 and state not in', "self.pbad >= 1 and state not in"), (P, 'self.pbad >= 2 and state not in ("capped", "low")', "False"),
 (P, 'self._power_lost(now - since["power"] >= BEAT_S', "self._power_lost(False"), (P, "(on and now - self.guard_at >= 5)", "(on and now - self.guard_at >= 15)"),
 (P, "(self.gstate in ON and now - self.guard_at >= 15)", "False"), (P, 'if g.get("emergency") is not None:', "if False:"),
 (P, 'A.owe("heat" if on else "full", "guard"', '0 and A.owe("heat" if on else "full", "guard"'), (P, "now - self.inhibit_since >= 5", "False"),
 (P, "if age is not None and age >= BEAT_S:", "if False:"), (P, 'self._while("stop", now - self.stop_since >= 15', 'self._while("stop", False'),
 (P, "attend_age is None or attend_age > ATTEND_S", "attend_age is None"), (P, 'if now - self.at["vm"] > VM_S:', "if False:"), (P, 'if now - self.at["host"] > HOST_S:', "if False:"),
 (P, "self.squeezed >= 3", "False"), (P, '("ovr", 3 if on else 10', '("ovr", 10'), (P, "self.est_at < self.dis_at <= t0", "self.est_at < self.dis_at"),
 (P, "self.dis_at = (self.dis_at or oa) if", "self.dis_at = oa if"), (P, "            self.live.pop(key, None)", "            pass"),
 (P, 'self.loads = sorted({*units, *(["unreadable"] if self.workers is None else self.workers)})', "self.loads = units"), (P, "elif inv and inv != self.inv:", "elif False:"),
 # who answers
 (P, "if at is not None and (at <= d[\"by\"] or capped):", "if at is not None:"), (P, 'self.proof.at(d["since"]) if', "self.proof.at(0) if"),
 (P, 'due = [d for d in self.left if now >= d["by"]]', "due = self.left"), (P, 'due = [d for d in self.left if now >= d["by"]]', "due = self.left if all(now >= d['by'] for d in self.left) else []"),
 (P, 'elif d["kind"] == "heat" and self.cooler', "elif self.cooler"), (P, "self.at - max(self.since, since) >= 5", "True"),
 (P, 'else {"kind": "power", "name": "unreadable", "since": 0.0, "by": 0.0,', 'else {"kind": "power", "name": "unreadable", "since": 0.0, "by": 1e18,'),
 (P, 'x["by"] <= d["by"] for x in self.owed.values()', "True for x in self.owed.values()"), (P, 'if mode == "moving" and clock() - since > MOVING_S and', "if False and"),
 (P, "            self.want, start, self.aborting = reason, not self.aborting, True", "            self.want, start, self.aborting = reason if not self.aborting else None, not self.aborting, True"),
 (P, 'if how == "success exited 0" and retired(name, env("INVOCATION_ID")):', 'if how == "success exited 0":'),
 (P, 'if how == "success exited 0" and retired(name, env("INVOCATION_ID")):', 'if retired(name, env("INVOCATION_ID")):'), (P, 'min(now, h["mono"] + BEAT_S)', "now"),
 # the caps
 (P, "> CAP_W * 1_000_000", "!= CAP_W * 1_000_000"), (P, 'in ("long_term", "short_term") and int', 'in ("long_term", "short_term", "peak_power") and int'),
 (P, 'and rd(zone + "/enabled") == "1"', ""), (P, "            self.jobs.put((key, fn, args))", "            pass"), (P, "        self.last, self.tries = clock(), self.tries + 1", "        self.last, self.tries = clock(), self.tries + 1; rapl()"),
 # the two processes
 (P, "j.proof.at(asked) is not None", "True"), (P, 'silent or inv is not None and inv == left\n', "silent\n"), (P, "silent and inv not in (left, told)", "silent and inv != told"),
 (P, "j is not None and j.on is False and", "j is None or j.on is False and"), (S, "not unread(s) and not s", "not s"),
 (S, 'need(wait(fresh, 20), "the keeper', 'need(True, "the keeper'), (S, 'start_unit("keeper")  # it finds', "pass  # it finds"),
 # the steps' judgements
 (S, "(done - start_us) / 1e6 >= 289", "True"), (S, "t > start_us > 0", "True"), (S, 'and result == "success"', 'and result in ("success", "")'), (S, "if off >= 2:", "if off >= 1:"),
 (S, "high = high or hot >= 2", "high = high or hot >= 1"), (S, "if at - low >= 5:", "if at - low >= 9:"), (S, "span >= seconds - 0.2", "True"), (S, 'run[-1]["obs_mono"] - r["obs_mono"] > 2.5', "False"),
 (S, "not 0 < at - (recs[-1].get(\"obs_mono\") or 0) <= 2.5", "False"), (S, "for r in [last, *reversed(recs)]:", "for r in reversed(recs):"), (S, 'last.get("nonce"), last.get("policy")', 'c["nonce"], last.get("policy")'),
 (S, '-1 <= at - g["mono"] <= 3', "True"), (S, "if worst > limit + 1:", "if False:"), (S, 'rows_[0]["lost_lines"] != rows_[-1]["lost_lines"]', "False"), (S, "if v and clock() <= end:", "if v:"),
 (S, 'need(found == x["found"] and', "need("), (S, "    if got != found:", "    if False:"), (S, 'all(x["late"] is False for x in m.values())', 'any(x["late"] is False for x in m.values())'),
 (S, 'if d["since"] < since:', "if False:"), (S, 's["unwell"] is None, f"unwell', 'True, f"unwell'), (S, 'need(s["mode"] == mode and', "need("),
 (S, ' and s["ovr"] is True, "full speed is not', ', "full speed is not'), (S, "need(not old and not unread(s),", "need(not unread(s),"), (S, 'need(not s["critical"],', "need(True,"),
 (S, "and pf.load_ok() == 0", ""), (S, "    n, end = 0, clock() + 1200", "    n, end = 2, clock() + 1200"), (S, 'n = n + 1 if s["temp"] <= 55 else 0', 'n = n + 1 if s["temp"] <= 55 else n'),
 (S, "        left_by_watcher()\n        return rec\n    try", "        return rec\n    try"), (S, "raise Kept(f\"NOT STARTED: {state()['unwell']}\")", "pass"),
 (S, 'not os.path.exists(f"{pr.RUN}/tripped") and not os.path.exists(pf.INHIBIT), f"more', 'True, f"more'),
 # their order and verdicts
 (S, 'if v in ("FAIL", "STOP") and n != "abandon"]', 'if v == "FAIL" and n != "abandon"]'), (S, '.get("verdict", "STOP")', '.get("verdict", "INCOMPLETE")'),
 (S, 'if x[0] == "t6"), default=0):]', "if False), default=0):]"), (S, "for n, _, d in h) > 1:", "for n, _, d in h) > 2:"), (S, "need(not unresolved(),", "need(True,"),
 (S, "    except Refused as e:\n        verdict, text, code = \"INCOMPLETE\", str(e), 3\n", ""), (S, 'if s in ("inactive", "failed") and pf.loads_quiet():\n            rest(', 'if s in ("inactive", "failed") and pf.loads_quiet():\n            str('),
 (S, 'verdict, text, code = "STOP", f"{text}; the evidence was not written: {e!r}; {attempt(repr(e), False)}", 1', "pass"),
 # stock power back; these need the POSIX tests
 (S, '((1, "short_term"), (0, "long_term"))', '((0, "long_term"), (1, "short_term"))'), (S, "            self.caps()\n", ""), (S, '            pr.owe("power", "restore"', '            0 and pr.owe("power", "restore"'),
 (S, "need(self.noted() == self.trips,", "need(True,"), (S, "need(pr.rpm() >= pr.FULL_RPM and pr.override() is True", "need(True"), (S, 'h["owed"] or h["writers"] or h["aborting"]', 'h["owed"] or h["aborting"]'),
 (S, 'and not pr.duties() and quiet_aborts(), "a cap', 'and not pr.duties(), "a cap'), (S, 'need(s["unwell"] is None and s["on"] is False', 'need(s["on"] is False'),
 (S, 'need(mode == "moving" and token == self.token', "need(True"), (S, "            sound(False, tripped=True)\n        except", "        except")]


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
        r = subprocess.run([sys.executable, "-m", "unittest", "test_protect.py", "test_steps.py"], cwd=f"{d}/session-r14", capture_output=True, text=True, timeout=240, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    except subprocess.TimeoutExpired:
        return i, "TIMEOUT"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    if not re.search(rf"^Ran {TOTAL} tests in ", r.stderr, re.M):
        return i, "NOT EVERY TEST RAN"
    if r.returncode == 0:
        return i, "SURVIVED"
    return i, "caught" if re.search("^AssertionError", r.stderr, re.M) else "ONLY ERRORS"


with ThreadPoolExecutor(6) as ex:
    out = list(ex.map(run, range(len(M))))
for i, r in out:
    if r != "caught":
        print(r, i, M[i][:2], "->", M[i][2][:80])
print(sum(r == "caught" for _, r in out), "of", len(M), "caught")
sys.exit(any(r != "caught" for _, r in out))
