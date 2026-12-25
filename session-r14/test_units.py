#!/usr/bin/python3
"""CI only, as root on a throwaway machine: the real s14-watch and s14-keeper units, their watchdogs and stop hooks and the steps that prove
them, under a real systemd, with the hardware replaced by fixture.py and `prox-fan abort` by a stand-in. Refuses to run on prox."""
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

if os.environ.get("CI") != "true" or os.geteuid() != 0 or os.path.exists("/etc/pve") or os.path.exists("/usr/local/sbin/prox-fan"):
    sys.exit("only in CI, as root")
ROOT = tempfile.mkdtemp(prefix="s14-")
open(ROOT + "/.s14-fixture", "w").close()
os.environ["S14_ROOT"] = ROOT
import fixture
import protect as pr
import steps

N = 0


def ok(what, cond):
    global N
    N += 1
    print(("ok   " if cond else "FAIL ") + what, flush=True)
    if not cond:
        for f in ("watch.log", "keeper.log"):
            os.system(f"tail -n 25 {steps.E}/{f} | cut -c1-600")
        os.system("systemctl status s14-watch s14-keeper --no-pager; journalctl -b --no-pager -u s14-watch -u s14-keeper | tail -n 30")
        os.killpg(link.pid, signal.SIGKILL)
        os._exit(1)


def fan(rpm=None, on=None):
    if rpm is not None:
        fixture.put(ROOT, "sys/class/hwmon/hwmon1/fan1_input", rpm)
    if on is not None:
        fixture.put(ROOT, "sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value", "Enabled" if on else "Disabled")


def msr():
    fd = os.open(ROOT + "/dev/cpu/0/msr", os.O_RDWR | os.O_CREAT)
    for reg, v in ((0x606, 0xA0E03), (0x1B2, 0x2000003)):
        os.pwrite(fd, v.to_bytes(8, "little"), reg)
    while True:
        try:
            os.pwrite(fd, fixture.register(ROOT).to_bytes(8, "little"), 0x610)
        except ValueError:
            pass  # a limit file between truncation and write
        time.sleep(0.05)


def guest():
    s = socket.socket(socket.AF_UNIX)
    os.makedirs(ROOT + "/run/qemu-server")
    s.bind(ROOT + "/run/qemu-server/100.qga")
    s.listen(5)
    while True:
        c, _ = s.accept()
        c.sendall(json.dumps({"return": json.loads(c.recv(4096))["arguments"]["id"]}).encode() + b"\n")
        c.close()


def attended():
    return subprocess.Popen(["bash", "-c", f"while sleep 2; do echo; done | /usr/bin/python3 {pr.HERE}/protect.py attend"], start_new_session=True)


def fresh(name):
    """A new pair of units after a loss that was the point of the test."""
    steps.aborts_done()
    fan(5600, True)  # so that the stop hooks need not wait out their whole time
    for f in ("tripped", "expected.json"):
        pr.pf.remove(f"{pr.RUN}/{f}")
    pr.pf.remove(pr.pf.INHIBIT)
    for u in ("keeper", "watch"):
        if steps.show(f"s14-{u}.service", "ActiveState")["ActiveState"] == "active":
            os.kill(int(steps.show(f"s14-{u}.service", "MainPID")["MainPID"]), signal.SIGKILL)
    steps.wait(lambda: all(steps.show(f"s14-{u}.service", "ActiveState")["ActiveState"] == "failed" for u in ("keeper", "watch")), 200)
    steps.aborts_done()
    shutil.rmtree(pr.RUN + "/duty")
    os.mkdir(pr.RUN + "/duty")
    for f in ("tripped", "power.json", "watch.hb"):  # a dead watcher's last beat would rightly trip a new keeper
        pr.pf.remove(f"{pr.RUN}/{f}")
    pr.pf.remove(pr.pf.INHIBIT)
    for i, w in ((0, 65), (1, 175)):
        fixture.put(ROOT, os.path.relpath(fixture.limit_file(ROOT, i), ROOT), w * fixture.W)
    time.sleep(0.2)
    steps.start_unit("keeper")
    steps.start_unit("watch")
    steps.established()
    steps.sound(False)
    ok(f"{name}: a new pair runs", True)


def pid(u):
    return int(steps.show(f"s14-{u}.service", "MainPID")["MainPID"])


