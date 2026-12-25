#!/usr/bin/python3
"""Independent protection for the attended stock-power session (SCOPE.md, "Stock-power session"; astra review 36).

Two processes, each its own systemd unit, started before the curve and retired after it:

  watch    s14-watch: samples everything once a second and judges it. It ends control (stop the load, inhibit, `prox-fan abort`)
           when something is wrong, and stops the curve cleanly when attendance or VM 100's health is lost.
  keeper   s14-keeper: judges only one thing, whether the watcher is alive, and enforces the deadlines.

A deadline is a file in RUN/duty: "full speed (or an answer to heat, or a verified power state) is owed since S by T". It is written
once and never extended. Each process verifies the cooling itself; a duty not met by its time makes both lower the package limits to
30 W directly through sysfs, every limit in its own thread, and verify them in sysfs and the MSR. Nothing here raises a limit. Heat
alone never lowers power: only cooling that is not verified in time, or a power state that is not verified.

  post watch|keeper   ExecStopPost of those units: any end but the acknowledged retirement protects, with the same deadlines
  attend              reads lines from the attended ssh session; without them the curve and the load are stopped

Times are CLOCK_MONOTONIC. Tests replace ROOT, RUN, clock and the actions; S14_ROOT, a folder marked by .s14-fixture, does the same for a
whole process and exists only for the unit tests under a real systemd in CI (test_units.py).
"""
import collections
import glob
import importlib.machinery
import importlib.util
import json
import math
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def module(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


pf = module("prox_fan", os.path.join(HERE, "..", "bin", "prox-fan"))
r11 = module("r11", os.path.join(HERE, "..", "session-r11", "r11.py"))
FIXTURES = os.path.join(HERE, "..", "session-r11", "fixtures")

ROOT, RUN = "/", "/run/s14"
PROX_FAN = "/usr/local/sbin/prox-fan"
if os.environ.get("S14_ROOT"):
    ROOT = os.environ["S14_ROOT"]
    if not os.path.isfile(ROOT + "/.s14-fixture"):
        sys.exit(f"S14_ROOT {ROOT} is not a fixture root")
    RUN, PROX_FAN, FIXTURES = ROOT + "/run/s14", ROOT + "/usr/local/sbin/prox-fan", ROOT + "/fixtures"
    pf.set_paths(ROOT + "/var/lib/prox-fan", ROOT + "/run/prox-fan")
CTL, GUARD, VM = "prox-fan.service", "prox-fan-guard.service", "100"
LOADS = [f"prox-fan-load@{n}.service" for n in (4, 8, 16)]
UNITS = [CTL, GUARD, "prox-fan-probe.service", "prox-fan-calibrate.service", *LOADS]
ON = ("active", "activating", "reloading")
FULL_RPM, CAP_W, HOT_C, ANSWER_S = 4500, 30, 85, 30
BEAT_S, ATTEND_S, VM_S, MOVING_S = 6, 15, 25, 20   # longest silence of a process, of the attendance, of VM 100; longest power restoration
MIN_FREE_KB, MAX_PRESSURE = 2 * 1024 * 1024, 20.0  # host memory; share of 10 s in which a thread of VM 100 waited for a CPU
clock, sleep = time.monotonic, time.sleep
ERR = (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError)


def p(rel):
    return os.path.join(ROOT, rel.lstrip("/"))


def rd(path):
    with open(path) as f:
        return f.read().strip()


def rj(path):
    """A JSON record, or None."""
    try:
        with open(path) as f:
            v = json.load(f)
        return v if isinstance(v, dict) else None
    except ERR:
        return None


def spawn(fn, *args):
    t = threading.Thread(target=fn, args=args, daemon=True)
    t.start()
    return t


class Log:
    """Printing may block; protection must not. One thread prints; a full queue drops lines."""

    def __init__(self):
        self.q = queue.Queue(2000)
        self.thread = None

    def __call__(self, msg):
        if self.thread is None:
            self.thread = spawn(self._run)
        try:
            self.q.put_nowait(f"{time.strftime('%FT%TZ', time.gmtime())} {msg}")
        except queue.Full:
            pass

    def _run(self):
        while True:
            line = self.q.get()
            try:
                print(line, flush=True)
            except Exception:
                pass
            self.q.task_done()

    def flush(self, within=2):
        end = time.monotonic() + within
        while self.q.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.05)


log = Log()


# ---- readings (their own code, not the controller's)

def hwmon(name):
    for f in glob.glob(p("/sys/class/hwmon/hwmon*/name")):
        if rd(f) == name:
            return os.path.dirname(f)
    raise OSError(f"no hwmon {name}")


def temp():
    v = int(rd(hwmon("coretemp") + "/temp1_input")) / 1000
    if not 1 <= v <= 150:
        raise ValueError(f"temperature {v}")
    return v


