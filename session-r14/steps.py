#!/usr/bin/python3
"""The steps of the attended stock-power session on prox, as root (SCOPE.md, "Stock-power session"; astra review 36).

  steps.py run STEP [ARG...]   from ssh: runs the step as the unit s14-step and follows its log. If ssh is lost the step and the
                               protection go on; the curve and the load are stopped (protect.py, attendance). Nothing continues to
                               the next step by itself: every step is one command of the operator.
In order:
  enter                 the reviewed files, their tests, the state revision 13 left, install, watcher and keeper started
  baseline              five minutes at full speed: temperatures, power, VM 100
  prove watch|keeper|retire|link   the protection itself: hung watcher, killed keeper, clean retirement, lost ssh
  capdemo, restore      the real emergency caps, by a test trigger; then stock power back
  on                    wait for 55 C, then `/usr/local/sbin/fan on`; after a yield this is the manual return
  t6                    30 minutes at idle;  `listen steady|surged|not-heard` records what the operator heard
  load 4|16             one stage at stock power
  fault kill|stall|stop|guard      one deliberate fault at cool idle
  review                archive and clear exactly the inhibit reasons that the step before expects, or a stop by the watcher
  close                 `fan off`, the original settings back, five minutes at stock power, the watcher retired last
  abandon               the same end after a trip or a failed step: any inhibit stays

Exit: 0 PASS, 1 STOP (control ended by abort), 2 FAIL, 3 NOT STARTED or INCOMPLETE. A verdict is written last."""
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
from protect import CTL, GUARD, LOADS, pf, r11, rd, rj

REPO = os.path.dirname(pr.HERE)
ALL_EVIDENCE = "/root/prox-fan-evidence"
E = None                     # this session's evidence folder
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


class Failed(Exception):
    """The measured result is not good enough: control is ended cleanly."""


def say(msg):
    print(f"{time.strftime('%FT%TZ', time.gmtime())} {msg}", flush=True)


def need(ok, why):
    if not ok:
        raise Stop(why)


def keep(name, text):
    """Evidence: written, flushed to the disk and read back."""
    f = f"{E}/{name}"
    pf.write_sync(f, text if isinstance(text, str) else json.dumps(text, indent=1, sort_keys=True) + "\n")
    need(rd(f) == (text if isinstance(text, str) else json.dumps(text, indent=1, sort_keys=True)).strip(), f"evidence {name} not written")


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
    end = clock() + within
    while True:
        v = cond()
        if v:
            return v
        if clock() >= end:
            return None
        sleep(every)


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


# ---- the state every step stands on

def state():
    s = rj(f"{pr.RUN}/state.json")
    need(s is not None and 0 <= pr.clock() - s["mono"] < pr.BEAT_S, "no fresh record of the watcher")
    return s


def protected():
    """Both protecting units are the recorded invocations, active and heard within 6 s."""
    for name in PROTECTORS:
        want = rj(f"{pr.RUN}/{name}.unit")
        inv, age = pr.beat_age(name)
        need(want is not None and inv == want["invocation"] and age < pr.BEAT_S, f"{name} is not running fresh")
        u = show(f"s14-{name}.service", "ActiveState", "InvocationID")
        need(u == {"ActiveState": "active", "InvocationID": inv}, f"s14-{name} is {u}")


def left_by_watcher():
    """Stops when the watcher or the keeper tripped, or stopped the curve."""
    f = f"{pr.RUN}/tripped"
    need(not os.path.exists(f), f"tripped: {rd(f) if os.path.exists(f) else ''}")
    f = f"{pr.RUN}/stopped"
    if os.path.exists(f):
        raise Incomplete(f"the watcher stopped the curve: {rd(f)}")


def sound(curve, mode="stock", tripped=False):
    """Everything that must hold in and between steps; `curve`: verified curve control runs, or full speed is established without it.
    `tripped`: after an emergency, an inhibit and the notes of the trip are no obstacle."""
    if not tripped:
        left_by_watcher()
        need(not os.path.exists(pf.INHIBIT), f"inhibited: {reasons()}")
    protected()
    s = state()
    need(s["mode"] == mode and s["power"] == mode, f"power is {s['power']}, mode {s['mode']}, not {mode}")
    need(s["unwell"] is None, f"unwell: {s['unwell']}")
    if curve:
        need(s["on"] is True and pf.load_ok() == 0, "the curve does not run verified")
    else:
        need(s["on"] is False and s["full_since"] is not None and s["rpm"] >= pr.FULL_RPM and s["ovr"] is True, "full speed is not established")
        need(not s["owed"] and not pr.duties(), f"still owed: {s['owed']}")
    return s


def established(within=40):
    """The watcher has seen the end of control and full speed, and nothing is owed any more."""
    need(wait(lambda: (lambda s: s["on"] is False and s["full_since"] is not None and not s["owed"] and not pr.duties())(state()), within), "full speed is not established")


def aborts_done():
    need(wait(lambda: subprocess.run(["pgrep", "-f", "sbin/prox-fan abort"], capture_output=True).returncode == 1, 120), "an abort still runs")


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
    """Every deadline from `since` on was met in time; returns them."""
    out = []
    for f in sorted(glob.glob(f"{pr.RUN}/duty/*.json")):
        d = rj(f)
        need(d is not None, f"unreadable {f}")
        if d["since"] < since:
            continue
        m = rj(f[:-5] + ".met")
        need(m is not None, f"not met: {d}")
        need(m["late"] is False, f"met late: {d} {m}")
        out.append(dict(d, met=m))
    return out


def watch_rows(since):
    return [x for x in (r.split(" ", 1)[1] for r in rd(f"{E}/watch.log").splitlines() if " {" in r) for x in rows(x) if x["mono"] >= since]


# ---- starting and ending the protection

