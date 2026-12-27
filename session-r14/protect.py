#!/usr/bin/python3
"""Independent protection for the attended stock-power session (SCOPE.md, "Stock-power session"; astra review 36).

Two processes, each its own systemd unit, started before the curve and retired after it:

  watch    s14-watch: samples everything once a second and judges it. It ends control (stop the load, inhibit, `prox-fan abort`)
           when something is wrong, and stops the curve cleanly when attendance or VM 100's health is lost.
  keeper   s14-keeper: stands by. It judges whether the watcher is alive and enforces the deadlines with its own readings; once the
           watcher is gone, by fault or retirement, it does all the watcher did.

A duty is "full speed (or an answer to heat, or a verified power state) is owed since S by T". Its deadline is never extended. Each
process keeps its duties in its own memory and shares them as files in RUN/duty; each verifies the cooling itself. One not met by its time makes
that process lower the package limits to 30 W directly through sysfs, every limit in its own thread, and verify them in sysfs and the MSR.
Nothing here raises a limit. Heat alone never lowers power: only cooling that is not verified in time, or a power state that is not verified.

  watch always        prox-fan-watch.service, the permanent watcher for everyday use with nobody there: the same readings, judgement, deadlines and
                      caps, without attendance, keeper and session. What a power state other than stock, or a guest that does not answer, means for
                      a session means nothing for the cooling, so it lowers no power for them; the guard and the controller watch over it instead
  bye                 ExecStop of that unit: it retires if everything is at rest; otherwise its stop hook protects
  post watch|keeper   ExecStopPost of those units: any end but the acknowledged retirement protects, with the same deadlines
  attend              reads lines from the attended ssh session; without them the curve and the load are stopped

Times are CLOCK_MONOTONIC. Tests replace ROOT, RUN, clock and the actions; S14_ROOT, a folder marked by .s14-fixture, does the same for a
whole process and exists only for the unit tests under a real systemd in CI (test_units.py).
"""
import collections
import glob
import hashlib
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
FULL_RPM, CAP_W, HOT_C, ANSWER_S = 4500, 30, 90, 30
RETIRE_S = 25  # an acknowledged retirement asked for longer ago is refused
TAKEN_S = 6  # the least time for a duty that another process owed
BEAT_S, ATTEND_S, VM_S, HOST_S, MOVING_S = 6, 15, 25, 10, 20  # longest silence of a process, of the attendance, of VM 100, of the host's figures; longest power restoration
MIN_FREE_KB, MAX_PRESSURE = 2 * 1024 * 1024, 20.0  # host memory; share of 10 s in which a thread of VM 100 waited for a CPU
ATTENDED = True  # False: the permanent watcher
clock, sleep = time.monotonic, time.sleep
ERR = (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError)


def p(rel):
    return os.path.join(ROOT, rel.lstrip("/"))


def rd(path):
    with open(path) as f:
        return f.read().strip()


def rj(path):
    """A JSON record, or None; `withdrawn` if its writer took it back."""
    try:
        v = pf.read_json(path)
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
        self.thread, self.lost = None, 0

    def __call__(self, msg):
        try:
            if self.thread is None:
                self.thread = spawn(self._run)
            self.q.put_nowait(f"{time.strftime('%FT%TZ', time.gmtime())} {msg}")
        except (queue.Full, RuntimeError):
            self.lost += 1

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
    """Package power between two readings of the energy counter, and when the counter was read: (W, after the first, before the second, after the second
    reading): W counts from the first to the last of these, and surely covers the time between the first two. An invalid reading is never a baseline."""
    last = None

    def __call__(self):
        z = p("/sys/class/powercap/intel-rapl:0")
        try:
            rng, t0, e, at = int(rd(z + "/max_energy_range_uj")), clock(), int(rd(z + "/energy_uj")), clock()
            if not 0 <= e < rng:
                raise ValueError(e)
        except ERR:
            self.last = None
            return None, None, None, None
        prev, self.last = self.last, (e, t0, at)
        if prev is None or at <= prev[2]:
            return None, None, None, None
        return (e - prev[0]) % rng / 1e6 / (at - prev[2]), prev[2], t0, at


class Minute:
    """The package energy of the 60 s that end at the counter's last reading, as a mean power: from the counter's own intervals, each once, each beginning
    where the one before it ended and at most GAP_S long. Anything else starts it again. The interval in which that minute begins counts whole:
    nothing says when in it its energy was used, so the mean is never too low."""
    SPAN_S, GAP_S = 60, 6

    def __init__(self):
        self.parts = []  # (from, to, J)

    def add(self, watts, began, done):
        if self.parts and self.parts[-1][1] != began or done - began > self.GAP_S:
            self.parts = []
        if 0 < done - began <= self.GAP_S:
            self.parts.append((began, done, watts * (done - began)))
        while len(self.parts) > 1 and self.parts[-1][1] - self.parts[1][0] >= self.SPAN_S:
            self.parts.pop(0)

    def lost(self):
        """The counter gave nothing usable."""
        self.parts = []

    def mean(self):
        """{"watts", "from", "to"}, or None until it covers SPAN_S."""
        if not self.parts or self.parts[-1][1] - self.parts[0][0] < self.SPAN_S:
            return None
        b = self.parts[-1][1]
        return {"watts": sum(j for _, _, j in self.parts) / self.SPAN_S, "from": b - self.SPAN_S, "to": b}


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
    """(available memory in kB, VM 100's CPU pressure over 10 s in %, the load, controller, probe and calibration units with processes left)."""
    mem = next(int(line.split()[1]) for line in rd(p("/proc/meminfo")).splitlines() if line.startswith("MemAvailable"))
    try:
        pressure = float(rd(p(f"/sys/fs/cgroup/qemu.slice/{VM}.scope/cpu.pressure")).splitlines()[0].split("avg10=")[1].split()[0])
    except OSError:
        if ATTENDED:
            raise
        pressure = 0.0  # the guest is off, as at every shutdown: no reason not to know the rest
    return mem, pressure, pf.busy_cgroups(root=p("/sys/fs/cgroup"))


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
    """Full speed: three readings in a row at FULL_RPM, each followed by the override read Enabled, at least 0.9 s apart. Each with when it began: one
    that was under way already proves nothing about what came after."""

    def __init__(self):
        self.runs, self.last = [], None

    def add(self, r, ra, o, oa, began):
        if r is None or r < FULL_RPM or o is not True:
            self.runs = []
        elif not self.runs or ra - self.runs[-1][1] >= 0.9:
            if self.runs and ra - self.runs[-1][1] > 5:
                self.runs = []
            self.runs = (self.runs + [(began, ra, oa)])[-3:]
            if len(self.runs) == 3:
                self.last = self.runs[0][0], oa

    def at(self, since):
        """When the third such reading was complete, if all three began after `since`; else None."""
        return self.runs[-1][2] if len(self.runs) == 3 and self.runs[0][0] >= since else None

    def once(self, since):
        """The same of the last three there were, whatever was read after them: enough for what somebody else owed before them, and for nothing later (436)."""
        return self.last[1] if self.last is not None and self.last[0] >= since else None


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
        return self.since is not None and self.at - max(self.since, since) >= pf.HEAT_COOL_S


# ---- what is owed

def duty_file(kind, name, since):
    return f"{RUN}/duty/{int(since * 1000):012d}-{kind}-{name}.json"


def create(path, obj):
    """A new record, whole or not at all, and never over one that is there: that may be a later version, which came while this one waited for the disk (416)."""
    tmp = f"{path}.{os.urandom(8).hex()}.new"
    try:
        pf.write_json_atomic(tmp, obj)
        os.link(tmp, path)
    except FileExistsError:
        pass
    finally:
        pf.remove(tmp)


def owe(kind, name, since, within, why, of=None):
    """Leave a duty for the protecting processes: each takes it over and answers it itself. `of`: the start of the curve whose end it is."""
    create(duty_file(kind, name, since), {"kind": kind, "name": name, "since": since, "by": since + within, "why": why, "of": of})


def sound(d, f):
    """A duty that comes from outside, with everything that is used of one; anything else is one that cannot be read, and due now (430)."""
    try:
        if (d["kind"] in ("full", "heat", "power") and isinstance(d["name"], str) and isinstance(d["why"], str) and (d.get("of") is None or isinstance(d["of"], dict))
                and pf.is_num(d["since"]) and pf.is_num(d["by"]) and d["since"] <= d["by"]):
            return dict({k: d.get(k) for k in ("kind", "name", "since", "by", "why", "of")}, file=f)
    except ERR:
        pass
    return {"kind": "power", "name": "unreadable", "since": 0.0, "by": 0.0, "why": f, "of": None, "file": f}