def rpm():
    v = int(rd(hwmon("dell_smm") + "/fan1_input"))
    if not 0 <= v <= 20000:
        raise ValueError(f"fan speed {v}")
    return v


def override():
    return {"Enabled": True, "Disabled": False}[rd(p("/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value"))]


def fan_reading():
    """(fan speed or None, when, override or None, when): the override is always read after the speed."""
    r = o = None
    try:
        r = rpm()
    except ERR:
        pass
    ra = clock()
    try:
        o = override()
    except ERR:
        pass
    return r, ra, o, clock()


def msr(cpu, reg):
    fd = os.open(p(f"/dev/cpu/{cpu}/msr"), os.O_RDONLY)
    try:
        return pf._msr(fd, reg)
    finally:
        os.close(fd)


def rapl():
    return pf.rapl_info(0, p("/sys/class/powercap"), p("/dev/cpu/0/msr"), p(pf.NO_TURBO))


def reference():
    """The reviewed stock record: every RAPL field, and MSR 0x1B2."""
    return r11.load(FIXTURES + "/T2b-rapl-pre-write.json"), int(rd(FIXTURES + "/T9-1b2.txt").split("0x1B2=")[1].split()[0], 16)


def power_state(ref, info, r1b2):
    """'stock' or 'capped' (exactly 30/30 W, all else as recorded), 'low' (other limits, verified at or under 30 W), else 'other'."""
    rapl_ref, want = ref
    if r1b2 == want:
        if not r11.rapl_diff(rapl_ref, info):
            return "stock"
        if not r11.rapl_diff(rapl_ref, info, CAP_W):
            return "capped"
    return "other" if pf.rapl_caps_ok(info, CAP_W, CAP_W) else "low"


def power_now(ref=None):
    return power_state(ref or reference(), rapl(), msr(0, 0x1B2))


class Meter:
    """Package power between two readings of the energy counter; an invalid reading is never a baseline."""
    last = None

    def __call__(self):
        z = p("/sys/class/powercap/intel-rapl:0")
        try:
            rng, e, at = int(rd(z + "/max_energy_range_uj")), int(rd(z + "/energy_uj")), clock()
            if not 0 <= e < rng:
                raise ValueError(e)
        except ERR:
            self.last = None
            return None, None
        prev, self.last = self.last, (e, at)
        if prev is None or at <= prev[1]:
            return None, None
        return round((e - prev[0]) % rng / 1e6 / (at - prev[1]), 1), round(at - prev[1], 2)


def critical():
    """(CPUs whose critical temperature status is set now, CPUs with the sticky log bit): 0x1B1 is the package, shown as -1."""
    v = {-1: msr(0, 0x1B1)}
    v.update({int(d.rsplit("/", 1)[1]): msr(int(d.rsplit("/", 1)[1]), 0x19C) for d in glob.glob(p("/dev/cpu/[0-9]*"))})
    return sorted(c for c, x in v.items() if x >> 4 & 1), sorted(c for c, x in v.items() if x >> 5 & 1)


def manager():
    """The units' state as systemd answers it in one call."""
    r = subprocess.run(["systemctl", "show", "--no-pager", "-p", "Id", "-p", "ActiveState", "-p", "InvocationID", "-p", "MainPID", "-p", "Result", "-p", "Job", *UNITS],
                       capture_output=True, text=True, timeout=4)
    out = {}
    for block in r.stdout.strip().split("\n\n"):
        d = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        out[d["Id"]] = d
    if r.returncode != 0 or set(out) != set(UNITS):
        raise OSError(f"systemctl show: {r.returncode}, {sorted(out)}")
    return out


def guest():
    """VM 100 answers its agent (one small exchange, nothing started in the guest or here): ms. Raises when it does not."""
    n, t0 = int(time.monotonic() * 1000), time.monotonic()
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(3)
        s.connect(p(f"/run/qemu-server/{VM}.qga"))
        s.sendall(json.dumps({"execute": "guest-sync", "arguments": {"id": n}}).encode() + b"\n")
        buf = b""
        while not any(json.loads(x) == {"return": n} for x in buf.split(b"\n")[:-1]):
            got = s.recv(4096)
            if not got or time.monotonic() - t0 > 3:
                raise OSError("no answer")
            buf += got
    return round((time.monotonic() - t0) * 1000, 1)


def host():
    """(available memory in kB, VM 100's CPU pressure over 10 s in %, load processes present)."""
    mem = next(int(line.split()[1]) for line in rd(p("/proc/meminfo")).splitlines() if line.startswith("MemAvailable"))
    some = rd(p(f"/sys/fs/cgroup/qemu.slice/{VM}.scope/cpu.pressure")).splitlines()[0]
    return mem, float(some.split("avg10=")[1].split()[0]), pf.busy_cgroups(owners=False, root=p("/sys/fs/cgroup"))


