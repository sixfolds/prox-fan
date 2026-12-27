#!/usr/bin/python3
"""CI only, as root on a throwaway machine: the installed programs and units, unchanged, under a real systemd, over boots and shutdowns. Only the
hardware is a stand-in: folders bound over /sys and /dev in every unit and for this script, with a fan that follows them. A boot is new ones of
/run/prox-fan and /run/prox-fan-watch and another boot id. Refuses to run on prox.

With the argument `session` instead: a supervised session's own watcher, keeper and steps around the installed controller, over the faults that it makes on purpose
(review 49, 407).

With the argument `record`: the recorder of a restart beside them, over boots, a shutdown and its own loss."""
import glob
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
if os.environ.get("CI") != "true" or os.geteuid() != 0 or os.path.exists("/etc/pve"):
    sys.exit("only in CI, as root")
if os.environ.get("FAKE_ROOT") is None:  # its own view of the machine, like that of the units
    root = tempfile.mkdtemp(prefix="fake-prox-")
    os.environ["FAKE_ROOT"] = root
    os.execvp("unshare", ["unshare", "--mount", "--propagation", "private", sys.executable, os.path.abspath(__file__), *sys.argv[1:]])
ROOT = os.environ["FAKE_ROOT"]
sys.path.insert(0, REPO + "/session-r14")
import fixture  # noqa: E402

SESSION = sys.argv[1:] == ["session"]
RECORD = sys.argv[1:] == ["record"]
UNITS = ("prox-fan-boot", "prox-fan", "prox-fan-guard", "prox-fan-watch") + (("fan-boot-record",) if RECORD else ())
SESSION_UNITS = ("s14-watch", "s14-keeper") if SESSION else ()
BOUND = {"sys/class": "/sys/class", "sys/module": "/sys/module", "sys/devices/system/cpu": "/sys/devices/system/cpu", "dev/cpu": "/dev/cpu", "boot_id": "/proc/sys/kernel/random/boot_id"}
if SESSION:
    del BOUND["boot_id"]  # no boots here, and the steps read the journal of this one
OVR = "sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value"
FAN, ENABLE, STATE = "sys/class/hwmon/hwmon1/fan1_input", "sys/class/hwmon/hwmon1/pwm1_enable", "sys/class/thermal/cooling_device0/cur_state"
INHIBIT, OWNER = "/var/lib/prox-fan/inhibit", "/var/lib/prox-fan/manual-owner"
N = 0
stuck = threading.Event()  # the fan does not follow
jammed = threading.Event()  # every command to the driver hangs
OPEN = "/var/lib/prox-fan/everyday-open.json"


def get(rel):
    with open(f"{ROOT}/{rel}") as f:
        return f.read().strip()


def swap(rel, text):
    """Whole at once, as sysfs answers."""
    with open(f"{ROOT}/{rel}.new", "w") as f:
        f.write(f"{text}\n")
    os.replace(f"{ROOT}/{rel}.new", f"{ROOT}/{rel}")


def machine():
    """The fan and the limits' register."""
    rpm, fd = 5600.0, os.open(ROOT + "/dev/cpu/0/msr", os.O_RDWR | os.O_CREAT)
    for reg, v in ((0x606, 0xA0E03), (0x1B2, 0x2000003)):  # a file, so neighbours overlap; the thermal status registers read 0 without
        os.pwrite(fd, v.to_bytes(8, "little"), reg)
    while True:
        try:
            on, manual, state = get(OVR) == "Enabled" if os.path.exists(f"{ROOT}/{OVR}") else True, not jammed.is_set() and get(ENABLE) == "1", "2" if jammed.is_set() else get(STATE)
            want = 1900 if stuck.is_set() else 5600 if on else {"1": 1188, "2": 4017}[state] if manual else 1910
            rpm += max(-35, min(35 if not on else 200, want - rpm))
            swap(FAN, int(rpm))
            os.pwrite(fd, fixture.register(ROOT).to_bytes(8, "little"), 0x610)
        except (ValueError, KeyError, OSError):
            pass  # a file between truncation and write
        time.sleep(0.1)


def sh(*a, **k):
    return subprocess.run(a, capture_output=True, text=True, **k)


def show(unit, prop):
    r = sh("systemctl", "show", "-p", prop, "--value", unit)
    if r.returncode != 0 or prop == "ActiveState" and not r.stdout.strip():  # no answer is not "not running"
        raise RuntimeError(f"systemd says nothing of {unit}: {r.stderr}")
    return r.stdout.strip()