def duties():
    """Every duty on disk that nobody has met yet. A file that cannot be read is due now; one that is gone again was answered by another process meanwhile, in permanent use (425).
    Raises OSError if the folder cannot be read: that says nothing about what is in it (436)."""
    out = []
    try:
        names = os.listdir(f"{RUN}/duty")
    except FileNotFoundError:  # nobody ever left any
        names = []
    answered = {n[:-4].rpartition(".")[0] for n in names if n.endswith(".met")}  # one look for them all: they pile up in a session, and this comes twice a second
    for f in sorted(f"{RUN}/duty/{n}" for n in names if n.endswith(".json") and n[:-5] not in answered):
        if not glob.glob(f[:-5] + ".*.met"):  # meanwhile
            try:
                d = pf.read_json(f)
            except FileNotFoundError:
                if not ATTENDED:
                    continue
                d = None
            except ERR:
                d = None
            out.append(sound(d, f))
    return out


def sealed(obj):
    """One line of the pipe between the watcher and its reserve."""
    data = json.dumps(obj).encode()
    return hashlib.sha256(data).hexdigest().encode() + b" " + data + b"\n"


def unsealed(line):
    """What the watcher wrote, or ValueError: a line that was cut off or damaged says nothing at all, and what came before it stands (430, 437, 440 to 442)."""
    seal, _, data = line.rstrip(b"\n").partition(b" ")
    if seal != hashlib.sha256(data).hexdigest().encode():
        raise ValueError("a damaged line")
    return json.loads(data)


def due(d):
    """When this process enforces it."""
    return max(d["by"], d.get("grace", 0))


def met(f):
    """How each process answered this duty, by its name."""
    return {m[len(f) - 4:-4]: rj(m) or {"late": True, "how": "unreadable"} for m in glob.glob(f[:-5] + ".*.met")}


def power_mode():
    """What the limits should be: ('stock' | 'capped' | 'moving', since, token)."""
    m = rj(f"{RUN}/power.json") or {}
    return (m.get("mode") if m.get("mode") in ("capped", "moving") and pf.is_num(m.get("since")) else "stock"), m.get("since", 0.0), m.get("token")


def set_power_mode(mode, why):
    token = os.urandom(8).hex()
    pf.write_json_atomic(f"{RUN}/power.json", {"mode": mode, "since": clock(), "why": why, "token": token})
    log(f"power mode {mode}: {why}")
    return token


# ---- the emergency caps

def lower(zone, i):
    """One limit of an enabled package zone, from a value read above 30 W down to 30 W. It reads nothing but this limit and writes nothing else."""
    try:
        f = f"{zone}/constraint_{i}_"
        if (rd(zone + "/name").startswith("package") and rd(zone + "/enabled") == "1" and os.path.exists(f + "name")
                and rd(f + "name") in ("long_term", "short_term") and int(rd(f + "power_limit_uw")) > CAP_W * 1_000_000):
            with open(f + "power_limit_uw", "w") as out:
                out.write(str(CAP_W * 1_000_000))
            log(f"{os.path.basename(zone)} {i}: {CAP_W} W")
    except ERR as e:
        log(f"cap {os.path.basename(zone)} {i}: {e!r}")


QUALIFIED = ("intel-rapl:0", "intel-rapl-mmio:0")  # the power interfaces of this machine's package


def zones():
    """Those, whether they are there at this moment or not: at boot one may come later than this process, which must be able to lower it then (452). And any other that is there."""
    return sorted({p(f"/sys/class/powercap/{z}") for z in QUALIFIED} | {z for z in glob.glob(p("/sys/class/powercap/intel-rapl*:*")) if os.path.basename(z).count(":") == 1})


def caps_bad():
    """Why the limits are not verified at or under 30 W, in sysfs and the MSR (empty: they are)."""
    try:
        return pf.rapl_caps_ok(rapl(), CAP_W, CAP_W)
    except ERR as e:
        return [repr(e)]


OTHER = ("lease", "verify", "store", "record", "abort", "kill", "inhibit", "note", "stop", "fan", "temp", "ended", "reserve", "told", "relief")


class Crew:
    """Every kind of work that must happen whatever else blocks has two threads of its own, started beforehand: one that blocks holds up neither another
    kind nor the next attempt of its own. What comes while both are busy gets a new thread; without any to be had it waits for the first of them. The
    caller never does such work in between: what nobody could take is in `undone`, for a caller that has nothing else left to ask for (345).
    `whole`: every thread is there; a process that is to protect does not start without. `busy` counts by key."""
    LANES = 2

    def __init__(self, zones_=()):
        self.lock, self.busy, self.lanes, self.undone, self.whole = threading.Lock(), collections.Counter(), {}, collections.deque(), True
        self.zones = tuple(zones_)
        for key in [("cap", z, i) for z in zones_ for i in range(3)] + [("cap", "mode")] + [(k,) for k in OTHER]:
            for _ in range(self.LANES):
                lane = [0, queue.SimpleQueue()]  # its jobs, those under way included
                try:
                    spawn(self._lane, lane)
                except RuntimeError as e:
                    log(f"{key}: {e!r}")
                    self.whole = False
                    continue
                self.lanes.setdefault(key, []).append(lane)

    def _lane(self, lane):
        while True:
            self._do(*lane[1].get())
            with self.lock:
                lane[0] -= 1

    def last_resort(self):
        """One piece of the work that no thread could take, by the caller, which may block in it: the caps first."""
        with self.lock:
            job = next((j for j in self.undone if j[0][0] == "cap"), self.undone[0] if self.undone else None)
            if job is not None:
                self.undone.remove(job)
        if job is not None:
            self._do(*job)
        return job is not None

    def _do(self, key, fn, args):
        try:
            fn(*args)
        except Exception as e:
            log(f"{key}: {e!r}")
        finally:
            with self.lock:
                self.busy[key] -= 1

    def send(self, key, fn, *args, most=20, here=True):
        """`here`: leave it in `undone` if there is no thread at all? False: nobody took it."""
        job = (key, fn, args)
        with self.lock:
            if self.busy[key] >= most:
                return False
            self.busy[key] += 1
            lane = min(self.lanes.get(key, ()), key=lambda x: x[0], default=None)
            if lane is not None and lane[0] == 0:
                lane[0] = 1
                lane[1].put(job)
                return True
        try:
            spawn(self._do, *job)
            return True
        except RuntimeError:  # no new thread
            pass
        with self.lock:
            if lane is not None:
                lane[0] += 1
                lane[1].put(job)
            elif here:
                self.undone.append(job)
            else:
                self.busy[key] -= 1
                return False
        return True


class Capper:
    """The emergency caps. When due, every limit is lowered at once by its own thread, every 3 s again until verified; the verification is
    beside it and holds up nothing. One that blocks stops neither the others nor the next attempt."""
    RETRY_S = 3

    def __init__(self, crew):
        self.crew, self.ok_at, self.last, self.tries, self.zones = crew, None, -math.inf, 0, crew.zones or zones()  # once: nothing is looked for when the caps are due

    def step(self, why):
        if clock() - self.last < self.RETRY_S:
            return
        self.last, self.tries = clock(), self.tries + 1
        if self.tries == 1:
            log(f"CAPPING at {CAP_W} W: {why}")
        for z in self.zones:
            for i in range(3):
                self.crew.send(("cap", z, i), lower, z, i)
        self.crew.send(("cap", "mode"), set_power_mode, "capped", why)  # a new token for every attempt, capped before or not
        self.crew.send(("verify",), self._verify)

    def _verify(self):
        bad = None
        for _ in range(4):
            time.sleep(0.2)
            began, bad = clock(), caps_bad()
            if not bad:
                if self.ok_at is None:
                    log("caps verified")
                self.ok_at = max(self.ok_at or began, began)
                return
        log(f"caps NOT VERIFIED: {bad}")

    def writers(self):
        """Limits and modes that a thread of this process may still write."""
        return sum(n for k, n in list(self.crew.busy.items()) if k[0] == "cap" and n > 0)


def rollback(capper, why, within=20):
    """Both limits down again at once by `capper`, and owed by the watcher and the keeper as well. True once that is verified."""
    end = clock() + within
    capper.step(why)
    capper.crew.send(("record",), owe, "power", "restore", clock(), 0, why)
    while capper.ok_at is None and clock() < end:
        sleep(0.5)
        capper.step(why)
        capper.crew.last_resort()
    return capper.ok_at is not None


# ---- who answers for it