class Sampler:
    """One reading in its own thread, so that one that blocks holds up nothing else. Every reader has its own queue of (began, ended, value or None)."""

    def __init__(self, fn, every=1.0, when=lambda: True):
        self.fn, self.every, self.when, self.out, self.err = fn, every, when, [], None

    def subscribe(self):
        self.out.append(collections.deque(maxlen=120))
        return self.out[-1]

    def poll(self):
        t0, v = clock(), None
        try:
            v = self.fn()
        except Exception as e:
            self.err = repr(e)
        for q in self.out:
            q.append((t0, clock(), v))

    def start(self):
        spawn(self._run)
        return self

    def _run(self):
        while True:
            if self.when():
                self.poll()
            time.sleep(self.every)


def drain(q):
    out = []
    while q:
        out.append(q.popleft())
    return out


class Proof:
    """Full speed: three readings in a row at FULL_RPM, each followed by the override read Enabled, at least 0.9 s apart."""

    def __init__(self):
        self.runs = []

    def add(self, r, ra, o, oa):
        if r is None or r < FULL_RPM or o is not True:
            self.runs = []
        elif not self.runs or ra - self.runs[-1][0] >= 0.9:
            if self.runs and ra - self.runs[-1][0] > 5:
                self.runs = []
            self.runs = (self.runs + [(ra, oa)])[-3:]

    def at(self, since):
        """When the third such reading was complete, if all three began after `since`; else None."""
        return self.runs[-1][1] if len(self.runs) == 3 and self.runs[0][0] >= since else None


class Cooler:
    """Under HOT_C without a break: readings at most 2.5 s apart."""
    since = at = None

    def add(self, t, at):
        if t is None or t >= HOT_C:
            self.since = None
        elif self.since is None or at - self.at > 2.5:
            self.since = at
        self.at = at

    def held(self, since):
        return self.since is not None and self.at - max(self.since, since) >= 5


# ---- what is owed

def owe(kind, name, since, within, why):
    f = f"{RUN}/duty/{int(since * 1000):012d}-{kind}-{name}.json"
    if not os.path.exists(f):
        pf.write_json_atomic(f, {"kind": kind, "name": name, "since": since, "by": since + within, "why": why})
        log(f"OWED {kind} by {since + within:.1f}: {why}")


def duties():
    """Everything not met yet. A file that cannot be read is due now."""
    out = []
    for f in sorted(glob.glob(f"{RUN}/duty/*.json")):
        if not os.path.exists(f[:-5] + ".met"):
            d = rj(f)
            out.append(dict(d, file=f) if d is not None and pf.is_num(d.get("by")) and pf.is_num(d.get("since"))
                       else {"kind": "power", "name": "unreadable", "since": 0.0, "by": 0.0, "why": f, "file": f})
    return out


def meet(d, how, late=False):
    pf.write_json_atomic(d["file"][:-5] + ".met", {"how": how, "at": clock(), "late": late})
    log(f"MET {d['kind']} {d['name']}: {how}")


def power_mode():
    """What the limits should be: ('stock' | 'capped' | 'moving', since, token)."""
    m = rj(f"{RUN}/power.json") or {}
    return (m.get("mode") if m.get("mode") in ("capped", "moving") and pf.is_num(m.get("since")) else "stock"), m.get("since", 0.0), m.get("token")


def set_power_mode(mode, why):
    token = os.urandom(8).hex()
    pf.write_json_atomic(f"{RUN}/power.json", {"mode": mode, "since": clock(), "why": why, "token": token})
    log(f"power mode {mode}: {why}")
    return token


def lower(zone, i):
    """One limit of an enabled package zone, from a value read above 30 W down to 30 W. Nothing else is ever written."""
    try:
        f = f"{zone}/constraint_{i}_"
        if (rd(zone + "/name").startswith("package") and rd(zone + "/enabled") == "1" and os.path.exists(f + "name")
                and rd(f + "name") in ("long_term", "short_term") and int(rd(f + "power_limit_uw")) > CAP_W * 1_000_000):
            with open(f + "power_limit_uw", "w") as out:
                out.write(str(CAP_W * 1_000_000))
    except ERR as e:
        log(f"cap {os.path.basename(zone)} {i}: {e!r}")


def caps_bad():
    """Why the limits are not verified at or under 30 W, in sysfs and the MSR (empty: they are)."""
    try:
        return pf.rapl_caps_ok(rapl(), CAP_W, CAP_W)
    except ERR as e:
        return [repr(e)]


