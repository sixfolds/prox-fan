#!/usr/bin/python3
"""The steps of the attended stock-power session on prox, as root (SCOPE.md, "Stock-power session"; astra reviews 36 to 40).

  steps.py run STEP [ARG...]   from ssh: runs the step as the unit s14-step and follows its log. If ssh is lost the step and the
                               protection go on; the curve and the load are stopped (protect.py, attendance). Nothing continues to
                               the next step by itself: every step is one command of the operator.
In this order, each once (ORDER, missing()):
  enter SHA256          the approved package by the digest of its manifest, its tests, the state revision 13 left, install, protection started
  baseline              five minutes at full speed: temperatures, power, VM 100
  prove watch|keeper|retire|link   the protection itself: hung watcher, killed keeper, the watcher retired and the keeper alone, lost ssh
  capdemo, restore      the real emergency caps, by a test trigger; then stock power back
  on                    wait for 55 C, the guard alone until all three have verified full speed, then `/usr/local/sbin/fan on`; whenever the curve is off, after a yield as the manual return
  t6                    30 minutes at idle;  `listen steady|surged|not-heard` records what the operator heard of it
  load 4|16             one stage at stock power; each runs once
  fault guard|stall|kill|stop      one deliberate fault at cool idle; the guard first, so that the last one is alive for `close`
  close                 `fan off`, the original settings back, five minutes at stock power, the watcher retired, the keeper last
When needed:
  review                archive and clear exactly the inhibit reasons that the step before expects, or a stop by the watcher; if it is interrupted, only `abandon` is left
  restore               stock power back after an emergency, by the operator's decision, once prox-fan is gone and 30 W has settled (8 minutes)
  abandon               the end after a trip or a failed step, after which nothing else runs: any inhibit stays

Exit: 0 PASS, 1 STOP (control ended by abort), 2 FAIL, 3 NOT STARTED or INCOMPLETE. A verdict is written last. Every attempt has its own
evidence folder NNN-step; a value that a later step needs is in state/ as well."""
import contextlib
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import protect as pr
from protect import CTL, GUARD, pf, r11, rd, rj

REPO = os.path.dirname(pr.HERE)
ALL_EVIDENCE = "/root/prox-fan-evidence"
E = D = None                 # the evidence folders of this session and of this attempt
WATCHER = "watcher"          # whose record is the state: at the very end the keeper's
# The end of revision 13 on this machine, as reviewed: any other end is another state.
CLOSED = {"step-t9-20261225T041746Z.log": "b4e24de8273a038df53cf485a974df931f339ea02a19af73f183de2974151677",
          "step-t9-20261225T041746Z.rc": "9a271f2a916b0b6ee6cecb2426f0b3206ef074578be55d9bc94f6f3fe3ab86aa",
          "guard-invocation.txt": "7f4d2fc744e2ffb7f089927e9eeef45e98b8a63e475abb45fe12fc1302e84e0f",
          "r11-last-controller-1f8fe23b94284fb7a321452811239749.txt": "04a39aa6930d4ef74c17ea4dee84abfed917aa7647c47625249902e4b3e9862d"}
FAN = "/usr/local/sbin/fan"
PROTECTORS = ("watch", "keeper")
STOCK_MSR, CAPPED_MSR = "0x42857800618208", "0x4280f0006180f0"
clock, sleep = time.monotonic, time.sleep


class Stop(Exception):
    """Something is wrong: control is ended by abort."""


class Incomplete(Exception):
    """Not a pass and not a fault: control is ended cleanly, or was never started."""


class Kept(Exception):
    """Incomplete or not started, and whatever runs verified goes on."""


class Refused(Exception):
    """`enter` found another session, or not the approved state: nothing was changed and nothing is ended."""


class Failed(Exception):
    """The measured result is not good enough: control is ended cleanly."""


def say(msg):
    print(f"{time.strftime('%FT%TZ', time.gmtime())} {msg}", flush=True)


def need(ok, why):
    if not ok:
        raise Stop(why)


def keep(name, text):
    """Evidence of this attempt: written, flushed to the disk and read back."""
    f, text = f"{D}/{name}", text if isinstance(text, str) else json.dumps(text, indent=1, sort_keys=True) + "\n"
    pf.write_sync(f, text)
    need(rd(f) == text.strip(), f"evidence {name} not written")


def put(name, value):
    """A value for later steps: evidence of this attempt, and the current one in state/."""
    keep(f"{name}.json", value)
    pf.write_json_atomic(f"{E}/state/{name}.json", value)


def get(name):
    return rj(f"{E}/state/{name}.json")


def a_name(x):
    return isinstance(x, str) and x != ""


def starts():
    """The record that every `on` of this session kept of its curve, oldest first; one that cannot be read is among them."""
    return [x for x in (rj(f) or {"controller": "unreadable"} for f in sorted(glob.glob(f"{E}/[0-9][0-9][0-9]-on/control.json"))) if x.get("controller") is not None]


def a_yield(y, known):
    """Of a curve that `on` started (`known`), with what its class was taken from; if it was answered, then by a later start."""
    c, back, of, under = y["controller"], y["returned"], y["of"], y["under_load"]
    return (a_name(c) and a_name(y["reason"]) and pf.is_num(y["at"]) and isinstance(under, bool) and isinstance(y["halted"], bool) and (y["tried"] is None or a_name(y["tried"]))
            and (y["there"] is None or isinstance(y["there"], dict)) and c in known and (back is None or back in known[known.index(c) + 1:])
            and (of is None or of == "idle" and not under or of == "load" and under and a_name(y["tried"]) and bool(y["there"]) and not y["halted"]))


def history_of(name):
    """What `enter` began and every later step adds to: never taken for empty because it cannot be read."""
    try:
        v, kept = pf.read_json(f"{E}/state/{name}.json"), starts()
        if name == "yields" and isinstance(v["list"], list) and all(a_yield(y, [x["controller"] for x in kept]) for y in v["list"]):
            return v
        if name == "control" and (v == {"controller": None} and not kept  # nothing was started yet
                                  or all(a_name(v[k]) for k in ("controller", "nonce", "guard", "policy")) and pf.is_num(v["mono"]) and kept[-1:] == [v]):
            return v
        raise ValueError(f"unusable: {v}")
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Stop(f"the history of this session cannot be read ({name}): {e!r}")