class Enforcer:
    """What this process owes, in its own memory: a duty of another process is taken over from the disk, but neither the disk nor another
    process can discharge one, and a disk that hangs holds up nothing that is known already. It is met only by this process's own readings; missed,
    it means the caps."""

    def __init__(self, me, fan_q, temp_q, capper):
        self.me, self.fan_q, self.temp_q, self.capper = me, fan_q, temp_q, capper
        self.proof, self.cooler, self.beat, self.lock = Proof(), Cooler(), clock(), threading.Lock()
        self.owed, self.seen = {}, set()
        self.rev = 0                        # counts every change of what is owed
        self.kept = {}                      # the duties that were answered, for a name that comes later: all of a session, else the last eight without one (408)
        self.gone = set()                   # those that need no file any more
        self.judged = None                  # when the last complete round of judgement of this process began, or what it had seen by then and not concluded yet
        self.scanned = False                # what others left on the disk was read and taken over once
        self.beside = False                 # it is the reserve of a watcher that is still there: the disk is that one's
        self.found, self.moving = [], None  # as read last: the duties on disk, and (since, token) of a restoration under way
        self.copied = lambda: None          # tells the reserve of a duty that is new here
        self.looked = None                  # when the last complete reading of the disk began; one at a time, so no earlier one comes in later
        self.asked, self.said = None, None  # the steps' challenge, and the last one answered
        self.missed = {}                    # by file, each duty that the permanent watcher saw late: [the reason to inhibit and when it came up, when that was tried, written, seconds to the next attempt]
        self.leaving = False                # this process is asked to retire: there is little time left for that

    @property
    def left(self):
        return list(self.owed.values())

    def told(self):
        """What is owed, by which count, and what was judged by then, all of one moment: a judgement comes after every duty that it found, and none is added during this (443)."""
        with self.lock:
            return self.left, self.rev, self.judged

    def owing(self, kind):
        return any(d["kind"] == kind for d in self.left)

    def owe(self, kind, name, since, within, why, of=None, taken=False):
        """First here, then on disk for the others. An unanswered duty of the same kind and name, and of the same start of the curve, keeps its earlier deadline."""
        f, d = duty_file(kind, name, since), {"kind": kind, "name": name, "since": since, "by": since + within, "why": why, "of": of}
        with self.lock:
            mine = self.owed.get(f) or self.kept.get(f)
            if mine is not None and mine.get("of") != of:  # whose end it is came to light later: the same duty, by the same deadline, answered or not (408)
                mine["of"] = of
                log(f"NAMED {os.path.basename(f)}, since {mine['since']:.1f}, by {mine['by']:.1f}, answer {mine.get('answer')}: {json.dumps(of)}")
                if f not in self.gone:
                    self._record(dict(mine, file=f), pf.write_json_atomic)
            if f in self.seen or any((x["kind"], x["name"], x.get("of")) == (kind, name, of) and x["by"] <= d["by"] for x in self.owed.values()):
                return
            self.seen.add(f)
            self.rev += 1
            self.owed[f] = self._taken(dict(d, file=f)) if taken else dict(d, file=f)
        log(f"OWED {kind} by {d['by']:.1f}: {why}")
        self._record(dict(d, file=f))
        self.copied()

    @property
    def unsaid(self):
        """Is the reason of a missed deadline still not on the disk?"""
        return any(not m[2] for m in list(self.missed.values()))

    def rests(self):
        """The count of the duties if nothing is owed and no reason of a missed deadline is still to be written, else None: of one moment, for a duty that is answered late goes from the one
        to the other (458). The same count later: no duty came or was answered in between."""
        with self.lock:
            return self.rev if not self.owed and not self.unsaid else None

    def _miss(self, d):
        """Somebody has to look before anything starts by itself again, after the next boot too, although the cooling may be back by then, or came too late just now (453). Of any process but
        the permanent watcher that is its stop hook's."""
        if self.me == "watcher" and not ATTENDED:
            why = f"{self.me}: {pf.MISSED}: {d['kind']} {d['name']} since {d['since']:.3f}, due by {d['by']:.1f}: {d['why']} (invocation {os.environ.get('INVOCATION_ID')})"
            self.missed.setdefault(d["file"], [(why, pf.now_utc()), -math.inf, False, Capper.RETRY_S / 2])

    def _blame(self, late):
        """Each reason is tried until it is on the disk, less and less often, as an attempt may leave a file, but at once when this process is asked to retire (456). The caps wait for none of it. `late`: the files of those not answered yet."""
        for f, m in list(self.missed.items()):
            if m[2]:
                if f not in late:
                    del self.missed[f]
            elif clock() >= m[1] + (Capper.RETRY_S if self.leaving else m[3]):
                m[1], m[3] = clock(), min(2 * m[3], 384)
                self.capper.crew.send(("inhibit",), self._inhibit, m)

    @staticmethod
    def _inhibit(m):
        if pf.set_inhibit(*m[0]):
            m[2] = True

    def _record(self, d, fn=None):
        """The file of this duty, by a worker, which may be held up for any time. All files are best effort: who finds an old one has time to see that it is answered."""
        self.capper.crew.send(("record",), fn or create, d["file"], {k: v for k, v in d.items() if k not in ("file", "answer", "grace")})

    @staticmethod
    def _taken(d):
        """Another process owed it. In permanent use there is always time for three readings of one's own: it may be answered already, and its file or its copy too old (424, 428, 429)."""
        return d if ATTENDED or d["kind"] == "power" else dict(d, grace=clock() + TAKEN_S)

    def hold(self, duties_):
        """What the watcher owes now by its own word, in its reserve: what is new is owed here too from now on, what the watcher answered is not any more, and the rest keeps its time (439)."""
        told = {d["file"]: d for d in duties_}
        with self.lock:
            new = [d for f, d in told.items() if f not in self.seen]
            self.owed = {**{f: dict(d, of=told[f]["of"]) for f, d in self.owed.items() if f in told}, **{d["file"]: self._taken(d) for d in new}}
            self.seen = set(told)
        for d in new:
            log(f"OWED {d['kind']} by {d['by']:.1f} (told): {d['why']}")

    def publish(self):
        """What is owed here also on the disk, for whoever comes after."""
        for d in self.left:
            self._record(d)

    def _look(self):
        """The disk, in its own thread. What cannot be read changes nothing."""
        began, self.asked = clock(), rj(f"{RUN}/challenge.json")
        self.found = duties()
        try:
            m = pf.read_json(f"{RUN}/power.json")
        except FileNotFoundError:
            m = {}
        self.moving = (m["since"], m["token"]) if m.get("mode") == "moving" else None
        self.looked = began

    @property
    def wanted(self):
        """Is an answer to the challenge still to come? Then the readings go on, although nothing is owed."""
        return self.asked is not None and self.asked.get("id") != self.said

    def _answer(self, looked):
        """Full speed by this process's own readings since the challenge, the duties read since then and taken over, and nothing owed."""
        a = self.asked
        if self.wanted and pf.is_num(a.get("at")) and looked is not None and looked >= a["at"] and not self.owed and self.proof.at(a["at"]) is not None:
            self.said = a["id"]
            self.capper.crew.send(("record",), pf.write_json_atomic, f"{RUN}/challenge.{self.me.replace(' ', '-')}.json",
                                  {"id": a["id"], "invocation": os.environ.get("INVOCATION_ID"), "at": clock()})

    def _take(self):
        self.capper.crew.send(("store",), self._look, most=1, here=False)
        found, moving = self.found, self.moving
        for d in found:
            if d["file"] in self.gone:  # its removal failed, or a late write brought it back
                self.capper.crew.send(("record",), pf.remove, d["file"], most=2, here=False)
        if moving is not None and clock() - moving[0] > MOVING_S:
            found = found + [{"kind": "power", "name": "moving", "since": moving[0], "by": moving[0] + MOVING_S, "why": f"restoration not finished in {MOVING_S} s", "of": None,
                              "file": duty_file("power", "moving", moving[0])}]
        with self.lock:
            for d in found:
                if d["file"] not in self.seen:
                    self.seen.add(d["file"])
                    self.rev += 1
                    self.owed[d["file"]] = self._taken(d)
                    log(f"OWED {d['kind']} by {d['by']:.1f} (taken over): {d['why']}")

    def _met(self, d, how, late):
        if late:
            self._miss(d)
        with self.lock:
            self.owed.pop(d["file"], None)
            self.rev += 1
            if ATTENDED or None in (d.get("of") or {}).values():
                self.kept[d["file"]] = dict(d, answer={"how": how, "at": clock(), "late": late})
            if not ATTENDED:  # for months, and nobody else reads them
                self.gone.add(d["file"])
                while len(self.kept) > 8:
                    self.kept.pop(next(iter(self.kept)))
        log(f"MET {d['kind']} {d['name']}: {how}")
        if not ATTENDED:
            if not self.beside:
                self.capper.crew.send(("record",), pf.remove, d["file"])
            self.copied()
            return
        self.capper.crew.send(("record",), pf.write_json_atomic, f"{d['file'][:-5]}.{self.me.replace(' ', '-')}.met", {"how": how, "at": clock(), "late": late})

    def step(self):
        for t0, _, v in drain(self.fan_q):
            self.proof.add(*(v or (None, 0, None, 0)), t0)
        for _, at, t in drain(self.temp_q):
            self.cooler.add(t, at)
        looked = self.looked  # before its result is taken over
        if not self.beside:
            self._take()
        self.scanned = self.scanned or looked is not None
        now = clock()
        for d in self.left:
            at = self.proof.at(d["since"]) if d["kind"] in ("full", "heat") else None
            if at is None and "grace" in d:
                at = self.proof.once(d["since"])
            by = due(d)
            capped = self.capper.ok_at is not None and self.capper.ok_at >= by
            if at is not None and (at <= by or capped):
                self._met(d, "full speed", at > by)
            elif d["kind"] == "heat" and self.cooler.held(d["since"]) and (self.cooler.at <= by or capped):
                self._met(d, f"cooler for {pf.HEAT_COOL_S} s", self.cooler.at > by)
            elif d["kind"] == "power" and capped:
                self._met(d, "power capped and verified", False)
        late = [d for d in self.left if now >= due(d)]
        if late:
            self.capper.step("; ".join(f"{d['kind']} {d['name']}: {d['why']}" for d in late)[:400])
        for d in late:
            self._miss(d)
        self._blame({d["file"] for d in late})
        self._answer(looked)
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
    """Everything concluded from observations it is given (so it can be tested). `act` has trip(key, reason, since), stop(reason),
    owe(...) and product_capped(why)."""
    AGAIN_S = 60  # a fault that stays is a trip again after this; one that went and came back is one at once

    def __init__(self, act, now):
        self.act, self.began = act, now
        self.at = dict.fromkeys(("temp", "rpm", "ovr", "power", "energy", "crit", "mgr", "vm", "host"), now)  # the last good reading of each
        self.t0 = dict(self.at)   # and when it began
        self.read = set()         # of which there was one at all: until then `at` only counts the time without
        self.guard_at = now
        self.temp = self.rpm = self.ovr = self.units = self.watts = self.state = self.vm = None
        self.proof, self.cooler = Proof(), Cooler()
        self.on, self.inv, self.ended_inv, self.off_since = None, None, None, now
        self.run = {}             # the controller's record of its run, read after the one of this round
        self.nameless = collections.deque(maxlen=8)  # [what is known of it, when, why] of each end whose start is not known by its whole name yet
        self.heard = None         # the controller whose last end is owed for: only one that rests may have had another since
        self.nonce, self.said = None, {}  # of the last such start; the controller's record of this round
        self.gen, self.rest = None, False  # of this controller: the last start that was seen to begin or to end; it recovers from heat or rests, and may come back by itself
        self.est_at = None        # full speed established since control ended, and not lost again
        self.took = None          # when this controller was first seen with the override off
        self.dis_at = self.low = self.under = self.short = self.hot = self.valid_at = self.exp = None
        self.zeros = self.pbad = 0
        self.unread = True        # the last reading of the power limits failed
        self.ginv, self.gstate, self.loads, self.stop_since, self.inhibit_since = None, None, [], None, None
        self.mem, self.pressure, self.workers, self.squeezed = None, None, [], 0
        self.minute = Minute()
        self.told, self.live, self.lived = set(), {}, set()  # `lived`: the guards this judge has seen running
        self.halted = set()       # the controllers that were running when a stop was asked for: no end of theirs counts as their own
        act.owe("full", "start", now, ANSWER_S, "the watch starts")

    def _started(self, inv, at):
        self.on, self.inv, self.est_at, self.under = True, inv, None, None
        self.valid_at = self.exp = self.short = None
        self.took = self.dis_at
        self.guard_at = max(self.guard_at, at)

    def _ended(self, inv, at, why):
        of = self._of(inv)
        self.on, self.inv, self.ended_inv, self.off_since, self.est_at, self.heard = False, inv, inv, at, None, inv
        self.valid_at = self.exp = self.short = self.took = self.under = None
        self._owe_end(of, at, why)

    def _owe_end(self, of, at, why):
        if None in of.values():
            self.nameless.append([of, at, why])
        self.act.owe("full", "end", at, ANSWER_S, f"curve control ended ({why})", of)

    def _name(self):
        """The record that says which start it was may come later than its end, and when another controller is there: it is bound to the duty that there is (408)."""
        for end in list(self.nameless):
            end[0] = of = self._learn(end[0])
            if None not in of.values():
                self.nameless.remove(end)
                self.act.owe("full", "end", end[1], ANSWER_S, f"curve control ended ({end[2]})", of)

    def _last_word(self, now):
        """The last word of a controller that rested, if it does not say after which start: that may have been one that nobody saw, so full speed is owed for at once (408, 418). If it
        was the one that is owed for already, this is one more proof of it, by its own deadline: nothing is taken back (420, 421). The full speed that was established goes on being watched."""
        s = self.said
        if (self.on is not False or self.gen is None or self.inv == self.heard or s.get("mode") != "stopped" or s.get("invocation") != self.inv
                or s.get("gen") is not None or s.get("nonce") not in (None, self.nonce)):
            return
        self.heard, last = self.inv, self.gen
        known = self._learn({"invocation": self.inv, "nonce": self.nonce, "gen": None})
        if known["gen"] is None or known["gen"] > last:
            self.gen = known["gen"]
            self._owe_end(known, now, "a return that was over when it was first seen")

    def _of(self, inv):
        """Which start of the curve it was: as followed, or as the records say if it was never seen running (408)."""
        return self._learn({"invocation": inv, "nonce": self.nonce, "gen": self.gen} if self.gen is not None and inv == self.inv else {"invocation": inv})

    def _learn(self, known):
        """What is `known` of a start, and what is not by the record of this round or by the controller's own of its run, which is written before the override goes off (408)."""
        return self._whole(self._whole(known, self.said), self.run)

    def _whole(self, s, r):
        """The start that `s` names, with what only `r` knows of it, if that is about the same invocation and contradicts nothing."""
        who = {k: s.get(k) for k in ("invocation", "nonce", "gen")}
        return {k: r.get(k) for k in who} if all(v is None and k != "invocation" or v == r.get(k) for k, v in who.items()) else who

    def _once(self, key, what, reason, now):
        """A condition that stays true, such as a dead process, is one trip; the deadlines go on without it."""
        if (key, what) not in self.told:
            self.told.add((key, what))
            self.act.trip(key, reason, now)

    def _while(self, key, bad, reason, since):
        """A fault with an end: one trip when it begins, however soon after the last one, and again while it stays."""
        now = clock()
        if not bad:
            self.live.pop(key, None)
        elif now - self.live.get(key, -math.inf) >= self.AGAIN_S:
            self.live[key] = now
            self.act.trip(key, reason, since)

    def _lost(self, how, since):
        since = self.origin(since)  # another sign of the same loss may have been there first (438)
        self.est_at, self.off_since, self.under = None, since, None
        self.act.trip("full-lost", f"full speed lost: {how}", since)

    def _manager(self, t0, at, units):
        self._read("mgr", t0, at)
        self.units = units
        c, g = units[CTL], units[GUARD]
        inv, on = c["InvocationID"], c["ActiveState"] in ON
        if on and inv != self.ended_inv:
            if self.on is not True or inv != self.inv:
                self._started(inv, at)
                self.gen = None
        elif self.on is not False:
            if self.on is None:
                self.on, self.inv, self.ended_inv = False, inv, inv  # as found at the start: owed already
            else:
                self._ended(inv, at, c["ActiveState"])
        elif inv and inv != self.inv:
            self._ended(inv, at, "between two answers")  # it came and went unseen
            self.gen = None
        elif self.est_at is not None and self.dis_at is not None and self.est_at < self.dis_at <= t0:
            self._lost("FanCtrlOvrd Disabled", self.dis_at)
        if g["ActiveState"] in ON and (g["InvocationID"], self.gstate in ON) != (self.ginv, True):
            self.guard_at = max(self.guard_at, at)  # a guard that has just started gets its time to report
        self.rest = self.rest and on and inv == self.inv
        self.ginv, self.gstate = g["InvocationID"], g["ActiveState"]
        if self.gstate in ON:
            self.lived.add(self.ginv)

    def _boost(self, s, now):
        """A controller that yields to heat goes on without control and may take it again: each start of it has a number of its own (`gen`), published before the
        override goes off, and each end is owed full speed like any other, also of one that systemd is already stopping when it is first seen (294)."""
        mode, gen, nonce, first = s.get("mode"), s.get("gen"), s.get("nonce"), self.gen is None
        if (self.units is None or not self.inv or s.get("invocation") != self.inv or not pf.is_num(gen) or not (first or nonce == self.nonce)
                or mode not in ("recovering", "boost", "verifying", "curve", "ending", "stopped")):
            return
        there, begun = self.units[CTL]["ActiveState"] in ON, first or gen > self.gen
        over = begun and not first and not self.on and (mode in ("ending", "stopped") or not there)
        if not there and not over:
            return
        self.rest, self.gen, self.nonce = there and mode in ("recovering", "boost"), gen, nonce
        if self.rest and (self.on or begun):
            self._ended(self.inv, now, "heat, the controller rests")
            self.heard = None
        elif over:
            self._ended(self.inv, now, "a return that was over when it was first seen")
        elif mode in ("verifying", "curve") and not self.on and begun and not first:
            self._started(self.inv, now)
            self.ended_inv = None  # the same unit is in control again

    def origin(self, began):
        """Since when a loss may count that this round, which began then, has not concluded yet: at rest, from the first reading of it (434)."""
        return min([began] + [x for x in (self.dis_at, self.under) if x is not None]) if self.on is False and self.est_at is not None else began

    def stock(self, now):
        """The stock limits, by readings that are fresh, the last one included: one that failed says nothing about now (406)."""
        return "power" in self.read and not self.unread and self.state == "stock" and self.pbad == 0 and now - self.at["power"] < BEAT_S

    def _read(self, key, t0, at):
        self.at[key], self.t0[key] = at, t0
        self.read.add(key)

    def _fan(self, r, ra, o, oa, t0):
        self.proof.add(r, ra, o, oa, t0)
        if self.on is False and self.est_at is None:  # with every reading: the next one may be a loss already
            self.est_at = self.proof.at(self.off_since)
        if r is not None:
            self._read("rpm", t0, ra)
            self.rpm = r
            self.zeros = self.zeros + 1 if r == 0 else 0
            self.low = (self.low or ra) if r < 800 else None
            self.under = (self.under or ra) if r < FULL_RPM and self.est_at is not None else None
            self.short = (self.short or ra) if self.exp is not None and r < 0.75 * self.exp else None
            self._while("stopped", self.zeros >= 2, "fan stopped", ra)
        if o is not None:
            self._read("ovr", t0, oa)
            self.ovr = o
            self.dis_at = (self.dis_at or oa) if o is False else None  # the first one, until systemd's answer explains it
            if self.on and self.took is None:
                self.took = self.dis_at

    def _temp(self, t, at):
        self.temp = t
        self.cooler.add(t, at)
        if t >= HOT_C and self.est_at is None:
            if self.hot is None:
                self.hot = at
                self.act.owe("heat", "hot", at, ANSWER_S, f"{t:.0f} C")
        elif self.hot is not None and (self.est_at is not None or self.cooler.held(self.hot)):
            self.hot = None

    def _power(self, v, mode, now):
        self.state, self.watts, began, ended, done = v
        state = self.state
        if self.watts is not None:  # by the times of the counter itself, not of whoever read it
            self._read("energy", began, ended)
            self.energy_to = done
            self.minute.add(self.watts, began, done)
        else:
            self.minute.lost()
        good = mode == "moving" or state == mode or (mode, state) == ("capped", "low")
        self.pbad = 0 if good else self.pbad + 1  # two samples in a row: one may be older than the mode
        if self.pbad == 2 and state in ("capped", "low"):
            self.act.product_capped("found at or under 30 W, not by this session")
        self._while("capped", (ATTENDED or self.on is True) and self.pbad >= 2 and state in ("capped", "low"), "prox-fan capped the power", now)
        self._power_lost(self.pbad >= 2 and state not in ("capped", "low"), "state", f"limits are {state}, expected {mode}", now)

    def _power_lost(self, bad, key, why, now):
        bad = bad and (ATTENDED or self.on is True)
        if bad and ATTENDED:
            self.act.owe("power", key, now, 0, why)
        self._while(f"power-{key}", bad, f"power state not verified: {why}", now)

    def see(self, o):
        """One round. `o`: lists of samples `temp`, `fan`, `power`, `crit`, `mgr`, `vm`, `host`, and the records and ages read just now."""
        s, g = o["status"] or {}, o["guard"] or {}
        self.run = o.get("run") or {}
        self.run = self.run if pf.is_num(self.run.get("gen")) else {}
        if s.get("mode") == "stopped":  # by the stop hook: it names the controller whose end it is, but maybe not its last start (408)
            s = dict(s, invocation=s.get("by"))
        self.said = s
        self._name()
        self._last_word(clock())
        self._boost(s, clock())  # before systemd's answer: a start that is new here explains why the override is off
        for t0, at, v in o["mgr"]:
            if v is not None:
                self._manager(t0, at, v)
        now = clock()
        self._boost(s, now)
        if self.on:
            if s.get("mode") in ("ending", "stopped") and s.get("invocation") == self.inv:
                self._ended(self.inv, now, s["mode"])
            elif s.get("invocation") == self.inv and s.get("valid") is True and pf.is_num(s.get("mono")) and s["mono"] <= now:
                self.valid_at = max(self.valid_at or 0, s["mono"])
                self.exp = s.get("exp_rpm") if s.get("mode") == "curve" and pf.is_num(s.get("exp_rpm")) else None
                if s.get("mode") == "curve" and g.get("invocation") == self.ginv and g.get("policy") != s.get("policy"):
                    self._once("policy", self.inv, "controller and guard run different settings", now)
        for t0, _, v in o["fan"]:
            if v is not None:
                self._fan(*v, t0)
        for t0, at, v in o["temp"]:
            if v is None:
                self.cooler.add(None, at)  # a gap in the cooler readings, as for the Enforcer (411)
            else:
                self._read("temp", t0, at)
                self._temp(v, at)
        for t0, at, v in o["power"]:
            self.unread = v is None
            if v is not None:
                self._read("power", t0, at)
                self._power(v, o["mode"][0], at)
        for t0, at, v in o["crit"]:
            if v is not None:
                self._read("crit", t0, at)
                self._while("critical", bool(v[0]), f"critical temperature status on {v[0]}", at)
        for t0, at, v in o["vm"]:
            if v is not None:
                self._read("vm", t0, at)
                self.vm = v
        for t0, at, v in o["host"]:
            if v is not None:
                self._read("host", t0, at)
                self.mem, self.pressure, self.workers = v
                self.squeezed = self.squeezed + 1 if self.mem < MIN_FREE_KB or self.pressure > MAX_PRESSURE else 0
        units = [u for u in LOADS if self.units and (self.units[u]["ActiveState"] not in ("inactive", "failed") or self.units[u]["Job"] not in ("", "0"))]
        self.loads = sorted({*units, *(["unreadable"] if self.workers is None else set(self.workers) - set(pf.OWNER_UNITS))})  # a unit can be inactive with workers left
        self._ages(o, g)

    def _ages(self, o, g):
        """Judged when every reading of this round is in."""
        A, on, now, since = self.act, self.on, clock(), self.at
        for key, limit, what in (("temp", 3, "temperature"), ("rpm", 5, "fan speed"), ("ovr", 3 if on else 10, "FanCtrlOvrd"), ("mgr", BEAT_S, "systemd")):
            self._while(key, now - since[key] >= limit, f"{what} unreadable for {limit} s", since[key] + limit)
        self._power_lost(now - since["power"] >= BEAT_S, "unreadable", "unreadable", now)
        mode, began, _ = o["mode"]
        self._while("power-moving", mode == "moving" and now - began > MOVING_S, f"restoration not finished in {MOVING_S} s", now)  # owed by every Enforcer
        self._while("floor", self.low is not None and now - self.low >= 3, "fan under 800 RPM for 3 s", now)
        if self.est_at is not None and self.under is not None and now - self.under >= 5:
            self._lost("under 4,500 RPM for 5 s", self.under)
        self._while("short", bool(on) and self.short is not None and now - self.short >= 20, "fan under 75 % of the expected speed for 20 s", now)
        mine = g.get("invocation") == self.ginv and pf.is_num(g.get("mono")) and g["mono"] <= now
        if mine:
            self.guard_at = max(self.guard_at, g["mono"])
            if g.get("emergency") is not None and self.ginv in self.lived:  # else it is history: whoever watched then has answered it
                self._once("guard-emergency", self.ginv, f"guard emergency: {g['emergency']}", now)
            for kind, by in (g.get("owes") or {}).items():  # what the guard waits for is owed here as well, by its deadline
                if pf.is_num(by) and now - g["mono"] < BEAT_S:
                    A.owe("heat" if kind == "heat" else "full", f"guard-{kind}", by - ANSWER_S, ANSWER_S, "the guard waits for an answer")
        if on is False and self.est_at is None and not A.owing("full"):  # never without full speed, or the wait for it
            A.owe("full", "again", now, ANSWER_S, "full speed is not established")
        self._while("capped-on", bool(on) and o["mode"][0] == "capped", "the curve goes on at capped power", now)
        if (on and now - self.guard_at >= 5) or (self.gstate in ON and now - self.guard_at >= 15):
            self._once("guard", (self.ginv, self.inv), "no record of the guard", now)
        # a complete valid cycle within 5 s of the last one; of the first Disabled reading for the first one
        quiet = None if not on else self.valid_at if self.valid_at is not None else self.took
        stuck = quiet is not None and now - quiet >= 5
        if stuck:
            A.owe("full", "lost", quiet + 5, ANSWER_S, "no valid controller cycle for 5 s")
        e = o["expect"] or {}
        planned = self.valid_at is not None and e.get("kind") == "stall" and e.get("invocation") == self.inv and pf.is_num(e.get("at")) and 0 <= now - e["at"] < 30
        self._while("cycle", stuck and not planned, "no valid controller cycle for 5 s", now)
        self.inhibit_since = (self.inhibit_since or now) if on and o["inhibit"] else None
        self._while("inhibit", self.inhibit_since is not None and now - self.inhibit_since >= 5, "the curve goes on although it is inhibited", now)
        peer, age = o["peer"]
        if age is not None and age >= BEAT_S:
            self._once(f"keeper-{peer[:8]}", peer, "the keeper is silent", now)
        why = self.unwell(o["attend_age"], now)
        if why is None and self.hot is not None and on and now - self.hot >= 15:  # the deadline of the heat itself goes on beside it
            why = f"{HOT_C} C for 15 s and control goes on"
        c = (self.units or {}).get(CTL, {})
        gone = (c.get("ActiveState") in ("inactive", "failed") and c.get("Job") in ("", "0") and self.workers == [] and not self.loads
                and min(self.t0["mgr"], self.t0["host"]) > (self.stop_since or 0))  # all of it read by what began after the request
        if not on and (gone if self.stop_since is not None else not self.loads and not (self.rest and why)):
            self.stop_since = None
        elif self.stop_since is not None:  # asked for: whatever became of the reason, it must have stopped
            self._while("stop", now - self.stop_since >= 15, "curve or load not stopped after it was asked for", now)
        elif why:
            self.stop_since = now
            if on or self.rest:
                self.halted.add(self.inv)
            A.stop(why)

    def unwell(self, attend_age, now):
        """Why no curve or load may go on, though nothing is wrong with the cooling."""
        if not ATTENDED:
            return None
        if attend_age is None or attend_age > ATTEND_S:
            return "attendance lost"
        if now - self.at["vm"] > VM_S:
            return f"VM {VM} does not answer"
        if now - self.at["host"] > HOST_S:
            return "host memory and CPU pressure unreadable"
        if self.squeezed >= 3:
            return f"VM {VM} short of host resources ({self.mem} kB free, pressure {self.pressure} %)"
        return None