class Capper:
    """The emergency caps. Every attempt and every limit has its own thread: one that blocks stops neither the others nor the next attempt."""
    RETRY_S, MOST = 3, 40

    def __init__(self):
        self.ok_at, self.last, self.tries, self.threads = None, -math.inf, 0, []

    def step(self, why):
        if clock() - self.last < self.RETRY_S:
            return
        self.threads = [t for t in self.threads if t.is_alive()]
        if len(self.threads) >= self.MOST:
            return
        self.last, self.tries = clock(), self.tries + 1
        self.threads.append(spawn(self.attempt, why))

    def attempt(self, why):
        bad = caps_bad()
        if bad:
            log(f"CAPPING at {CAP_W} W: {why}")
            spawn(self._mark, why)  # beside the writes: they wait for nothing
            each = [spawn(lower, z, i) for z in glob.glob(p("/sys/class/powercap/intel-rapl*:*")) if os.path.basename(z).count(":") == 1 for i in range(3)]
            for t in each:
                t.join(1)
            bad = caps_bad()
            log(f"caps {'NOT VERIFIED: ' + str(bad) if bad else 'verified'}")
        elif power_mode()[0] != "capped":
            self._mark(why)
        if not bad:
            self.ok_at = clock()

    def _mark(self, why):
        try:
            set_power_mode("capped", why)
        except ERR as e:
            log(f"power mode: {e!r}")


class Enforcer:
    """Judges what is owed by its own readings. Runs in the watcher, in the keeper and in their stop hooks."""

    def __init__(self, me, fan_q, temp_q, capper=None):
        self.me, self.fan_q, self.temp_q, self.capper = me, fan_q, temp_q, capper or Capper()
        self.proof, self.cooler, self.beat, self.left = Proof(), Cooler(), clock(), []

    def step(self):
        for _, _, v in drain(self.fan_q):
            self.proof.add(*(v or (None, 0, None, 0)))
        for _, at, t in drain(self.temp_q):
            self.cooler.add(t, at)
        left, now = [], clock()
        for d in duties():
            at = self.proof.at(d["since"]) if d["kind"] in ("full", "heat") else None
            capped = self.capper.ok_at is not None and self.capper.ok_at >= d["by"]
            if at is not None and (at <= d["by"] or capped):
                meet(d, f"{self.me}: full speed", at > d["by"])
            elif d["kind"] == "heat" and self.cooler.held(d["since"]) and (self.cooler.at <= d["by"] or capped):
                meet(d, f"{self.me}: cooler for 5 s", self.cooler.at > d["by"])
            elif d["kind"] == "power" and capped:
                meet(d, f"{self.me}: power capped and verified")
            else:
                left.append(d)
        self.left = left
        due = [d for d in left if now >= d["by"]]
        if due:
            self.capper.step("; ".join(f"{d['kind']} {d['name']}: {d['why']}" for d in due)[:400])
        self.beat = clock()

    def run(self):
        while True:
            try:
                self.step()
            except Exception as e:
                log(f"enforcer: {e!r}")  # `beat` stands still: its process notices
            time.sleep(0.5)


# ---- what is judged