def active(unit):
    return show(unit, "ActiveState") == "active"


def wait(fn, most):
    end = time.monotonic() + most
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.5)
    return False


def rj(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def inhibited():
    """The reasons; one without any inhibits too."""
    return "\n".join(open(f).read().strip() or f"{f} is empty" for f in sorted(glob.glob(INHIBIT + "*")))


def ok(what, cond):
    global N
    N += 1
    print(("ok   " if cond else "FAIL ") + what, flush=True)
    if not cond:
        print(f"inhibit: {inhibited()!r} fan {get(FAN)} run {rj('/run/prox-fan/everyday-run.json')} status {rj('/run/prox-fan/status.json')} guard {rj('/run/prox-fan/guard.json')} watcher {rj('/run/prox-fan-watch/watch.hb')}")
        for u in UNITS + SESSION_UNITS:
            print(sh("systemctl", "status", "--no-pager", "-n", "0", u).stdout)
            print("\n".join(x[:400] for x in sh("journalctl", "--no-pager", "-o", "short-precise", "-n", "25", "-u", u).stdout.splitlines()), flush=True)
        os._exit(1)


def crash(kind, e, tb):
    sys.__excepthook__(kind, e, tb)
    ok("no exception", False)


sys.excepthook = crash
curve = lambda: rj("/run/prox-fan/status.json").get("mode") == "curve" and rj("/run/prox-fan/status.json").get("valid") is True and active("prox-fan")
full = lambda: get(OVR) == "Enabled" and int(get(FAN)) >= 4500
gone = lambda: all(show(u, "ActiveState") in ("inactive", "failed") for u in UNITS)
started = lambda: show("prox-fan", "InvocationID")  # of the last start of the controller, tried ones too
FIRST = ""  # the same before this boot


def no_start(most, since=None):
    """The controller was not even tried, from the boot (or `since`) until `most` s from now."""
    since = FIRST if since is None else since
    return not wait(lambda: started() != since, most) and started() == since


def shutdown():
    """What systemd does with these units when the machine goes down: all at once, in their order."""
    open(ROOT + "/stopping", "w").close()
    r = sh("systemctl", "stop", *(u + ".service" for u in UNITS))
    os.remove(ROOT + "/stopping")
    return r.returncode


def power_on(ovr="Enabled", meanwhile=lambda: None):
    """The next boot: /run is empty, the BIOS setting is `ovr`, the two enabled units start. `meanwhile`: what happened to the machine while it was off."""
    global FIRST
    before = set(glob.glob(INHIBIT + "*"))
    for u in UNITS:
        sh("systemctl", "kill", "--signal=KILL", u + ".service")
    sh("systemctl", "stop", "--no-block", *(u + ".service" for u in UNITS))  # else the watcher comes back by itself
    ok("all units are gone", wait(gone, 200))
    for f in set(glob.glob(INHIBIT + "*")) - before:  # what their stop hooks left: without power there are none
        os.remove(f)
    sh("systemctl", "reset-failed")
    for d in ("/run/prox-fan", "/run/prox-fan-watch"):
        shutil.rmtree(d, ignore_errors=True)
    fixture.put(ROOT, "boot_id", str(uuid.uuid4()))
    swap(OVR, ovr)
    meanwhile()
    for i, w in ((0, 65), (1, 175)):
        swap(os.path.relpath(fixture.limit_file(ROOT, i), ROOT), w * fixture.W)
    time.sleep(2)
    FIRST = started()
    sh("systemctl", "start", "--no-block", *(["fan-boot-record.service"] if RECORD else []), "prox-fan-watch.service", "prox-fan-boot.service")


def clear():
    """The operator reviewed it."""
    r = sh("prox-fan", "clear-inhibit")
    if r.returncode != 0 or inhibited() or os.path.exists(OPEN):
        ok(f"cleared: {r.stdout} {r.stderr}", False)


# ---- the machine
fixture.build(ROOT)
for rel, v in {"sys/class/hwmon/hwmon0/temp1_label": "Package id 0", ENABLE: "2", "sys/class/thermal/cooling_device0/type": "dell-smm-fan1", "sys/class/thermal/cooling_device0/max_state": "2",
               STATE: "2", "sys/module/dell_smm_hwmon/srcversion": "75382D657E888C1546A3278", "sys/module/dell_smm_hwmon/parameters/fan_control": "2",
               "sys/class/dmi/id/product_name": "OptiPlex Micro Plus 7010", "sys/class/dmi/id/board_name": "B", "sys/class/dmi/id/bios_version": "1.0", "sys/class/dmi/id/bios_date": "D",
               "boot_id": "11111111-1111-4111-8111-111111111111"}.items():
    fixture.put(ROOT, rel, v)
os.chmod(f"{ROOT}/{ENABLE}", 0o200)
threading.Thread(target=machine, daemon=True).start()
for src, dst in BOUND.items():
    subprocess.run(["mount", "--bind", f"{ROOT}/{src}", dst], check=True) if os.path.exists(dst) else ok(f"{dst} is there", False)

# ---- installed by the lines of install.sh itself
with open(REPO + "/install.sh") as f:
    text = f.read()
part = text[text.index("# Recovery helper and units first."):text.index("# Verify the installed units")]
units = next(line for line in text.splitlines() if line.startswith("UNITS="))
subprocess.run(["bash", "-euc", f"die() {{ echo \"$*\" >&2; exit 1; }}\n{units}\n{part}"], cwd=REPO, check=True)
if RECORD:  # by the lines at the top of its unit
    with open(REPO + "/boot/fan-boot-record.service") as f:
        subprocess.run(["bash", "-euc", "\n".join(line[4:] for line in f if line.startswith("#   install "))], cwd=REPO, check=True)
os.makedirs(ROOT + "/bin")
with open(ROOT + "/bin/systemctl", "w") as f:
    f.write(f"#!/bin/sh\n[ \"$1\" = is-system-running ] && [ -e {ROOT}/stopping ] && echo stopping && exit 1\nexec /usr/bin/systemctl \"$@\"\n")
os.chmod(ROOT + "/bin/systemctl", 0o755)
for u in UNITS + SESSION_UNITS:
    os.makedirs(f"/etc/systemd/system/{u}.service.d", exist_ok=True)
    with open(f"/etc/systemd/system/{u}.service.d/fake.conf", "w") as f:
        f.write(f"[Service]\nEnvironment=PATH={ROOT}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n" + "".join(f"BindPaths={ROOT}/{a}:{b}\n" for a, b in BOUND.items()))
with open("/etc/systemd/system/keep-loaded.service", "w") as f:  # named by a running unit, they stay loaded; else systemd forgets when they ended
    f.write(f"[Unit]\nAfter={' '.join(u + '.service' for u in UNITS)}\n[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n")
subprocess.run(["systemctl", "daemon-reload"], check=True)
subprocess.run(["systemctl", "start", "keep-loaded.service"], check=True)
r = sh("systemd-analyze", "verify", "--man=no", *(f"/etc/systemd/system/{u}.service" for u in UNITS))
ok(f"the units are valid {r.stderr[-300:]}", r.returncode == 0)
LIB = "/usr/local/lib/prox-fan"
if SESSION:  # as it is copied to the machine: a folder of its own, but for the stock record and the settings, which are those of this machine
    LIB = "/root/s14-package"
    shutil.copytree(REPO, LIB, ignore=shutil.ignore_patterns(".git"))
sys.path.insert(0, LIB + "/session-r14")
import protect as pr  # noqa: E402  the installed copy

time.sleep(1)
for lib in {LIB, "/usr/local/lib/prox-fan"}:
    with open(lib + "/session-r11/fixtures/T2b-rapl-pre-write.json", "w") as f:  # the stock record of this machine
        json.dump(pr.rapl(), f)
pf = pr.pf
ident = pf.identity(pf.Hw())
levels = [[1, 1188], [2, 4017]]
pf.write_json_atomic(pf.PROBE, dict(ident, ok=True, handback_ok=True, run="P", ec_auto_rpm=1910))
pf.write_json_atomic(pf.CALIB, dict(ident, ok=True, handback_ok=True, levels=levels, ec_auto_rpm=1910, probe_run="P"))
pf.write_json_atomic("/etc/prox-fan.json", {"levels": levels, "ec_auto_rpm": 1910, "qualified_kernel": ident["kernel"], "qualified_srcversion": ident["srcversion"], "qualified_fan_control": 2})


def guest():
    """VM 100, as far as a session looks at it."""
    s = socket.socket(socket.AF_UNIX)
    os.makedirs("/run/qemu-server", exist_ok=True)
    s.bind("/run/qemu-server/100.qga")
    s.listen(5)
    while True:
        c, _ = s.accept()
        c.sendall(json.dumps({"return": json.loads(c.recv(4096))["arguments"]["id"]}).encode() + b"\n")
        c.close()


def session():
    import steps
    os.makedirs("/sys/fs/cgroup/qemu.slice/100.scope", exist_ok=True)
    threading.Thread(target=guest, daemon=True).start()
    with open("/dev/kmsg", "w") as f:  # what the patched driver says when it is loaded
        f.write("<6>dell_smm_hwmon: Forcing automatic/manual fan control commands\n")
    ok("the kernel journal reaches the driver load", wait(lambda: "dell_smm_hwmon: Forcing automatic/manual fan control commands" in sh("journalctl", "-k", "-b", "--no-pager").stdout, 10))
    want = json.loads(json.dumps(dict(pf.everyday(pf.load_config()), auto_return=False)))
    pf.write_json_atomic(LIB + "/session-r14/everyday.json", {"config": want, "policy": pf.policy(want)})
    steps.E = "/root/s14-evidence"
    os.makedirs(steps.E + "/state")
    os.makedirs(pr.RUN + "/duty", exist_ok=True)

    def passed(*names):
        """Steps that test_units.py makes, or that need a load."""
        for name in names:
            d = f"{steps.E}/{len(steps.history()) + 1:03d}-{name}"
            os.mkdir(d)
            pf.write_json_atomic(d + "/verdict.json", {"verdict": "PASS"})

    def do(*a):
        code = steps.step(list(a))
        if code != 0:
            print(sh("bash", "-c", f"tail -n 5 {steps.E}/watch.log {steps.E}/keeper.log | cut -c1-900").stdout)
        ok(f"step {' '.join(a)}", code == 0)
    pf.write_sync(pr.RUN + "/evidence", steps.E)
    pf.write_json_atomic(steps.E + "/state/control.json", {"controller": None})  # as `enter` begins them
    pf.write_json_atomic(steps.E + "/state/yields.json", {"list": []})
    pf.write_json_atomic(OWNER, {"state": "released"})
    link = subprocess.Popen(["bash", "-c", f"while sleep 2; do echo; done | /usr/bin/python3 {pr.HERE}/protect.py attend"], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # else it keeps the log of a failed run open
    try:
        time.sleep(3)
        steps.D = steps.E + "/state"
        steps.start_unit("keeper")
        steps.start_unit("watch")
        steps.established()
        ok("watcher and keeper of a session run", True)
        passed(*steps.ORDER[:steps.ORDER.index("t6")])
        do("on")
        passed(*steps.ORDER[steps.ORDER.index("t6"):steps.ORDER.index("fault-stall")])
        known = []
        for kind in ("stall", "kill"):
            before = steps.rj(steps.E + "/state/control.json")["controller"]
            known.append(before)
            ok("the genuine controller runs", active("prox-fan") and show("prox-fan", "InvocationID") == before and curve())
            do("fault", kind)
            left = rj(OPEN)
            ok(f"{kind}: inhibited, its run left open, full speed: {left}", bool(inhibited()) and left.get("invocation") == before and full() and rj(OWNER)["state"] == "released")
            ok("nothing starts before the review", sh("fan", "on").returncode == 1 and not active("prox-fan"))
            do("review")
            ok("reviewed: nothing inhibits, no run is open", not inhibited() and not os.path.exists(OPEN))
            do("on")
            now = steps.rj(steps.E + "/state/control.json")["controller"]
            ok("a fresh start, another controller", now not in known and curve() and rj(OPEN).get("invocation") == now)
        do("fault", "stop")
        ok("and a clean stop leaves nothing", not inhibited() and not os.path.exists(OPEN) and full())
    finally:
        os.killpg(link.pid, signal.SIGKILL)


if SESSION:
    session()
    print(f"{N} of {N} system checks passed", flush=True)
    os._exit(0)
for a in (("fan", "always", "on"), ("prox-fan", "carry"), ("prox-fan", "returns", "begin")):
    r = sh(*a)
    ok(f"{' '.join(a)}: {(r.stdout + r.stderr)[-200:]}", r.returncode == 0)



def record():
    """Two boots with the recorder, a shutdown, and its loss in the middle."""
    sys.path.insert(0, REPO + "/boot")
    import record as rec
    out, unit = "/var/lib/fan-boot-record", "fan-boot-record"
    folders = lambda: sorted(glob.glob(out + "/*"))
    lines = lambda folder, name: [json.loads(x) for x in open(f"{folder}/{name}.jsonl")] if os.path.exists(f"{folder}/{name}.jsonl") else []
    power_on()
    ok("the curve runs by itself with the recorder there", wait(curve, 150) and active(unit))
    ok("the recorder was ready before the watcher began", 0 < int(show(unit, "ActiveEnterTimestampMonotonic")) <= int(show("prox-fan-watch", "InactiveExitTimestampMonotonic")))
    real = "/sys/kernel/mm/transparent_hugepage/enabled"  # the stand-ins for the fan and the limits are bound to be written; on the machine they are in /sys itself
    look = """
import os, sys
for f in sys.argv[1:]:
    try:
        os.close(os.open(f, os.O_WRONLY))
        print("open")
    except OSError as e:
        print(e.errno)
st = os.stat(sys.argv[1])
print(st.st_dev, st.st_ino)
"""
    args = ("python3", "-c", look, real, pf.OWNER, "/etc/prox-fan.json", folders()[0] + "/files.jsonl")
    inside, outside = sh("nsenter", "-t", show(unit, "MainPID"), "-m", *args).stdout.splitlines(), sh(*args).stdout.splitlines()
    ok(f"where it runs /sys, the records and the settings are read-only, its own folder is not, and /sys is the same one {inside} {outside}", inside[:4] == ["30", "30", "30", "open"] and outside[:4] == ["open"] * 4 and inside[4] == outside[4])
    time.sleep(15)
    reserve = rj("/run/prox-fan-watch/reserve.json")["pid"]
    t0 = time.monotonic()
    rc = shutdown()
    ends = {u: int(show(u, "InactiveEnterTimestampMonotonic")) for u in UNITS}
    ok(f"shutdown: clean, the recorder last, {time.monotonic() - t0:.0f} s: {rc} {ends}", rc == 0 and min(ends.values()) > 0 and t0 * 1e6 < ends["prox-fan"] and max(ends, key=ends.get) == unit and show(unit, "Result") == "success" and not inhibited() and full())
    one = folders()
    ok(f"one folder {one}", len(one) == 1)
    files, notes = lines(one[0], "files"), lines(one[0], "notes")
    ok(f"nothing is missing, and it ended whole {notes}", [n for n in notes if "lack" in n] == [] and notes[-1].get("end") is True and notes[-1]["lost"] == 0)
    ok("the end of the reserve too", [n["ended"] for n in notes if n.get("reserve") == reserve and "ended" in n] == [True] and not pf.pid_alive(reserve))
    seen, bad = {}, []
    for f in files:
        if "text" in f:
            seen[f["file"]] = f["text"]
    gone_by = {f["file"] for f in files if f["what"] == "deleted"}
    ended = json.loads(seen.get("/run/prox-fan/everyday-run.json", "{}"))
    ok(f"the records of the handback: the run and its end, its open run taken away, the guard's word, the watcher's {ended.get('end')} {sorted(seen)}",
       ended.get("end") == 0 and ended.get("confirmed") is not None and OPEN in seen and OPEN in gone_by and "/run/prox-fan/guard-disarm-ack" in seen and "/run/prox-fan-watch/watch.retired" in seen)
    for tree in rec.TREES:
        for d, _, names in os.walk(tree):
            bad += [f"{d}/{n}" for n in names if not n.endswith((".jsonl", ".tmp", ".new")) and os.path.getsize(f"{d}/{n}") < rec.LARGE and seen.get(f"{d}/{n}") != rec.rd(f"{d}/{n}")]
    ok(f"the last version of every file is kept, that of the watcher's end too {bad}", not bad and "/run/prox-fan-watch/watch.hb" in seen)
    with open(one[0] + "/run-prox-fan-cycles.jsonl.tail", "rb") as a, open(pf.CYCLES, "rb") as b:
        ok("every cycle, byte for byte", a.read() == b.read() != b"")
    versions = lambda name: len({f["text"] for f in files if f["file"].endswith("/" + name) and "text" in f})
    ok(f"the versions in between: status {versions('status.json')}, guard {versions('guard.json')}, watcher {versions('watch.hb')}", min(map(versions, ("status.json", "guard.json", "watch.hb"))) >= 15)
    duties = {f["file"] for f in files if "/duty/" in f["file"] and "text" in f}
    ok(f"duties that are long answered and deleted {duties}", duties and any(not os.path.exists(f) for f in duties))
    wrote = {os.path.basename(f["file"]) for f in lines(one[0], "writes") if "watched" not in f}
    ok(f"the writes to the fan {wrote}", {"pwm1_enable", "cur_state", "current_value"} <= wrote)
    cpu, fan = lines(one[0], "cpu"), lines(one[0], "fan")
    ok(f"its own readings until the end {cpu[-1:]} {fan[-1:]}", len(cpu) > 15 and len(fan) > 15 and isinstance(cpu[-1]["temp_c"], float) and fan[-1]["rpm"] >= 4500 and fan[-1]["override"] == "Enabled" and min(cpu[-1]["at"], fan[-1]["at"]) * 1e6 > ends["prox-fan-watch"] - 4e6)
    facts = lines(one[0], "facts")
    ok(f"the machine at the start and at the end {[f['when'] for f in facts]}", [facts[0]["when"], facts[-1]["when"]] == ["start", "end"] and "/usr/local/sbin/prox-fan" in facts[0]["programs"] and facts[0]["files"]["/proc/sys/kernel/random/boot_id"] == get("boot_id"))
    power_on()
    ok("the next boot: a folder of its own, the first one stays", wait(curve, 150) and len(folders()) == 2 and folders()[0] == one[0])
    same = started()
    sh("systemctl", "kill", "--signal=KILL", unit + ".service")
    ok("its loss does not touch the curve, and it is back", not wait(lambda: not curve(), 15) and started() == same and len(folders()) == 3 and active(unit) and not inhibited())
    ok("a clean end of the curve while it goes on", sh("fan", "off").returncode == 0 and active(unit))
    ok("and `fan` changes its settings beside it", all(sh("fan", "always", x).returncode == 0 for x in ("off", "on")))
    ok("the shutdown after that is clean", shutdown() == 0 and not inhibited() and full())

    # the parts of it that no such boot shows
    d, folder = tempfile.mkdtemp(), tempfile.mkdtemp()
    rec.TREES, keep = (d,), rec.Keeper(folder)
    watch, f, line = rec.Watch(keep), d + "/x.jsonl", d + "/guard.json"
    for path, text in ((f, "1\n"), (line, "healthy")):
        with open(path, "w") as h:
            h.write(text)
    watch.look()
    watch.appended()
    with open(f, "a") as h:  # added after the last look, then rotated, and the new one is written at once
        h.write("2\n")
        h.flush()
        os.replace(f, f + ".1")
    with open(f, "w") as h:
        h.write("3\n")
    os.utime(line, (0, 0))
    watch.events()
    watch.appended()
    keep.start()
    keep.q.put(None)
    keep.join(10)
    with open(f"{folder}/{f.strip('/').replace('/', '-')}.tail") as h:
        ok("nothing is missing over a rotation", h.read() == "1\n2\n3\n" and keep.whole)
    ok("a record that its writer took back is one", any(x["file"] == line and x["changed"] == 0 and x["what"] == "touched" for x in lines(folder, "files")))
    free, rec.MIN_FREE = rec.MIN_FREE, 1 << 62
    keep = rec.Keeper(tempfile.mkdtemp())
    keep.write([("x.jsonl", b"x")])
    ok("a disk that is nearly full gets nothing more", keep.full and not os.listdir(keep.folder))
    rec.MIN_FREE = free
    keep.start()
    keep.q.put(None)
    keep.join(10)
    ok("and that counts to the end, with room again", not keep.is_alive() and not keep.whole and lines(keep.folder, "notes")[-1]["lost"] == 1)


if RECORD:
    record()
    print(f"{N} of {N} system checks passed", flush=True)
    os._exit(0)
# ---- boots and shutdowns
for n in (1, 2):
    power_on()
    ok(f"boot {n}: the curve runs by itself, watched", wait(curve, 150) and active("prox-fan-guard") and active("prox-fan-watch") and not inhibited() and os.path.exists(OPEN))
    ok("and holds", not wait(lambda: not curve(), 25))
    ok("the watcher has its reserve", rj("/run/prox-fan-watch/watch.hb").get("reserve") is True and pf.pid_alive(rj("/run/prox-fan-watch/reserve.json")["pid"]))
    ok("fan says so", "Watcher      on" in sh("fan").stdout)
    began, rc = time.monotonic() * 1e6, shutdown()
    at, finished = [int(show(u, "InactiveEnterTimestampMonotonic")) for u in UNITS], time.monotonic() * 1e6
    ok("the reserve has gone with it", wait(lambda: not pf.pid_alive(rj("/run/prox-fan-watch/reserve.json")["pid"]), 5))
    ok(f"shutdown {n}: clean, the controller first, then the guard, then the watcher: {rc} {at} {[show(u, 'Result') for u in UNITS]} {inhibited()}",
       rc == 0 and began < at[1] < at[2] < at[3] < finished and not inhibited() and not os.path.exists(OPEN) and full() and rj(OWNER)["state"] == "released" and all(show(u, "Result") == "success" for u in UNITS[1:]))

pf.write_json_atomic(OWNER, {"state": "held"})  # the power went while the curve ran
pf.write_json_atomic(OPEN, {"invocation": "X"})
jammed.set()
time.sleep(1)
PARAM = "sys/module/dell_smm_hwmon/parameters/fan_control"
for rel, mode in ((ENABLE, 0o200), (STATE, 0o644), (PARAM, 0o444)):  # and on this boot every command to the driver hangs, and so does its parameter
    os.rename(f"{ROOT}/{rel}", f"{ROOT}/{rel}.real")
    os.mkfifo(f"{ROOT}/{rel}")
    os.chmod(f"{ROOT}/{rel}", mode)
power_on("Disabled")
ok("after an abrupt end: the BIOS has the fan again although the driver hangs", wait(lambda: get(OVR) == "Enabled", 20) and wait(lambda: active("prox-fan-watch"), 60) and wait(full, 30))
ok("reviewed first", "manual control was never released" in inhibited() and "no confirmed end" in inhibited())
ok("no start, full speed, stock power", no_start(40) and not active("prox-fan-boot") and not active("prox-fan") and active("prox-fan-watch") and full() and fixture.limits(ROOT) == [65, 175])
for rel in (ENABLE, STATE, PARAM):
    os.rename(f"{ROOT}/{rel}.real", f"{ROOT}/{rel}")
jammed.clear()
clear()
ok("after the review `fan on` works", sh("fan", "on").returncode == 0 and curve())

was, t0 = rj("/run/prox-fan-watch/reserve.json")["pid"], time.monotonic()
os.kill(int(show("prox-fan-watch", "MainPID")), signal.SIGKILL)
ok("the watcher is killed: control ends", wait(lambda: not active("prox-fan"), 30) and time.monotonic() - t0 < 20)
ok("at full speed, inhibited, stock power", wait(full, 30) and inhibited() and fixture.limits(ROOT) == [65, 175])
ok("the watcher is back by itself, and nothing else", wait(lambda: active("prox-fan-watch"), 60) and not active("prox-fan"))
ok("with another reserve, the old one is done", wait(lambda: rj("/run/prox-fan-watch/watch.hb").get("reserve") is True and rj("/run/prox-fan-watch/reserve.json")["pid"] != was and not pf.pid_alive(was), 60))
ok("`fan on` refuses", sh("fan", "on").returncode == 1)
clear()


def refused(what, why):
    was = show("prox-fan-boot", "InvocationID")
    power_on()
    ok(f"{what}: the start at boot gives up", wait(lambda: show("prox-fan-boot", "ActiveState") == "failed" and show("prox-fan-boot", "InvocationID") != was, 90))
    ok(f"for that reason: {why}", why in said())
    ok("at full speed, no start of the controller, watched", full() and no_start(5) and active("prox-fan-watch") and rj(OWNER)["state"] == "released")
    clear()


def said():
    """By the start at boot, this one only."""
    return sh("journalctl", "--no-pager", "-o", "cat", "_SYSTEMD_INVOCATION_ID=" + show("prox-fan-boot", "InvocationID")).stdout


TEMP, AUTH, RUN_REC = "sys/class/hwmon/hwmon0/temp1_input", "/run/prox-fan/resume-auth", "/run/prox-fan/everyday-run.json"


def warmer():
    """As soon as `fan` has asked systemd for the controller, which reads the temperature itself."""
    while not os.path.exists(AUTH):
        time.sleep(0.002)
    swap(TEMP, "80000")


power_on()
threading.Thread(target=warmer, daemon=True).start()
ok("warm between the request and the controller's own reading: that refuses", wait(lambda: rj(RUN_REC).get("end") == pf.EXIT_REFUSED, 150) and rj(RUN_REC).get("warm") is True)
ok("for that alone, at full speed, not inhibited, and the start at boot goes on", wait(lambda: not active("prox-fan"), 30) and full() and get(OVR) == "Enabled" and not inhibited() and active("prox-fan-boot"))
swap(TEMP, "50000")
ok("cool again: its next try starts the curve", wait(curve, 150) and not inhibited())
ok("which stops cleanly", shutdown() == 0 and full() and not inhibited() and not os.path.exists(OPEN))

swap("sys/class/hwmon/hwmon0/temp1_input", "80000")
was = show("prox-fan-boot", "InvocationID")
power_on()
ok("too warm at boot: this start waits", wait(lambda: show("prox-fan-boot", "InvocationID") not in ("", was) and "not yet" in said(), 150) and active("prox-fan-boot") and not curve())
last = started()
r = sh("fan", "off")
ok(f"`fan off` ends that as well: {r.stdout} {r.stderr}", r.returncode == 0 and show("prox-fan-boot", "ActiveState") in ("inactive", "failed"))
swap("sys/class/hwmon/hwmon0/temp1_input", "50000")
ok("and nothing starts any more", no_start(70, last) and full() and not inhibited())

swap("sys/class/dmi/id/bios_version", "2.0")
refused("another BIOS", "calibration.json is not a passing calibration")
swap("sys/class/dmi/id/bios_version", "1.0")
swap("sys/module/dell_smm_hwmon/srcversion", "OTHER")
refused("another driver", "srcversion OTHER is not the qualified")
swap("sys/module/dell_smm_hwmon/srcversion", ident["srcversion"])
os.chmod(f"{ROOT}/{ENABLE}", 0o644)
os.remove(ROOT + "/sys/module/dell_smm_hwmon/parameters/fan_control")
refused("the stock driver", "driver capability is stock")
swap("sys/module/dell_smm_hwmon/parameters/fan_control", "2")
os.chmod(f"{ROOT}/{ENABLE}", 0o200)

power_on()
ok("everything as it was: the curve runs again", wait(curve, 150) and not inhibited())
stuck.set()
t0 = time.monotonic()
ok("no cooling any more: 30 W", wait(lambda: fixture.limits(ROOT) == [30, 30], 90))
ok(f"after {time.monotonic() - t0:.0f} s, inhibited", bool(inhibited()))
stuck.clear()
clear()

power_on(meanwhile=stuck.set)
owed = lambda: [d for d in map(rj, glob.glob("/run/prox-fan-watch/duty/*-full-start.json")) if d]
ok("no cooling at boot: full speed is owed, and the reserve holds that too", wait(lambda: owed() and any(f.endswith("-full-start.json") for f in rj("/run/prox-fan-watch/reserve.json").get("owed", [])), 60))
by, pid = owed()[0]["by"], int(show("prox-fan-watch", "MainPID"))
time.sleep(max(0, by - 1 - time.monotonic()))
os.kill(pid, signal.SIGSTOP)
capped = wait(lambda: fixture.limits(ROOT) == [30, 30], 8)
took = time.monotonic() - by
ok(f"the whole watcher stands still just before: 30 W by the reserve, {took:.1f} s after the deadline", capped and -0.5 <= took <= 4 and int(show("prox-fan-watch", "MainPID")) == pid and not active("prox-fan-guard"))
stuck.clear()
ok("a watcher is there again, at full speed", wait(lambda: int(show("prox-fan-watch", "MainPID")) not in (0, pid) and active("prox-fan-watch") and full(), 200))
clear()

power_on(meanwhile=stuck.set)
ok("no cooling at boot, and the watcher lives: 30 W", wait(lambda: fixture.limits(ROOT) == [30, 30], 90) and active("prox-fan-watch") and not active("prox-fan-guard"))
pid = show("prox-fan-watch", "MainPID")
ok("a review is wanted, by the watcher itself", wait(lambda: "watcher: cooling not verified in time: full start" in inhibited(), 10))
stuck.clear()
ok("cooling again: nothing is owed any more", wait(lambda: full() and rj("/run/prox-fan-watch/watch.hb").get("owed") == 0, 60) and show("prox-fan-watch", "MainPID") == pid)
power_on()
ok("the next boot has stock power and full speed, and no start before the review", wait(lambda: active("prox-fan-watch") and full(), 60) and no_start(40) and "full start" in inhibited() and fixture.limits(ROOT) == [65, 175])
clear()

power_on(meanwhile=lambda: (shutil.move(os.path.dirname(f"{ROOT}/{OVR}"), ROOT + "/ovr"), stuck.set()))  # nor does the BIOS hold it
ok("no firmware interface and a slow fan at boot: 30 W, no curve", wait(lambda: fixture.limits(ROOT) == [30, 30], 150) and bool(inhibited()) and not active("prox-fan"))
print(f"{N} of {N} system checks passed", flush=True)
os._exit(0)
