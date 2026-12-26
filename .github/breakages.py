"""CI: every one of these deliberate faults in session-r14 must fail an assertion of the test that is there for it (breakages.json: the change and
the names of those tests). Works on copies; needs POSIX for some of them. A run that does not run every test, skips one or ends in another
way (import error, crash, time out) is a failure of this experiment, not a caught fault. `breakages.py N...` runs only these, `list` prints what failed."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

if os.environ.get("GITHUB_ACTIONS") != "true":
    sys.exit("runs on GitHub Actions only: it repeats the whole test set for every fault")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P, S = "protect.py", "steps.py"
TOTAL = json.load(open(f"{ROOT}/session-r14/totals.json"))["session"]
M = [  # what is judged, who answers, the caps, the two processes, the steps' judgements, their order, stock power back (that needs the POSIX tests)
 (P, "stuck = quiet is not None and now - quiet >= 5", "stuck = False"),
 (P, "(mode in (\"ending\", \"stopped\") or not there)", "(mode == \"never\")"),
 (P, "(mode in (\"ending\", \"stopped\") or not there)", "(mode == \"ending\")"),
 (P, "if not there and not over:", "if not there:"),
 (P, "        self._boost(s, clock())  # before", "        # before"),
 (P, "not (first or nonce == self.nonce)", "False"),
 (P, "(x[\"kind\"], x[\"name\"], x.get(\"of\")) == (kind, name, of)", "(x[\"kind\"], x[\"name\"]) == (kind, name)"),
 (S, " and not kept  #", "  #"),
 (S, " and kept[-1:] == [v]", ""),
 (S, " and c in known and", " and"),
 (S, "back in known[known.index(c) + 1:]", "a_name(back)"),
 (S, " and a_name(y[\"tried\"]) and bool(y[\"there\"]) and not y[\"halted\"]", ""),
 (P, "self.valid_at if self.valid_at is not None else self.took", "self.valid_at"),
 (P, "0 <= now - e[\"at\"] < 30", "True"),
 (P, "e.get(\"invocation\") == self.inv and pf", "pf"),
 (P, "A.owe(\"full\", \"lost\", quiet + 5, ANSWER_S, \"no valid controller cycle for 5 s\")", "pass"),
 (P, "self.zeros >= 2", "self.zeros >= 9"),
 (P, "now - self.low >= 3", "False"),
 (P, "now - self.under >= 5", "False"),
 (P, "now - self.short >= 20", "now - self.short >= 2"),
 (P, "now - self.short >= 20", "False"),
 (P, "now - self.hot >= 15", "False"),
 (P, "if t >= HOT_C and self.est_at is None:", "if t >= HOT_C:"),
 (P, "self.pbad >= 2 and state in (\"capped\", \"low\")", "False"),
 (P, "self.pbad >= 2 and state not in", "self.pbad >= 1 and state not in"),
 (P, "self.pbad >= 2 and state not in (\"capped\", \"low\")", "False"),
 (P, "self._power_lost(now - since[\"power\"] >= BEAT_S", "self._power_lost(False"),
 (P, "(on and now - self.guard_at >= 5)", "(on and now - self.guard_at >= 15)"),
 (P, "(self.gstate in ON and now - self.guard_at >= 15)", "False"),
 (P, "A.owe(\"heat\" if kind == \"heat\" else \"full\", f\"guard", "A.owe(\"heat\", f\"guard"),
 (P, "A.owe(\"heat\" if kind == \"heat\" else \"full\", f\"guard", "0 and A.owe(\"heat\" if kind == \"heat\" else \"full\", f\"guard"),
 (P, "            if self.on and self.took is None:\n                self.took = self.dis_at", "            self.took = self.dis_at"),
 (P, "if on is False and self.est_at is None and not A.owing(\"full\"):", "if False:"),
 (P, "        if self.on is False and self.est_at is None:  # with", "        if False:  # with"),
 (P, "bool(on) and o[\"mode\"][0] == \"capped\"", "False"),
 (P, " or self.units[u][\"Job\"] not in (\"\", \"0\"))]", ")]"),
 (P, "now - self.inhibit_since >= 5", "False"),
 (P, "if age is not None and age >= BEAT_S:", "if False:"),
 (P, "self._while(\"stop\", now - self.stop_since >= 15", "self._while(\"stop\", False"),
 (P, "attend_age is None or attend_age > ATTEND_S", "attend_age is None"),
 (P, "if now - self.at[\"vm\"] > VM_S:", "if False:"),
 (P, "if now - self.at[\"host\"] > HOST_S:", "if False:"),
 (P, "self.squeezed >= 3", "False"),
 (P, "(\"ovr\", 3 if on else 10", "(\"ovr\", 10"),
 (P, "self.est_at < self.dis_at <= t0", "self.est_at < self.dis_at"),
 (P, "self.dis_at = (self.dis_at or oa) if", "self.dis_at = oa if"),
 (P, "            self.live.pop(key, None)", "            pass"),
 (P, "elif inv and inv != self.inv:", "elif False:"),
 (P, "if at is not None and (at <= d[\"by\"] or capped):", "if at is not None:"),
 (P, "self.proof.at(d[\"since\"]) if", "self.proof.at(0) if"),
 (P, "due = [d for d in self.left if now >= d[\"by\"]]", "due = self.left"),
 (P, "due = [d for d in self.left if now >= d[\"by\"]]", "due = self.left if all(now >= d['by'] for d in self.left) else []"),
 (P, "elif d[\"kind\"] == \"heat\" and self.cooler", "elif self.cooler"),
 (P, "self.at - max(self.since, since) >= pf.HEAT_COOL_S", "True"),
 (P, "else {\"kind\": \"power\", \"name\": \"unreadable\", \"since\": 0.0, \"by\": 0.0,", "else {\"kind\": \"power\", \"name\": \"unreadable\", \"since\": 0.0, \"by\": 1e18,"),
 (P, "x[\"by\"] <= d[\"by\"] for x in self.owed.values()", "True for x in self.owed.values()"),
 (P, "if moving is not None and clock() - moving[0] > MOVING_S:", "if False:"),
 (P, "            self.want, start, self.aborting = reason, not self.aborting, True", "            self.want, start, self.aborting = reason if not self.aborting else None, not self.aborting, True"),
 (P, "if pf.is_num(h.get(\"mono\")) and h[\"mono\"] + BEAT_S < now:", "if False:"),
 (P, "self.capper.crew.send((\"store\",), self._look, most=1, here=False)", "try:\n            self._look()\n        except OSError:\n            pass"),
 (P, "            elif here:\n                self.undone.append(job)", "            elif here:\n                pass"),
 (P, "moving=(self.enf.moving or (None, None))[1])", "moving=None)"),
 (P, "> CAP_W * 1_000_000", "!= CAP_W * 1_000_000"),
 (P, "in (\"long_term\", \"short_term\") and int", "in (\"long_term\", \"short_term\", \"peak_power\") and int"),
 (P, "and rd(zone + \"/enabled\") == \"1\"", ""),
 (P, "                lane[0] += 1\n                lane[1].put(job)", "                lane[0] += 1"),
 (P, "        self.last, self.tries = clock(), self.tries + 1", "        self.last, self.tries = clock(), self.tries + 1; rapl()"),
 (P, "silent or inv is not None and inv == left\n", "silent\n"),
 (P, "silent and inv not in (left, told)", "silent and inv != told"),
 (S, "not unread(s) and not s", "not s"),
 (S, "need(wait(fresh, 20), \"the keeper", "need(True, \"the keeper"),
 (S, "and result == \"success\"", "and result in (\"success\", \"\")"),
 (S, "[\"no records\"]", "[]"),
 (S, "bad.append({\"seq\": recs[n - 1][\"seq\"] + 1, \"missing\": True})", "pass"),
 (S, "thermal_errors([*recs, rec[\"last\"]])", "thermal_errors(recs)"),
 (S, "last.get(\"cycle_seq\") != recs[-1][\"seq\"] + 1 or", ""),
 (S, "run[-1][\"seq\"] != r[\"seq\"] + 1 or", ""),
 (S, "if (r.get(\"valid\") is not True or r.get(\"temp_c\")", "if (r.get(\"temp_c\")"),
 (S, "    established()\n    need(at_rest()", "    need(at_rest()"),
 (S, "g.get(\"owes\") == {} and", ""),
 (S, "if abs(b - a) > 2.0:", "if b - a > 2.0:"),
 (S, "for at, t in seen if 0 <= at < 60]", "for at, t in seen if at < 60]"),
 (S, "high = high or hot >= 2", "high = high or hot >= 1"),
 (S, "if at - low >= 5:", "if at - low >= 9:"),
 (S, "run[-1][when] - r[when] > 2.5", "False"),
 (S, "not 0 < at - (recs[-1].get(\"obs_mono\") or 0) <= 2.5", "False"),
 (S, "for r in [dict(last, seq=last[\"cycle_seq\"]), *reversed(recs)]:", "for r in reversed(recs):"),
 (S, "last.get(\"nonce\"), last.get(\"policy\")", "c[\"nonce\"], last.get(\"policy\")"),
 (S, "-1 <= at - g[\"mono\"] <= 3", "True"),
 (S, "if worst > limit + 1:", "if False:"),
 (S, "rows_[0][\"lost_lines\"] != rows_[-1][\"lost_lines\"]", "False"),
 (S, "if v and clock() <= end:", "if v:"),
 (S, "need(found == x[\"found\"] and", "need("),
 (S, "all(x[\"late\"] is False for x in m.values())", "any(x[\"late\"] is False for x in m.values())"),
 (S, "if d[\"since\"] < since:", "if False:"),
 (S, "s[\"unwell\"] is None, f\"unwell", "True, f\"unwell"),
 (S, "need(s[\"mode\"] == mode and", "need("),
 (S, " and s[\"ovr\"] is True, \"full speed is not", ", \"full speed is not"),
 (S, "need(not s[\"critical\"],", "need(True,"),
 (S, "and pf.load_ok(True) == 0", ""),
 (S, "    n, end = 0, clock() + 1200", "    n, end = 2, clock() + 1200"),
 (S, "n = n + 1 if s[\"temp\"] <= 55 else 0", "n = n + 1 if s[\"temp\"] <= 55 else n"),
 (S, "        left_by_watcher()\n        return rec\n    try", "        return rec\n    try"),
 (S, "raise Kept(f\"NOT STARTED: {state()['unwell']}\")", "pass"),
 (S, "if before.get(\"controller\") == c[\"controller\"]:", "if False:"),
 (S, "        return rd(f\"{pr.RUN}/evidence\") == E", "        return True"),
 (S, "verdict == \"PASS\" and os.path.basename(D)[4:] in (\"close\", \"abandon\") and not closed", "False"),
 (S, "any(m == n and v == \"PASS\" for m, v, _ in h)  #", "[v for m, v, _ in h if m == n][-1:] == [\"PASS\"]  #"),
 (S, "if not t6_stands or", "if"),
 (S, ".get(\"verdict\", \"STOP\")", ".get(\"verdict\", \"INCOMPLETE\")"),
 (S, "if x[0] == \"t6\"), default=0):]", "if False), default=0):]"),
 (S, "need(not unresolved(),", "need(True,"),
 (S, "    except Refused as e:\n        verdict, text, code = \"INCOMPLETE\", str(e), 3\n", ""),
 (S, "if s in (\"inactive\", \"failed\") and pf.loads_quiet():\n            rest(", "if s in (\"inactive\", \"failed\") and pf.loads_quiet():\n            str("),
 (S, "verdict, text, code = \"STOP\", f\"{text}; the evidence was not written: {e!r}; {attempt(repr(e), False)}\", 1", "pass"),
 (S, "((1, \"short_term\"), (0, \"long_term\"))", "((0, \"long_term\"), (1, \"short_term\"))"),
 (S, "done = pr.rollback(self.capper, f\"restoration failed", "done = str(f\"restoration failed"),
 (S, "need(pr.rpm() >= pr.FULL_RPM and pr.override() is True", "need(True"),
 (S, "h[\"owed\"] or h[\"writers\"] or h[\"aborting\"] for h in beats)", "h[\"owed\"] or h[\"aborting\"] for h in beats)"),
 (S, "and not s[\"owed\"] and not pr.duties(), \"a cap", "and not s[\"owed\"], \"a cap"),
 (S, "need(quiet_aborts() and product_gone(),", "need(quiet_aborts(),"),
 (S, "need(quiet_aborts() and product_gone(),", "need(product_gone(),"),
 (S, "need(s[\"unwell\"] is None and pr.clock()", "need(pr.clock()"),
 (S, "need(mode == \"moving\" and token == self.token and all(h.get(\"moving\") == token for h in beats), \"the", "need(True, \"the"),
 (S, "            need(pr.clock() < self.end,", "            need(True,"),
 (S, "pr.clock() - s[\"at\"][\"vm\"] <= pr.VM_S and", ""),
 (S, "and here is not None and here <= pr.ATTEND_S, f", ", f"),
 (S, "pr.clock() - h[\"mono\"] < pr.BEAT_S for h in beats)", "True for h in beats)"),
 (S, "all((rj(f\"{pr.RUN}/{name}.hb\") or {}).get(\"moving\") == self.token for name in PROTECTORS)", "True"),
 (P, "if g.get(\"emergency\") is not None and self.ginv in self.lived:", "if False:"),
 (P, " and self.ginv in self.lived:", ":"),
 (P, "min(self.t0[\"mgr\"], self.t0[\"host\"]) > (self.stop_since or 0)", "True"),
 (P, "min(self.t0[\"mgr\"], self.t0[\"host\"]) > (self.stop_since or 0)", "min(self.at[\"mgr\"], self.at[\"host\"]) > (self.stop_since or 0)"),
 (P, "and self.workers == [] and not self.loads", "and not self.loads"),
 (P, "c.get(\"ActiveState\") in (\"inactive\", \"failed\") and c.get(\"Job\")", "c.get(\"Job\")"),
 (P, "set(self.workers) - set(pf.OWNER_UNITS))})", "())})"),
 (P, "why = f\"{HOT_C} C for 15 s and control goes on\"", "pass"),
 (P, "full is not None and now - full <= 5", "True"),
 (P, "j.t0[k] > asked and now - j.at[k] <= most", "now - j.at[k] <= most"),
 (P, "j.t0[k] > asked and now - j.at[k] <= most", "j.t0[k] > asked"),
 (P, "looked is not None and looked >= a[\"at\"] and", ""),
 (P, "not self.owed and self.proof.at(a[\"at\"]) is not None", "not self.owed"),
 (P, "not self.owed and self.proof.at(a[\"at\"]) is not None", "self.proof.at(a[\"at\"]) is not None"),
 (P, "or bool(self.enf.owed) or self.enf.wanted", "or bool(self.enf.owed)"),
 (S, "done - start_us / 1e6 >= 289", "True"),
 (S, "not began > start_us / 1e6 > 0", "not start_us"),
 (S, " or when(\"worker lost; ending load\") is not None", ""),
 (S, "not 0 <= out[\"end\"] - alive <= 2.5", "False"),
 (S, "list(range(first, last + 1))", "sorted(r[\"seq\"] for r in part)"),
 (S, "not all(0 < b - a <= 2.5 for a, b in zip(at, at[1:]))", "False"),
 (S, "t0 is not None and at[0] > t0 or", ""),
 (S, "got[older[-1] if older else 0:]", "got[older[-1] + 1 if older else 0:]"),
 (S, "if v in (\"FAIL\", \"STOP\") and n != \"abandon\"]", "if v == \"FAIL\" and n != \"abandon\"]"),
 (S, "(pf.INHIBIT + CLAIMED, f\"{of}/inhibit\")", "(pf.INHIBIT + CLAIMED,)"),
 (S, "phase is not None and phase.get(\"session\") == E and phase.get(\"invocation\") == os.environ.get(\"INVOCATION_ID\")", "False"),
 (S, "phase.get(\"session\") == E and", ""),
 (S, "and phase.get(\"invocation\") == os.environ.get(\"INVOCATION_ID\"):", ":"),
 (S, "n == name and os.path.exists(f\"{d}/attempted.json\") for", "n == name for"),
 (S, "n == name and os.path.exists(f\"{d}/attempted.json\") for", "False for"),
 (S, "need(self.noted() == self.before,", "need(True,"),
 (S, "token=pr.power_mode()[2])", "token=0)"),
 (S, "and quiet_aborts(\"steps.py step restore\")", ""),
 (S, "need(not curve or pf.load_ok() == 0,", "need(not curve or pf.load_ok(True) == 0,"),
 (S, "rj(pf.EVERYDAY_RUN) == was and", ""),
 (S, "g.get(\"pending\") is False and", ""),
 (S, "u.get(\"invocation\") is not None", "a.get(\"invocation\")"),
 (S, "need(rec.get(\"end\") == pf.EXIT_YIELD, f\"the curve ended", "need(True, f\"the curve ended"),
 (P, "if self.watts is not None:", "if self.watts is not None or self._read(\"energy\", now, now) or setattr(self, \"energy_to\", now):"),
 (S, "by_it and found.index(r) < found.index(abort)", "by_it"),
 (S, "need(not old, f", "need(True, f"),
 (S, "if get(\"demo\") != was:", "if False:"),
 (S, "if old or here is None or here > pr.ATTEND_S:", "if here is None or here > pr.ATTEND_S:"),
 (S, "if old or here is None or here > pr.ATTEND_S:", "if old:"),
 (P, "[(began, ra, oa)]", "[(ra, ra, oa)]"),
 (P, "(\"rpm\", 3), (\"ovr\", 3), (\"mgr\",", "(\"mgr\","),
 (P, "            if on or self.rest:\n                self.halted.add(self.inv)\n", ""),
 (P, "        self.halt = reason\n\n", "        self.halt = reason\n        self.dispatch()\n\n"),
 (P, "            self._read(\"energy\", began, ended)", "            self._read(\"energy\", began, now)"),
 (P, "t if k in j.read else None", "t"),
 (P, "prev[2], t0", "prev[2], at"),
 (S, " or None in s[\"at\"].values()", ""),
 (S, "limit + (k not in (\"vm\", \"host\"))", "limit + 1"),
 (S, "need(not pr.duties(), \"something is owed\")", "pass"),
 (S, "h.get(\"invocation\") == inv and pf.is_num", "pf.is_num"),
 (S, "and now - h[\"mono\"] < pr.BEAT_S and not h[\"owed\"]", "and not h[\"owed\"]"),
 (S, "need(s[\"on\"] is curve and s[\"mode\"]", "need(s[\"mode\"]"),
 (S, "\"InvocationID\", \"ActiveState\")\n    last()\n", "\"InvocationID\", \"ActiveState\")\n"),
 (S, "            raise Kept(\"NOT STARTED: the power was capped again meanwhile; `restore` again, which settles first\")", "            pass"),
 (S, "(x[\"controller\"], x[\"nonce\"]) == (c[\"controller\"], c[\"nonce\"])", "x[\"controller\"] == c[\"controller\"]"),
 (S, "(x[\"controller\"], x[\"nonce\"]) == (c[\"controller\"], c[\"nonce\"])", "x[\"nonce\"] == c[\"nonce\"]"),
 (S, "r.get(\"cycle_dropped\") == 0 and r.get(\"cycle_errors\") == 0", "True"),
 (S, "cycle_errors=log.get(\"errors\"))", "cycle_errors=0)"),
 (S, "cycle_dropped=log.get(\"dropped\"),", "cycle_dropped=0,"),
 (S, "under = not halted(c) and under_load(", "under = under_load("),
 (S, "set(load[\"workers\"]) <= set(there[\"by\"].get(load[\"unit\"], []))", "len(load[\"workers\"]) <= len(there[\"by\"].get(load[\"unit\"], []))"),
 (S, "set(load[\"workers\"]) <= set(there[\"by\"].get(load[\"unit\"], []))", "bool(there[\"by\"].get(load[\"unit\"], []))"),
 (S, "0 <= there[\"from\"] - at <= 2.5", "True"),
 (S, "len(set(ids)) == n and", "len(ids) == n and"),
 (S, "if out[\"how\"] == \"protection\" and result not in (\"exit-code\", \"signal\"):", "if False:"),
 (S, "t0 <= min(wrote) <= seen_on", "t0 <= min(wrote)"),
 (S, "t0 <= min(wrote) <= seen_on", "min(wrote) <= seen_on"),
 (S, "min(seen) > t0,", "True,"),
 (S, "if got != found or late:", "if late:"),
 (S, "not os.path.exists(f\"{pr.RUN}/tripped\") and pr.inhibited() is None, f\"more", "True, f\"more"),
 (P, "if inhibited() == r.get(\"inhibit\") and self.may_go(self.ask_at, issued):", "if self.may_go(self.ask_at, issued):"),
 (S, "load[\"began\"] < at and (load[\"end\"]", "(load[\"end\"]"),
 (S, "if not at or at[0] > t0 or last < t1:", "if not at:"),
 (S, "    left_by_watcher()\n    need(pr.inhibited() is None, \"inhibited meanwhile\")", "    need(pr.inhibited() is None, \"inhibited meanwhile\")"),
 (S, "need(pr.inhibited() is None, \"inhibited meanwhile\")", "pass"),
 (S, "[r[\"energy_from\"], r[\"energy_to\"]]", "[r[\"energy_to\"]]"),
 (P, "0 <= now - issued <= RETIRE_S and", "now - asked <= RETIRE_S and"),
 (P, "0 <= now - issued <= RETIRE_S and", ""),
 (P, "not 0 <= clock() - issued <= RETIRE_S:", "clock() - issued > RETIRE_S:"),
 (P, "            self.act.dispatch()  # before anything else is read for the log", "            pass"),
 (P, "return pf.why_blocked() if pf.blocked() else None", "return rd(pf.INHIBIT) if os.path.exists(pf.INHIBIT) else None"),
 (P, "            self.energy_to = done", "            self.energy_to = ended"),
 (S, "    need(not curve or pf.load_records_ok(*records, *ids, now=now), \"the curve does not run verified by now\")\n", ""),
 (S, "*ids, now=now)", "*ids, running=True, now=now)"),
 (S, "[r[\"energy_from\"], r[\"energy_to\"]]", "[r[\"energy_from\"], r[\"at\"][k], r[\"energy_to\"]]"),
 (S, "if k == \"energy\" else at[-1] if at else 0", "if False else at[-1] if at else 0"),
 (S, "same = self.emergency() == self.was", "same = True"),
 (S, "            if not same:\n                pf.remove(PHASE())", "            pass"),
 (S, "ran is None or not under and ran[\"end\"] is not None and rec[\"last\"][\"obs_mono\"] > ran[\"end\"]\n", "ran is None\n"),
 (S, "    if not under and not idle:\n        raise Incomplete(f\"no proof", "    if False:\n        raise Incomplete(f\"no proof"),
 (S, "        belongs(rec, ran, under)\n        put(", "        put("),
 (S, "(load[\"end\"] is None or at <= load[\"end\"]) and", ""),
 (S, "(load[\"how\"] != \"ended\" or load[\"result\"] == \"signal\")", "True"),
 (S, "and bool(load[\"workers\"]) and pf.is_num", "and pf.is_num"),
 (S, "or m[\"watts\"] > QUIET_W:", "or False:"),
 (S, "if got != found or late:", "if got != found:"),
 (S, "    files = pf.inhibits(raw=False)\n    lines =", "    files = [pf.INHIBIT] if os.path.exists(pf.INHIBIT) else []\n    lines ="),
 (S, "    for f in files:\n        if f != pf.INHIBIT:", "    for f in pf.inhibits():\n        if f != pf.INHIBIT:"),
 (S, "gather(pf.INHIBIT + CLAIMED, f\"{of}/inhibit\")", "gather()"),
 (S, "    account()\n    unsettled()\n", "    account()\n"),
 (S, "y[\"returned\"] and y[\"of\"] == \"load\" for", "y[\"returned\"] for"),
 (S, "return rj(f\"{d}/ran.json\") or load_ran(", "return load_ran("),
 (S, "    keep(\"ran.json\", ran)", "    pass"),
 (S, "not 0 <= now - m[\"to\"] <= LONGEST[\"energy\"] + 1 or ", ""),
 (P, "if self.parts and self.parts[-1][1] != began or done - began > self.GAP_S:", "if False:"),
 (P, "self.parts[-1][1] - self.parts[0][0] < self.SPAN_S:", "False:"),
 (S, "run.get(\"confirmed\") is True and run.get(\"end\") in", "run.get(\"end\") in"),
 (P, "            self.ended_inv = None  # the same unit is in control again\n", ""),
 (P, "if self.rest and (self.on or begun):", "if self.rest and self.on:"),
 (P, " and not (self.rest and why)", ""),
 (P, "for _, _, j in self.parts) / self.SPAN_S,", "for _, _, j in self.parts) / (b - self.parts[0][0]),"),
 (P, "        \"\"\"The counter gave nothing usable.\"\"\"\n        self.parts = []", "        \"\"\"The counter gave nothing usable.\"\"\""),
 (S, "        raise Stop(f\"the history of this session cannot be read ({name}): {e!r}\")", "        return {\"controller\": None, \"list\": []}"),
 (S, "x for x in pf.inhibit_lines(f) if", "x for x in rd(f).splitlines() if"),
 (S, "pf.inhibits(raw=False)", "pf.inhibits()"),
 (S, "auto_return=False))) == want, \"the curve", "auto_return=False))) != 0, \"the curve"),
 (S, "        admit(False)\n        approved_settings()\n", "        admit(False)\n"),
 (S, "need((rj(pf.GUARD_STATUS) or {}).get(\"policy\") == policy and", "need("),
 (P, "stock=self.judge is not None and self.judge.stock(clock())", "stock=True"),
 (P, "if crew.undone and enf.capper.tries == 0:", "if False:"),
 (P, "        pf.systemctl(\"start\", \"--no-block\", \"prox-fan-watch.service\")", "        pass"),
 (P, "            settled(self.enf)\n", ""),
 (P, "(mode in (\"ending\", \"stopped\") or not there)", "(mode == \"ending\" or not there)"),
 (P, "        if self.halt is None:\n            self.end_lease()\n", ""),
 (P, "def trip(self, key, reason, since):\n        self.end_lease()\n", "def trip(self, key, reason, since):\n"),
 (S, "whole = settled and all(", "whole = all("),
 (P, "if (not hook or how == \"success exited 0\") and soon(crew, lambda: retired(name, env(\"INVOCATION_ID\"))):", "if not hook or how == \"success exited 0\":"),
 (P, "if (not hook or how == \"success exited 0\") and soon(crew, lambda: retired(name, env(\"INVOCATION_ID\"))):", "if soon(crew, lambda: retired(name, env(\"INVOCATION_ID\"))):"),
 (P, "(not hook or how == \"success exited 0\") and soon", "how == \"success exited 0\" and soon"),
 (S, "if run and span >= seconds else", "if run else"),
 (S, "held(95, 5, \"temp_mono\")", "held(95, 4, \"temp_mono\")"),
 (S, "not (its_own(y) and under_load", "not (under_load"),
 (S, "(its_own(y) and under_load(y[\"at\"], ran_of(y[\"tried\"], \"again\"), y[\"there\"])):", "its_own(y):"),
 (S, "            if not its_own(y):", "            if False:"),
 (S, " and bool(tried.get(\"nonce\")) and any(", " and any("),
 (P, "            s = dict(s, invocation=s.get(\"by\"))", "            pass"),
 (P, "            self.unread = v is None", "            self.unread = False"),
 (P, "stock_at=self.judge and self.judge.t0[\"power\"]", "stock_at=0"),
 (P, "reserve=self.reserve and self.reserve.there()", "reserve=True"),
 (P, "and clock() - self.at >= 10:", "and True:"),
 (P, " or not hook and not relieved():", ":"),
 (P, "    if hook:\n        act.protect(", "    if True:\n        act.protect("),
 (P, "        if not here:\n            break", "        if False:\n            break"),
 (S, "o.get(\"invocation\"), o.get(\"nonce\")) == ", "o.get(\"invocation\"), c[\"nonce\"]) == "),
 (S, "    released()\n    archive(pf.OPEN", "    archive(pf.OPEN"),
 (S, "    close_run()\n    archive(", "    archive("),
 (S, "need(not os.path.lexists(pf.INHIBIT + CLAIMED), \"an earlier", "need(True, \"an earlier")]

RUNNER = """
import io, json, sys, unittest
r = unittest.TextTestRunner(stream=io.StringIO()).run(unittest.defaultTestLoader.loadTestsFromNames(["test_protect", "test_steps"]))
name = lambda t: getattr(t, "test_case", t).id().split(".")[-1]
print("RESULT " + json.dumps({"ran": r.testsRun, "skipped": len(r.skipped), "errors": sorted({name(t) for t, _ in r.errors}), "failed": sorted({name(t) for t, _ in r.failures})}))
"""
WANT = json.load(open(f"{ROOT}/.github/breakages.json"))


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
        r = subprocess.run([sys.executable, "-c", RUNNER], cwd=f"{d}/session-r14", capture_output=True, text=True, timeout=240, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    except subprocess.TimeoutExpired:
        return i, "TIMEOUT"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    m = re.search("^RESULT (.*)$", r.stdout, re.M)
    if r.returncode != 0 or not m:
        return i, f"NO RESULT (exit {r.returncode})"
    got = json.loads(m[1])
    if "list" in sys.argv:
        return i, got
    if got["ran"] != TOTAL or got["skipped"]:
        return i, f"NOT EVERY TEST RAN: {got['ran']}, {got['skipped']} skipped"
    if not got["failed"] and not got["errors"]:
        return i, "SURVIVED"
    if got["errors"]:
        return i, f"ERRORS: {got}"
    return i, "caught" if set(got["failed"]) & set(WANT.get(M[i][1] + " -> " + M[i][2], ())) else f"NOT BY ITS OWN TEST: {got['failed']}"


with ThreadPoolExecutor(6) as ex:
    out = list(ex.map(run, [int(x) for x in sys.argv[1:] if x.isdigit()] or range(len(M))))
if "list" in sys.argv:
    for i, r in out:
        print(json.dumps([i, M[i][1] + " -> " + M[i][2], r]))
    sys.exit()
for i, r in out:
    if r != "caught":
        print(r, i, M[i][:2], "->", M[i][2][:80])
print(sum(r == "caught" for _, r in out), "of", len(out), "caught")
sys.exit(any(r != "caught" for _, r in out))