class Judge:
    """Everything the watcher concludes, from observations it is given (so it can be tested). `act` has trip(key, reason, since), stop(reason),
    owe(...) and product_capped(why)."""

    def __init__(self, act, now):
        self.act, self.began = act, now
        self.temp_at = self.rpm_at = self.ovr_at = self.pow_at = self.mgr_at = self.vm_at = self.guard_at = now
        self.temp = self.rpm = self.ovr = self.units = self.watts = self.window = self.state = self.vm = None
        self.proof, self.cooler = Proof(), Cooler()
        self.on, self.inv, self.ended_inv, self.off_since = None, None, None, now
        self.est_at = None        # full speed established since control ended, and not lost again
        self.dis_at = self.low = self.under = self.short = self.hot = self.valid_at = self.exp = None
        self.zeros = self.pbad = 0
        self.ginv, self.gstate, self.loads, self.stop_since, self.inhibit_since = None, None, [], None, None
        self.mem, self.pressure, self.squeezed = None, None, 0
        self.told = set()
        act.owe("full", "start", now, ANSWER_S, "the watcher starts")

    def _started(self, inv, at):
        self.on, self.inv, self.est_at, self.dis_at, self.under = True, inv, None, None, None
        self.valid_at = self.exp = self.short = self.stop_since = None
        self.guard_at = max(self.guard_at, at)

    def _ended(self, inv, at, why):
        self.on, self.inv, self.ended_inv, self.off_since, self.est_at = False, inv, inv, at, None
        self.valid_at = self.exp = self.short = self.stop_since = self.under = None
        self.act.owe("full", "end", at, ANSWER_S, f"curve control ended ({why})")

    def _once(self, key, what, reason, now):
        """A condition that stays true, such as a dead process, is one trip; the deadlines go on without it."""
        if (key, what) not in self.told:
            self.told.add((key, what))
            self.act.trip(key, reason, now)

    def _lost(self, how, since):
        self.est_at, self.off_since, self.under = None, since, None
        self.act.trip("full-lost", f"full speed lost: {how}", since)

    def _manager(self, t0, at, units):
        self.mgr_at, self.units = at, units
        c, g = units[CTL], units[GUARD]
        inv, on = c["InvocationID"], c["ActiveState"] in ON
        self.loads = [u for u in LOADS if units[u]["ActiveState"] not in ("inactive", "failed")]
        if on and inv != self.ended_inv:
            if self.on is not True or inv != self.inv:
                self._started(inv, at)
        elif self.on is not False:
            if self.on is None:
                self.on, self.inv, self.ended_inv = False, inv, inv  # as found at the start: owed already
            else:
                self._ended(inv, at, c["ActiveState"])
        elif inv and inv != self.inv:
            self._ended(inv, at, "between two answers")  # it came and went unseen
        elif self.est_at is not None and self.dis_at is not None and self.est_at < self.dis_at <= t0:
            self._lost("FanCtrlOvrd Disabled", self.dis_at)
        if g["ActiveState"] in ON and (g["InvocationID"], self.gstate in ON) != (self.ginv, True):
            self.guard_at = max(self.guard_at, at)  # a guard that has just started gets its time to report
        self.ginv, self.gstate = g["InvocationID"], g["ActiveState"]

    def _fan(self, r, ra, o, oa):
        self.proof.add(r, ra, o, oa)
        if r is not None:
            self.rpm_at, self.rpm = ra, r
            self.zeros = self.zeros + 1 if r == 0 else 0
            self.low = (self.low or ra) if r < 800 else None
            self.under = (self.under or ra) if r < FULL_RPM and self.est_at is not None else None
            self.short = (self.short or ra) if self.exp is not None and r < 0.75 * self.exp else None
            if self.zeros >= 2:
                self.act.trip("stopped", "fan stopped", ra)
        if o is not None:
            self.ovr_at, self.ovr = oa, o
            if o is False:
                self.dis_at = oa

    def _temp(self, t, at):
        self.temp_at, self.temp = at, t
        self.cooler.add(t, at)
        if t >= HOT_C and self.est_at is None:
            if self.hot is None:
                self.hot = at
                self.act.owe("heat", "hot", at, ANSWER_S, f"{t:.0f} C")
        elif self.hot is not None and (self.est_at is not None or self.cooler.held(self.hot)):
            self.hot = None

    def _power(self, v, mode, since, now):
        state, self.watts, self.window = v
        self.pow_at, self.state = now, state
        if mode == "moving" or state == mode or (mode, state) == ("capped", "low"):
            self.pbad = 0
            return
        self.pbad += 1  # two samples in a row: one may be older than the mode
        if self.pbad >= 2 and state in ("capped", "low"):
            self.act.product_capped("found at or under 30 W, not by this session")
            self.act.trip("capped", "prox-fan capped the power", now)
        elif self.pbad >= 2:
            self._power_lost(f"limits are {state}, expected {mode}", now)

    def _power_lost(self, why, now):
        self.act.owe("power", "state", now, 0, why)
        self.act.trip("power", f"power state not verified: {why}", now)

    def see(self, o):
        """One round. `o`: lists of samples `temp`, `fan`, `power`, `crit`, `mgr`, `vm`, `host`, and the records and ages read just now."""
        A = self.act
        for t0, at, v in o["mgr"]:
            if v is not None:
                self._manager(t0, at, v)
        s, g = o["status"] or {}, o["guard"] or {}
        now = clock()
        if self.on:
            if s.get("mode") == "ending" and s.get("invocation") == self.inv or s.get("mode") == "stopped" and s.get("by") == self.inv:
                self._ended(self.inv, now, s["mode"])
            elif s.get("invocation") == self.inv and s.get("valid") is True and pf.is_num(s.get("mono")) and s["mono"] <= now:
                self.valid_at = max(self.valid_at or 0, s["mono"])
                self.exp = s.get("exp_rpm") if s.get("mode") == "curve" and pf.is_num(s.get("exp_rpm")) else None
                if s.get("mode") == "curve" and g.get("invocation") == self.ginv and g.get("policy") != s.get("policy"):
                    self._once("policy", self.inv, "controller and guard run different settings", now)
        for _, _, v in o["fan"]:
            if v is not None:
                self._fan(*v)
        if self.on is False and self.est_at is None:
            self.est_at = self.proof.at(self.off_since)
        for _, at, v in o["temp"]:
            if v is not None:
                self._temp(v, at)
        mode, since, _ = o["mode"]
        for _, at, v in o["power"]:
            if v is not None:
                self._power(v, mode, since, at)
        for _, _, v in o["crit"]:
            if v and not v[0]:
                self.told.discard(("critical", 0))
            elif v:
                self._once("critical", 0, f"critical temperature status on {v[0]}", now)
        for _, at, v in o["vm"]:
            if v is not None:
                self.vm_at, self.vm = at, v
        for _, _, v in o["host"]:
            if v is not None:
                self.mem, self.pressure = v[:2]
                self.squeezed = self.squeezed + 1 if self.mem < MIN_FREE_KB or self.pressure > MAX_PRESSURE else 0
        self._ages(o, g, mode, since)

    def _ages(self, o, g, mode, since):
        """Judged when every reading of this round is in."""
        A, on, now = self.act, self.on, clock()
        for key, at, limit, what in (("temp", self.temp_at, 3, "temperature"), ("rpm", self.rpm_at, 5, "fan speed"),
                                     ("ovr", self.ovr_at, 3 if on else 10, "FanCtrlOvrd"), ("mgr", self.mgr_at, BEAT_S, "systemd")):
            if now - at >= limit:
                A.trip(key, f"{what} unreadable for {limit} s", at + limit)
        if now - self.pow_at >= BEAT_S:
            self._power_lost("unreadable", now)
        if mode == "moving" and now - since > MOVING_S:
            self._power_lost(f"restoration not finished in {MOVING_S} s", now)
        if self.low is not None and now - self.low >= 3:
            A.trip("floor", "fan under 800 RPM for 3 s", now)
        if self.est_at is not None and self.under is not None and now - self.under >= 5:
            self._lost("under 4,500 RPM for 5 s", self.under)
        if on and self.short is not None and now - self.short >= 20:
            A.trip("short", "fan under 75 % of the expected speed for 20 s", now)
        if self.hot is not None and on and now - self.hot >= 15:
            A.trip("heat", "85 C and control goes on", self.hot)
        if g.get("invocation") == self.ginv and pf.is_num(g.get("mono")) and g["mono"] <= now:
            self.guard_at = max(self.guard_at, g["mono"])
            if g.get("emergency") is not None:
                self._once("guard-emergency", self.ginv, f"guard emergency: {g['emergency']}", now)
        if (on and now - self.guard_at >= 5) or (self.gstate == "active" and now - self.guard_at >= 15):
            self._once("guard", (self.ginv, self.inv), "no record of the guard", now)
        if on and self.valid_at is not None and now - self.valid_at >= 5:
            A.owe("full", "lost", self.valid_at + 5, ANSWER_S, "no valid controller cycle for 5 s")
            e = o["expect"] or {}
            if not (e.get("kind") == "stall" and e.get("invocation") == self.inv and pf.is_num(e.get("at")) and 0 <= now - e["at"] < 30):
                A.trip("cycle", "no valid controller cycle for 5 s", now)
        self.inhibit_since = (self.inhibit_since or now) if on and o["inhibit"] else None
        if self.inhibit_since is not None and now - self.inhibit_since >= 5:
            A.trip("inhibit", "the curve goes on although it is inhibited", now)
        peer, age = o["peer"]
        if age is not None and age >= BEAT_S:
            self._once(f"keeper-{peer[:8]}", peer, "the keeper is silent", now)
        why = self.unwell(o["attend_age"], now)
        if why and (on or self.loads):
            if self.stop_since is None:
                self.stop_since = now
                A.stop(why)
            elif now - self.stop_since >= 15:
                A.trip("stop", f"not stopped after: {why}", now)
        elif not on and not self.loads:
            self.stop_since = None

    def unwell(self, attend_age, now):
        """Why no curve or load may go on, though nothing is wrong with the cooling."""
        if attend_age is None or attend_age > ATTEND_S:
            return "attendance lost"
        if now - self.vm_at > VM_S:
            return f"VM {VM} does not answer"
        if self.squeezed >= 3:
            return f"VM {VM} short of host resources ({self.mem} kB free, pressure {self.pressure} %)"
        return None