def archive(src, dst):
    """A verified copy, flushed, that appears whole: source and evidence are on different filesystems. The source stays."""
    with open(src, "rb") as f:
        data = f.read()
    with open(dst + ".part", "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    need(sha(dst + ".part") == hashlib.sha256(data).hexdigest(), f"{src} not archived")
    os.replace(dst + ".part", dst)
    return hashlib.sha256(data).hexdigest()


def sh(*args, timeout=60, check=True):
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise Stop(f"{' '.join(args)[:120]}: exit {r.returncode}: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout


def show(unit, *props):
    out = sh("systemctl", "show", "--no-pager", unit, *[x for q in props for x in ("-p", q)])
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def journal(name, *args):
    text = sh("journalctl", "--no-pager", "-b", *args, timeout=120)
    keep(name, text)
    return text


def rows(text):
    out = []
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def wait(cond, within, every=1.0):
    """What cond() returned once it was true, or None: an answer that came after the time does not count."""
    end = clock() + within
    while True:
        v = cond()
        if v and clock() <= end:
            return v
        if clock() >= end:
            return None
        sleep(every)


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


# ---- the state every step stands on

def fresh():
    """The present record, or None: one of an earlier takeover by the keeper is no record."""
    s = rj(f"{pr.RUN}/{WATCHER}.json")
    return s if s is not None and 0 <= pr.clock() - s["mono"] < pr.BEAT_S else None


def state():
    s = fresh()
    need(s is not None, f"no fresh record of the {WATCHER}")
    return s


def beating(name):
    """The recorded invocation of this protecting unit is active and heard within 6 s; its heartbeat."""
    want, h = rj(f"{pr.RUN}/{name}.unit"), rj(f"{pr.RUN}/{name}.hb") or {}
    need(want is not None and h.get("invocation") == want["invocation"] and pr.clock() - h["mono"] < pr.BEAT_S, f"{name} is not running fresh")
    u = show(f"s14-{name}.service", "ActiveState", "InvocationID")
    need(u == {"ActiveState": "active", "InvocationID": h["invocation"]}, f"s14-{name} is {u}")
    return h


def protected():
    return [beating(name) for name in PROTECTORS if name != "watch" or WATCHER == "watcher"]


def left_by_watcher():
    """Stops when the watcher or the keeper tripped, or stopped the curve."""
    f = f"{pr.RUN}/tripped"
    need(not os.path.exists(f), f"tripped: {rd(f) if os.path.exists(f) else ''}")
    f = f"{pr.RUN}/stopped"
    if os.path.exists(f):
        raise Incomplete(f"the watcher stopped the curve: {rd(f)}")


LONGEST = {"temp": 3, "rpm": 5, "ovr": 4, "power": 6, "energy": 6, "crit": 8, "mgr": 6, "vm": pr.VM_S, "host": pr.HOST_S}  # between two good readings of a channel, s


def unread(s):
    """Has a protecting process that has just started not had an answer from every channel yet?"""
    return None in [s[k] for k in ("temp", "rpm", "ovr", "power", "critical", "vm_ms", "free_kb", "pressure")] or None in s["at"].values()


def sound(curve, mode="stock", tripped=False):
    """Everything that must hold in and between steps; `curve`: verified curve control runs, or full speed is established without it.
    `tripped`: after an emergency, an inhibit and the notes of the trip are no obstacle."""
    if not tripped:
        left_by_watcher()
        need(pr.inhibited() is None, f"inhibited: {reasons()}")
    beats, s = protected(), state()
    need(not unread(s), f"not read: {s}")
    old = [k for k, limit in LONGEST.items() if s["mono"] - s["at"][k] > limit]
    need(not old, f"not read: {old}")
    need(s["mode"] == mode and s["power"] == mode, f"power is {s['power']}, mode {s['mode']}, not {mode}")
    need(s["unwell"] is None, f"unwell: {s['unwell']}")
    need(not s["critical"], f"critical temperature status: {s['critical']}")
    if curve:
        need(s["on"] is True and pf.load_ok(True) == 0, "the curve does not run verified")
    else:
        need(s["on"] is False and s["full_since"] is not None and s["rpm"] >= pr.FULL_RPM and s["ovr"] is True, "full speed is not established")
        need(not s["owed"] and not pr.duties() and not any(h["owed"] or h["aborting"] for h in beats), f"still owed: {s['owed']}")
    return s


def admit(curve):
    """The last thing before the curve (`curve` False) or a load is submitted. First what may wait for systemd or a process; then once more, from the
    records alone and by the clock of now, everything that can have changed or grown old meanwhile. Nothing is running yet that would have to be
    ended for a guest or a link that is away."""
    why = state()["unwell"]
    if why:
        raise Kept(f"NOT STARTED: {why}")
    need(not os.path.exists(PHASE()) and quiet_aborts("steps.py step restore"), "a restoration of power is not finished")
    sound(curve)
    ids = (pf.unit_invocation(CTL), pf.unit_invocation("prox-fan-guard.service")) if curve else None
    need(not curve or pf.load_ok() == 0, "the curve does not run verified")
    left_by_watcher()
    need(pr.inhibited() is None, "inhibited meanwhile")
    need(not pr.duties(), "something is owed")
    s, units = state(), {name: ((rj(f"{pr.RUN}/{name}.unit") or {}).get("invocation"), rj(f"{pr.RUN}/{name}.hb") or {}) for name in PROTECTORS}
    records = rj(pf.STATUS) or {}, rj(pf.GUARD_STATUS) or {}
    here, now = pr.attend_age(), pr.clock()
    need(not curve or pf.load_records_ok(*records, *ids, now=now), "the curve does not run verified by now")
    need(all(inv is not None and h.get("invocation") == inv and pf.is_num(h.get("mono")) and now - h["mono"] < pr.BEAT_S and not h["owed"] and not h["aborting"]
             for inv, h in units.values()), "the watcher or the keeper is silent or not at rest")
    need(s["on"] is curve and s["mode"] == s["power"] == "stock" and not s["critical"] and (curve or s["full_since"] is not None and s["rpm"] >= pr.FULL_RPM), "it changed meanwhile")
    if s["unwell"]:
        raise Kept(f"NOT STARTED: {s['unwell']}")
    if curve:  # a load: never on top of a guest's
        m = s["minute"]
        if m is None or not 0 <= now - m["to"] <= LONGEST["energy"] + 1 or m["watts"] > QUIET_W:
            raise Kept(f"NOT STARTED: the machine is busy, or its power over the last minute is not known: {m and dict(m, age=round(now - m['to'], 1))}")
    old = [k for k, limit in LONGEST.items() if now - s["at"][k] > limit + (k not in ("vm", "host"))]  # 1 s for the watcher's own round, but none on the guest and the host
    if old or here is None or here > pr.ATTEND_S:
        raise Kept(f"NOT STARTED: too old by now: {old or 'the attendance'}")
    return s


def established(within=40):
    """Watcher and keeper have both verified full speed, and nothing is owed any more."""
    def rest():
        s = state()
        return s["on"] is False and s["full_since"] is not None and not unread(s) and not s["owed"] and not pr.duties() and not any(h["owed"] or h["aborting"] for h in protected())
    need(wait(rest, within), "full speed is not established")


def reach(row, t):
    """Was every channel of this record read at or after t?"""
    return row["mono"] >= t and all(row["at"][k] is not None and row["at"][k] >= t for k in LONGEST)


def gaps(rows_, t0, t1):
    """Where the watcher's records do not cover t0 to t1: channels without a real reading before the start or after the end, or for too long
    between them, and dropped records. A power measurement counts from the end of one reading of the energy counter to the end of the next: that is how long
    it is. What it surely covers ends where the second reading began: that must be after the end."""
    out = []
    for k, limit in dict(LONGEST, mono=3.5).items():
        at = sorted({x for r in rows_ for x in ([r["mono"]] if k == "mono" else [r["energy_from"], r["energy_to"]] if k == "energy" else [r["at"][k]])} - {None})
        last = max((r["at"][k] for r in rows_ if r["at"][k] is not None), default=0) if k == "energy" else at[-1] if at else 0
        if not at or at[0] > t0 or last < t1:
            out.append(f"{k}: no reading {'before the start' if not at or at[0] > t0 else 'after the end'}")
            continue
        worst = max([b - a for a, b in zip(at, at[1:]) if b > t0 and a < t1], default=0)
        if worst > limit + 1:
            out.append(f"{k}: {worst:.1f} s without a reading")
    if not rows_ or rows_[0]["lost_lines"] != rows_[-1]["lost_lines"]:
        out.append("records were dropped")
    return out


def covered(t0, extremes=("temp", "rpm", "watts", "vm_ms", "free_kb", "pressure")):
    """The watcher's records from t0 to now, kept, with nothing missing: {channel: [lowest, highest]}. They begin with the last one whose readings are
    all older and end with the first whose readings are all newer."""
    t1 = pr.clock()
    end = wait(lambda: next((r for r in watch_rows(t1) if reach(r, t1)), None), pr.VM_S + 5, 0.5)
    if end is None:
        raise Incomplete("the evidence has gaps: the records do not reach the end")
    got = [r for r in watch_rows(t0 - pr.VM_S - 5) if r["mono"] <= end["mono"]]
    older = [i for i, r in enumerate(got) if all(r["at"][k] is not None and r["at"][k] <= t0 for k in LONGEST)]
    got = got[older[-1] if older else 0:]
    keep("watcher.jsonl", "".join(json.dumps(r) + "\n" for r in got))
    bad = gaps(got, t0, t1)
    out = {k: [min(v), max(v)] for k in extremes for v in [[r[k] for r in got if r[k] is not None]] if v}
    if bad or len(out) != len(extremes):
        raise Incomplete(f"the evidence has gaps: {bad or sorted(set(extremes) - set(out))}")
    return out


def quiet_aborts(what="sbin/prox-fan abort"):
    """No abort and no stop hook of a protecting unit is running."""
    return subprocess.run(["pgrep", "-f", what + "|protect.py post"], capture_output=True).returncode == 1


def product_gone():
    """No process of prox-fan is left, the guard and what it started included: none that could still write a limit."""
    return pf.guard_down() and quiet_aborts("sbin/prox-fan")


def aborts_done():
    need(wait(quiet_aborts, 200), "an abort or a stop hook still runs")


def stock_exact(name):
    """Every RAPL field and 0x1B2 exactly as the reviewed record; the raw values are kept."""
    ref, want = pr.reference()
    info, r = pr.rapl(), pr.msr(0, 0x1B2)
    keep(name, dict(info, msr_0x1b2=hex(r)))
    diff = r11.rapl_diff(ref, info)
    need(not diff and info["msr_0x610"] == STOCK_MSR and r == want, f"power limits are not stock: {diff}, 0x1B2 {hex(r)}")


def released():
    o = rj(pf.OWNER) or {}
    need(o.get("state") == "released" and not os.path.exists(pf.HB_FAILED), f"control not released: {o}")
    need(pf.writers_quiet(), "a controller, probe, calibration or load is still there")
    for f in (pf.RESUME_AUTH, pf.DISARM, pf.DISARM_USED, pf.DISARM_ACK):
        need(not os.path.exists(f), f"left over: {f}")
    return o


def slow_smm(name):
    text = journal(name, "-k")
    need("dell_smm_hwmon: Forcing automatic/manual fan control commands" in text, "the kernel journal does not reach the driver load")
    need("SMM call took" not in text, "a slow SMM call since the driver load")


def answered(since):
    """Every deadline from `since` on was met in time, by every process that answered; returns them."""
    out = []
    for f in sorted(glob.glob(f"{pr.RUN}/duty/*.json")):
        d = rj(f)
        need(d is not None, f"unreadable {f}")
        if d["since"] < since:
            continue
        m = pr.met(f)
        need(m, f"not met: {d}")
        need(all(x["late"] is False for x in m.values()), f"met late: {d} {m}")
        out.append(dict(d, met=m))
    return out


def watch_rows(since):
    return [x for x in (r.split(" ", 1)[1] for r in rd(f"{E}/{'watch' if WATCHER == 'watcher' else 'keeper'}.log").splitlines() if " {" in r) for x in rows(x) if x.get("mono", 0) >= since]


# ---- starting and ending the protection

def fixture_root():
    return [f"--setenv=S14_ROOT={pr.ROOT}"] if pr.ROOT != "/" else []  # only in CI (test_units.py)


def start_unit(name):
    """One protecting unit; recorded only once it is up, heard and shown to be watched by systemd."""
    unit = f"s14-{name}.service"
    subprocess.run(["systemctl", "reset-failed", unit], capture_output=True)
    for f in (f"{name}.hb", f"{name}.retire", f"{name}.retired", f"{name}.ended"):
        pf.remove(f"{pr.RUN}/{f}")
    exe = f"/usr/bin/python3 {pr.HERE}/protect.py"
    sh("systemd-run", f"--unit=s14-{name}", *fixture_root(), *[x for prop in (
        "Type=notify", "NotifyAccess=main", "WatchdogSec=10", "TimeoutAbortSec=10", "TimeoutStopSec=170", "KillMode=process", "Restart=no", "LimitCORE=0",
        "OOMScoreAdjust=-900", "Nice=-10", f"StandardOutput=append:{E}/{name}.log", f"StandardError=append:{E}/{name}.log",
        f"ExecStopPost={exe} post {name}") for x in ("-p", prop)], *f"{exe} {name}".split())
    inv = show(unit, "InvocationID")["InvocationID"]
    need(re.fullmatch("[0-9a-f]{32}", inv), f"{unit}: no invocation")
    need(wait(lambda: pr.beat_age(name)[0] == inv, 10, 0.2), f"{unit} was not heard")
    a = show(unit, "WatchdogTimestampMonotonic", "WatchdogUSec", "KillMode", "ActiveState")
    sleep(3)
    b = show(unit, "WatchdogTimestampMonotonic")
    need(a["WatchdogUSec"] == "10s" and a["KillMode"] == "process" and a["ActiveState"] == "active"
         and 0 < int(a["WatchdogTimestampMonotonic"]) < int(b["WatchdogTimestampMonotonic"]), f"{unit}: watchdog not fed: {a} {b}")
    pf.write_json_atomic(f"{pr.RUN}/{name}.unit", {"invocation": inv})
    say(f"{unit} {inv}, watchdog 10 s, pings received")
    return inv


def retire(name):
    inv = rj(f"{pr.RUN}/{name}.unit")["invocation"]
    pf.write_json_atomic(f"{pr.RUN}/{name}.retire", {"invocation": inv, "inhibit": pr.inhibited(), "at": pr.clock()})
    need(wait(lambda: show(f"s14-{name}.service", "ActiveState")["ActiveState"] in ("inactive", "failed"), 30), f"{name} did not retire")
    r = show(f"s14-{name}.service", "ActiveState", "Result")
    need(r["ActiveState"] == "inactive" and r["Result"] == "success" and pr.retired(name, inv), f"{name} did not retire cleanly: {r}")
    say(f"{name} {inv} retired")


# ---- reviewing the end of control

def merged(files):
    """The lines of all these files, each once, the newest first."""
    out = []
    for f in files:
        new = [x for x in pf.inhibit_lines(f) if x not in out]
        out = sorted(out + new, key=lambda x: x.split(" ", 1)[0], reverse=True) if out and new else out + new
    return out


def reasons():
    """The reasons in force; a file without one, which blocks as well, is a reason that no step expects."""
    return [line.split(" ", 1)[-1] for line in merged(pf.inhibits())]


def unexplained(found, required, optional=()):
    """What does not fit: reasons no pattern allows (one pattern allows one), and required patterns without a reason."""
    left, extra = list(required), list(optional)
    bad = []
    for r in found:
        for pats in (left, extra):
            m = next((x for x in pats if re.fullmatch(x, r)), None)
            if m is not None:
                pats.remove(m)
                break
        else:
            bad.append(r)
    return bad + [f"missing: {x}" for x in left]


def expect(step, required, optional=()):
    """Leave the inhibit for the operator's `review`."""
    found = reasons()
    keep(f"inhibit-{step}.txt", "\n".join(found) + "\n")
    bad = unexplained(found, required, optional)
    need(not bad, f"inhibit reasons are not exactly the expected ones: {bad}")
    pf.write_json_atomic(f"{pr.RUN}/expected.json", {"step": step, "required": list(required), "optional": list(optional), "found": found})
    say("inhibited as expected; look at the reasons, then `steps.py run review`:")
    for r in found:
        say(f"  {r}")


def end_of(inv, name, end):
    """The controller invocation `inv` ended as `end` and everything about that end is verified; its records are kept. Returns its own record."""
    def done():
        rec = rj(pf.EVERYDAY_RUN) or {}
        return show(CTL, "ActiveState")["ActiveState"] in ("inactive", "failed") and pf.writers_quiet() and (end is None or rec.get("confirmed") is True)
    need(wait(done, 90), "the controller and its recovery did not finish")
    rec = rj(pf.EVERYDAY_RUN) or {}
    keep(f"{name}-everyday-run.json", rec)
    keep(f"{name}-status.json", rj(pf.STATUS) or {})
    keep(f"{name}-guard.json", rj(pf.GUARD_STATUS) or {})
    keep(f"{name}-unit.json", show(CTL, "ActiveState", "Result", "ExecMainCode", "ExecMainStatus", "InvocationID", "NRestarts"))
    text = journal(f"{name}-controller.txt", "-o", "cat", f"_SYSTEMD_INVOCATION_ID={inv}")
    journal(f"{name}-controller.json", "-o", "json", f"_SYSTEMD_INVOCATION_ID={inv}")
    journal(f"{name}-manager.txt", "-u", CTL, "-n", "80")
    need(rec.get("invocation") == inv, f"the last everyday run is not {inv}: {rec}")
    if end is not None:
        need(rec.get("end") == end and rec.get("confirmed") is True, f"ended as {rec.get('end')}, confirmed {rec.get('confirmed')}, not {end}")
    n = len(re.findall(r"^recover: full speed verified \(\d+ RPM\); release ok; FanCtrlOvrd True; OK$", text, re.M))
    need(n >= (2 if end is not None else 1), f"{n} verified recoveries of this controller and its stop hook")
    released()
    return rec


def full_again(since):
    """The deadline that the end of control opened was met in time, by the watcher's or the keeper's own readings."""
    need(wait(lambda: not pr.duties(), 40), "full speed still owed")
    met = answered(since)
    need(any(d["name"] in ("end", "lost") for d in met), "the watcher saw no end of control")
    for d in met:
        for who, m in d["met"].items():
            say(f"{d['kind']} {d['name']}: {who} {m['at'] - d['since']:.1f} s after its start of {pr.ANSWER_S} s ({m['how']})")
    established(10)
    return met


# ---- the steps

def approved(digest):
    """The files are exactly those of the approved manifest."""
    need(sha(f"{pr.HERE}/SHA256SUMS") == digest, "the manifest is not the approved one")
    listed = [line.split("  ", 1) for line in rd(f"{pr.HERE}/SHA256SUMS").splitlines()]
    have = sorted(os.path.relpath(os.path.join(d, f), REPO).replace(os.sep, "/") for d, _, fs in os.walk(REPO) for f in fs if "__pycache__" not in d)
    need(have == sorted([f for _, f in listed] + ["session-r14/SHA256SUMS"]), "the file set is not the reviewed one")
    for h, f in listed:
        need(sha(f"{REPO}/{f}") == h, f"{f} is not the reviewed file")


def everyday():
    """The settings this session is approved for, and their identity, from the reviewed file and not from the product."""
    e = rj(f"{pr.HERE}/everyday.json")
    need(hashlib.sha256(json.dumps(e["config"], sort_keys=True).encode()).hexdigest()[:16] == e["policy"], "everyday.json")
    return e["config"], e["policy"]


def approved_settings():
    """The settings as saved are exactly the approved ones: what `fan on` would run."""
    want, policy = everyday()
    cfg = json.loads(json.dumps(pf.load_config()))
    need(cfg == want and pf.policy(cfg) == policy, "the settings in use are not the approved everyday settings")


def settle_settings():
    """Before any guard is started: whatever test settings were there, `fan on` would make exactly the approved ones of them, but for the return after
    heat, which this session does without: so it saves them itself. The original ones come back at the end (put_config)."""
    want, _ = everyday()
    cfg = pf.load_config()
    need(json.loads(json.dumps(dict(pf.everyday(cfg), auto_return=False))) == want, "the curve or another setting is not the approved one")
    if json.loads(json.dumps(cfg)) != want:
        need(pf.guard_down(), "a guard runs with other settings")
        pf.write_json_atomic(pf.CONF, want)
    approved_settings()


def qualified():
    """The machine, its calibration and the settings in use are those of the approval."""
    want, _ = everyday()
    hw, cfg = pf.Hw(), pf.load_config()
    ident = pf.identity(hw)
    need((ident["kernel"], ident["srcversion"], ident["fan_control"], hw.max_state()) == (want["qualified_kernel"], want["qualified_srcversion"], want["qualified_fan_control"], 2),
         f"not the qualified driver: {ident}")
    fans = glob.glob(hw.hwmon("dell_smm") + "/fan*_input")
    need([os.path.basename(f) for f in fans] == ["fan1_input"], f"not exactly one fan: {fans}")
    for k in pf.CALIBRATED:
        need(json.loads(json.dumps(cfg[k])) == want[k], f"{k} is {cfg[k]}, not {want[k]}")
    why = pf.qualify(hw, cfg, ident)
    need(not why, f"not qualified: {why}")
    return ident


def unresolved():
    """The session that the pointer names, if it was not closed."""
    old = rd(f"{pr.RUN}/evidence") if os.path.exists(f"{pr.RUN}/evidence") else None
    return old if old and old != E and not os.path.exists(f"{old}/session.json") else None


def handed_back(owner, last):
    """Was the last controller `last`, or that of a watched everyday run since (review 43, part 2), whose stop hook confirmed its end at full speed?"""
    run = rj(pf.EVERYDAY_RUN) or {}
    return owner.get("invocation") == last or (run.get("invocation") == owner.get("invocation") is not None and run.get("confirmed") is True and run.get("end") in (pf.EXIT_STOPPED, pf.EXIT_YIELD))


def enter(a):
    """Until the pointer to this session is written, every refusal leaves another session and the machine as they are."""
    try:
        say("no other session, and the approved files")
        units = sh("systemctl", "list-units", "--all", "--no-legend", "--plain", "--state=active,activating,deactivating,reloading", "prox-fan*", "r11-*", "s14-*")
        need([u.split()[0] for u in units.splitlines()] == ["s14-step.service"], f"running: {units}")
        need(not unresolved(), f"{unresolved()} was not closed; `close` or `abandon` it")
        need(not re.search("prox-fan|r11-", sh("systemctl", "list-jobs", "--no-legend", "--plain")), "a job is queued")
        need(pr.inhibited() is None, f"inhibited: {reasons()}; kept")
        approved(a[0])
        need(pr.attend_age() is not None and pr.attend_age() < pr.ATTEND_S, "no attended session (`protect.py attend`)")
        say("the state that revision 13 left")
        for f, h in CLOSED.items():
            need(sha(f"{ALL_EVIDENCE}/{f}") == h, f"{f} is not of the reviewed close")
        last = rd(f"{ALL_EVIDENCE}/r11-last-controller-{rd(ALL_EVIDENCE + '/guard-invocation.txt')}.txt")
        owner = released()
        need(handed_back(owner, last), f"ownership was not released by revision 13's last controller {last}, nor by an everyday run of this boot with a verified end: {owner}")
        for f in ("T2b-rapl-pre-write.json", "T9-1b2.txt"):
            need(sha(f"{ALL_EVIDENCE}/{f}") == sha(f"{pr.FIXTURES}/{f}"), f"{f} is not the reviewed record")
        need(sh("systemctl", "is-enabled", CTL, check=False).strip() == "disabled", "prox-fan starts at boot")
        ident = qualified()
        proof = pr.Proof()
        need(wait(lambda: (proof.add(*pr.fan_reading(), 0), proof.at(0))[1], 15), "full speed is not verified")
        sh("modprobe", "msr")
        stock_exact("rapl-entry.json")
        slow_smm("kernel-entry.txt")
        live, sticky = pr.critical()
        say(f"critical temperature status now: {live}; sticky log bit on {len(sticky)} of {len(glob.glob('/dev/cpu/[0-9]*'))} CPUs and the package (history, cleared by nobody)")
        need(not live, "critical temperature status")
    except Exception as e:
        raise Refused(f"NOT STARTED: {e if isinstance(e, Stop) else repr(e)}") from e
    archive(f"{pr.HERE}/SHA256SUMS", f"{E}/SHA256SUMS.approved")
    for f in os.listdir(pr.RUN):  # a closed session of this boot
        if f not in ("evidence", "attend"):
            os.makedirs(f"{D}/earlier-run", exist_ok=True)
            shutil.move(f"{pr.RUN}/{f}", f"{D}/earlier-run/{f}")
    os.makedirs(f"{pr.RUN}/duty", exist_ok=True)
    put("control", {"controller": None})
    put("yields", {"list": []})
    pf.write_sync(f"{pr.RUN}/evidence", E)  # from here on this is the session
    keep("identity.json", dict(ident, model=rd("/sys/class/dmi/id/product_name"), probe=rj(pf.PROBE), calibration=rj(pf.CALIB), owner=owner, last_run=rj(pf.EVERYDAY_RUN)))
    say("install")  # the tests ran in CI, on exactly the approved files; none runs on this machine (operator, 2026-12-26)
    config = f"{E}/original-config.json"
    need(archive(pf.CONF, config) == sha(pf.CONF), "the original settings were not kept")
    r = subprocess.run(["bash", "install.sh"], cwd=REPO, capture_output=True, text=True, timeout=900)
    keep("install.txt", r.stdout + r.stderr)
    need(r.returncode == 0, f"install.sh: {(r.stderr or r.stdout).strip()[-300:]}")
    installed = [("bin/prox-fan", "/usr/local/sbin/prox-fan"), ("bin/fan", FAN)] + [(f"systemd/{os.path.basename(f)}", f"/etc/systemd/system/{os.path.basename(f)}")
                                                                                  for f in sorted(glob.glob(REPO + "/systemd/*.service"))]
    for a, b in installed:
        need(sha(f"{REPO}/{a}") == sha(b), f"{b} is not the reviewed file")
    keep("installed.json", {b: sha(b) for _, b in installed})
    need(sha(config) == sha(pf.CONF), "install changed the settings")
    sh("/usr/local/sbin/prox-fan", "validate")
    qualified()
    say("the protection")
    start_unit("keeper")
    start_unit("watch")
    established()
    sound(False)
    return "the protection runs; the curve was not started"


def baseline(_):
    sound(False)
    keep("guests.txt", sh("qm", "list") + sh("pct", "list"))
    t0 = pr.clock()
    kernel = sh("journalctl", "-k", "-b", "--no-pager")
    while pr.clock() - t0 < 300:
        sound(False)
        sleep(2)
    lo_hi = covered(t0)
    new = sh("journalctl", "-k", "-b", "--no-pager")[len(kernel):]
    need(not re.search("thermal|throttl|SMM call took", new, re.I), f"kernel messages: {new[-300:]}")
    need(lo_hi["vm_ms"][1] <= 1000 and lo_hi["free_kb"][0] >= pr.MIN_FREE_KB and lo_hi["pressure"][1] <= pr.MAX_PRESSURE, f"VM {pr.VM} is not healthy at rest: {lo_hi}")
    keep("baseline.json", dict(lo_hi, criterion={
        "guest agent answer at least every (s)": pr.VM_S, "host memory free (kB)": pr.MIN_FREE_KB, "CPU pressure of the VM, 10 s (%)": pr.MAX_PRESSURE}))
    stock_exact("rapl-baseline.json")
    return json.dumps(lo_hi)


def hand_over():
    """The watcher retires; from here on the keeper alone watches, and its record is the state."""
    global WATCHER
    retire("watch")
    WATCHER = "keeper"
    need(wait(fresh, 20), "the keeper did not take over")
    established()


def prove(a):
    what = a[0]
    sound(False)
    t0 = pr.clock()
    if what in PROTECTORS:
        inv = rj(f"{pr.RUN}/{what}.unit")["invocation"]
        u = show(f"s14-{what}.service", "MainPID", "InvocationID", "WatchdogTimestampMonotonic")
        pid = int(u["MainPID"])
        need(u["InvocationID"] == inv and pid > 1, f"not the recorded process: {u}")
        os.kill(pid, signal.SIGSTOP if what == "watch" else signal.SIGKILL)
        other, said = ("keeper", "the watcher is silent") if what == "watch" else ("watcher", "the keeper is silent")
        ended = wait(lambda: rj(f"{pr.RUN}/{what}.ended"), 40, 0.5)
        need(ended is not None and ended["invocation"] == inv, f"no stop hook of {inv}")
        r = wait(lambda: (lambda x: x if x["ActiveState"] in ("inactive", "failed") else None)(show(f"s14-{what}.service", "ActiveState", "Result", "InvocationID")), 180)
        keep(f"prove-{what}-unit.json", dict(r or {}, hook=ended, before=u))
        need(r is not None and r["InvocationID"] == inv and r["Result"] == ("watchdog" if what == "watch" else "signal"), f"ended as {r}")
        how = r"watchdog (killed|dumped) ABRT" if what == "watch" else "signal killed KILL"
        need(re.fullmatch(how, ended["how"]), f"the stop hook saw {ended['how']}")
        if what == "watch":
            text = journal("prove-watch-manager.json", "-u", "s14-watch.service", "-o", "json")
            at = [int(e["__MONOTONIC_TIMESTAMP"]) for e in rows(text) if "Watchdog timeout" in str(e.get("MESSAGE")) and e.get("INVOCATION_ID") == inv]
            need(len(at) == 1, f"{len(at)} watchdog timeouts recorded")
            after = (at[0] - int(u["WatchdogTimestampMonotonic"])) / 1e6
            say(f"systemd ended it {after:.1f} s after the last ping seen before the stop")
            need(9 <= after <= 13, "not at its 10 s watchdog")
        need(wait(lambda: any(said in r for r in reasons()), 20), f"the {other} did not notice")
        need(wait(lambda: not pr.duties() and pf.writers_quiet(), 90), "full speed still owed")
        aborts_done()
        need(answered(t0), "nothing was owed")
        stock_exact(f"rapl-prove-{what}.json")
        hook = f"{what} ended \\({how}\\)"
        expect(f"prove-{what}", [f"s14 {other}: {said}", f"abort: s14 {other}: {said}", f"s14 {what} stop hook: {hook}", f"abort: s14 {what} stop hook: {hook}"])
        pf.write_json_atomic(f"{pr.RUN}/restart.json", {"unit": what})
        return f"{what} lost: seen by the {other} and by its stop hook, full speed verified, stock power kept"
    if what == "retire":
        hand_over()
        try:
            for _ in range(10):
                sound(False)
                sleep(1)
        finally:
            globals().update(WATCHER="watcher")
        start_unit("watch")
        need(wait(fresh, 20) and wait(lambda: not beating("keeper")["active"], 20, 0.5), "the keeper did not hand back")
        established()
        sound(False)
        return "the watcher retired without an abort, the keeper watched alone, a new watcher took over again"
    need(what == "link", f"prove {what}?")
    say("end the attended session now (120 s)")
    need(wait(lambda: state()["unwell"] == "attendance lost", 120), "the attendance was not lost")
    for _ in range(10):  # the protection goes on without ssh
        protected()
        sleep(1)
    need(not os.path.exists(f"{pr.RUN}/tripped") and pr.inhibited() is None, "a lost link was taken for a fault")
    say("start the attended session again (10 min)")
    need(wait(lambda: state()["unwell"] is None, 600), "the attended session did not come back")
    sound(False)
    return "the link was lost and came back; watcher and keeper ran on"


def review_stop():
    """The watcher stopped the curve for the attendance or the VM, or a load ended by itself, with no fault in the cooling. The operator goes on
    only from full speed."""
    f = f"{pr.RUN}/stopped"
    need(os.path.exists(f), "no step is waiting for a review")
    need(not os.path.exists(f"{pr.RUN}/tripped") and pr.inhibited() is None, f"more than a stop: {reasons()}")
    if state()["unwell"] is not None:
        raise Kept(f"NOT STARTED: {state()['unwell']}")
    released()
    established()
    account(stopped=True)
    text = rd(f)
    archive(f, f"{D}/stopped")
    os.remove(f)
    sound(False)
    return f"read and cleared: {text}. The curve is off; `on` starts it again"


CLAIMED = ".s14-reviewed"  # beside the inhibit file: the reasons a review has taken


def claim_inhibit(found):
    """Take exactly the reasons that were read, in one rename under the writers' lock; one that comes later is a new inhibit."""
    with pf.file_lock(pf.INHIBIT_LOCK, 2, True, "inhibit lock"):
        need(not os.path.lexists(pf.INHIBIT + CLAIMED), "an earlier review is not finished: `abandon`")
        gather()
        archive(pf.INHIBIT, f"{D}/inhibit")
        os.rename(pf.INHIBIT, pf.INHIBIT + CLAIMED)
        got = [line.split(" ", 1)[-1] for line in rd(pf.INHIBIT + CLAIMED).splitlines()]
        late = pf.inhibits()  # written without the lock since gather() looked
    if got != found or late:  # all of it stays in force
        reinstate(D)
        raise Stop(f"a reason was added during the review: {got}")


def gather(*taken):
    """Under the writers' lock: everything in force and in the files `taken` in the one inhibit file, by one replacement or not at all. The single files go
    only once it is seen there. Who writes without the lock adds a file and replaces none (pf.set_inhibit), so nothing is lost to this. One look at the
    folder: exactly the files that were read go. A file of the last resort (pf.inhibits) stays for the operator."""
    files = pf.inhibits(raw=False)
    lines = merged([*files, *(f for f in taken if os.path.exists(f))])
    if not lines:
        return
    pf.write_sync(pf.INHIBIT, "\n".join(lines) + "\n")
    need(rd(pf.INHIBIT).splitlines() == lines, f"not all reasons are in force: {lines}")
    for f in files:
        if f != pf.INHIBIT:
            os.remove(f)


def reinstate(of):
    """The reasons that the unfinished review with the folder `of` took are in force again before the claim goes. Its own copy of them counts as
    well: the claim may be gone already."""
    with pf.file_lock(pf.INHIBIT_LOCK, 2, True, "inhibit lock"):
        gather(pf.INHIBIT + CLAIMED, f"{of}/inhibit")
        pf.remove(pf.INHIBIT + CLAIMED)


def close_run():
    """An abnormal end leaves its run open on the disk (pf.OPEN), and nothing starts. The review of its reasons closes exactly that one: the last curve of this session, given back (407)."""
    if not os.path.lexists(pf.OPEN):
        return
    o, c = rj(pf.OPEN) or {}, history_of("control")
    need(c["controller"] is not None and c["nonce"] and (o.get("invocation"), o.get("nonce")) == (c["controller"], c["nonce"]), f"the open run is not the last curve of this session: {o}")
    released()
    archive(pf.OPEN, f"{D}/open-run.json")
    os.remove(pf.OPEN)
    pf.sync_dir(pf.OPEN)


def review(_):
    """The operator has read the reasons that the step before printed, or why the watcher stopped the curve."""
    x = rj(f"{pr.RUN}/expected.json")
    if x is None:
        return review_stop()
    need(not pr.duties() and pf.writers_quiet() and quiet_aborts(), "something is still running or owed")
    found = reasons()
    need(found == x["found"] and not unexplained(found, x["required"], x["optional"]), f"the inhibit changed since: {found}")
    claim_inhibit(found)
    if os.path.exists(f"{pr.RUN}/tripped"):
        archive(f"{pr.RUN}/tripped", f"{D}/tripped")
        os.remove(f"{pr.RUN}/tripped")
    again = rj(f"{pr.RUN}/restart.json")
    if again is not None:
        if show(f"s14-{again['unit']}.service", "ActiveState")["ActiveState"] != "active":
            start_unit(again["unit"])
        os.remove(f"{pr.RUN}/restart.json")
    established()
    sound(False)
    close_run()
    archive(f"{pr.RUN}/expected.json", f"{D}/expected.json")
    os.remove(pf.INHIBIT + CLAIMED)
    os.remove(f"{pr.RUN}/expected.json")
    return f"{len(x['found'])} reasons of {x['step']} archived and cleared"


def capdemo(_):
    """The keeper's and the watcher's real emergency caps, through a duty that is due now."""
    sound(False)
    stock_exact("rapl-before-demo.json")
    t0 = pr.clock()
    pr.owe("power", "demo", t0, 0, "test trigger of the emergency caps")
    need(wait(lambda: not pr.duties(), 15, 0.5), "the emergency caps were not verified in 15 s")
    took = pr.clock() - t0
    info, r = pr.rapl(), pr.msr(0, 0x1B2)
    keep("rapl-demo.json", dict(info, msr_0x1b2=hex(r)))
    ref, want = pr.reference()
    diff = r11.rapl_diff(ref, info, pr.CAP_W)
    need(not diff and info["msr_0x610"] == CAPPED_MSR and r == want, f"not exactly 30/30 W: {diff}, {info['msr_0x610']}, 0x1B2 {hex(r)}")
    sleep(5)
    sound(False, "capped")
    put("demo", Raise.emergency())
    return f"30/30 W applied by the protection itself in {took:.1f} s, every other field unchanged; now `restore`"


PHASE = lambda: f"{pr.RUN}/restoring.json"  # there from before the first write until everything is verified: ended() undoes what this step left


def hold(at):
    """Only under a fixture root (test_units.py): stand still here until the test has looked."""
    if pr.ROOT != "/" and os.path.exists(f"{pr.RUN}/hold-{at}"):
        pf.write_json_atomic(f"{pr.RUN}/held-{at}", {})
        while os.path.exists(f"{pr.RUN}/hold-{at}"):
            time.sleep(0.1)


class Raise:
    """Stock power back, from a state safer than the machine's everyday one to that one: the BIOS holds full speed and no process of prox-fan is
    left (review 40, A1). A failure is reported, and both limits are lowered again; if this process is gone, its stop hook does it, and the watcher
    and the keeper after MOVING_S. The mode is `moving` until the last check is done."""

    def __init__(self, was=None):
        """`was`: the emergency() that this restoration was decided on; anything since then needs a new decision."""
        self.was = was or self.emergency()
        self.z = pr.p("/sys/class/powercap/intel-rapl:0")
        self.token, self.end, self.before = None, None, {k: self.was[k] for k in ("tripped", "inhibit")}
        self.capper = pr.Capper(pr.Crew(pr.zones()))  # its threads are there before anything is written
        need(self.capper.crew.whole, "not every emergency thread could be started")

    @staticmethod
    def noted():
        f = f"{pr.RUN}/tripped"
        return {"tripped": rd(f) if os.path.exists(f) else None, "inhibit": pr.inhibited()}

    @classmethod
    def emergency(cls):
        """What every further trip, reason or attempt to cap would change."""
        return dict(cls.noted(), token=pr.power_mode()[2])

    def safe(self):
        """What may take time: the units, the cooling, the registers; no cap, abort or process of the product can still write. Then still()."""
        s = protected() and state()
        need(quiet_aborts() and product_gone(), "an abort or a process of prox-fan is outstanding")
        need(s["on"] is False and not s["loads"] and s["full_since"] is not None and s["temp"] is not None, f"not at rest: {s}")
        released()
        need(pr.msr(0, 0x1B2) == pr.reference()[1], "MSR 0x1B2 is not the record's")
        need(pr.rpm() >= pr.FULL_RPM and pr.override() is True, "full speed was lost meanwhile")
        self.still()

    def still(self):
        """Immediately before each write: by the clock of now, from files in memory only. Nothing here waits for systemd, the hardware or the guest."""
        s = state()
        beats = [rj(f"{pr.RUN}/{name}.hb") or {} for name in PROTECTORS]
        mode, _, token = pr.power_mode()
        here = pr.attend_age()
        need(all(pf.is_num(h.get("mono")) and pr.clock() - h["mono"] < pr.BEAT_S for h in beats), "the watcher or the keeper is silent")
        need(not any(h["owed"] or h["writers"] or h["aborting"] for h in beats) and not s["owed"] and not pr.duties(), "a cap, an abort or a duty is outstanding")
        need(s["unwell"] is None and pr.clock() - s["at"]["vm"] <= pr.VM_S and pr.clock() - s["at"]["host"] <= pr.HOST_S and here is not None and here <= pr.ATTEND_S, f"unwell: {s['unwell'] or 'guest, host or attendance too old'}")
        need(s["on"] is False and s["full_since"] is not None and s["rpm"] >= pr.FULL_RPM, "full speed was lost meanwhile")
        need(self.noted() == self.before, "the protection tripped meanwhile")
        if self.token is not None:
            need(mode == "moving" and token == self.token and all(h.get("moving") == token for h in beats), "the protection capped the power meanwhile")
            need(pr.clock() < self.end, f"not finished in {pr.MOVING_S} s")

    def go(self, name):
        ref, _ = pr.reference()
        lim = ref["zones"]["intel-rapl:0"]
        self.safe()
        same = False
        try:
            pf.write_json_atomic(PHASE(), {"session": E, "invocation": os.environ.get("INVOCATION_ID")})
            same = self.emergency() == self.was  # the last thing before the mode; nothing is written yet, so there is nothing to undo
        finally:
            if not same:
                pf.remove(PHASE())
        if not same:
            raise Kept("NOT STARTED: the power was capped again meanwhile; `restore` again, which settles first")
        try:
            self.token = pr.set_power_mode("moving", "operator: stock power back")  # from here on watcher and keeper cap after MOVING_S
            self.end = pr.power_mode()[1] + pr.MOVING_S
            need(wait(lambda: all((rj(f"{pr.RUN}/{name}.hb") or {}).get("moving") == self.token for name in PROTECTORS), 6, 0.2), "the watcher and the keeper did not take note")
            for i, k in ((1, "short_term"), (0, "long_term")):  # PL2 first
                self.safe()
                pf.write(f"{self.z}/constraint_{i}_power_limit_uw", lim[k]["power_limit_uw"])
                hold(i)
            need(wait(lambda: pr.power_now() == "stock", 2, 0.2), "the limits are not the stock record")
            stock_exact(name)
            sleep(4)
            stock_exact(name)
            self.safe()
            pr.set_power_mode("stock", "operator: verified against the reviewed record")
            pf.remove(PHASE())
        except BaseException as e:
            done = pr.rollback(self.capper, f"restoration failed: {e!r}")
            say(f"30 W again: {'verified' if done else 'NOT VERIFIED; the watcher and the keeper go on'}")
            raise


def restore(_):
    """The operator's decision, after the demonstration or after an emergency whose cause is gone; then only once the package has settled at 30 W."""
    keep("why-capped.json", rj(f"{pr.RUN}/power.json") or {})
    cool_gate("capped", True)
    was = Raise.emergency()
    if get("demo") != was:  # not the demonstration's caps any more, with nothing since: an emergency
        settle()
    need(r11.rapl_diff(pr.reference()[0], pr.rapl(), pr.CAP_W) == {}, "not the exact 30/30 W state")
    Raise(was).go("rapl-restored.json")
    need(wait(lambda: (lambda s: s["mode"] == s["power"] == "stock")(state()), 10, 0.5), "the watcher does not see stock power")
    sound(False, tripped=True)
    return "stock power verified in every field"


def settle():
    """180 s, then 300 s in which the means of the first and the last minute differ by 2.0 C at most (as in revision 13), everything checked each 10 s."""
    t0, seen = pr.clock(), []
    while pr.clock() - t0 <= 480:
        s = sound(False, "capped", True)
        seen.append((pr.clock() - t0 - 180, s["temp"]))
        sleep(10)
    first, last = [t for at, t in seen if 0 <= at < 60], [t for at, t in seen if at >= 240]
    need(len(first) >= 3 and len(last) >= 3, f"too few readings: {len(first)}, {len(last)}")
    a, b = sum(first) / len(first), sum(last) / len(last)
    say(f"at 30 W: {a:.1f} C in the first minute, {b:.1f} C in the last of 300 s")
    if abs(b - a) > 2.0:
        raise Kept(f"NOT STARTED: not settled at 30 W, {b - a:+.1f} C in 300 s; `restore` again")


def cool_gate(mode="stock", tripped=False):
    """Three readings at or under 55 C, 10 s apart, with full speed established throughout; at most 20 minutes."""
    n, end = 0, clock() + 1200
    while n < 3:
        s = sound(False, mode, tripped)
        n = n + 1 if s["temp"] <= 55 else 0
        if n < 3:
            if clock() > end:
                raise Incomplete(f"NOT STARTED: {s['temp']:.0f} C, not at or under 55 C for three readings within 20 min")
            sleep(10)
    say(f"cool: {s['temp']:.0f} C")


def guard_alone():
    """The guard without the curve, until it, the watcher and the keeper have each verified full speed and wait for nothing; its invocation."""
    if show(GUARD, "ActiveState")["ActiveState"] != "active":
        fan_on("guard")
    alone = show(GUARD, "InvocationID")["InvocationID"]

    def at_rest():
        g = rj(pf.GUARD_STATUS) or {}
        return pf.guard_healthy(alone) and g.get("invocation") == alone and g.get("pending") is False and g.get("owes") == {} and state()["guard"] == alone
    need(wait(at_rest, 40), "the guard still waits for something")
    ask, f = {"id": os.urandom(8).hex(), "guard": alone, "at": pr.clock()}, f"{pr.RUN}/challenge.json"
    pf.write_json_atomic(f, ask)

    def answers():
        """Of the running watcher and keeper, both: their own proof of full speed and their own reading of what is owed, begun after the challenge."""
        got = [(rj(f"{pr.RUN}/challenge.{me}.json") or {}, rj(f"{pr.RUN}/{unit}.unit") or {}) for me, unit in (("watcher", "watch"), ("keeper", "keeper"))]
        return all(a.get("id") == ask["id"] and a.get("invocation") == u.get("invocation") is not None for a, u in got) and got
    got = wait(answers, 40, 0.5)
    keep("challenge.json", {"asked": ask, "answers": got})
    pf.remove(f)
    need(got, "the watcher and the keeper did not both verify full speed for this guard")
    established()
    need(at_rest(), "the guard waits for something again")
    return alone


def fan_on(*args, last=lambda: None):
    """`fan on ...`, right after last(). Too warm before anything was started is no fault: the next `on` waits for a cool package again."""
    was, unit = rj(pf.EVERYDAY_RUN), show(CTL, "InvocationID", "ActiveState")
    last()
    r = subprocess.run([FAN, "on", *args], capture_output=True, text=True, timeout=240)
    text = (r.stdout + r.stderr).strip()
    say(text)
    if r.returncode == 0:
        return
    if re.search(r"^fan: CPU at \d+ ?C; wait until it is (at or )?under 65 ?C$", text, re.M) and rj(pf.EVERYDAY_RUN) == was and show(CTL, "InvocationID", "ActiveState") == unit \
            and unit["ActiveState"] in ("inactive", "failed") and not os.path.exists(pf.RESUME_AUTH):
        sound(False)
        stock_exact("rapl-too-warm.json")
        raise Kept("NOT STARTED: over 65 C by the time of the start, nothing was acquired; `on` again")
    raise Stop(f"fan on {' '.join(args)}: exit {r.returncode}: {text[-300:]}")


def on(_):
    _, policy = everyday()
    sound(False)
    account()
    unsettled()
    before, came = history_of("control"), get("last-end")
    released()
    qualified()
    settle_settings()
    cool_gate()
    alone = guard_alone()

    def last():
        admit(False)
        approved_settings()
        need((rj(pf.GUARD_STATUS) or {}).get("policy") == policy and pf.guard_healthy(alone), "the guard does not run the approved settings")
    fan_on(last=last)
    need(wait(lambda: (lambda x: x["on"] is True and x["ovr"] is False)(state()), 10, 0.5), "the watcher does not see the curve")
    s, g = rj(pf.STATUS), rj(pf.GUARD_STATUS)
    c, u = show(CTL, "InvocationID", "MainPID", "ActiveState"), show(GUARD, "InvocationID", "MainPID", "ActiveState")
    now = {"controller": c["InvocationID"], "nonce": s["nonce"], "guard": u["InvocationID"], "mono": pr.clock(), "policy": policy}
    approved_settings()
    need(s["policy"] == g["policy"] == policy, "controller and guard do not run these settings")
    need(s["invocation"] == now["controller"] and str(s["pid"]) == c["MainPID"] and g["invocation"] == now["guard"] and str(g["pid"]) == u["MainPID"]
         and c["ActiveState"] == u["ActiveState"] == "active", "the records are not of the running units")
    need(now["nonce"] and now["nonce"] != before.get("nonce") and now["controller"] != before["controller"], "not a new start")
    back = (came or {}).get("kind") == "yield"
    need(now["guard"] == alone, "not the guard that was waited for")
    need(not back or now["guard"] == before["guard"], "the guard changed over the yield")
    need((rj(pf.OWNER) or {}).get("state") == "held", "ownership is not held")
    put("control", now)
    t0 = clock()
    while clock() - t0 < 60:
        x = sound(True)
        need(x["controller"] == now["controller"] and x["guard"] == now["guard"] and x["ovr"] is False, "control changed in its first minute")
        sleep(2)
    stock_exact("rapl-curve.json")
    if back:
        put("yields", {"list": [dict(y, returned=now["controller"]) if y["controller"] == came["controller"] else y for y in history_of("yields")["list"]]})
    put("last-end", {"kind": "none", "controller": None})
    return f"controller {now['controller']} guard {now['guard']} policy {policy}, one minute verified" + (", manual return after a yield" if back else "")


def account(stopped=False):
    """The last curve that `on` started, if its end was not seen by a step: verified and listed now, before its record is replaced or a result
    stands without it. A yield belongs to the load of this very start whose workers were there when it was decided; any other was at idle.
    `stopped`: the watcher ended it."""
    c = history_of("control")
    history_of("yields")
    if c["controller"] is None or (get("last-end") or {}).get("controller") == c["controller"] or state()["on"]:
        return
    rec = rj(pf.EVERYDAY_RUN) or {}
    need((rec.get("invocation"), rec.get("nonce")) == (c["controller"], c["nonce"]), f"the last curve left no record of its end: {rec}")
    if stopped and rec.get("end") == pf.EXIT_STOPPED:
        end_of(c["controller"], "between", pf.EXIT_STOPPED)
        put("last-end", {"kind": "stop", "controller": c["controller"]})
        return
    need(rec.get("end") == pf.EXIT_YIELD, f"the curve ended between two steps: {rec.get('reason')}")
    loads = [d for x, d in ((rj(f"{d}/attempted.json"), d) for n, _, d in history() if n.startswith("load")) if x and (x["controller"], x["nonce"]) == (c["controller"], c["nonce"])]
    ran = ran_of(loads[-1], "between") if loads else None
    settle_yield(c, "between", c["mono"], tried=loads[-1] if loads else None)
    belongs(rec, ran, not halted(c) and under_load(rec["last"]["obs_mono"], ran, rec.get("load")))


def running():
    """The curve that `on` started still runs; returns its record."""
    c, s = history_of("control"), sound(True)
    need(s["controller"] == c["controller"] and s["guard"] == c["guard"], "not the controller and guard that `on` started")
    return c


def end_cleanly(name):
    """Stop the curve on purpose, everything verified, the guard still there."""
    c, t0 = history_of("control"), pr.clock()
    sh("systemctl", "stop", CTL, timeout=100)
    rec = end_of(c["controller"], name, pf.EXIT_STOPPED)
    full_again(t0)
    put("last-end", {"kind": "stop", "controller": c["controller"]})
    return rec


def cycles(name, inv):
    """This controller's complete record, the rotated part first."""
    text = "".join(open(f).read() for f in (pf.CYCLES + ".1", pf.CYCLES) if os.path.exists(f))
    keep(f"raw-{name}", text)
    mine = [r for r in rows(text) if r.get("invocation") == inv]
    keep(name, "".join(json.dumps(r) + "\n" for r in mine))
    return mine


def t6(_, seconds=1800):
    c, before = running(), get("t6") or {}
    if before.get("controller") == c["controller"]:  # that interval was judged already: a repeat needs one of its own
        end_cleanly("T6-before")
        say(on([]))
        c = running()
    t0 = started = c["mono"]
    while pr.clock() - started < seconds + 30:
        x = sound_or_yield(c)
        if x is not None:
            settle_yield(c, "T6", t0)
            raise Failed(f"yielded at idle: {x['reason']}")
        sleep(2)
    n = last_cycle(c)
    got = cycles_to("T6-cycles.jsonl", c, n)
    t1 = pr.clock()
    r = subprocess.run([sys.executable, f"{REPO}/session-r11/r11.py", "t6", f"{D}/T6-cycles.jsonl", c["controller"], str(seconds), str(n)], capture_output=True, text=True)
    keep("T6-summary.txt", r.stdout + r.stderr)
    for line in r.stdout.splitlines():
        say(line)
    if r.returncode == 4:
        raise Incomplete("the cycle log never reached its last record")
    if r.returncode != 0:
        raise Failed("the numerical criteria are not met")
    bad = thermal_errors(got)
    need(not bad, f"thermal priority did not follow its rule: {bad[:3]}")
    slow_smm("kernel-T6.txt")
    seen = covered(t0)
    running()
    put("t6", {"controller": c["controller"], "nonce": c["nonce"], "from": t0, "to": t1, "last_cycle": n, "seconds": seconds, "watcher": seen})
    return "numerical; provisional until `listen` records what the operator heard. The curve runs on"


def listen(a):
    """Of the T6 just before (missing() lets it follow nothing else)."""
    keep("listening.json", {"heard": a[0], "of": get("t6")})
    if a[0] == "surged":
        raise Failed("the operator heard surging")
    if a[0] != "steady":
        raise Kept("T6 stays provisional; `t6` again when the operator can listen")
    if state()["on"]:
        running()
    account()
    return "T6: steady to the operator's ear"


def sound_or_yield(c):
    """None while the curve of `c` runs verified; its record once it ended by a yield. Anything else stops."""
    s = rj(f"{pr.RUN}/{WATCHER}.json") or {}
    rec = rj(pf.EVERYDAY_RUN) or {}
    if rec.get("invocation") == c["controller"] and rec.get("ending", rec.get("end")) == pf.EXIT_YIELD:
        left_by_watcher()
        return rec
    try:
        sound(True)
    except Stop:
        sleep(2)  # an end by yield is recorded within a cycle of its first sign
        rec = rj(pf.EVERYDAY_RUN) or {}
        if rec.get("invocation") == c["controller"] and rec.get("ending", rec.get("end")) == pf.EXIT_YIELD:
            left_by_watcher()
            return rec
        sound(True)
    need(s.get("controller") == c["controller"], "another controller")
    return None


def thermal_errors(recs):
    """Where thermal priority does not follow its rule: on after five readings in a row at or above 85 C, off after 5 s at or under 81 C, by
    the times of the readings themselves (temp_mono), as the controller judges it. No record at all, or a missing one, is an error too."""
    bad, hot, low, high, last = [] if recs else ["no records"], 0, None, False, None
    for n, r in enumerate(recs):
        t, at = r.get("temp_c"), r.get("temp_mono")
        if n and r.get("seq", r.get("cycle_seq")) != recs[n - 1]["seq"] + 1:
            bad.append({"seq": recs[n - 1]["seq"] + 1, "missing": True})
        if t is None or at is None:
            hot, low, last = 0, None, None
        else:
            gap = last is None or at - last > 2.5
            if t >= 85:
                low, hot = None, 1 if gap else hot + 1
                high = high or hot >= 5
            else:
                hot = 0
                if high and t <= 81:
                    low = at if low is None or gap else low
                    if at - low >= 5:
                        high, low = False, None
                else:
                    low = None
            last = at
        if high is not (r.get("thermal_high") is True):
            bad.append({"seq": r.get("seq", r.get("cycle_seq")), "temp": t, "expected": high})
            high, low = not high, None
    return bad


def whole(recs, first, last, t0=None, t1=None):
    """Why these cycles are not complete from number `first` to `last` (empty: they are): every one there and valid, its reading later than the one
    before it by at most 2.5 s, the log without a loss, the first at or before t0 and the last at or after t1."""
    part = [r for r in recs if first <= r["seq"] <= last]
    at = [r.get("obs_mono") for r in part]
    if [r["seq"] for r in part] != list(range(first, last + 1)):
        return f"{len(part)} of {last - first + 1} cycles"
    if not all(r.get("valid") is True for r in part) or None in at or not all(0 < b - a <= 2.5 for a, b in zip(at, at[1:])):
        return "invalid cycles or gaps between them"
    if not all(r.get("cycle_dropped") == 0 and r.get("cycle_errors") == 0 for r in part):
        return "the cycle log lost records or had errors"
    if t0 is not None and at[0] > t0 or t1 is not None and at[-1] < t1:
        return "the cycles do not reach from the start to the end"
    return ""


QUIET_W = 35  # idle is 16-22 W; a busy guest took 61 W to 99 C at full fan speed on 2026-12-25


def last_cycle(c):
    """The number of the running controller's last cycle, its log without a loss so far."""
    for _ in range(5):
        s = rj(pf.STATUS) or {}
        if s.get("invocation") == c["controller"] and s.get("valid") is True and s.get("cycle_dropped") == 0 and s.get("cycle_errors") == 0 and not s.get("cycle_log_unavailable") and s.get("cycle_seq"):
            return s["cycle_seq"]
        sleep(1)
    raise Incomplete("no valid last record without lost cycles")


def cycles_to(name, c, n):
    """cycles(), once they have reached number n."""
    for _ in range(10):
        got = cycles(name, c["controller"])
        if got and got[-1]["seq"] >= n:
            break
        sleep(1)
    return got


def trigger(rec, recs, c):
    """Was the recorded reason to yield one of the four, by measurements up to and with the observation that decided (`last`, which no cycle
    record has)? `rec`: the controller's own record of its end; `recs`: its cycles. Returns the evidence, or None."""
    reason, last = rec.get("reason") or "", rec.get("last") or {}
    if (last.get("invocation"), last.get("nonce"), last.get("policy"), last.get("mode"), last.get("valid")) != (c["controller"], c["nonce"], c["policy"], "curve", True):
        return None
    t, at = last.get("temp_c"), last.get("obs_mono")
    if t is None or at is None or not recs or last.get("cycle_seq") != recs[-1]["seq"] + 1 or not 0 < at - (recs[-1].get("obs_mono") or 0) <= 2.5:
        return None

    def held(limit, seconds, more=lambda r: True, apart=("temp_mono",)):
        """By the times of the temperatures, as the controller counts. `apart`: the times of which none may be more than 2.5 s after the last one."""
        run = []
        for r in [dict(last, seq=last["cycle_seq"]), *reversed(recs)]:
            if (r.get("valid") is not True or r.get("temp_c") is None or any(r.get(k) is None for k in apart) or r["temp_c"] < limit or not more(r)
                    or (run and (run[-1]["seq"] != r["seq"] + 1 or any(run[-1][k] - r[k] > 2.5 for k in apart)))):
                break
            run.append(r)
        span = run[0]["temp_mono"] - run[-1]["temp_mono"] if run else 0
        return f"{len(run)} readings in a row over {span:.1f} s at or above {limit} C, the last one included" if run and span >= seconds else None

    def says(pattern):
        m = re.fullmatch(pattern, reason)
        return m is not None and int(m[1]) == round(t)
    if says(r"critical (\d+)C"):
        return held(95, 5)
    if says(r"(\d+)C >= hot_c: full speed"):
        return held(90, 10, apart=("temp_mono", "obs_mono"))
    if says(r"(\d+)C: at or above thermal_high_c for 30 s in the top state"):
        return held(85, 30, lambda r: r.get("thermal_high") is True and r.get("state") == 2)
    g = last.get("guard_asked") or {}
    if reason == "the guard saw heat without an answer" and (g.get("invocation"), g.get("policy"), g.get("yield_request")) == (c["guard"], c["policy"], True) \
            and -1 <= at - g["mono"] <= 3:
        return f"the guard's request, {at - g['mono']:.1f} s old, at {g.get('temp_c')} C"
    return None


def settle_yield(c, name, since, ran=None, tried=None):
    """A yield, every part of it verified: the reason measured, its own and the hook's recovery, 30 s, stock power, no inhibit, no restart. `ran`: of a
    load, the controller's last cycle before it, and load_outcome(). `tried`: the folder of the load that it may belong to. Returns the controller's own record, and whether it was decided under that load."""
    rec = end_of(c["controller"], name, pf.EXIT_YIELD)
    need(rec["nonce"] == c["nonce"], "the yield is not of this start")
    full_again(since)
    recs = cycles(f"{name}-cycles.jsonl", c["controller"])
    why = trigger(rec, recs, c)
    need(why, f"no measurements for the reason '{rec['reason']}'")
    bad = thermal_errors([*recs, rec["last"]])
    need(not bad, f"thermal priority did not follow its rule: {bad[:3]}")
    under = False
    if ran is not None:
        first, load = ran
        end, log = rec["last"]["cycle_seq"], rec.get("cycle_log") or {}  # the log's own count, taken once the recovery was over
        gap = whole([*recs, dict(rec["last"], seq=end, cycle_dropped=log.get("dropped"), cycle_errors=log.get("errors"))], first, end, load["began"])
        if gap:
            raise Incomplete(f"no complete cycles from the load to the yield: {gap}")
        under = not halted(c) and under_load(rec["last"]["obs_mono"], load, rec.get("load"))
    g = rj(pf.GUARD_STATUS) or {}
    need(g.get("invocation") == c["guard"] and g.get("emergency") is None and 0 <= pr.clock() - g["mono"] < 5, "the guard did not come through the yield")
    need(pf.loads_quiet(), "load processes are left")
    stock_exact(f"rapl-{name}.json")
    for _ in range(15):  # no restart by itself
        sound(False)
        sleep(2)
    now = show(CTL, "ActiveState", "InvocationID")
    need(now["ActiveState"] != "active" and now["InvocationID"] in ("", c["controller"]), f"control came back by itself: {now}")
    put("last-end", {"kind": "yield", "controller": c["controller"]})
    put("yields", {"list": history_of("yields")["list"] + [{"step": name, "reason": rec["reason"], "controller": c["controller"], "under_load": under, "returned": None,
                                                                          "of": None, "at": rec["last"]["obs_mono"], "there": rec.get("load"), "tried": tried, "halted": halted(c)}]})
    say(f"yield: {rec['reason']}; {why}")
    return rec, under


def belongs(rec, ran, under):
    """Whichever step finds a yield: one that was decided `under` the load `ran` belongs to it. One without a load, or after the load's end, was at idle; of
    any other it is not known, and that stays with the yield (`of` None) until unsettled() finds the proof."""
    idle = ran is None or not under and ran["end"] is not None and rec["last"]["obs_mono"] > ran["end"]
    if not under and not idle:
        raise Incomplete(f"no proof that the yield was decided under the load: {ran}")
    put("yields", {"list": [dict(y, of="idle" if idle else "load", under_load=not idle) if y["controller"] == rec["last"]["invocation"] else y for y in history_of("yields")["list"]]})
    if idle:
        raise Failed(f"yielded at idle, not under a load: {rec['reason']}")


def ran_of(d, name):
    """load_outcome() of the load that was tried in the folder `d`: as that step verified it, or, if it did not come to that, from the journal of now."""
    return rj(f"{d}/ran.json") or load_ran(rj(f"{d}/attempted.json"), name)


def its_own(y):
    """Is the load that was tried before this yield one of the very start that yielded, by both names of that start?"""
    tried = rj(f"{y['tried']}/attempted.json") or {}
    names = tried.get("controller"), tried.get("nonce")
    return all(map(a_name, names)) and names[0] == y["controller"] and any((x.get("controller"), x.get("nonce")) == names for x in starts())


def unsettled():
    """The yields of which it is not known whether they were under a load, tried once more; then all that were, those just found included, by the evidence itself and not by what was written of it (371)."""
    for y in history_of("yields")["list"]:
        if y["of"] is None:
            need(y["tried"], f"a yield without a class: {y}")
            if not its_own(y):
                raise Incomplete(f"no proof that the load tried before it was of the start that yielded: {y}")
            ran = ran_of(y["tried"], "again")
            belongs({"reason": y["reason"], "last": {"invocation": y["controller"], "obs_mono": y["at"]}}, ran, not y["halted"] and under_load(y["at"], ran, y["there"]))
    for y in history_of("yields")["list"]:
        if y["of"] == "load" and not (its_own(y) and under_load(y["at"], ran_of(y["tried"], "again"), y["there"])):
            raise Incomplete(f"no evidence that this yield was under a load: {y}")


def halted(c):
    """Had the watcher asked for a stop while this controller ran? By its own record, written before anything was stopped."""
    return c["controller"] in state()["halted"]


def load_outcome(js, start_us, n, result):
    """What the load itself recorded. `how`: 'refused', 'complete', 'protection' (it saw protection lost) or 'ended' (from outside), once its workers had
    started; 'fault' if they never did, or one was lost. When they `began`, when it said its `end` (None if it does not), and when it last saw every worker
    `alive`, which it does each second and before either end. `workers`: which processes they were, or [] if that is not known of every one."""
    said = [(e.get("MESSAGE"), int(e["__MONOTONIC_TIMESTAMP"]) / 1e6) for e in js]
    when = lambda text: next((t for m, t in said if m == text), None)
    began, done, lost = when(f"workers started {n}"), when("load complete"), when("protection lost; ending load")
    alive = max((t for m, t in said if m == f"workers alive {n}"), default=None)
    ids = next((m.split()[2:] for m, _ in said if str(m).startswith("worker ids ")), [])
    ids = ids if len(set(ids)) == n and all(re.fullmatch(r"\d+:\d+", x) for x in ids) else []
    out = {"how": "refused", "began": None, "end": None, "alive": None, "workers": ids, "result": result}
    if when("not safe to start") is not None:
        return out
    if began is None or not began > start_us / 1e6 > 0 or when("worker lost; ending load") is not None:
        return dict(out, how="fault")
    out.update(how="ended" if lost is None else "protection", began=began, end=lost if done is None else done, alive=alive)
    if out["end"] is not None and (alive is None or not 0 <= out["end"] - alive <= 2.5):
        return dict(out, how="fault")
    if out["how"] == "protection" and result not in ("exit-code", "signal"):
        return dict(out, how="fault")
    if done is not None:
        out["how"] = "complete" if done - start_us / 1e6 >= 289 and result == "success" else "fault"
    return out


def under_load(at, load, there):
    """Was a yield decided at `at` with all the workers there? Only the controller's own look says so (`there`, begun after the decision and finished before
    its kill): every one of the original processes was alive in the load's cgroup. The load's last lines say when it wrote them, not when it looked. And
    what ended the load fits: that kill, its own end, or that it saw the protection go."""
    there = there or {}
    return (load is not None and load["how"] in ("complete", "protection", "ended") and load["began"] < at and (load["end"] is None or at <= load["end"]) and (load["how"] != "ended" or load["result"] == "signal")
            and bool(load["workers"]) and pf.is_num(there.get("from")) and 0 <= there["from"] - at <= 2.5
            and set(load["workers"]) <= set(there["by"].get(load["unit"], [])))


def load_ran(x, name):
    """load_outcome() of the attempt `x`, by its unit's result and its journal."""
    unit, inv = x["unit"], x["load"]
    result = show(unit, "Result", "InvocationID", "ExecMainStatus")
    keep(f"{name}-load-unit.json", result)
    js = rows(journal(f"{name}-load.json", "-o", "json", f"_SYSTEMD_INVOCATION_ID={inv}"))
    said = [str(e.get("MESSAGE")) for e in rows(journal(f"{name}-load-manager.json", "-u", unit, "-o", "json")) if e.get("INVOCATION_ID") == inv]
    if result["InvocationID"] != inv:  # unloaded after its end: then systemd's own message must say how it ended
        failed = next((m[1] for m in (re.fullmatch(re.escape(unit) + r": Failed with result '([a-z-]+)'\.", t) for t in said) if m), "unknown")
        result["Result"] = "success" if f"{unit}: Deactivated successfully." in said else failed
    return dict(load_outcome(js, x["start"], x["n"], result["Result"]), unit=unit)


def load(a):
    n = int(a[0])
    c, name = running(), f"T7-{n}"
    need(pf.loads_quiet(), "a load is still there")
    if pf.load_ok() != 0 or state()["temp"] > 65:
        raise Kept(f"NOT STARTED: not cool idle: {state()['temp']} C")
    unit = f"prox-fan-load@{n}.service"
    subprocess.run(["systemctl", "reset-failed", unit], capture_output=True)
    first = last_cycle(c)
    admit(True)
    t0 = pr.clock()
    sh("systemctl", "start", unit)  # nothing between this and admit() that could wait; a failure from here on is a STOP, so no attempt is lost
    u = show(unit, "InvocationID", "ExecMainStartTimestampMonotonic", "MainPID", "ActiveState")
    keep(f"{name}-start.json", u)
    inv, start = u["InvocationID"], int(u["ExecMainStartTimestampMonotonic"])
    need(re.fullmatch("[0-9a-f]{32}", inv) and start > 0, f"load not identified: {u}")
    tried = {"unit": unit, "n": n, "load": inv, "start": start, "controller": c["controller"], "nonce": c["nonce"], "at": t0, "cycle": first}
    keep("attempted.json", tried)
    say(f"load {n}: {inv}")
    y = None
    while show(unit, "ActiveState")["ActiveState"] not in ("inactive", "failed"):
        left_by_watcher()
        protected()
        y = y or sound_or_yield(c)
        need(pr.clock() - t0 < 320, "the load runs past its limit")
        sleep(2)
    need(show(unit, "InvocationID")["InvocationID"] in ("", inv), "another load ran")
    ran = load_ran(tried, name)
    keep("ran.json", ran)  # what a later step goes by: the journal may be gone by then
    how = ran["how"]
    need(wait(pf.loads_quiet, 10), "load processes are left")
    y = y or sound_or_yield(c)
    slow_smm(f"kernel-{name}.txt")
    top = {k: v[1] for k, v in covered(t0).items()}
    out = {"load": inv, "outcome": how, "yield": None if y is None else y["reason"], "seconds": round(pr.clock() - t0), "highest": top}
    say(json.dumps(out))
    need(how not in ("fault", "refused"), f"load: {how}")
    if y is not None:
        rec, under = settle_yield(c, name, t0, (first, ran), tried=D)
        if halted(c):
            raise Incomplete("the watcher had asked for a stop as well: this end proves nothing")
        belongs(rec, ran, under)
        put(f"load-{n}", dict(out, outcome="complete" if how == "complete" else "yielded"))
        return f"YIELDED: {rec['reason']}; the load: {how}; highest {top}. The curve is off; `on` is the manual return"
    if how == "protection":
        running()
        raise Incomplete("the load saw protection lost while the curve ran on")
    need(how == "complete", f"load: {how}, without a yield")
    running()
    last = last_cycle(c)
    recs = cycles_to(f"{name}-cycles.jsonl", c, last)
    gap = whole(recs, first, last, ran["began"], ran["end"])
    if gap:
        raise Incomplete(f"no complete cycles of the load: {gap}")
    bad = thermal_errors(recs)
    need(not bad, f"thermal priority did not follow its rule: {bad[:3]}")
    put(f"load-{n}", out)
    return f"COMPLETED at stock power; highest {top}. The curve runs on"


def not_by_abort(found, abort, controller, guard, t0, seen_on):
    """Which of the controller's two reasons this abort does not explain. It writes its reason first: the controller sees that only later, and only after the
    kill at t0. The override it must have found Disabled itself, written, and read Enabled (its journal: `guard`, with the time by which the write was
    done); and the reading by which the controller saw it Enabled must have begun after that (`seen_on`). `found`: newest first."""
    seen = [int(e["__MONOTONIC_TIMESTAMP"]) / 1e6 for e in controller if "inhibit file present" in str(e.get("MESSAGE"))]
    wrote = [float(m[1]) for m in (re.fullmatch(r"protect: FanCtrlOvrd was False, written at (\d+\.\d+), then read True", str(e.get("MESSAGE"))) for e in guard) if m]
    shown = {"inhibit file present": bool(seen) and min(seen) > t0,
             "FanCtrlOvrd turned on outside prox-fan": bool(wrote) and pf.is_num(seen_on) and t0 <= min(wrote) <= seen_on}
    return [r for r, by_it in shown.items() if r in found and not (by_it and found.index(r) < found.index(abort))]


def fault(a):
    kind = a[0]
    c, name = running(), f"fault-{kind}"
    s = state()
    if s["loads"] or not pf.loads_quiet() or s["temp"] > 60:
        raise Kept(f"NOT STARTED: not cool idle: {s['temp']} C, loads {s['loads']}")
    unit = GUARD if kind == "guard" else CTL
    u = show(unit, "InvocationID", "MainPID", "ActiveState")
    pid = int(u["MainPID"])
    need(u["InvocationID"] == c["guard" if kind == "guard" else "controller"] and u["ActiveState"] == "active" and pid > 1 and pf.pid_alive(pid)
         and f"/{unit}" in rd(f"/proc/{pid}/cgroup"), f"not the recorded process: {u}")
    t0 = pr.clock()
    if kind == "stop":
        end_cleanly(name)
        slow_smm(f"kernel-{name}.txt")
        need(pr.inhibited() is None, "an inhibit after a clean stop")
        return "recorded end 0, confirmed by the stop hook, full speed in time, no inhibit"
    if kind == "stall":
        pf.write_json_atomic(f"{pr.RUN}/expect.json", {"kind": "stall", "invocation": c["controller"], "at": pr.clock()})
    os.kill(pid, {"kill": signal.SIGKILL, "guard": signal.SIGKILL, "stall": signal.SIGSTOP}[kind])
    wait(lambda: state()["on"] is False, 60, 0.5)
    r = wait(lambda: (lambda x: x if x["ActiveState"] in ("inactive", "failed") else None)(show(unit, "ActiveState", "Result", "ExecMainCode", "ExecMainStatus", "InvocationID", "NRestarts")), 180)
    keep(f"{name}-ended.json", r or {})
    pf.remove(f"{pr.RUN}/expect.json")
    want = {"kill": [("signal", "2", "9")], "guard": [("signal", "2", "9")], "stall": [("watchdog", "2", "6"), ("watchdog", "3", "6")]}[kind]
    need(r is not None and r["InvocationID"] == u["InvocationID"] and (r["Result"], r["ExecMainCode"], r["ExecMainStatus"]) in want and r["NRestarts"] == "0", f"ended as {r}")
    how = f"{r['Result']} {'dumped' if r['ExecMainCode'] == '3' else 'killed'} {'ABRT' if kind == 'stall' else 'KILL'}"  # as the stop hook sees it
    rec = end_of(c["controller"], name, None)
    full_again(t0)
    if kind == "guard":
        aborts_done()
        text = journal(f"{name}-guard.txt", "-o", "cat", f"_SYSTEMD_INVOCATION_ID={c['guard']}")
        guard = rows(journal(f"{name}-guard.json", "-o", "json", f"_SYSTEMD_INVOCATION_ID={c['guard']}"))
        bad = not_by_abort(reasons(), f"abort: guard ended: {how}", rows(rd(f"{D}/{name}-controller.json")), guard, t0, rec.get("ovr_on_at")) if f"abort: guard ended: {how}" in reasons() else []
        if bad:
            raise Incomplete(f"not shown to be this abort's doing, so the reasons stay: {bad}")
        need(re.search(r"^abort: full speed verified \(\d+ RPM\); release True; FanCtrlOvrd True; OK$", text, re.M), "the guard's stop hook did not verify its abort")
        expect(name, [rf"abort: guard ended: {how}"],  # the controller or the watcher may notice before the abort has ended control
               [r"no good record of the guard", r"the guard was silent", r"inhibit file present", r"FanCtrlOvrd turned on outside prox-fan", r"s14 watcher: no record of the guard", r"abort: s14 watcher: no record of the guard"])
    else:
        need(not os.path.exists(f"{pr.RUN}/tripped"), "the watcher tripped as well")
        g = rj(pf.GUARD_STATUS) or {}
        need(g.get("invocation") == c["guard"] and g.get("emergency") is None, f"the guard did not come through: {g.get('emergency')}")
        if kind == "stall":
            said = [e for e in rows(journal(f"{name}-manager.json", "-u", CTL, "-o", "json")) if e.get("INVOCATION_ID") == c["controller"] and "Watchdog timeout (limit 15s)" in str(e.get("MESSAGE"))]
            need(len(said) == 1 and 0 < int(said[0]["__MONOTONIC_TIMESTAMP"]) / 1e6 - t0 <= 17, f"not one watchdog timeout after the stall: {said}")
        expect(name, [rf"everyday control ended abnormally \({how}, recorded end None\)"])
    stock_exact(f"rapl-{name}.json")
    slow_smm(f"kernel-{name}.txt")
    sleep(5)
    need(show(CTL, "ActiveState")["ActiveState"] != "active", "control came back by itself")
    put("last-end", {"kind": "fault", "controller": c["controller"]})
    return f"{kind}: ended as it must, full speed verified in time"


def observe():
    """300 s at stock power and full speed, supervised and recorded without a gap; earlier, power kept, if the package holds 92 C for 10 s."""
    t0, hot, end = pr.clock(), None, "300 s"
    while pr.clock() - t0 < 300:
        s = sound(False, tripped=True)
        hot = (hot or pr.clock()) if s["temp"] >= 92 else None
        if hot is not None and pr.clock() - hot >= 10:
            end = "ended early at 92 C for 10 s, fan at full speed, stock power kept"
            break
        sleep(2)
    lo, hi = covered(t0)["temp"]
    return f"{lo:.0f}-{hi:.0f} C; {end}"


def put_config():
    """The original settings back: complete or not at all."""
    config, new = f"{E}/original-config.json", pf.CONF + ".s14"
    archive(pf.CONF, f"{D}/config-at-close.json")
    if archive(config, new) != sha(config):
        os.remove(new)
        raise Stop("the kept settings changed")
    shutil.copymode(pf.CONF, new)
    os.replace(new, pf.CONF)
    need(sha(config) == sha(pf.CONF), "the original settings are not back byte for byte")
    sh("/usr/local/sbin/prox-fan", "validate")
    say("the original settings are back, byte for byte")


def finish(name):
    """The settings, the observation, the retirement and the last checks, alike for a good and an abandoned session. The keeper takes over from
    the watcher and stays until everything else is checked. Its own readings after the request are the last check: full speed, stock power, VM, host,
    the inhibit unchanged, nothing owed. Refused, it goes on watching; so nothing is left to be checked while nobody watches."""
    inhibited = reasons()
    released()
    if os.path.exists(f"{E}/original-config.json"):  # an entry that never came to its install changed nothing
        put_config()
    need(sh("systemctl", "is-enabled", CTL, check=False).strip() == "disabled", "prox-fan starts at boot")
    stock_exact(f"rapl-{name}.json")
    seen = observe()
    say(f"stock power, full speed: {seen}")
    for f in (f"{pr.RUN}/tripped", f"{pr.RUN}/stopped"):  # only after a trip; the watcher retires only without them
        if os.path.exists(f):
            archive(f, f"{D}/{os.path.basename(f)}")
            os.remove(f)
    hand_over()
    sound(False, tripped=True)
    need(reasons() == inhibited, f"the inhibit changed: {reasons()}")
    stock_exact(f"rapl-{name}-keeper.json")
    for u in (GUARD, CTL):
        journal(f"{name}-{u}.txt", "-u", u)
    for f in (pf.OWNER, pf.STATUS, pf.GUARD_STATUS):
        if os.path.exists(f):
            archive(f, f"{D}/{os.path.basename(f)}")
    shutil.copytree(f"{pr.RUN}/duty", f"{D}/duty", dirs_exist_ok=True)
    retire("keeper")
    return seen


def rest(what):
    """Three readings of full speed by this step itself."""
    proof = pr.Proof()
    need(wait(lambda: (proof.add(*pr.fan_reading(), 0), proof.at(0))[1], 15), f"{what}: full speed is not verified")


def guard_off(give_up):
    """`fan off` until the guard, which stays while anything is warm, has taken and acknowledged its disarm. `give_up`: may a guard that does not work be ended?"""
    inv = show(GUARD, "InvocationID", "ActiveState")
    for i in range(20):
        r = subprocess.run([FAN, "off"], capture_output=True, text=True, timeout=300)
        say((r.stdout + r.stderr).strip())
        if r.returncode == 0:
            break
        g = rj(pf.GUARD_STATUS) or {}
        works = g.get("invocation") == inv["InvocationID"] and g.get("emergency") is None and 0 <= pr.clock() - g.get("mono", 0) < 5
        if give_up and not works:
            subprocess.run(["systemctl", "stop", GUARD], capture_output=True, timeout=200)
            return "ended by its stop hook"
        need("`fan off` again later" in r.stderr and i < 19, "fan off")
        sleep(30)
    need(pf.guard_down(), "the guard is still there")
    if inv["ActiveState"] != "active":
        return "no guard was running"
    need("guard-disarm: acknowledged True, unit inactive: clean" in r.stdout and show(GUARD, "ActiveState")["ActiveState"] == "inactive", "the guard did not acknowledge its disarm")
    return f"guard {inv['InvocationID']} acknowledged its disarm"


def close(_):
    running_now = state()["on"]
    sound(bool(running_now))
    account()
    settled = False
    with contextlib.suppress(Incomplete):  # then the session is INCOMPLETE below
        unsettled()
        settled = True
    t0, c = pr.clock(), history_of("control")
    if c["controller"] is not None:
        g = show(GUARD, "InvocationID", "ActiveState")
        need(g == {"InvocationID": c["guard"], "ActiveState": "active"}, f"not the guard that `on` started: {g}")
    ack = guard_off(False)
    say(ack)
    if running_now:
        end_of(c["controller"], "close", pf.EXIT_STOPPED)
        full_again(t0)
    established()
    sound(False)
    seen = finish("close")
    done = {n: ([v for m, v, _ in history() if m == n] or [None])[-1] for n in ORDER}
    yields = history_of("yields")["list"]
    under_load = [y for y in yields if y["under_load"]]
    whole = settled and all(v == "PASS" for v in done.values()) and under_load and all(y["returned"] and y["of"] == "load" for y in yields) and ack.endswith("its disarm")
    for k, v in done.items():
        say(f"  {k}: {v or 'not run'}")
    return ("the session is PASS in every part" if whole else "closed cleanly; the session as a whole is INCOMPLETE" + ("" if under_load else ": no yield under load was seen"),
            {"overall": "PASS" if whole else "INCOMPLETE", "steps": done, "yields": yields, "guard": ack, "stock": seen})


def abandon(_):
    """After a trip or a stop. A guard that works is asked to leave as in `close`; one in an emergency is stopped, and its stop hook aborts once more."""
    for n, v, d in history():
        if n == "review" and v != "PASS":
            reinstate(d)
    if show(CTL, "ActiveState")["ActiveState"] not in ("inactive", "failed"):
        subprocess.run(["systemctl", "stop", CTL], capture_output=True, timeout=120)
    for unit in PROTECTORS[::-1]:  # one that died is needed again for the way out
        if show(f"s14-{unit}.service", "ActiveState")["ActiveState"] != "active":
            start_unit(unit)
    if not pf.guard_down():
        say(guard_off(True))
    need(wait(pf.guard_down, 30), "the guard is still there")
    aborts_done()
    established(60)
    if pr.power_mode()[0] != "stock":
        need(wait(product_gone, 60), "a process of prox-fan is left")
        raise Kept("the power is capped: `restore` is the operator's decision, then `abandon` again")
    seen = finish("abandon")
    return f"closed; inhibit kept: {reasons() or 'none'}", {"overall": "ABANDONED", "inhibit": reasons(), "stock": seen}


STEPS = {f.__name__: f for f in (enter, baseline, prove, capdemo, restore, on, t6, listen, load, fault, review, close, abandon)}
ARGS = {"prove": ("watch", "keeper", "retire", "link"), "listen": ("steady", "surged", "not-heard"), "load": ("4", "16"), "fault": ("guard", "stall", "kill", "stop")}
ORDER = ("enter", "baseline", "prove-watch", "prove-keeper", "prove-retire", "prove-link", "capdemo", "restore", "t6", "listen-steady", "load-4", "load-16",
         "fault-guard", "fault-stall", "fault-kill", "fault-stop")
LONGEST_STEP = {"enter": 2400, "baseline": 600, "prove": 1200, "capdemo": 120, "restore": 2400, "on": 1800, "t6": 4400, "listen": 60, "load": 900, "fault": 900, "review": 300,
                "close": 2400, "abandon": 2400}  # s; systemd ends a step that takes longer, and its stop hook does what the step cannot


def label(a):
    return a[0] if a[0] == "enter" else "-".join(a)


def history():
    """(step, verdict, folder) of every attempt in order; one without a verdict was ended from outside."""
    ds = sorted(d for d in glob.glob(f"{E}/[0-9][0-9][0-9]-*") if d != D)
    return [(os.path.basename(d)[4:], (rj(f"{d}/verdict.json") or {}).get("verdict", "STOP"), d) for d in ds]


def missing(a):
    """Why this step may not run now (empty: it may). Every step once and in order; after a failure or a stop only the way out."""
    name, h = label(a), history()
    if name == "enter":
        return []
    if os.path.exists(f"{E}/session.json"):
        return ["the session is closed"]
    if name in ("abandon", "restore") and (h and (name == "abandon" or pr.power_mode()[0] == "capped")):
        return []
    if name == "abandon":
        return ["no step has run"]
    bad = [n for n, v, _ in h if v in ("FAIL", "STOP") and n != "abandon"]
    if bad:
        return [f"{bad[-1]} failed: only `abandon` (and `restore`)"]
    passed = lambda n: any(m == n and v == "PASS" for m, v, _ in h)  # once and for all, whatever was asked for later
    t6_stands = [v for m, v, _ in h if m == "t6"][-1:] == ["PASS"]
    before = lambda n: [f"{x} first" for x in ORDER[:ORDER.index(n)] if not passed(x)]
    if name in ("review", "close"):
        return before("baseline")
    if name == "on":
        return before("t6")
    after = [n for n, _, _ in h][max((i for i, x in enumerate(h) if x[0] == "t6"), default=0):]  # since the last T6
    if a[0] == "listen":
        return before("t6") + ([] if t6_stands else ["t6 first"]) + (["that T6 is judged already"] if any(n.startswith("listen") for n in after) else [])
    if name == "t6" and passed("t6"):
        return [] if not t6_stands or "listen-not-heard" in after and "listen-steady" not in after else ["t6 passed already"]
    out = before(name) + ([f"{name} passed already"] if passed(name) else [])
    if a[0] in ("load", "fault") and "listen-steady" not in after:
        out.append("listen steady, of the last T6, first")
    if a[0] == "load" and any(n == name and os.path.exists(f"{d}/attempted.json") for n, _, d in h):
        out.append("this stage was tried already; it runs once")
    return out


def usage_ok(a):
    if not a or a[0] not in STEPS:
        return False
    if a[0] == "enter":
        return len(a) == 2 and re.fullmatch("[0-9a-f]{64}", a[1]) is not None
    return len(a) == 2 and a[1] in ARGS[a[0]] if a[0] in ARGS else len(a) == 1


def recover_control(why, clean):
    """End whatever control or load is left: cleanly for a result, by `abort` for anything wrong. That nothing runs is no proof of cooling."""
    try:
        s = wait(lambda: (lambda x: x if x not in ("activating", "deactivating") else None)(show(CTL, "ActiveState")["ActiveState"]), 90)
        if s in ("inactive", "failed") and pf.loads_quiet():
            rest("no curve or load was running")
            return "no curve or load was running; full speed verified"
    except Exception as e:
        s, why = repr(e), f"{why}; {e!r}"
    if clean and s == "active":
        try:
            end_cleanly(f"end-{int(time.time())}")
            return "the curve was stopped cleanly; full speed verified"
        except Exception as e:
            why = f"{why}; {e!r}"
    r = subprocess.run(["/usr/local/sbin/prox-fan", "abort", f"s14 step: {why}"[:300]], capture_output=True, text=True, timeout=200)
    return f"abort: exit {r.returncode} ({r.stdout.strip().splitlines()[-1:]})"


def newest_log():
    return max(glob.glob(f"{E}/step-*.log"), key=os.path.getmtime, default=None)


def hashes():
    """Every file of the session but this inventory, its mark and the log that is still written: what that one says is in verdict.json."""
    logs = [newest_log(), f"{E}/SHA256SUMS", f"{E}/session.json"]
    text = "".join(f"{sha(os.path.join(d, f))}  {os.path.relpath(os.path.join(d, f), E)}\n" for d, _, fs in sorted(os.walk(E)) for f in sorted(fs) if os.path.join(d, f) not in logs)
    pf.write_sync(f"{E}/SHA256SUMS", text)
    need(rd(f"{E}/SHA256SUMS") == text.strip(), "the hashes were not written")
    return sha(f"{E}/SHA256SUMS")


def step(a):
    """One step, with its verdict written last."""
    global D
    name, code, final, D = label(a), 0, None, None
    why = missing(a)
    if why:  # refused before it began: no attempt
        say(f"{name.upper()} INCOMPLETE NOT STARTED: {'; '.join(why)}")
        return 3
    D = f"{E}/{max([int(os.path.basename(d)[:3]) for d in glob.glob(f'{E}/[0-9][0-9][0-9]-*')], default=0) + 1:03d}-{name}"
    try:
        os.makedirs(f"{E}/state", exist_ok=True)
        os.mkdir(D)
        text = STEPS[a[0]](a[1:])
        verdict, (text, final) = "PASS", text if isinstance(text, tuple) else (text, None)
    except Refused as e:
        verdict, text, code = "INCOMPLETE", str(e), 3
    except Kept as e:
        verdict, text, code = "INCOMPLETE", str(e), 3
    except Incomplete as e:
        verdict, text, code = "INCOMPLETE", f"{e}; {attempt(str(e), True)}", 3
    except Failed as e:
        verdict, text, code = "FAIL", f"{e}; {attempt(str(e), True)}", 2
    except BaseException as e:  # a signal too
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        verdict, text, code = "STOP", f"{e if isinstance(e, Stop) else repr(e)}; {attempt(repr(e), False)}", 1
    try:
        keep("verdict.json", {"verdict": verdict, "text": text, "time": pf.now_utc()})
        if final is not None:  # the one mark of a finished session: last, over the hashes of everything else
            pf.write_sync(f"{E}/session.json", json.dumps(dict(final, evidence=hashes()), indent=1) + "\n")
    except Exception as e:  # no result without its evidence, and no curve without a result
        for f in (f"{D}/verdict.json", f"{E}/session.json" if final is not None else None):
            if f:
                pf.remove(f)
        verdict, text, code = "STOP", f"{text}; the evidence was not written: {e!r}; {attempt(repr(e), False)}", 1
    say(f"{name.upper()} {verdict} {text}")
    return code


def owned():
    """Is this session the one that the pointer names? Until `enter` has written it, nothing on this machine is this step's to end."""
    try:
        return rd(f"{pr.RUN}/evidence") == E
    except OSError:
        return not D.endswith("-enter")


def attempt(why, clean):
    if not owned():
        return "it was not a session yet: nothing was changed and nothing is ended"
    try:
        return recover_control(why, clean)
    except BaseException as e:
        return f"NOT RECOVERED: {e!r}; the watcher and the keeper go on"


def ended():
    """The stop hook of s14-step. First, whatever else hangs: a restoration of power that this very step did not finish is undone. Then a step that
    ended without a verdict, by a kill or by its time, ends control as a stop does; so does the last step without the mark of a finished session."""
    global D
    undone, phase = "", rj(PHASE())
    if phase is not None and phase.get("session") == E and phase.get("invocation") == os.environ.get("INVOCATION_ID"):
        done = pr.rollback(pr.Capper(pr.Crew(pr.zones())), "the restoration was ended from outside")
        undone = f"the restoration was undone, 30 W {'verified' if done else 'NOT VERIFIED; the watcher and the keeper go on'}; "
        if done:
            pf.remove(PHASE())
    ds = sorted(glob.glob(f"{E}/[0-9][0-9][0-9]-*"))
    D = ds[-1] if ds else None
    verdict = (rj(f"{D}/verdict.json") or {}).get("verdict") if ds else "none"
    closed = os.path.exists(f"{E}/session.json")
    if verdict is None or verdict == "PASS" and os.path.basename(D)[4:] in ("close", "abandon") and not closed:
        text = f"the step was ended from outside; {undone}{attempt('the step was ended from outside', False)}"
        say(f"{os.path.basename(D)[4:].upper()} STOP {text}")
        keep("verdict.json", {"verdict": "STOP", "text": text, "time": pf.now_utc()})
    return 0


def run(a):
    """The ssh side: start the unit, follow its log, return its exit code."""
    os.makedirs(pr.RUN + "/duty", exist_ok=True)
    now = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    if a[0] == "enter":  # the pointer to it is the step's to write, once nothing else is there
        where = f"{ALL_EVIDENCE}/session-r14-{now}"
        os.mkdir(where)
    else:
        where = rd(f"{pr.RUN}/evidence")
    log = f"{where}/step-{now}-{label(a)}.log"
    me = f"/usr/bin/python3 {os.path.abspath(__file__)}"
    sh("systemd-run", "--unit=s14-step", "--collect", f"--setenv=S14_E={where}", *fixture_root(), *[x for prop in (
        f"StandardOutput=append:{log}", f"StandardError=append:{log}", "KillMode=mixed", "TimeoutStopSec=300", f"RuntimeMaxSec={LONGEST_STEP[a[0]]}", f"ExecStopPost={me} ended") for x in ("-p", prop)],
       *me.split(), "step", *a)
    done = 0
    while True:
        alive = show("s14-step.service", "ActiveState")["ActiveState"] in pr.ON + ("deactivating",)
        text = open(log).read() if os.path.exists(log) else ""
        sys.stdout.write(text[done:])
        sys.stdout.flush()
        done = len(text)
        if not alive:
            break
        time.sleep(1)
    m = re.findall(rf"^\S+Z {re.escape(label(a).upper())} (PASS|FAIL|INCOMPLETE|STOP) ", text, re.M)
    return {"PASS": 0, "FAIL": 2, "INCOMPLETE": 3}.get(m[-1] if m else None, 1)


def main(a):
    global E
    if len(a) > 1 and a[1] == "run" and usage_ok(a[2:]):
        return run(a[2:])
    E = os.environ.get("S14_E")
    if E and a[1:] == ["ended"]:
        return ended()
    if E and len(a) > 1 and a[1] == "step" and usage_ok(a[2:]):
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(Stop("the step was stopped")))
        return step(a[2:])
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