def start_unit(name):
    """One protecting unit; recorded only once it is up, heard and shown to be watched by systemd."""
    unit = f"s14-{name}.service"
    subprocess.run(["systemctl", "reset-failed", unit], capture_output=True)
    for f in (f"{name}.hb", f"{name}.retire", f"{name}.retired", f"{name}.ended"):
        pf.remove(f"{pr.RUN}/{f}")
    exe = f"/usr/bin/python3 {pr.HERE}/protect.py"
    root = [f"--setenv=S14_ROOT={pr.ROOT}"] if pr.ROOT != "/" else []
    sh("systemd-run", f"--unit=s14-{name}", *root, *[x for prop in (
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
    pf.write_json_atomic(f"{pr.RUN}/{name}.retire", {"invocation": inv})
    need(wait(lambda: show(f"s14-{name}.service", "ActiveState")["ActiveState"] in ("inactive", "failed"), 30), f"{name} did not retire")
    r = show(f"s14-{name}.service", "ActiveState", "Result")
    need(r["ActiveState"] == "inactive" and r["Result"] == "success" and pr.retired(name, inv), f"{name} did not retire cleanly: {r}")
    say(f"{name} {inv} retired")


# ---- reviewing the end of control

def reasons():
    return [line.split(" ", 1)[1] for line in rd(pf.INHIBIT).splitlines()] if os.path.exists(pf.INHIBIT) else []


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
        say(f"{d['kind']} {d['name']}: met {d['met']['at'] - d['since']:.1f} s after its start of {pr.ANSWER_S} s ({d['met']['how']})")
    established(10)
    return met


# ---- the steps

def enter(_):
    say("the reviewed files")
    listed = [line.split("  ", 1) for line in rd(f"{pr.HERE}/SHA256SUMS").splitlines()]
    have = sorted(os.path.relpath(os.path.join(d, f), REPO) for d, _, fs in os.walk(REPO) for f in fs if "__pycache__" not in d)
    need(have == sorted([f for _, f in listed] + ["session-r14/SHA256SUMS"]), "the file set is not the reviewed one")
    for h, f in listed:
        need(sha(f"{REPO}/{f}") == h, f"{f} is not the reviewed file")
    shutil.copy(f"{pr.HERE}/SHA256SUMS", f"{E}/SHA256SUMS.reviewed")
    say("the state that revision 13 left")
    units = sh("systemctl", "list-units", "--all", "--no-legend", "--plain", "--state=active,activating,deactivating,reloading", "prox-fan*", "r11-*", "s14-*")
    need([u.split()[0] for u in units.splitlines()] == ["s14-step.service"], f"running: {units}")
    need(not re.search("prox-fan|r11-", sh("systemctl", "list-jobs", "--no-legend", "--plain")), "a job is queued")
    need(not os.path.exists(pf.INHIBIT), f"inhibited: {reasons()}; kept, nothing changed")
    for f in os.listdir(pr.RUN):  # an earlier session of this boot
        if f not in ("evidence", "attend", "duty") or f == "duty" and os.listdir(f"{pr.RUN}/duty"):
            os.makedirs(f"{E}/earlier-run", exist_ok=True)
            shutil.move(f"{pr.RUN}/{f}", f"{E}/earlier-run/{f}")
    os.makedirs(f"{pr.RUN}/duty", exist_ok=True)
    base = rd(f"{ALL_EVIDENCE}/step-t9.latest")
    need(re.search(r"^T9 PASS \(stock power restored and kept", rd(base + ".log").splitlines()[-1]) and rd(base + ".rc") == "0", "revision 13 was not closed by T9 PASS")
    last = rd(f"{ALL_EVIDENCE}/r11-last-controller-{rd(ALL_EVIDENCE + '/guard-invocation.txt')}.txt")
    owner = released()
    need(owner.get("invocation") == last, f"ownership was not released by revision 13's last controller {last}")
    for f in ("T2b-rapl-pre-write.json", "T9-1b2.txt"):
        need(sha(f"{ALL_EVIDENCE}/{f}") == sha(f"{pr.FIXTURES}/{f}"), f"{f} is not the reviewed record")
    need(sh("systemctl", "is-enabled", CTL, check=False).strip() == "disabled", "prox-fan starts at boot")
    proof = pr.Proof()
    need(wait(lambda: (proof.add(*pr.fan_reading()), proof.at(0))[1], 15), "full speed is not verified")
    sh("modprobe", "msr")
    stock_exact("rapl-entry.json")
    slow_smm("kernel-entry.txt")
    live, sticky = pr.critical()
    say(f"critical temperature status now: {live}; sticky log bit on {len(sticky)} of {len(glob.glob('/dev/cpu/[0-9]*'))} CPUs and the package (history, cleared by nobody)")
    need(not live, "critical temperature status")
    keep("identity.json", dict(pf.identity(pf.Hw()), model=rd("/sys/class/dmi/id/product_name"), probe=rj(pf.PROBE), calibration=rj(pf.CALIB), owner=owner))
    say("the tests, with their exact totals")
    for name, folder, cmd, total in tests():
        r = subprocess.run(cmd, cwd=f"{REPO}/{folder}", capture_output=True, text=True, timeout=1200, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        keep(f"tests-{name}.txt", r.stdout + r.stderr)
        lines = (r.stdout + r.stderr).splitlines()
        need(r.returncode == 0 and any(re.fullmatch(total, x) for x in lines) and "skipped" not in r.stderr, f"tests {name}: not exactly the reviewed total")
        say(f"  {name}: {next(x for x in lines if re.fullmatch(total, x))}")
    say("install")
    config = f"{E}/original-config.json"
    shutil.copy2(pf.CONF, config)
    need(sha(config) == sha(pf.CONF), "the original settings were not kept")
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
    cfg = pf.everyday(pf.load_config())
    keep("everyday-config.json", dict(cfg, policy_identity=pf.policy(cfg)))
    say(f"the everyday settings of this calibration have the identity {pf.policy(cfg)}")
    say("the protection")
    need((pr.attend_age() or 99) < pr.ATTEND_S, "no attended session (`protect.py attend`)")
    start_unit("keeper")
    start_unit("watch")
    established()
    sound(False)
    return "the protection runs; the curve was not started"


def tests():
    """(name, folder, command, the exact line that must appear)"""
    totals = rj(f"{pr.HERE}/totals.json")
    ran = lambda k: rf"Ran {totals[k]} tests in .*"
    return [("controller", ".", ["python3", "-m", "unittest", "tests/test_prox_fan.py"], ran("controller")),
            ("fan", ".", ["python3", "-m", "unittest", "tests/test_fan.py"], ran("fan")),
            ("r11", "session-r11", ["python3", "-m", "unittest", "test_r11.py"], ran("r11")),
            ("scripts", ".", ["bash", "session-r11/test_lib.sh"], f"{totals['scripts']} of {totals['scripts']} script fixture checks passed"),
            ("session", "session-r14", ["python3", "-m", "unittest", "test_protect.py", "test_steps.py"], ran("session"))]


def baseline(_):
    sound(False)
    keep("guests.txt", sh("qm", "list") + sh("pct", "list"))
    t0, s = pr.clock(), None
    kernel = sh("journalctl", "-k", "-b", "--no-pager")
    while pr.clock() - t0 < 300:
        s = sound(False)
        sleep(2)
    r = watch_rows(t0)
    need(len(r) >= 270, f"only {len(r)} records in five minutes")
    new = sh("journalctl", "-k", "-b", "--no-pager")[len(kernel):]
    need(not re.search("thermal|throttl|SMM call took", new, re.I), f"kernel messages: {new[-300:]}")
    need(not any(x["critical"] for x in r), "critical temperature status during the baseline")
    lo_hi = {k: [min(v), max(v)] for k in ("temp", "rpm", "watts", "vm_ms", "free_kb", "pressure") for v in [[x[k] for x in r if x[k] is not None]]}
    need(lo_hi["vm_ms"][1] <= 1000 and lo_hi["free_kb"][0] >= pr.MIN_FREE_KB and lo_hi["pressure"][1] <= pr.MAX_PRESSURE, f"VM {pr.VM} is not healthy at rest: {lo_hi}")
    keep("baseline.json", dict(lo_hi, records=len(r), critical_log=s and r[-1]["critical_log"], criterion={
        "guest agent answer at least every (s)": pr.VM_S, "host memory free (kB)": pr.MIN_FREE_KB, "CPU pressure of the VM, 10 s (%)": pr.MAX_PRESSURE}))
    stock_exact("rapl-baseline.json")
    return json.dumps(lo_hi)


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
        answered(t0)
        aborts_done()
        stock_exact(f"rapl-prove-{what}.json")
        hook = f"{what} ended \\({how}\\)"
        expect(f"prove-{what}", [f"s14 {other}: {said}", f"abort: s14 {other}: {said}", f"s14 {what} stop hook: {hook}", f"abort: s14 {what} stop hook: {hook}"])
        pf.write_json_atomic(f"{pr.RUN}/restart.json", {"unit": what})
        return f"{what} lost: seen by the {other} and by its stop hook, full speed verified, stock power kept"
    if what == "retire":
        retire("watch")
        retire("keeper")
        sleep(3)
        need(not os.path.exists(pf.INHIBIT) and not os.path.exists(f"{pr.RUN}/tripped"), "a retirement was taken for a loss")
        start_unit("keeper")
        start_unit("watch")
        established()
        sound(False)
        return "both retired without an abort and were started again"
    need(what == "link", f"prove {what}?")
    say("end the attended session now (120 s)")
    need(wait(lambda: state()["unwell"] == "attendance lost", 120), "the attendance was not lost")
    for _ in range(10):  # the protection goes on without ssh
        protected()
        sleep(1)
    need(not os.path.exists(f"{pr.RUN}/tripped") and not os.path.exists(pf.INHIBIT), "a lost link was taken for a fault")
    say("start the attended session again (10 min)")
    need(wait(lambda: state()["unwell"] is None, 600), "the attended session did not come back")
    sound(False)
    return "the link was lost and came back; watcher and keeper ran on"


def review_stop():
    """The watcher stopped the curve for the attendance or the VM, with no fault in the cooling. The operator goes on only from full speed."""
    f = f"{pr.RUN}/stopped"
    need(os.path.exists(f), "no step is waiting for a review")
    need(not os.path.exists(f"{pr.RUN}/tripped") and not os.path.exists(pf.INHIBIT), f"more than a stop: {reasons()}")
    if state()["unwell"] is not None:
        raise Kept(f"NOT STARTED: {state()['unwell']}")
    released()
    established()
    text = rd(f)
    os.replace(f, f"{E}/reviewed-{len(glob.glob(f'{E}/reviewed-*')) + 1}-stopped")
    sound(False)
    return f"read and cleared: {text}. The curve is off; `on` starts it again"


def review(_):
    """The operator has read the reasons that the step before printed, or why the watcher stopped the curve."""
    x = rj(f"{pr.RUN}/expected.json")
    if x is None:
        return review_stop()
    found = reasons()
    need(found == x["found"] and not unexplained(found, x["required"], x["optional"]), f"the inhibit changed since: {found}")
    need(not pr.duties() and pf.writers_quiet(), "something is still running or owed")
    n = len(glob.glob(f"{E}/reviewed-*"))
    d = f"{E}/reviewed-{n + 1}-{x['step']}"
    os.mkdir(d)
    for f in (f"{pr.RUN}/tripped", pf.INHIBIT):  # the inhibit last
        if os.path.exists(f):
            shutil.copy2(f, d)
            need(sha(f) == sha(f"{d}/{os.path.basename(f)}"), f"{f} not archived")
            os.remove(f)
    need([line.split(" ", 1)[1] for line in rd(f"{d}/inhibit").splitlines()] == found, "a reason was added during the review; it is archived and the session must stop")
    os.replace(f"{pr.RUN}/expected.json", f"{d}/expected.json")
    again = rj(f"{pr.RUN}/restart.json")
    if again is not None:
        start_unit(again["unit"])
        os.remove(f"{pr.RUN}/restart.json")
    established()
    sound(False)
    return f"{len(found)} reasons archived in {os.path.basename(d)} and cleared"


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
    return f"30/30 W applied by the protection itself in {took:.1f} s, every other field unchanged; now `restore`"


class Raise:
    """Stock power back. From the first write until everything is verified, any failure lowers both limits again before anything else."""

    def __init__(self):
        self.z = pr.p("/sys/class/powercap/intel-rapl:0")
        self.token, self.trips = None, self.noted()

    @staticmethod
    def noted():
        f = f"{pr.RUN}/tripped"
        return rd(f) if os.path.exists(f) else None

    def caps(self):
        for i in (0, 1):
            pr.spawn(pr.lower, self.z, i)

    def mine(self):
        mode, _, token = pr.power_mode()
        need(mode == "moving" and token == self.token, "the protection capped the power meanwhile")

    def go(self):
        ref, _ = pr.reference()
        lim = ref["zones"]["intel-rapl:0"]
        self.token = pr.set_power_mode("moving", "operator: stock power back")
        try:
            for i, k in ((1, "short_term"), (0, "long_term")):  # PL2 first
                self.mine()
                pf.write(f"{self.z}/constraint_{i}_power_limit_uw", lim[k]["power_limit_uw"])
            need(wait(lambda: pr.power_now() == "stock", 2, 0.2), "the limits are not the stock record")
            need(pr.rpm() >= pr.FULL_RPM and pr.override() is True, "full speed was lost meanwhile")
            need(self.noted() == self.trips and not pr.duties(), "the protection tripped meanwhile")
            self.mine()
            pr.set_power_mode("stock", "operator: verified against the reviewed record")
        except BaseException as e:
            self.caps()
            pr.owe("power", "restore", pr.clock(), 0, f"restoration failed: {e!r}")
            raise


def restore(_):
    """The operator's decision, after the demonstration or after an emergency whose cause is gone."""
    sound(False, "capped", tripped=True)
    need(r11.rapl_diff(pr.reference()[0], pr.rapl(), pr.CAP_W) == {}, "not the exact 30/30 W state")
    Raise().go()
    sleep(4)
    stock_exact("rapl-restored.json")
    sound(False, tripped=True)
    return "stock power verified in every field"


def cool_gate():
    """Three readings at or under 55 C, 10 s apart, with full speed established throughout; at most 20 minutes."""
    n, end = 0, clock() + 1200
    while n < 3:
        s = sound(False)
        n = n + 1 if s["temp"] <= 55 else 0
        if n < 3:
            if clock() > end:
                raise Incomplete(f"NOT STARTED: {s['temp']:.0f} C, not at or under 55 C for three readings within 20 min")
            sleep(10)
    say(f"cool: {s['temp']:.0f} C")


def on(_):
    want = {k: v for k, v in rj(f"{E}/everyday-config.json").items() if k != "policy_identity"}
    before, came = rj(f"{E}/control.json"), rj(f"{E}/last-end.json")
    sound(False)
    released()
    cool_gate()
    say(sh(FAN, "on", timeout=240).strip())
    need(wait(lambda: (lambda x: x["on"] is True and x["ovr"] is False)(state()), 10, 0.5), "the watcher does not see the curve")
    s, g = rj(pf.STATUS), rj(pf.GUARD_STATUS)
    cfg = pf.load_config()
    policy = pf.policy(want)
    c, u = show(CTL, "InvocationID", "MainPID", "ActiveState"), show(GUARD, "InvocationID", "MainPID", "ActiveState")
    now = {"controller": c["InvocationID"], "nonce": s["nonce"], "guard": u["InvocationID"], "mono": pr.clock(), "policy": policy}
    keep("control.json", now)
    need(json.loads(json.dumps(cfg)) == json.loads(json.dumps(want)) == json.loads(json.dumps(pf.everyday(cfg))), "the settings in use are not the everyday settings")
    need(cfg["guard_max_w"] is None and cfg["heat_yields"] is True and cfg["require_guard"] is True and cfg["curve"] == [[45, 2200], [70, 4017]]
         and (cfg["hot_c"], cfg["hot_hold_s"], cfg["crit_c"], cfg["start_max_c"], cfg["ema_tau_s"], cfg["shortfall_ratio"]) == (80, 10, 95, 65, 30, 0.75), "not the reviewed everyday limits")
    need(s["policy"] == g["policy"] == policy, "controller and guard do not run these settings")
    need(s["invocation"] == now["controller"] and str(s["pid"]) == c["MainPID"] and g["invocation"] == now["guard"] and str(g["pid"]) == u["MainPID"]
         and c["ActiveState"] == u["ActiveState"] == "active", "the records are not of the running units")
    need(now["nonce"] and now["nonce"] != (before or {}).get("nonce") and now["controller"] != (before or {}).get("controller"), "not a new start")
    if (came or {}).get("kind") == "yield":
        need(now["guard"] == before["guard"], "the guard changed over the yield")
    need((rj(pf.OWNER) or {}).get("state") == "held", "ownership is not held")
    t0 = clock()
    while clock() - t0 < 60:
        x = sound(True)
        need(x["controller"] == now["controller"] and x["guard"] == now["guard"] and x["ovr"] is False, "control changed in its first minute")
        sleep(2)
    stock_exact("rapl-curve.json")
    if came:
        os.remove(f"{E}/last-end.json")
    return f"controller {now['controller']} guard {now['guard']} policy {policy}, one minute verified" + (", manual return after a yield" if (came or {}).get("kind") == "yield" else "")


def running():
    """The curve that `on` started still runs; returns its record."""
    c, s = rj(f"{E}/control.json"), sound(True)
    need(s["controller"] == c["controller"] and s["guard"] == c["guard"], "not the controller and guard that `on` started")
    return c


def end_cleanly(name):
    """Stop the curve on purpose, everything verified, the guard still there."""
    c, t0 = rj(f"{E}/control.json"), pr.clock()
    sh("systemctl", "stop", CTL, timeout=100)
    rec = end_of(c["controller"], name, pf.EXIT_STOPPED)
    full_again(t0)
    keep("last-end.json", {"kind": "stop", "step": name})
    return rec


def cycles(name, inv):
    """This controller's complete record, the rotated part first."""
    text = "".join(open(f).read() for f in (pf.CYCLES + ".1", pf.CYCLES) if os.path.exists(f))
    mine = [r for r in rows(text) if r.get("invocation") == inv]
    keep(name, "".join(json.dumps(r) + "\n" for r in mine))
    return mine


def t6(_, seconds=1800):
    c = running()
    t0, started = pr.clock(), c["mono"]
    while pr.clock() - started < seconds + 30:
        x = sound_or_yield(c)
        if x is not None:
            settle_yield(c, "T6", t0)
            raise Failed(f"yielded at idle: {x['reason']}")
        sleep(2)
    n = None
    for _ in range(5):
        s = rj(pf.STATUS) or {}
        if s.get("invocation") == c["controller"] and s.get("valid") is True and s.get("cycle_dropped") == 0 and s.get("cycle_errors") == 0 and not s.get("cycle_log_unavailable"):
            n = s.get("cycle_seq")
            break
        sleep(1)
    if n is None:
        raise Incomplete("no valid last record without lost cycles")
    for _ in range(10):
        got = cycles("T6-cycles.jsonl", c["controller"])
        if got and got[-1]["seq"] >= n:
            break
        sleep(1)
    r = subprocess.run([sys.executable, f"{REPO}/session-r11/r11.py", "t6", f"{E}/T6-cycles.jsonl", c["controller"], str(seconds), str(n)], capture_output=True, text=True)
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
    w = watch_rows(t0)
    keep("T6-watcher.json", {k: [min(v), max(v)] for k in ("temp", "rpm", "watts", "vm_ms", "pressure") for v in [[x[k] for x in w if x[k] is not None]]})
    running()
    return "numerical; provisional until `listen` records what the operator heard. The curve runs on"


def listen(a):
    need(a[0] in ("steady", "surged", "not-heard"), "steady, surged or not-heard")
    keep("T6-listening.json", {"heard": a[0], "time": pf.now_utc()})
    if a[0] == "surged":
        raise Failed("the operator heard surging")
    if a[0] != "steady":
        raise Incomplete("T6 stays provisional")
    return "T6: steady to the operator's ear"


def sound_or_yield(c):
    """None while the curve of `c` runs verified; its record once it ended by a yield. Anything else stops."""
    s = rj(f"{pr.RUN}/state.json") or {}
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
    """Where thermal priority does not follow its rule: on after two readings in a row at or above 70 C, off after 5 s at or under 67 C.
    One record of difference is not judged: a record's time is some milliseconds after its reading's, which moves the 5 s by one cycle."""
    bad, hot, low, high, last, off = [], 0, None, False, None, 0
    for r in recs:
        t, at = r.get("temp_c"), r.get("obs_mono")
        if t is None or at is None or r.get("valid") is not True:
            hot, low, last = 0, None, None
            high = r.get("thermal_high") is True
            continue
        gap = last is not None and at - last > 2.5
        if t >= 70:
            low, hot = None, 1 if gap else hot + 1
            high = high or hot >= 2
        else:
            hot = 0
            if high and t <= 67:
                low = at if low is None or gap else low
                if at - low >= 5:
                    high, low = False, None
            else:
                low = None
        last = at
        off = off + 1 if high is not (r.get("thermal_high") is True) else 0
        if off >= 2:
            bad.append({"seq": r.get("seq"), "temp": t, "expected": high})
            high, low, off = not high, None, 0
    return bad


def trigger(reason, recs, seen):
    """Was the recorded reason to yield one of the four, with its measurements? `recs`: the controller's cycles, which end one before the
    trigger; `seen`: the watcher's records. Returns the evidence, or None."""
    good = [r for r in recs if r.get("valid") is True and r.get("temp_c") is not None and r.get("obs_mono") is not None]

    def held(limit, seconds, more=lambda r: True):
        run = []
        for r in reversed(good):
            if r["temp_c"] < limit or not more(r) or (run and run[-1]["obs_mono"] - r["obs_mono"] > 2.5):
                break
            run.append(r)
        span = run[0]["obs_mono"] - run[-1]["obs_mono"] if run else 0
        return f"{len(run)} readings in a row over {span:.1f} s at or above {limit} C before the last one" if span >= seconds - 2.5 else None

    m = re.fullmatch(r"critical (\d+)C", reason)
    if m and int(m[1]) >= 95:
        return f"one valid reading of {m[1]} C; the watcher saw at most {max((x['temp'] for x in seen if x['temp'] is not None), default=None)} C"
    m = re.fullmatch(r"(\d+)C >= hot_c: full speed", reason)
    if m and int(m[1]) >= 80:
        return held(80, 10)
    m = re.fullmatch(r"(\d+)C: at or above thermal_high_c for 30 s in the top state", reason)
    if m and int(m[1]) >= 70:
        return held(70, 30, lambda r: r.get("thermal_high") is True and r.get("state") == 2)
    if reason == "the guard saw heat without an answer":
        n = [x for x in seen if x["grd"].get("yield_request") is True]
        return f"the guard asked in {len(n)} of the watcher's records, first at {n[0]['mono']:.1f}" if n else None
    return None


def settle_yield(c, name, since):
    """A yield, every part of it verified: the reason measured, its own and the hook's recovery, 30 s, stock power, no inhibit, no restart."""
    rec = end_of(c["controller"], name, pf.EXIT_YIELD)
    need(rec["nonce"] == c["nonce"], "the yield is not of this start")
    met = full_again(since)
    why = trigger(rec["reason"], cycles(f"{name}-cycles.jsonl", c["controller"]), [x for x in watch_rows(since) if x["controller"] == c["controller"]])
    need(why, f"no measurements for the reason '{rec['reason']}'")
    g = rj(pf.GUARD_STATUS) or {}
    need(g.get("invocation") == c["guard"] and g.get("emergency") is None and 0 <= pr.clock() - g["mono"] < 5, "the guard did not come through the yield")
    need(pf.loads_quiet(), "load processes are left")
    stock_exact(f"rapl-{name}.json")
    for _ in range(15):  # no restart by itself
        sound(False)
        sleep(2)
    now = show(CTL, "ActiveState", "InvocationID")
    need(now["ActiveState"] != "active" and now["InvocationID"] in ("", c["controller"]), f"control came back by itself: {now}")
    keep("last-end.json", {"kind": "yield", "step": name, "reason": rec["reason"]})
    say(f"yield: {rec['reason']}; {why}")
    return met


def load_outcome(js, start_us, n, result):
    """What the load itself recorded: 'refused', 'complete', 'protection' (it saw protection lost) or 'ended' (from outside), once its workers had started;
    'fault' if they never did."""
    at = lambda e: int(e["__MONOTONIC_TIMESTAMP"])
    say_ = [(e.get("MESSAGE"), at(e)) for e in js]
    if any(m == "not safe to start" for m, _ in say_):
        return "refused"
    began = next((t for m, t in say_ if m == f"workers started {n}" and t > start_us > 0), None)
    if began is None:
        return "fault"
    done = next((t for m, t in say_ if m == "load complete"), None)
    if done is not None:
        return "complete" if (done - start_us) / 1e6 >= 289 and result in ("success", "") else "fault"
    return "protection" if any(m == "protection lost; ending load" for m, _ in say_) else "ended"


def load(a):
    n = int(a[0])
    if n == 16 and rj(f"{E}/load-4.json") is None:
        raise Kept("NOT STARTED: four threads come first")
    c, name = running(), f"T7-{n}"
    marks = len(glob.glob(f"{E}/{name}-incomplete-*"))
    if marks > 1:
        raise Kept("NOT STARTED: this stage was incomplete twice")
    if marks == 1:
        name += "-second"
    need(pf.loads_quiet(), "a load is still there")
    unit, t0 = f"prox-fan-load@{n}.service", pr.clock()
    subprocess.run(["systemctl", "reset-failed", unit], capture_output=True)
    sh("systemctl", "start", unit)
    u = show(unit, "InvocationID", "ExecMainStartTimestampMonotonic", "MainPID", "ActiveState")
    keep(f"{name}-start.json", u)
    inv, start = u["InvocationID"], int(u["ExecMainStartTimestampMonotonic"])
    need(re.fullmatch("[0-9a-f]{32}", inv) and start > 0, f"load not identified: {u}")
    say(f"load {n}: {inv}")
    y = None
    while show(unit, "ActiveState")["ActiveState"] not in ("inactive", "failed"):
        left_by_watcher()
        protected()
        y = y or sound_or_yield(c)
        need(pr.clock() - t0 < 320, "the load runs past its limit")
        sleep(2)
    result = show(unit, "Result", "InvocationID", "ExecMainStatus")
    keep(f"{name}-unit.json", result)
    js = rows(journal(f"{name}-load.json", "-o", "json", f"_SYSTEMD_INVOCATION_ID={inv}"))
    how = load_outcome(js, start, n, result["Result"] if result["InvocationID"] == inv else "")
    need(wait(pf.loads_quiet, 10), "load processes are left")
    y = y or sound_or_yield(c)
    w = watch_rows(t0)
    top = {k: max((x[k] for x in w if x[k] is not None), default=None) for k in ("temp", "rpm", "watts", "vm_ms", "pressure")}
    out = {"load": inv, "outcome": how, "yield": None if y is None else y["reason"], "seconds": round(pr.clock() - t0), "highest": top}
    say(json.dumps(out))
    need(how not in ("fault", "refused"), f"load: {how}")
    if y is not None:
        need(how in ("ended", "protection", "complete"), f"load: {how}")
        settle_yield(c, name, t0)
        out["outcome"] = "yielded"
        keep(f"load-{n}.json", out)
        return f"YIELDED: {y['reason']}; highest {top}. The curve is off; `on` is the manual return"
    if how == "protection":
        running()
        keep(f"{name}-incomplete-{marks + 1}.json", out)
        subprocess.run(["systemctl", "reset-failed", unit], capture_output=True)
        raise Kept("INCOMPLETE: the load saw protection lost while the curve ran on; one repeat after a review")
    need(how == "complete", f"load: {how}, without a yield")
    running()
    bad = thermal_errors(cycles(f"{name}-cycles.jsonl", c["controller"]))
    need(not bad, f"thermal priority did not follow its rule: {bad[:3]}")
    keep(f"load-{n}.json", out)
    return f"COMPLETED at stock power; highest {top}. The curve runs on"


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
        need(not os.path.exists(pf.INHIBIT), "an inhibit after a clean stop")
        return "recorded end 0, confirmed by the stop hook, full speed in time, no inhibit"
    if kind == "stall":
        pf.write_json_atomic(f"{pr.RUN}/expect.json", {"kind": "stall", "invocation": c["controller"], "at": pr.clock()})
    os.kill(pid, {"kill": signal.SIGKILL, "guard": signal.SIGKILL, "stall": signal.SIGSTOP}[kind])
    wait(lambda: state()["on"] is False, 60, 0.5)
    r = wait(lambda: (lambda x: x if x["ActiveState"] in ("inactive", "failed") else None)(show(unit, "ActiveState", "Result", "ExecMainCode", "ExecMainStatus", "InvocationID", "NRestarts")), 180)
    keep(f"{name}-ended.json", r or {})
    pf.remove(f"{pr.RUN}/expect.json")
    want = {"kill": ("signal", "9"), "guard": ("signal", "9"), "stall": ("watchdog", "6")}[kind]
    need(r is not None and r["InvocationID"] == u["InvocationID"] and (r["Result"], r["ExecMainStatus"]) == want and r["NRestarts"] == "0", f"ended as {r}")
    end_of(c["controller"], name, None)
    full_again(t0)
    if kind == "stall":
        text = rd(f"{E}/{name}-manager.txt")
        need("prox-fan.service: Watchdog timeout (limit 15s)" in text, "no watchdog timeout recorded")
    if kind == "guard":
        aborts_done()
        need("abort: full speed verified" in journal(f"{name}-guard.txt", "-u", GUARD, "-n", "60"), "the guard's stop hook did not verify its abort")
        expect(name, [r"abort: guard ended: signal killed KILL"],  # the controller or the watcher may notice before the abort has ended control
               [r"no good record of the guard", r"the guard was silent", r"s14 watcher: no record of the guard", r"abort: s14 watcher: no record of the guard"])
    else:
        how = "signal killed KILL" if kind == "kill" else "watchdog killed ABRT"
        need(not os.path.exists(f"{pr.RUN}/tripped"), "the watcher tripped as well")
        g = rj(pf.GUARD_STATUS) or {}
        need(g.get("invocation") == c["guard"] and g.get("emergency") is None, f"the guard did not come through: {g.get('emergency')}")
        expect(name, [rf"everyday control ended abnormally \({how}, recorded end None\)"])
    stock_exact(f"rapl-{name}.json")
    sleep(5)
    need(show(CTL, "ActiveState")["ActiveState"] != "active", "control came back by itself")
    keep("last-end.json", {"kind": "fault", "step": name})
    return f"{kind}: ended as it must, full speed verified in time"


def observe():
    """300 s at stock power and full speed; earlier, power kept, if the package holds 92 C for 10 s."""
    t0, hot, lo, hi = pr.clock(), None, 200, 0
    while pr.clock() - t0 < 300:
        s = state()
        need(s["ovr"] is True and s["rpm"] >= pr.FULL_RPM and s["power"] == "stock" and s["temp"] is not None, f"lost at the end: {s}")
        lo, hi = min(lo, s["temp"]), max(hi, s["temp"])
        hot = (hot or pr.clock()) if s["temp"] >= 92 else None
        if hot is not None and pr.clock() - hot >= 10:
            return f"{lo:.0f}-{hi:.0f} C; ended early at 92 C for 10 s, fan at full speed, stock power kept"
        sleep(2)
    return f"{lo:.0f}-{hi:.0f} C in 300 s"


def finish(name, abnormal):
    """The settings, the observation, the retirement and the last checks, alike for a good and an abandoned session."""
    inhibited = reasons()
    released()
    config = f"{E}/original-config.json"
    shutil.copy2(pf.CONF, f"{E}/config-at-close.json")
    shutil.copy2(config, pf.CONF)
    need(sha(config) == sha(pf.CONF), "the original settings are not back byte for byte")
    say("the original settings are back, byte for byte")
    sh("/usr/local/sbin/prox-fan", "validate")
    need(sh("systemctl", "is-enabled", CTL, check=False).strip() == "disabled", "prox-fan starts at boot")
    stock_exact(f"rapl-{name}.json")
    seen = observe()
    say(f"stock power, full speed: {seen}")
    need(state()["unwell"] is None or abnormal, f"unwell: {state()['unwell']}")
    if abnormal:  # what was tripped is kept as evidence; the watcher retires only without it
        for f in ("tripped", "stopped"):
            if os.path.exists(f"{pr.RUN}/{f}"):
                os.replace(f"{pr.RUN}/{f}", f"{E}/{name}-{f}.txt")
    for unit in PROTECTORS:
        retire(unit)
    sleep(2)
    proof = pr.Proof()
    need(wait(lambda: (proof.add(*pr.fan_reading()), proof.at(0))[1], 15), "full speed not verified after the retirement")
    need(reasons() == inhibited, f"the inhibit changed: {reasons()}")
    stock_exact(f"rapl-{name}-last.json")
    pr.guest()
    for u in (GUARD, CTL):
        journal(f"{name}-{u}.txt", "-u", u)
    for f in (pf.OWNER, pf.STATUS, pf.GUARD_STATUS):
        if os.path.exists(f):
            shutil.copy2(f, f"{E}/{name}-{os.path.basename(f)}")
    shutil.copytree(f"{pr.RUN}/duty", f"{E}/duty", dirs_exist_ok=True)
    return seen


def close(_):
    running_now = state()["on"]
    sound(bool(running_now))
    t0 = pr.clock()
    c = rj(f"{E}/control.json")
    for i in range(20):  # a warm guard stays, and so do we
        r = subprocess.run([FAN, "off"], capture_output=True, text=True, timeout=300)
        say((r.stdout + r.stderr).strip())
        if r.returncode == 0:
            break
        need("`fan off` again later" in r.stderr and i < 19, "fan off")
        sound(False)
        sleep(30)
    if running_now:
        end_of(c["controller"], "close", pf.EXIT_STOPPED)
        full_again(t0)
    need(pf.guard_down(), "the guard is still there")
    established()
    sound(False)
    released()
    seen = finish("close", False)
    done = {n: (verdicts(n) or [None])[-1] for n in PROVEN + ("t6", "listen-steady", "load-4", "load-16", "fault-kill", "fault-stall", "fault-stop", "fault-guard")}
    yields = [f for f in ("load-4", "load-16") if (rj(f"{E}/{f}.json") or {}).get("outcome") == "yielded"]
    returned = bool(yields) and "manual return after a yield" in json.dumps([rj(f) for f in glob.glob(f"{E}/verdict-on*.json")])
    whole = all(v == "PASS" for v in done.values()) and returned
    keep("session.json", {"steps": done, "yields": yields, "manual_return": returned, "stock": seen, "overall": "PASS" if whole else "INCOMPLETE"})
    for k, v in done.items():
        say(f"  {k}: {v or 'not run'}")
    return ("the session is PASS in every part" if whole else "closed cleanly; the session as a whole is INCOMPLETE"
            + ("" if yields else ": no yield under load was seen") + ("" if returned or not yields else ": no manual return"))


def abandon(_):
    """After a trip or a stop. The guard may be in an emergency: then it is stopped, and its stop hook aborts once more."""
    if show(CTL, "ActiveState")["ActiveState"] not in ("inactive", "failed"):
        subprocess.run(["systemctl", "stop", CTL], capture_output=True, timeout=120)
    if not pf.guard_down():
        r = subprocess.run([FAN, "off"], capture_output=True, text=True, timeout=300)
        say((r.stdout + r.stderr).strip())
        if not pf.guard_down():
            subprocess.run(["systemctl", "stop", GUARD], capture_output=True, timeout=200)
    need(wait(pf.guard_down, 30), "the guard is still there")
    aborts_done()
    for unit in reversed(PROTECTORS):  # one that died is needed again for the way out
        if show(f"s14-{unit}.service", "ActiveState")["ActiveState"] != "active":
            start_unit(unit)
    established(60)
    if pr.power_mode()[0] != "stock":
        raise Incomplete("the power is capped: `restore` is the operator's decision, then `abandon` again")
    seen = finish("abandon", True)
    keep("session.json", {"overall": "ABANDONED", "inhibit": reasons(), "stock": seen})
    return f"closed; inhibit kept: {reasons() or 'none'}"


STEPS = {f.__name__: f for f in (enter, baseline, prove, capdemo, restore, on, t6, listen, load, fault, review, close, abandon)}
ARGS = {"prove": ("watch", "keeper", "retire", "link"), "listen": ("steady", "surged", "not-heard"), "load": ("4", "16"), "fault": ("kill", "stall", "stop", "guard")}


PROVEN = ("enter", "baseline", "prove-watch", "prove-keeper", "prove-retire", "prove-link", "capdemo", "restore")
FIRST = {"baseline": PROVEN[:1], "prove": PROVEN[:2], "capdemo": PROVEN[:6], "on": PROVEN, "t6": PROVEN, "load": PROVEN + ("t6",), "fault": PROVEN + ("t6",)}


def verdicts(name):
    """All verdicts of one step, in order."""
    fs = [f"{E}/verdict-{name}.json"] + [f"{E}/verdict-{name}-{i}.json" for i in range(2, 100)]
    return [rj(f)["verdict"] for f in fs if os.path.exists(f)]


def missing(a):
    """Steps that must have passed before this one; T6 not after a failure, nor when the operator heard it surge."""
    out = [n for n in FIRST.get(a[0], ()) if verdicts(n)[-1:] != ["PASS"] or n == "t6" and "FAIL" in verdicts(n)]
    return out + (["listen (it surged)"] if a[0] in ("load", "fault") and verdicts("listen-surged") else [])


def usage_ok(a):
    return bool(a) and a[0] in STEPS and (len(a) == 2 and a[1] in ARGS[a[0]] if a[0] in ARGS else len(a) == 1)


def recover_control(why, clean):
    """End whatever control or load is left: cleanly for a result, by `abort` for anything wrong."""
    try:
        s = wait(lambda: (lambda x: x if x not in ("activating", "deactivating") else None)(show(CTL, "ActiveState")["ActiveState"]), 90)
        if s in ("inactive", "failed") and pf.loads_quiet():
            return "no curve or load was running"
    except Exception as e:
        s = repr(e)
    if clean and s == "active":
        try:
            end_cleanly(f"end-{int(time.time())}")
            return "the curve was stopped cleanly; full speed verified"
        except Exception as e:
            why = f"{why}; {e!r}"
    r = subprocess.run(["/usr/local/sbin/prox-fan", "abort", f"s14 step: {why}"[:300]], capture_output=True, text=True)
    return f"abort: exit {r.returncode} ({r.stdout.strip().splitlines()[-1:]})"


def step(a):
    """One step, with its verdict written last."""
    name, code = "-".join(a), 0
    try:
        if missing(a):
            raise Kept(f"NOT STARTED: these have not passed: {', '.join(missing(a))}")
        verdict, text = "PASS", STEPS[a[0]](a[1:])
    except Kept as e:
        verdict, text, code = "INCOMPLETE", str(e), 3
    except Incomplete as e:
        verdict, text, code = "INCOMPLETE", f"{e}; {recover_control(str(e), True)}", 3
    except Failed as e:
        verdict, text, code = "FAIL", f"{e}; {recover_control(str(e), True)}", 2
    except BaseException as e:  # a signal too
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        verdict, text, code = "STOP", f"{e if isinstance(e, Stop) else repr(e)}; {recover_control(repr(e), False)}", 1
    n = len(verdicts(name))
    try:
        keep(f"verdict-{name}{'-' + str(n + 1) if n else ''}.json", {"verdict": verdict, "text": text, "time": pf.now_utc()})
        if a[0] in ("close", "abandon") and code == 0:
            sums = "".join(f"{sha(os.path.join(d, f))}  {os.path.relpath(os.path.join(d, f), E)}\n" for d, _, fs in sorted(os.walk(E)) for f in sorted(fs)
                           if f != "SHA256SUMS" and not f.startswith("step-"))
            keep("SHA256SUMS", sums)
    except Exception as e:
        verdict, text, code = "STOP", f"{text}; the evidence was not written: {e!r}", 1
    say(f"{name.upper()} {verdict} {text}")
    return code


def run(a):
    """The ssh side: start the unit, follow its log, return its exit code."""
    global E
    os.makedirs(pr.RUN + "/duty", exist_ok=True)
    ptr = f"{pr.RUN}/evidence"
    if a[0] == "enter":
        E = f"{ALL_EVIDENCE}/session-r14-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
        os.mkdir(E)
        pf.write_sync(ptr, E)
    else:
        E = rd(ptr)
    log = f"{E}/step-{'-'.join(a)}-{time.strftime('%H%M%S', time.gmtime())}.log"
    sh("systemd-run", "--unit=s14-step", "--collect", "-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}", "-p", "KillMode=mixed", "-p", "TimeoutStopSec=200",
       "/usr/bin/python3", os.path.abspath(__file__), "step", *a)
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
    last = (text.strip().splitlines() or [""])[-1]
    m = re.search(rf"Z {re.escape('-'.join(a).upper())} (PASS|FAIL|INCOMPLETE|STOP) ", last + " ")
    return {"PASS": 0, "FAIL": 2, "INCOMPLETE": 3}.get(m and m[1], 1)


def main(a):
    global E
    if len(a) > 1 and a[1] == "run" and usage_ok(a[2:]):
        return run(a[2:])
    if len(a) > 1 and a[1] == "step" and usage_ok(a[2:]):
        E = rd(f"{pr.RUN}/evidence")
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(Stop("the step was stopped")))
        return step(a[2:])
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