def eyes(me, crew, beside=False):
    """An Enforcer with readings of its own, in threads that are there already. Without a thread there is no reading, so the caps come at the deadline. In a reserve they are taken only
    while something is owed, until its watcher is gone."""
    when = lambda: bool(enf.owed) or not enf.beside
    fan_s, temp_s = Sampler(fan_reading, when=when), Sampler(temp, when=when)
    enf = Enforcer(me, fan_s.subscribe(), temp_s.subscribe(), Capper(crew))
    enf.beside = beside
    for key, s in (("fan", fan_s), ("temp", temp_s)):
        crew.send((key,), s._run, here=False)
    return enf


def pulse(enf):
    """One look at what is owed, by a process that has no other loop for it."""
    crew = enf.capper.crew
    try:
        if crew.undone and enf.capper.tries == 0:  # this loop must do that itself and may hang in it: the caps are not left to a deadline that nobody may see (397)
            enf.capper.step("no thread to protect with")
        enf.step()
    except Exception as e:
        log(f"{enf.me}: {e!r}")
    while crew.last_resort() and any(key[0] == "cap" for key, *_ in list(crew.undone)):  # everything was asked for by now, the caps first
        pass


# ---- the two processes

def beat(name, **more):
    pf.renew(f"{RUN}/{name}.hb", dict(more, invocation=os.environ["INVOCATION_ID"], mono=clock(), pid=os.getpid()))


