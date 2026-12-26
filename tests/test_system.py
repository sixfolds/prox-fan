#!/usr/bin/python3
"""CI only, as root on a throwaway machine: the installed programs and units, unchanged, under a real systemd, over boots and shutdowns. Only the
hardware is a stand-in: folders bound over /sys and /dev in every unit and for this script, with a fan that follows them. A boot is new ones of
/run/prox-fan and /run/prox-fan-watch and another boot id. Refuses to run on prox."""
import glob
import json
import os
import shutil
import signal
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
    os.execvp("unshare", ["unshare", "--mount", "--propagation", "private", sys.executable, os.path.abspath(__file__)])
ROOT = os.environ["FAKE_ROOT"]
sys.path.insert(0, REPO + "/session-r14")
import fixture  # noqa: E402

UNITS = ("prox-fan-boot", "prox-fan", "prox-fan-guard", "prox-fan-watch")
BOUND = {"sys/class": "/sys/class", "sys/module": "/sys/module", "sys/devices/system/cpu": "/sys/devices/system/cpu", "dev/cpu": "/dev/cpu", "boot_id": "/proc/sys/kernel/random/boot_id"}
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
    return sh("systemctl", "show", "-p", prop, "--value", unit).stdout.strip()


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
    return "\n".join(open(f).read() for f in sorted(glob.glob(INHIBIT + "*")))


def ok(what, cond):
    global N
    N += 1
    print(("ok   " if cond else "FAIL ") + what, flush=True)
    if not cond:
        print(f"inhibit: {inhibited()!r} fan {get(FAN)} run {rj('/run/prox-fan/everyday-run.json')} status {rj('/run/prox-fan/status.json')} guard {rj('/run/prox-fan/guard.json')} watcher {rj('/run/prox-fan-watch/watch.hb')}")
        for u in UNITS:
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


def shutdown():
    """What systemd does with these units when the machine goes down: all at once, in their order."""
    open(ROOT + "/stopping", "w").close()
    r = sh("systemctl", "stop", *(u + ".service" for u in UNITS))
    os.remove(ROOT + "/stopping")
    return r.returncode


def power_on(ovr="Enabled", meanwhile=lambda: None):
    """The next boot: /run is empty, the BIOS setting is `ovr`, the two enabled units start. `meanwhile`: what happened to the machine while it was off."""
    before = inhibited()
    for u in UNITS:
        sh("systemctl", "kill", "--signal=KILL", u + ".service")
    sh("systemctl", "stop", "--no-block", *(u + ".service" for u in UNITS))  # else the watcher comes back by itself
    ok("all units are gone", wait(gone, 200))
    if not before:
        for f in glob.glob(INHIBIT + "*"):  # what their stop hooks left: without power there are none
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
    sh("systemctl", "start", "--no-block", "prox-fan-watch.service", "prox-fan-boot.service")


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
os.makedirs(ROOT + "/bin")
with open(ROOT + "/bin/systemctl", "w") as f:
    f.write(f"#!/bin/sh\n[ \"$1\" = is-system-running ] && [ -e {ROOT}/stopping ] && echo stopping && exit 1\nexec /usr/bin/systemctl \"$@\"\n")
os.chmod(ROOT + "/bin/systemctl", 0o755)
for u in UNITS:
    os.makedirs(f"/etc/systemd/system/{u}.service.d", exist_ok=True)
    with open(f"/etc/systemd/system/{u}.service.d/fake.conf", "w") as f:
        f.write(f"[Service]\nEnvironment=PATH={ROOT}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n" + "".join(f"BindPaths={ROOT}/{a}:{b}\n" for a, b in BOUND.items()))
subprocess.run(["systemctl", "daemon-reload"], check=True)
r = sh("systemd-analyze", "verify", "--man=no", *(f"/etc/systemd/system/{u}.service" for u in UNITS))
ok(f"the units are valid {r.stderr[-300:]}", r.returncode == 0)
sys.path.insert(0, "/usr/local/lib/prox-fan/session-r14")
import protect as pr  # noqa: E402  the installed copy

time.sleep(1)
with open("/usr/local/lib/prox-fan/session-r11/fixtures/T2b-rapl-pre-write.json", "w") as f:  # the stock record of this machine
    json.dump(pr.rapl(), f)