fixture.build(ROOT)
os.makedirs(ROOT + "/usr/local/sbin")
with open(pr.PROX_FAN, "w") as f:  # what the real one does as far as these tests look: the reason, then the override
    f.write(f"""#!/usr/bin/python3
import os, sys, time
sys.path.insert(0, {pr.HERE!r})
import protect as pr
assert sys.argv[1] == "abort"
pr.pf.set_inhibit("abort: " + sys.argv[2])
time.sleep(2)
if not os.path.exists({ROOT!r} + "/broken"):
    open({ROOT!r} + "/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value", "w").write("Enabled")
""")
os.chmod(pr.PROX_FAN, 0o755)
threading.Thread(target=msr, daemon=True).start()
threading.Thread(target=guest, daemon=True).start()
time.sleep(0.5)
os.makedirs(pr.FIXTURES)
with open(pr.FIXTURES + "/T2b-rapl-pre-write.json", "w") as f:
    json.dump(pr.rapl(), f)
shutil.copy(os.path.join(pr.HERE, "..", "session-r11", "fixtures", "T9-1b2.txt"), pr.FIXTURES)
steps.E = ROOT + "/evidence"
os.mkdir(steps.E)
link = attended()


def failed(kind, e, tb):  # nothing of this may outlive the script: CI would wait for it
    sys.__excepthook__(kind, e, tb)
    try:
        ok("no exception", False)
    finally:
        os.killpg(link.pid, signal.SIGKILL)
        os._exit(1)


sys.excepthook = failed
time.sleep(3)

steps.start_unit("keeper")
steps.start_unit("watch")
steps.established()
steps.sound(False)
ok("both units run, fed watchdogs, full speed established", True)
for what in ("watch", "keeper"):
    print(steps.prove([what]))
    ok(f"prove {what}, stock power kept", fixture.limits(ROOT) == [65, 175])
    print(steps.review([]))
    ok(f"review and a new {what}", not os.path.exists(pr.pf.INHIBIT))
print(steps.prove(["retire"]))
ok("prove retire", True)


def cut():
    time.sleep(3)
    os.killpg(link.pid, signal.SIGKILL)
    time.sleep(40)
    globals()["link"] = attended()


threading.Thread(target=cut, daemon=True).start()
print(steps.prove(["link"]))
ok("prove link", True)
print(steps.capdemo([]))
ok("capdemo by the units themselves", fixture.limits(ROOT) == [30, 30])
print(steps.restore([]))
ok("restore", fixture.limits(ROOT) == [65, 175])
time.sleep(5)
steps.sound(False)

fixture.put(ROOT, "sys/class/hwmon/hwmon0/temp1_input", 97000)
time.sleep(40)
steps.sound(False)
ok("heat at full speed: no trip, no cap", fixture.limits(ROOT) == [65, 175])
fixture.put(ROOT, "sys/class/hwmon/hwmon0/temp1_input", 50000)

t0 = time.monotonic()
fan(3000)  # and no abort can help
steps.wait(lambda: fixture.limits(ROOT) == [30, 30], 60, 0.2)
took = time.monotonic() - t0
ok(f"cooling lost and not back: caps {took:.1f} s after its start", 28 <= took <= 34)
ok("inhibited and tripped", any("full speed lost" in r for r in steps.reasons()) and os.path.exists(pr.RUN + "/tripped"))
fresh("after the caps")

fan(on=False)
steps.wait(lambda: any(r.startswith("abort: ") for r in steps.reasons()), 20, 0.2)
steps.wait(lambda: not pr.duties(), 20)
ok("override lost, brought back by the abort: no caps", fixture.limits(ROOT) == [65, 175] and pr.override() is True and not pr.duties())
fresh("after the override")

open(ROOT + "/broken", "w").close()
t0 = time.monotonic()
os.kill(pid("watch"), signal.SIGKILL)
os.kill(pid("keeper"), signal.SIGKILL)
fan(on=False)
steps.wait(lambda: fixture.limits(ROOT) == [30, 30], 80, 0.2)
took = time.monotonic() - t0
ok(f"both killed, cooling lost: their stop hooks cap after {took:.1f} s", 24 <= took <= 40)
os.remove(ROOT + "/broken")
fresh("after both were killed")

os.kill(pid("watch"), signal.SIGSTOP)
os.kill(pid("keeper"), signal.SIGSTOP)
steps.wait(lambda: any("watch stop hook" in r for r in steps.reasons()) and any("keeper stop hook" in r for r in steps.reasons()), 40, 0.2)
ok("both hung: both watchdogs and stop hooks", len([r for r in steps.reasons() if "watchdog" in r]) >= 2)
fresh("after both hung")

steps.retire("watch")
steps.retire("keeper")
time.sleep(8)
ok("retired at the end without a trace", not os.path.exists(pr.pf.INHIBIT) and not os.path.exists(pr.RUN + "/tripped"))
os.killpg(link.pid, signal.SIGKILL)
print(f"{N} of {N} unit checks passed", flush=True)
os._exit(0)