def beat_age(name):
    """(invocation, seconds since the named process last reported); (None, None) before it ever did."""
    h = rj(f"{RUN}/{name}.hb")
    return (None, None) if h is None else (h.get("invocation"), clock() - h.get("mono", 0))


def attend_age():
    h = rj(f"{RUN}/attend")
    return None if h is None or not pf.is_num(h.get("mono")) else clock() - h["mono"]


def retired(name, inv):
    return (rj(f"{RUN}/{name}.retired") or {}).get("invocation") == inv


def inhibited():
    """Every reason in force, those with a file of their own included, or None."""
    return pf.why_blocked() if pf.blocked() else None


def note(name, text):
    """Append to RUN/<name>: what the steps look for."""
    with open(f"{RUN}/{name}", "a") as f:
        f.write(f"{pf.now_utc()} {text}\n")


class Act:
    """The actions of a protecting process. None of them waits for the hardware, systemd or a disk in the caller, and none that fails keeps
    another from its turn."""
    ABORT_S = 180

    def __init__(self, me, crew, owe, owing=None):
        self.me, self.crew, self.owe, self.owing = me, crew, owe, owing
        self.want, self.aborting, self.aborted, self.halt, self.lock = None, False, None, None, threading.Lock()
        self.by = f"s14 {me}" if ATTENDED else me

    def trip(self, key, reason, since):
        self.end_lease()
        self.owe("full", key, since, ANSWER_S, reason)
        self.protect(reason)
        self.crew.send(("note",), note, "tripped", f"{self.me}: {reason}")
        log(f"TRIP {key}: {reason}")

    def end_lease(self):
        self.crew.send(("lease",), pf.end_lease)  # what an attended controller reads before its next command and its next return, whatever else takes long

    def protect(self, reason):
        self.end_lease()
        with self.lock:  # one abort at a time; a loss during one is followed by another
            self.want, start, self.aborting = reason, not self.aborting, True
        if start and not self.crew.send(("abort",), self._aborts, here=False):  # no thread to wait for it: then nobody waits
            with self.lock:
                self.want, self.aborting = None, False
            self.crew.send(("abort",), self._abort, reason)
        self.crew.send(("kill",), pf.kill_units, list(LOADS))
        self.crew.send(("inhibit",), pf.set_inhibit, f"{self.by}: {reason}")

    def _abort(self, reason):
        return subprocess.Popen([PROX_FAN, "abort", f"{self.by}: {reason}"], stdin=subprocess.DEVNULL, start_new_session=True)

    def _aborts(self):
        while True:
            with self.lock:
                reason, self.want = self.want, None
                if reason is None:
                    self.aborting = False
                    return
            try:
                self.aborted = self._abort(reason).wait(self.ABORT_S)
            except (OSError, subprocess.SubprocessError) as e:  # one that hangs is left alone; the deadlines do not wait for it
                self.aborted = repr(e)
                log(f"abort: {e!r}")

    def product_capped(self, why):
        self.crew.send(("cap", "mode"), set_power_mode, "capped", why)

    def stop(self, reason):
        """Its authority ends now; the rest is only remembered: the record of this round, which names the controller, is written before anything is stopped, and may take long (391)."""
        if self.halt is None:
            self.end_lease()
        self.halt = reason

    def dispatch(self):
        reason, self.halt = self.halt, None
        if reason is None:
            return
        log(f"STOP: {reason}")
        self.crew.send(("note",), note, "stopped", reason)
        self.crew.send(("stop",), self._stop)

    def _stop(self):
        pf.kill_units(list(LOADS))
        pf.systemctl("stop", "--no-block", *LOADS)  # and a start that is still queued
        pf.systemctl("stop", CTL, timeout=100)


