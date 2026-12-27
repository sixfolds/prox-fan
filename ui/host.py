"""Runs ON the machine with the fan. fanui.py sends this file over SSH to `python3 - VERB [ARG]`. Only the logger (fan-log.service) needs it installed.

  stream          a reading every 3 s and the slow items every 15-30 s, one JSON object per line; only reads
  log             a reading every 3 s into a CSV file per day in LOGS, for as long as it runs; reads the machine only
  sessions        the recorded test sessions on the machine; only reads
  session N       the records of session N; only reads
  mode VALUE      FanCtrlOvrd to Enabled or Disabled, with read-back; refuses while any prox-fan unit is active
  software on|off the machine's own `fan on` / `fan off`, only if its `fan` command has them (revision 14)
"""
import contextlib
import csv
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time

FAN = "/usr/local/sbin/fan"
CONF = "/etc/prox-fan.json"
RUN, STATE = "/run/prox-fan", "/var/lib/prox-fan"
OVR = "/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value"
RAPL = "/sys/class/powercap/intel-rapl:0"
UNITS = ["prox-fan.service", "prox-fan-guard.service", "prox-fan-probe.service", "prox-fan-calibrate.service"]
LOGS = "/var/log/fan-log"
LOG_HEAD = ["utc", "cpu_c", "fan_rpm", "power_w", "cpu_busy_pct", "override", "control", "target_rpm", "ema_c", "thermal_high", "cpu_max_c", "demand_rpm"]
RECORDS = [RUN + "/cycles.jsonl*", "/root/prox-fan-evidence/**/*.jsonl"]
KEEP_DAYS, MIN_FREE = 400, 2_000_000_000  # about 3 MB a day
APPEND = 1 << 20  # more than one line, a header, a new file and the blocks for them can take
EVERY_S, SLOW_S, JOURNAL_S, FRESH_S = 3, 15, 30, 3
POINTS = 6000  # most records of one session that are sent

find = lambda pattern: sorted(glob.glob(pattern, recursive=True))  # the fake machine replaces find, read, write and run
sleep = time.sleep


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read().strip()


def write(path, value):
    with open(path, "w") as f:
        f.write(value)