# ---- the two processes

def beat(name):
    pf.write_json_atomic(f"{RUN}/{name}.hb", {"invocation": os.environ["INVOCATION_ID"], "mono": clock(), "pid": os.getpid()})


def beat_age(name):
    """(invocation, seconds since the named process last reported); (None, None) before it ever did."""
    h = rj(f"{RUN}/{name}.hb")
    return (None, None) if h is None else (h.get("invocation"), clock() - h.get("mono", 0))


def attend_age():
    h = rj(f"{RUN}/attend")
    return None if h is None or not pf.is_num(h.get("mono")) else clock() - h["mono"]


def retired(name, inv):
    return (rj(f"{RUN}/{name}.retired") or {}).get("invocation") == inv


def note(name, text):
    """Append to RUN/<name>: what the steps look for."""
    with open(f"{RUN}/{name}", "a") as f:
        f.write(f"{pf.now_utc()} {text}\n")


class Act:
    """The watcher's and the keeper's actions. None of them waits for the hardware, systemd or a disk in the caller."""
    AGAIN_S, ABORT_S = 60, 180
    LOSSES = ("full-lost", "stopped", "floor", "short", "cycle")  # each new one is owed, however soon after the last

    def __init__(self, me):
        self.me, self.last, self.abort, self.abort_at = me, {}, None, -math.inf
        self.owe = owe

    def trip(self, key, reason, since):
        again = clock() - self.last.get(key, -math.inf) < self.AGAIN_S
        if not again or (key in self.LOSSES and not any(d.get("name") == key for d in duties())):
            owe("full", key, since, ANSWER_S, reason)
        if again:
            return
        self.last[key] = clock()
        log(f"TRIP {key}: {reason}")
        try:
            note("tripped", f"{self.me}: {reason}")
        except OSError as e:
            log(f"tripped: {e!r}")
        self.protect(reason)

    def protect(self, reason):
        spawn(pf.kill_units, list(LOADS))
        spawn(pf.set_inhibit, f"s14 {self.me}: {reason}")
        spawn(self._abort, reason)

    def _abort(self, reason):
        if self.abort is not None and self.abort.poll() is None and clock() - self.abort_at < self.ABORT_S:
            return  # it is on its way; the deadlines do not wait for it
        self.abort_at = clock()
        try:
            self.abort = subprocess.Popen([PROX_FAN, "abort", f"s14 {self.me}: {reason}"], stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            log(f"abort: {e!r}")

    def product_capped(self, why):
        set_power_mode("capped", why)

    def stop(self, reason):
        log(f"STOP: {reason}")
        try:
            note("stopped", reason)
        except OSError as e:
            log(f"stopped: {e!r}")
        spawn(self._stop)

    def _stop(self):
        pf.kill_units(list(LOADS))
        pf.systemctl("stop", CTL, timeout=100)


def samplers(everything=True, when=lambda: True):
    ref, meter = reference(), Meter()
    s = {"fan": Sampler(fan_reading, 1, when), "temp": Sampler(temp, 1, when)}
    if everything:
        s.update(power=Sampler(lambda: (power_state(ref, rapl(), msr(0, 0x1B2)), *meter())), mgr=Sampler(manager), crit=Sampler(critical, 2),
                 vm=Sampler(guest, 5), host=Sampler(host, 2))
    return s


def watch():
    me = os.environ["INVOCATION_ID"]
    src = samplers()
    qs = {k: v.subscribe() for k, v in src.items()}
    act = Act("watcher")
    enf = Enforcer("watcher", src["fan"].subscribe(), src["temp"].subscribe())
    judge = Judge(act, clock())
    for s in src.values():
        s.start()
    spawn(enf.run)
    pf.notify("READY=1")
    last = clock()
    while True:
        t0 = clock()
        if t0 - last >= BEAT_S:
            act.trip("stall", f"the watcher stood still for {t0 - last:.0f} s", t0)
        last = t0
        o = {k: drain(q) for k, q in qs.items()}
        o.update(status=rj(pf.STATUS), guard=rj(pf.GUARD_STATUS), mode=power_mode(), expect=rj(f"{RUN}/expect.json"), inhibit=os.path.exists(pf.INHIBIT),
                 attend_age=attend_age(), peer=beat_age("keeper"))
        judge.see(o)
        now = clock()
        s, g = o["status"] or {}, o["guard"] or {}
        state = {"mono": now, "invocation": me, "temp": judge.temp, "rpm": judge.rpm, "ovr": judge.ovr, "watts": judge.watts, "window": judge.window,
                 "power": judge.state, "mode": o["mode"][0], "on": judge.on, "controller": judge.inv, "guard": judge.ginv, "guard_state": judge.gstate,
                 "full_since": judge.est_at, "loads": judge.loads, "owed": [os.path.basename(d["file"]) for d in enf.left], "unwell": judge.unwell(o["attend_age"], now),
                 "vm_ms": judge.vm, "free_kb": judge.mem, "pressure": judge.pressure, "inhibit": o["inhibit"], "caps": enf.capper.tries}
        pf.write_json_atomic(f"{RUN}/state.json", state)
        crit = [v for _, _, v in o["crit"] if v]
        log(json.dumps(dict(state, critical=crit[-1][0] if crit else None, critical_log=len(crit[-1][1]) if crit else None,
                            workers=[v[2] for _, _, v in o["host"] if v][-1:], units={u: [d["ActiveState"], d["Result"], d["MainPID"], d["Job"]] for u, d in (judge.units or {}).items()
                                                                                       if d["ActiveState"] != "inactive" or d["Job"] not in ("", "0")},
                            owner=rj(pf.OWNER), handback_failed=os.path.exists(pf.HB_FAILED), errors={k: v.err for k, v in src.items() if v.err},
                            ctl={k: s.get(k) for k in ("mode", "invocation", "nonce", "valid", "obs_mono", "mono", "cycle_seq", "policy", "target_rpm", "exp_rpm", "thermal_high")},
                            grd={k: g.get(k) for k in ("mono", "healthy", "emergency", "pending", "yield_request", "caps_due", "full_at", "policy")})))
        ask = f"{RUN}/watch.retire"
        if (rj(ask) or {}).get("invocation") == me:
            if judge.on is False and judge.est_at is not None and not duties() and not judge.loads and not os.path.exists(f"{RUN}/tripped"):
                pf.write_json_atomic(f"{RUN}/watch.retired", {"invocation": me})
                log("retired")
                return 0
            log("retirement refused")
            pf.remove(ask)
        if clock() - enf.beat < BEAT_S:  # without its enforcer this process is not alive
            beat("watch")
            pf.notify("WATCHDOG=1")
        sleep(max(0.05, t0 + 1 - clock()))


def keeper():
    me = os.environ["INVOCATION_ID"]
    owed = lambda: bool(enf.left) or bool(duties())
    src = samplers(False, lambda: owed())  # no reading of its own while nothing is owed
    act = Act("keeper")
    enf = Enforcer("keeper", src["fan"].subscribe(), src["temp"].subscribe())
    for s in src.values():
        s.start()
    pf.notify("READY=1")
    seen = last = told = None
    while True:
        t0 = clock()
        if last is not None and t0 - last >= BEAT_S:
            act.trip("keeper-stall", f"the keeper stood still for {t0 - last:.0f} s", t0)
        last = t0
        enf.step()
        h = rj(f"{RUN}/watch.hb")
        if h is not None and pf.is_num(h.get("mono")) and not retired("watch", h.get("invocation")):
            seen = h
        if seen is not None and seen["invocation"] != told and not retired("watch", seen["invocation"]) and clock() - seen["mono"] >= BEAT_S:
            told = seen["invocation"]
            act.trip(f"watcher-{told[:8]}", "the watcher is silent", seen["mono"] + BEAT_S)
        ask = f"{RUN}/keeper.retire"
        if (rj(ask) or {}).get("invocation") == me:
            if seen is not None and retired("watch", seen["invocation"]) and not duties():
                pf.write_json_atomic(f"{RUN}/keeper.retired", {"invocation": me})
                log("retired")
                return 0
            log("retirement refused")
            pf.remove(ask)
        beat("keeper")
        pf.notify("WATCHDOG=1")
        sleep(max(0.05, t0 + 0.5 - clock()))


def post(name, limit=150):
    """Any end of a protecting process but its acknowledged retirement protects, and stays until the cooling or the caps are verified."""
    env = os.environ.get
    how = f"{env('SERVICE_RESULT')} {env('EXIT_CODE')} {env('EXIT_STATUS')}"
    if how == "success exited 0" and retired(name, env("INVOCATION_ID")):
        log(f"{name}: retired")
        return 0
    h = rj(f"{RUN}/{name}.hb") or {}
    now = clock()
    owe("full", f"{name}-ended", now if not pf.is_num(h.get("mono")) else min(now, h["mono"] + BEAT_S), ANSWER_S, f"{name} ended: {how}")
    src = samplers(False)
    enf = Enforcer(f"{name} stop hook", src["fan"].subscribe(), src["temp"].subscribe())
    for s in src.values():
        s.start()
    act = Act(f"{name} stop hook")
    act.protect(f"{name} ended ({how})")
    spawn(pf.write_json_atomic, f"{RUN}/{name}.ended", {"invocation": env("INVOCATION_ID"), "how": how, "mono": now})
    end = now + limit
    while clock() < end:
        try:
            enf.step()
        except Exception as e:
            log(f"stop hook: {e!r}")
        if not enf.left and act.abort is not None and act.abort.poll() is not None:
            break
        sleep(0.5)
    log(f"{name} stop hook: owed {len(enf.left)}, abort {None if act.abort is None else act.abort.poll()}")
    return 0 if not enf.left and act.abort is not None and act.abort.poll() == 0 else 1


def attend():
    """Every line from the attended session keeps the attendance; the end of the input or silence loses it."""
    for _ in sys.stdin:
        pf.write_json_atomic(f"{RUN}/attend", {"mono": clock()})
    return 0


def main(a):
    os.makedirs(RUN + "/duty", exist_ok=True)
    if a[1:] == ["watch"]:
        return watch()
    if a[1:] == ["keeper"]:
        return keeper()
    if a[1:] == ["attend"]:
        return attend()
    if len(a) == 3 and a[1] == "post" and a[2] in ("watch", "keeper"):
        return post(a[2])
    sys.exit("usage: protect.py watch|keeper|post watch|post keeper|attend")


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        code = main(sys.argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (print(e.code, file=sys.stderr), 2)[1]
    except BaseException as e:
        log(f"ended by {e!r}")
        code = 1
    log.flush()
    os._exit(code)  # no interpreter shutdown: a thread that is printing or blocked there would turn a clean end into a crash