class Monitor:
    """All readings, their judgement, the deadlines and the caps of one process. The watcher's always runs. The keeper's stands by (`active`
    False): it reads the fan and the temperature only while something is owed, and does everything once the watcher is gone."""

    def __init__(self, me, active):
        self.me, self.active, self.judge = me, active, None
        self.crew = Crew(zones())
        owed = lambda: self.active or bool(self.enf.owed) or self.enf.wanted
        meter, ref, on = Meter(), reference(), lambda: self.active
        self.src = {"fan": Sampler(fan_reading, 1, owed), "temp": Sampler(temp, 1, owed),
                    "power": Sampler(lambda: (power_state(ref, rapl(), msr(0, 0x1B2)), *meter()), 1, on), "mgr": Sampler(manager, 1, on),
                    "crit": Sampler(critical, 2, on), "vm": Sampler(guest, 5, on), "host": Sampler(host, 2, on)}
        self.qs = {k: s.subscribe() for k, s in self.src.items()}
        self.enf = Enforcer(me, self.src["fan"].subscribe(), self.src["temp"].subscribe(), Capper(self.crew))
        self.act = Act(me, self.crew, self.enf.owe, self.enf.owing)
        self.crit, self.ask_at, self.logged, self.reserve = None, None, (None, 0), None

    def start(self):
        if not self.crew.whole:
            raise RuntimeError("not every emergency thread could be started")  # no READY: nothing is admitted; its stop hook protects
        for s in self.src.values():
            s.start()
        spawn(self.enf.run)

    def look(self, peer=(None, None)):
        """One round of judgement and its record; nothing while standing by."""
        began = clock()
        samples = {k: drain(q) for k, q in self.qs.items()}
        if not self.active:
            self.judge = None
            return None
        if self.judge is None:
            samples = {k: [] for k in samples}  # what was read before is no observation of this watch
            self.judge = Judge(self.act, clock())
        o = dict(samples, status=rj(pf.STATUS), run=rj(pf.EVERYDAY_RUN), guard=rj(pf.GUARD_STATUS), mode=power_mode(), expect=rj(f"{RUN}/expect.json"), inhibit=pf.blocked(),
                 attend_age=attend_age(), peer=peer)
        try:
            return self._round(o, began)
        finally:
            self.act.dispatch()

    def _round(self, o, began):
        j = self.judge
        j.see(o)
        self.enf.judged = j.origin(began)
        now, s, g = clock(), o["status"] or {}, o["guard"] or {}
        self.crit = next((v for _, _, v in reversed(o["crit"]) if v), self.crit)
        state = {"mono": now, "invocation": os.environ["INVOCATION_ID"], "temp": j.temp, "rpm": j.rpm, "ovr": j.ovr, "watts": None if j.watts is None else round(j.watts, 1), "minute": j.minute.mean(), **dict(zip(("energy_from", "energy_to"), (j.t0["energy"], j.energy_to) if "energy" in j.read else (None, None))),
                 "at": {k: t if k in j.read else None for k, t in j.at.items()}, "halted": sorted(j.halted),
                 "power": j.state, "mode": o["mode"][0], "on": j.on, "rest": j.rest, "gen": j.gen, "controller": j.inv, "guard": j.ginv, "guard_state": j.gstate,
                 "full_since": j.est_at, "loads": j.loads, "owed": [d["name"] for d in self.enf.left], "unwell": j.unwell(o["attend_age"], now),
                 "vm_ms": j.vm, "free_kb": j.mem, "pressure": j.pressure, "inhibit": o["inhibit"], "caps": self.enf.capper.tries, "lost_lines": log.lost,
                 "critical": self.crit and self.crit[0], "critical_log": self.crit and len(self.crit[1])}
        try:
            pf.write_json_atomic(f"{RUN}/{self.me}.json", state)
        finally:
            self.act.dispatch()  # before anything else is read for the log
        what = [state[k] for k in ("on", "rest", "gen", "controller", "guard", "guard_state", "owed", "power", "loads", "inhibit", "caps")]
        if not ATTENDED and what == self.logged[0] and now - self.logged[1] < 10:  # for months, into the journal: every change, else every 10 s
            return state
        self.logged = what, now
        log(json.dumps(dict(state, units={u: [d["ActiveState"], d["Result"], d["MainPID"], d["Job"]] for u, d in (j.units or {}).items() if d["ActiveState"] != "inactive" or d["Job"] not in ("", "0")},
                            owner=rj(pf.OWNER), handback_failed=os.path.exists(pf.HB_FAILED), errors={k: v.err for k, v in self.src.items() if v.err},
                            ctl={k: s.get(k) for k in ("mode", "invocation", "nonce", "gen", "valid", "obs_mono", "mono", "cycle_seq", "policy", "target_rpm", "exp_rpm", "thermal_high")},
                            grd={k: g.get(k) for k in ("invocation", "mono", "healthy", "emergency", "pending", "yield_request", "caps_due", "full_at", "policy", "temp_c", "rpm", "mean_c", "cool", "full_since", "rest", "steady", "owes")})))
        return state

    def may_go(self, asked, issued, known=None):
        """`issued` at most RETIRE_S ago, and at rest, by readings that all began after `asked` and are still fresh: full speed, stock power, no control, load, duty or trip, VM and
        host well, and no other reason in force than `known`. What may take time comes first, the disk with the reasons too; the ages are judged last, by the clock of then (460)."""
        j, rev = self.judge, self.enf.rests()
        try:
            owed = duties()
        except OSError:
            return False
        if j is None or owed or rev is None or ATTENDED and (os.path.exists(f"{RUN}/tripped") or power_mode()[0] != "stock"):
            return False
        if inhibited() != known:
            return False
        here, full, now = attend_age(), j.proof.at(asked), clock()
        more = (("power", BEAT_S), ("vm", VM_S), ("host", HOST_S)) if ATTENDED else ()
        return (0 <= now - issued <= RETIRE_S and j.on is False and j.est_at is not None and full is not None and now - full <= 5
                and (not ATTENDED or j.state == "stock" and j.pbad == 0)
                and all(j.t0[k] > asked and now - j.at[k] <= most for k, most in (("temp", 3), ("rpm", 3), ("ovr", 3), ("mgr", BEAT_S), *more))
                and j.ovr is True and j.unwell(here, now) is None
                and self.enf.rests() == rev and not j.loads and not self.enf.capper.writers() and not self.act.aborting)

    def leave(self, name):
        """Is an acknowledged retirement asked of this invocation, and possible? Refused RETIRE_S after it was issued,
        whenever this process came to see it."""
        ask = f"{RUN}/{name}.retire"
        r = rj(ask) or {}
        if r.get("invocation") != os.environ["INVOCATION_ID"]:
            self.ask_at, self.enf.leaving = None, False
            return False
        self.ask_at = self.ask_at or clock()
        issued = r.get("at")
        if not pf.is_num(issued) or not 0 <= clock() - issued <= RETIRE_S:
            log("retirement refused")
            self.enf.leaving = False
            pf.remove(ask)
            return False
        self.enf.leaving = True
        if inhibited() == r.get("inhibit") and self.may_go(self.ask_at, issued, r.get("inhibit")):  # the disk first; it looks there once more
            pf.write_json_atomic(f"{RUN}/{name}.retired", {"invocation": r["invocation"]})
            log("retired")
            settled(self.enf)
            return True
        return False

    def beat(self, name):
        left, rev, judged = self.enf.told()
        beat(name, stock=self.judge is not None and self.judge.stock(clock()), stock_at=self.judge and self.judge.t0["power"], reserve=self.reserve and self.reserve.there(rev), rev=rev, owed=len(left) if ATTENDED or self.enf.scanned else None, writers=self.enf.capper.writers(), aborting=self.act.aborting, active=self.active, judged=judged, moving=(self.enf.moving or (None, None))[1])

    told = None

    def go(self, name, round_):
        """The process: `round_()` once a second until it returns True. Whatever fails in it is a trip, not the end of the protection."""
        pf.notify("READY=1")
        last = clock()
        while True:
            t0 = clock()
            if t0 - last >= BEAT_S:
                self.act.trip("stall", f"{self.me} stood still for {t0 - last:.0f} s", t0)
            last, failed = t0, None
            try:
                if round_():
                    return 0
            except Exception as e:
                failed = e
            if clock() - self.enf.beat < BEAT_S:  # without its enforcer this process is not alive
                try:
                    self.beat(name)
                except OSError as e:
                    failed = failed or e
                pf.notify("WATCHDOG=1")
            if failed is None:
                self.told = None
            elif clock() - (self.told or -math.inf) >= 60:
                self.told = clock()
                self.act.trip("own", f"{self.me} cannot do its work: {failed!r}", t0)
            sleep(max(0.05, t0 + 1 - clock()))