pf = pr.pf
ident = pf.identity(pf.Hw())
levels = [[1, 1188], [2, 4017]]
pf.write_json_atomic(pf.PROBE, dict(ident, ok=True, handback_ok=True, run="P", ec_auto_rpm=1910))
pf.write_json_atomic(pf.CALIB, dict(ident, ok=True, handback_ok=True, levels=levels, ec_auto_rpm=1910, probe_run="P"))
pf.write_json_atomic("/etc/prox-fan.json", {"levels": levels, "ec_auto_rpm": 1910, "qualified_kernel": ident["kernel"], "qualified_srcversion": ident["srcversion"], "qualified_fan_control": 2})
for a in (("fan", "always", "on"), ("prox-fan", "carry"), ("prox-fan", "returns", "begin")):
    r = sh(*a)
    ok(f"{' '.join(a)}: {(r.stdout + r.stderr)[-200:]}", r.returncode == 0)

# ---- boots and shutdowns
for n in (1, 2):
    power_on()
    ok(f"boot {n}: the curve runs by itself, watched", wait(curve, 150) and active("prox-fan-guard") and active("prox-fan-watch") and not inhibited() and os.path.exists(OPEN))
    ok("and holds", not wait(lambda: not curve(), 25))
    ok("the watcher has its reserve", rj("/run/prox-fan-watch/watch.hb").get("reserve") is True and pf.pid_alive(rj("/run/prox-fan-watch/reserve.json")["pid"]))
    ok("fan says so", "Watcher      on" in sh("fan").stdout)
    rc = shutdown()
    at = [int(show(u, "InactiveEnterTimestampMonotonic")) for u in UNITS]
    ok("the reserve has gone with it", wait(lambda: not pf.pid_alive(rj("/run/prox-fan-watch/reserve.json")["pid"]), 5))
    ok(f"shutdown {n}: clean, the controller first, then the guard, then the watcher: {rc} {at} {[show(u, 'Result') for u in UNITS]} {inhibited()}",
       rc == 0 and at[1] <= at[2] <= at[3] and not inhibited() and not os.path.exists(OPEN) and full() and rj(OWNER)["state"] == "released" and all(show(u, "Result") == "success" for u in UNITS[1:]))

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
ok("no curve, full speed, stock power", not wait(curve, 40) and not active("prox-fan-boot") and not active("prox-fan") and active("prox-fan-watch") and full() and fixture.limits(ROOT) == [65, 175])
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


def refused(what):
    power_on()
    ok(f"{what}: the start at boot gives up", wait(lambda: show("prox-fan-boot", "ActiveState") == "failed", 90))
    ok("at full speed, without control, watched", full() and not active("prox-fan") and active("prox-fan-watch") and rj(OWNER)["state"] == "released")
    clear()


swap("sys/class/hwmon/hwmon0/temp1_input", "80000")
power_on()
said = lambda: sh("journalctl", "--no-pager", "-o", "cat", "-n", "40", "-u", "prox-fan-boot").stdout.rpartition("Starting ")[2]
ok("too warm at boot: it waits", wait(lambda: "not yet" in said(), 150) and not curve())
r = sh("fan", "off")
ok(f"`fan off` ends that as well: {r.stdout} {r.stderr}", r.returncode == 0 and show("prox-fan-boot", "ActiveState") in ("inactive", "failed"))
swap("sys/class/hwmon/hwmon0/temp1_input", "50000")
ok("and nothing starts any more", not wait(curve, 70) and full() and not inhibited())

swap("sys/class/dmi/id/bios_version", "2.0")
refused("another BIOS")
swap("sys/class/dmi/id/bios_version", "1.0")
swap("sys/module/dell_smm_hwmon/srcversion", "OTHER")
refused("another driver")
swap("sys/module/dell_smm_hwmon/srcversion", ident["srcversion"])
os.chmod(f"{ROOT}/{ENABLE}", 0o644)
os.remove(ROOT + "/sys/module/dell_smm_hwmon/parameters/fan_control")
refused("the stock driver")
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

power_on(meanwhile=lambda: (shutil.move(os.path.dirname(f"{ROOT}/{OVR}"), ROOT + "/ovr"), stuck.set()))  # nor does the BIOS hold it
ok("no firmware interface and a slow fan at boot: 30 W, no curve", wait(lambda: fixture.limits(ROOT) == [30, 30], 150) and bool(inhibited()) and not active("prox-fan"))
print(f"{N} of {N} system checks passed", flush=True)
os._exit(0)