def run(*argv, timeout=5):
    """The finished process, or None if it could not run or did not answer in time."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None


def attempt(fn):
    """The value, or None if it cannot be read."""
    try:
        return fn()
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, StopIteration):
        return None


def running():
    """Units of prox-fan or its test sessions that are active or queued, or None if systemd did not answer (as in bin/fan)."""
    ours = ("prox-fan", "r11-watch", "s14-")
    j = run("systemctl", "list-jobs", "--no-legend", "--plain")
    r = run("systemctl", "list-units", "--all", "--no-legend", "--plain",
            "--state=active,activating,deactivating,reloading", *[u + "*" for u in ours])
    if r is None or r.returncode != 0 or j is None or j.returncode != 0:
        return None
    jobs = [line.split()[1] for line in j.stdout.splitlines() if len(line.split()) > 1]
    return ([line.split()[0] for line in r.stdout.splitlines() if line.strip()]
            + [f"{u} (queued)" for u in jobs if u.startswith(ours)])


# reading

def hwmon(name):
    return next((os.path.dirname(p) for p in find("/sys/class/hwmon/hwmon*/name") if attempt(lambda: read(p)) == name), None)


def package_temp(paths):
    if paths.get("temp") is None:
        labels = find(f"{hwmon('coretemp')}/temp*_label")
        paths["temp"] = next(p[:-len("label")] + "input" for p in labels if read(p) == "Package id 0")
    return int(read(paths["temp"])) / 1000


def fan_rpm(paths):
    if paths.get("fan") is None:
        paths["fan"] = hwmon("dell_smm") + "/fan1_input"
    return int(read(paths["fan"]))


def counters():
    cpu = attempt(lambda: [int(x) for x in read("/proc/stat").splitlines()[0].split()[1:9]])
    return time.monotonic(), attempt(lambda: int(read(RAPL + "/energy_uj"))), cpu


def record(name, unit):
    """(last record, whether the running unit wrote it now). A record outlives the software, so it is live only if it is fresh and
    its process belongs to the unit; one of a control that is ending is written once and stays live until that process is gone."""
    rec = attempt(lambda: json.loads(read(f"{RUN}/{name}")))
    if not isinstance(rec, dict):
        return None, False
    ours = attempt(lambda: read(f"/proc/{int(rec['pid'])}/cgroup").endswith("/" + unit)) or False
    fresh = attempt(lambda: 0 <= time.monotonic() - rec["mono"] < FRESH_S) or False
    return rec, ours and (fresh or rec.get("mode") == "ending")


def controller(ovr, live):
    """Who drives the fan: bios (full speed), software, dell (automatic), or unknown."""
    if ovr is None:
        return "unknown"
    if ovr == "Enabled":
        return "bios"
    if live:
        return "software"
    owner = attempt(lambda: read(STATE + "/manual-owner"))
    released = owner is None or attempt(lambda: json.loads(owner)["state"]) == "released"
    return "dell" if released else "unknown"  # manual control held, but no running software: a test, or an end that failed


def reading(prev, paths):
    now = counters()
    (t0, e0, c0), (t1, e1, c1) = prev, now
    wrap = attempt(lambda: int(read(RAPL + "/max_energy_range_uj")))
    try:
        temp = package_temp(paths)
    except (OSError, ValueError, StopIteration):
        temp = paths["temp"] = None
    try:
        rpm = fan_rpm(paths)
    except (OSError, ValueError, TypeError):
        rpm = paths["fan"] = None
    ovr = attempt(lambda: read(OVR))
    (status, on), (guard, guarded) = record("status.json", UNITS[0]), record("guard.json", UNITS[1])
    return now, {
        "type": "sample", "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cpu_c": temp, "fan_rpm": rpm,
        "power_w": attempt(lambda: round((e1 - e0) % wrap / 1e6 / (t1 - t0), 1)),
        "cpu_busy_pct": attempt(lambda: round(100 * (1 - (c1[3] + c1[4] - c0[3] - c0[4]) / max(1, sum(c1) - sum(c0))), 1)),
        "override": ovr, "control": controller(ovr, on), "status": status if on else None, "guard": guard if guarded else None}


def unit_states():
    r = run("systemctl", "show", "-p", "Id,ActiveState,SubState,Result", *UNITS)
    if r is None or r.returncode != 0:
        return None
    return [dict(line.split("=", 1) for line in block.splitlines() if "=" in line) for block in r.stdout.strip().split("\n\n")]


def fan_help():
    r = run(FAN, "help", timeout=20)
    return None if r is None or r.returncode != 0 else r.stdout


def has_on(text):
    return bool(text and re.search(r"^\s*fan on\b", text, re.M) and re.search(r"^\s*fan off\b", text, re.M))


def last_run():
    """How the last run of the curve ended, and its rests after heat, by its own record."""
    r = json.loads(read(RUN + "/everyday-run.json"))
    return {"time": r["time"], "end": r.get("end"), "reason": r.get("reason"),
            "rests": [{k: x.get(k) for k in ("time", "reason", "returned", "full_after_s")} for x in r.get("rests") or []]}


def slow(help_text):
    return {
        "type": "slow", "running": running(), "units": unit_states(), "software_switch": has_on(help_text), "fan_command": help_text is not None,
        "can_return": bool(help_text and re.search(r"^\s*fan return on\|off\b", help_text, re.M)), "last_run": attempt(last_run),
        "unfinished": [name for name in ("everyday-open.json", "inhibit.s14-reviewed", "handback-failed") if find(f"{STATE}/{name}")],
        "limits": [attempt(lambda i=i: int(read(f"{RAPL}/constraint_{i}_power_limit_uw")) / 1e6) for i in (0, 1)],
        "inhibit": [line for p in find(STATE + "/inhibit") + find(STATE + "/inhibit.late-*") + find(STATE + "/inhibit.raw-*")
                    for line in (attempt(lambda: read(p)) or "a reason that cannot be read").splitlines()],
        "config": attempt(lambda: json.loads(read(CONF))) if find(CONF) else {},
        "last_status": attempt(lambda: json.loads(read(RUN + "/status.json"))),
        "logged_s": attempt(lambda: round(time.time() - os.stat(find(LOGS + "/fan-*.csv")[-1]).st_mtime))}  # None: there is no log


def journal():
    r = run("journalctl", "-u", "prox-fan*", "-n", "200", "--no-pager", "-o", "json", timeout=10)
    if r is None or r.returncode != 0:
        return None
    rows = []
    for line in r.stdout.splitlines():
        j = attempt(lambda: json.loads(line))
        if j:
            rows.append([int(j.get("__REALTIME_TIMESTAMP", 0)) / 1e6, j.get("UNIT") or j.get("_SYSTEMD_UNIT") or "", str(j.get("MESSAGE"))[:500]])
    return rows


def past():
    """The logged lines of the last day, so that the page also shows the time it was not open."""
    since, rows = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 24 * 3600)), []
    for path in find(LOGS + "/fan-*.csv")[-2:]:
        rows += [line for line in (attempt(lambda: read(path)) or "").splitlines() if line >= since and line[:1].isdigit()]
    return {"type": "past", "csv": "\n".join([",".join(LOG_HEAD), *rows])}


def prune(path):
    """Before every line for the file `path`: the oldest days go beyond KEEP_DAYS, a new one counted, or while less than MIN_FREE would be free after it (another program may fill the disk).
    Is there room now?"""
    days, new, short = sorted(glob.glob(LOGS + "/fan-*.csv")), not os.path.exists(path), lambda: shutil.disk_usage(LOGS).free < MIN_FREE + APPEND
    while len(days) > 1 and (len(days) + new > KEEP_DAYS or short()):
        os.remove(days.pop(0))
    return not short()


def highest(paths):
    """A reading a second until the next line: the highest of them. A spike is shorter than the time between two lines."""
    top = []
    for _ in range(EVERY_S):
        sleep(1)
        top.append(attempt(lambda: package_temp(paths)))
    return max((t for t in top if t is not None), default=None)


def log(rounds=None):
    """`cpu_max_c` is the highest temperature since the line before."""
    prev, paths, room = counters(), {}, True
    while rounds is None or rounds > 0:
        rounds, top = None if rounds is None else rounds - 1, highest(paths)
        prev, d = reading(prev, paths)
        s, out = d["status"] or {}, io.StringIO()
        d.update({k: s.get(k) for k in ("target_rpm", "ema_c", "thermal_high", "demand_rpm")}, cpu_max_c=max((t for t in (top, d["cpu_c"]) if t is not None), default=None))
        path = f"{LOGS}/fan-{d['utc'][:10]}.csv"
        if prune(path) != room:  # the page shows a log that stopped, the journal why
            room = not room
            print("logging again" if room else f"NOT logging: less than {MIN_FREE // 10**9} GB free", flush=True)
        if not room:
            continue
        with open(path, "a+", newline="") as f:
            w = csv.writer(out, lineterminator="\n")
            if f.tell() == 0:
                w.writerow(LOG_HEAD)
            else:
                f.seek(f.tell() - 1)
                if f.read(1) != "\n":  # the last run stopped in the middle of a line
                    out.write("\n")
            w.writerow([d[k] for k in LOG_HEAD])
            f.write(out.getvalue())


def stream():
    yield past()
    prev, paths, due_slow, due_journal, last, stamp, text = counters(), {}, 0, 0, None, 0, None
    while True:
        if time.monotonic() >= due_slow:
            due_slow = time.monotonic() + SLOW_S
            now = attempt(lambda: os.stat(FAN).st_mtime_ns)
            if now != stamp:  # the program only runs again after it was replaced
                stamp, text = now, fan_help()
            yield slow(text)
        if time.monotonic() >= due_journal:
            due_journal, rows = time.monotonic() + JOURNAL_S, journal()
            if rows != last:
                last = rows
                yield {"type": "journal", "rows": rows}
        top = highest(paths)
        prev, sample = reading(prev, paths)
        yield dict(sample, cpu_max_c=top)


# recorded sessions

def when(rec):
    if "wall" in rec:
        return float(rec["wall"])
    import datetime
    return datetime.datetime.fromisoformat(rec["time"]).timestamp()


def session_files():
    found = {}
    for path in [p for pattern in RECORDS for p in find(pattern)]:
        lines = attempt(lambda: read(path).splitlines()) or []
        first, last = attempt(lambda: json.loads(lines[0])), attempt(lambda: json.loads(lines[-1]))
        span = attempt(lambda: [when(first), when(last)])
        if span is None or "temp_c" not in first:
            continue
        key = (len(lines), lines[0], lines[-1])
        if key in found:
            found[key]["copies"] += 1
        else:
            found[key] = {"path": path, "start": span[0], "end": span[1], "records": len(lines), "copies": 1}
    return sorted(found.values(), key=lambda s: -s["end"])


def sessions():
    return {"sessions": session_files()}


def session(n):
    files = session_files()
    if int(n) >= len(files):
        return {"error": "that session is no longer there"}
    recs = [r for r in (attempt(lambda: json.loads(line)) for line in read(files[int(n)]["path"]).splitlines()) if isinstance(r, dict)]
    step = len(recs) // POINTS + 1
    temps = [r["temp_c"] for r in recs if r.get("temp_c") is not None]
    points = [attempt(lambda: [round(when(r), 1), r.get("temp_c"), r.get("rpm"), r.get("target_rpm")]) for r in recs[::step]]
    return dict(files[int(n)], step=step, max_c=max(temps, default=None), points=[p for p in points if p],
                priority=sum(r.get("thermal_high") is True for r in recs), runs=len({r.get("invocation") for r in recs}))


# changes

@contextlib.contextmanager
def hardware_lock():
    """prox-fan's own hardware lock, if it has run since the machine started. False: it is busy."""
    if not find(RUN + "/hw.lock"):
        yield True
        return
    import fcntl
    with open(RUN + "/hw.lock", "r+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def refused(why):
    return {"ok": False, "refused": why}


def mode(value):
    if value not in ("Enabled", "Disabled"):
        return refused("not a fan mode")
    with hardware_lock() as free:
        if not free:
            return refused("prox-fan is using the fan hardware now")
        units = running()
        if units is None:
            return refused("systemd did not answer, so the fan software may be running")
        if units:
            return refused(f"the fan software is running: {', '.join(units)}")
        before, error = attempt(lambda: read(OVR)), None
        try:
            write(OVR, value)
        except OSError as e:
            error = e.strerror or str(e)
        for _ in range(6):
            after = attempt(lambda: read(OVR))
            if after == value:
                break
            sleep(0.5)
    return {"ok": after == value and error is None, "before": before, "after": after, "error": error}


def software(state):
    if state not in ("on", "off"):
        return refused("not on or off")
    if not has_on(fan_help()):
        return refused("the `fan` command on the machine has no on / off (it comes with revision 14)")
    r = run(FAN, state, timeout=170)
    if r is None:
        return {"ok": False, "error": f"`fan {state}` did not finish; look at the live state"}
    return {"ok": r.returncode == 0, "output": (r.stdout + r.stderr).strip()}


VERBS = {"sessions": sessions, "session": session, "mode": mode, "software": software}

if __name__ == "__main__":
    if sys.argv[1] == "stream":
        with contextlib.suppress(BrokenPipeError):
            for item in stream():
                print(json.dumps(item), flush=True)
    elif sys.argv[1] == "log":
        log()
    else:
        print(json.dumps(VERBS[sys.argv[1]](*sys.argv[2:])))