class Reserve:
    """A process beside the permanent watcher, with every thread of its own started beforehand. What the watcher owes it is told at once and every second through its own input, so that
    nothing depends on a disk (410); its answer says what it holds. It keeps each of these deadlines from then on by its own readings, also when the watcher only stands still (439), and
    when the watcher ends, however that is, goes on with all that is owed, whatever systemd does first (405) and although no new thread or process may be had (397): it lowers the power
    when a deadline passes. Everything else is the stop hook's."""
    p, at = None, -math.inf

    def __init__(self, crew, enf):
        self.crew, self.enf, self.lock = crew, enf, threading.Lock()
        enf.copied = self.tell

    def there(self, rev):
        """It lives, answered just now, and holds exactly what is owed by this count, which is still the last one (439)."""
        r = rj(f"{RUN}/reserve.json") or {}
        return (self.p is not None and self.p.poll() is None and r.get("pid") == self.p.pid and pf.is_num(r.get("at")) and 0 <= clock() - r["at"] < BEAT_S
                and r.get("rev") == rev and self.enf.rev == rev)

    def keep(self):
        if (self.p is None or self.p.poll() is not None) and clock() - self.at >= 10:
            self.at = clock()
            self.crew.send(("reserve",), self._start, most=1, here=False)
        else:
            self.tell()

    def tell(self):
        self.crew.send(("told",), self._tell, most=2, here=False)  # may wait for a reserve that hangs: then no answer comes, and nothing starts

    def _tell(self):
        with self.lock:  # so what goes last is the newest
            if self.p is not None:
                owed, rev, judged = self.enf.told()
                self.p.stdin.write(sealed({"at": clock(), "judged": judged, "rev": rev, "owed": owed}))
                self.p.stdin.flush()

    def _start(self):
        self.p = subprocess.Popen([sys.executable, "-B", os.path.abspath(__file__), "reserve", "always"], stdin=subprocess.PIPE)  # its input ends with this process
        self.tell()


def reserve():
    crew, judged, ended = Crew(zones()), None, threading.Event()
    if not crew.whole:
        raise RuntimeError("not every emergency thread could be started")
    enf = eyes("watch reserve", crew, beside=True)

    def listen():
        nonlocal judged
        try:
            for line in sys.stdin.buffer:
                try:
                    told = unsealed(line)
                    enf.hold(told["owed"])
                    judged = told["judged"]
                    crew.send(("record",), pf.write_json_atomic, f"{RUN}/reserve.json", {"invocation": os.environ.get("INVOCATION_ID"), "pid": os.getpid(), "at": told["at"], "rev": told["rev"],
                                                                                         "owed": [d["file"] for d in told["owed"]]}, most=1, here=False)
                except Exception as e:  # no such line is the end of the watcher
                    log(f"{enf.me}: {e!r}")
        finally:
            ended.set()
    crew.send(("told",), listen, here=False)  # it waits for the watcher, and the deadlines do not wait for it
    while not ended.is_set():
        pulse(enf)
        sleep(0.5)
    enf.beside = False
    return post("watch", held=enf, judged=judged)


def relieved(enf, r):
    """Has a later watcher, which spoke to it just now, a reserve of its own that lives and holds everything that is still owed here? `r`: its answer as read last (410)."""
    return (r.get("invocation") not in (None, os.environ.get("INVOCATION_ID")) and pf.is_num(r.get("at")) and 0 <= clock() - r["at"] < BEAT_S
            and pf.pid_alive(r.get("pid")) and set(enf.owed) <= set(r.get("owed") or ()))


def watch():
    if not ATTENDED:  # a duty that is still there was never answered: it is taken over, with its own deadline (396)
        for f in [f"{RUN}/{x}" for x in ("tripped", "stopped", "power.json", "watch.hb", "watch.retire", "watch.retired", "watch.ended")]:
            pf.remove(f)
    m = Monitor("watcher", True)
    m.start()
    m.reserve = None if ATTENDED else Reserve(m.crew, m.enf)

    def one():
        if m.reserve is not None:
            m.reserve.keep()
        m.look(beat_age("keeper"))
        return m.leave("watch")
    return m.go("watch", one)


def settled(enf):
    """The permanent watcher, its reserve or its stop hook ends: the files of the duties that it answered go, those of what it still owes stay."""
    if not ATTENDED:
        for f in list(enf.gone):
            try:
                pf.remove(f)
            except OSError as e:
                log(f"{f}: {e!r}")


def bye(within=20):
    """Ask the permanent watcher to retire and wait for it, as long as it lives. Without it nothing is waited for: the stop hook comes next (405)."""
    inv, pid = os.environ["INVOCATION_ID"], os.environ.get("MAINPID", "")
    there, asked = lambda: pid.isdigit() and pf.pid_alive(int(pid)), False
    end = clock() + within
    while clock() < end:
        here = there()  # before its record is looked for: that is written first
        if retired("watch", inv):
            pf.let_go()
            break
        if not here:
            break
        if not asked:  # in a thread: the disk with the inhibit may hang
            spawn(lambda: pf.write_json_atomic(f"{RUN}/watch.retire", {"invocation": inv, "inhibit": inhibited(), "at": clock()}))
            asked = True
        sleep(0.5)
    return 0


def keeper():
    m = Monitor("keeper", False)
    m.start()
    seen, told, left = {}, None, None

    def one():
        nonlocal seen, told, left
        h = rj(f"{RUN}/watch.hb") or {}
        if pf.is_num(h.get("mono")):
            seen = h
        inv = seen.get("invocation")
        if inv is not None and retired("watch", inv):
            left = inv  # remembered: that record goes away when the next watcher is started
        silent = inv is not None and clock() - seen["mono"] >= BEAT_S
        if silent and inv not in (left, told):
            told = inv
            m.act.trip(f"watcher-{inv[:8]}", "the watcher is silent", seen["mono"] + BEAT_S)
        m.active = silent or inv is not None and inv == left
        m.look()
        return m.leave("keeper")  # never while standing by: then it has judged nothing
    return m.go("keeper", one)


def soon(crew, fn, within=2):
    """What fn() returned, or None if it did not in time."""
    got = queue.SimpleQueue()
    crew.send(("ended",), lambda: got.put(fn()), here=False)
    try:
        return got.get(timeout=within)
    except queue.Empty:
        return None


def post(name, limit=150, held=None, judged=None):
    """Any end of a protecting process but its acknowledged retirement protects, and stays until the cooling or the caps are verified. `held`: as the reserve of a watcher, with the
    Enforcer that it has already and all that this one holds; it only keeps the deadlines, and goes on until nothing is owed or a later one holds all of it.
    It keeps them from its first moment on: whether the watcher retired, and whether a later one is there, is read beside that and holds up nothing (414)."""
    env, hook = os.environ.get, held is None
    how = f"{env('SERVICE_RESULT')} {env('EXIT_CODE')} {env('EXIT_STATUS')}" if hook else "seen by its reserve"
    crew = Crew(zones()) if hook else held.capper.crew
    if hook and how == "success exited 0" and soon(crew, lambda: retired(name, env("INVOCATION_ID"))):
        log(f"{name}: retired")
        return 0
    now, enf = clock(), held or eyes(f"{name} stop hook", crew)
    act = Act(enf.me, crew, enf.owe)
    seen, open_ = {}, hook  # what was read beside; is this end known to be no retirement, and owed for?

    def since(at):
        if pf.is_num(at) and 0 <= at < now:
            enf.owe("full", f"{name}-ended", at, ANSWER_S, f"{name} ended: {how}", taken=True)

    def earlier():  # its last sign of life is where the time began, in permanent use its last round of judgement: what it saw after that it may have told nobody (427); only now, for this read may hang
        h = rj(f"{RUN}/{name}.hb") or {}
        at, j = h.get("mono"), h.get("judged")
        if ATTENDED:
            since(at + BEAT_S if pf.is_num(at) else None)
        elif pf.is_num(at) and pf.is_num(j) and j <= at <= now:  # else it is damaged, and no time (440)
            since(j)

    def owes():
        enf.publish()
        enf.owe("full", f"{name}-ended", now, ANSWER_S, f"{name} ended: {how}")
        since(judged)
        crew.send(("ended",), earlier, here=False)
    if not hook:
        crew.send(("ended",), lambda: seen.update(retired=retired(name, env("INVOCATION_ID"))), here=False)
    else:
        owes()
        act.protect(f"{name} ended ({how})")
        crew.send(("record",), pf.write_json_atomic, f"{RUN}/{name}.ended", {"invocation": env("INVOCATION_ID"), "how": how, "mono": now})
    while clock() < now + limit or not hook and not relieved(enf, seen.get("reserve") or {}):
        if not hook:
            crew.send(("relief",), lambda: seen.update(reserve=rj(f"{RUN}/reserve.json")), most=1, here=False)
        if not open_ and seen.get("retired"):
            log(f"{name}: retired")
            return 0
        if not open_ and ("retired" in seen or clock() >= now + 2):
            open_ = True
            owes()
        pulse(enf)
        if open_ and not enf.owed and not act.aborting and not enf.capper.writers() and not crew.undone:
            break
        sleep(0.5)
    log(f"{enf.me}: owed {len(enf.owed)}, abort {act.aborted}")
    if not hook:
        settled(enf)
        return 0
    if not ATTENDED and (enf.owed or enf.looked is None):  # or it could not see what is: after a stop nobody else starts it again; refused while the machine goes down
        pf.systemctl("start", "--no-block", "prox-fan-watch.service")
    settled(enf)
    return 0 if not enf.owed and act.aborted == 0 else 1


def attend():
    """Every line from the attended session keeps the attendance; the end of the input or silence loses it."""
    for _ in sys.stdin:
        pf.write_json_atomic(f"{RUN}/attend", {"mono": clock()})
    return 0


def main(a):
    global ATTENDED, RUN
    if a[-1] == "always" and len(a) > 2 or a[1:] == ["bye"]:
        ATTENDED, RUN = False, pf.WATCH_RUN
        a = [x for x in a if x != "always"]
    try:
        os.makedirs(RUN + "/duty", exist_ok=True)
    except OSError as e:
        log(f"{RUN}: {e!r}")  # the protection does without
    if a[1:] == ["watch"]:
        return watch()
    if a[1:] == ["keeper"]:
        return keeper()
    if a[1:] == ["bye"]:
        return bye()
    if a[1:] == ["reserve"]:
        return reserve()
    if a[1:] == ["attend"]:
        return attend()
    if len(a) == 3 and a[1] == "post" and a[2] in ("watch", "keeper"):
        return post(a[2])
    sys.exit("usage: protect.py watch [always]|reserve always|keeper|post watch [always]|post keeper|attend|bye")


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
