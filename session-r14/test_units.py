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
from unittest import mock

if os.environ.get("CI") != "true" or os.geteuid() != 0 or os.path.exists("/etc/pve") or os.path.exists("/usr/local/sbin/prox-fan"):
    sys.exit("only in CI, as root")
ROOT = tempfile.mkdtemp(prefix="s14-")
open(ROOT + "/.s14-fixture", "w").close()
os.mkdir(ROOT + "/run")
subprocess.run(["mount", "-t", "tmpfs", "none", ROOT + "/run"], check=True)  # another filesystem than the evidence, as on the machine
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
        os.system(f"tail -n 8 {steps.E}/step-*.log; journalctl -b --no-pager -u s14-step | tail -n 20")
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


def do(*a, code=0):
    """A step as the operator runs it, with its order and its verdict."""
    ok(f"step {' '.join(a)}", steps.step(list(a)) == code)


def passed(name):
    d = f"{steps.E}/{len([x for x in os.listdir(steps.E) if x[:3].isdigit()]) + 1:03d}-{name}"
    os.mkdir(d)
    pr.pf.write_json_atomic(d + "/verdict.json", {"verdict": "PASS"})
    return d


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
    steps.wait(lambda: all(steps.show(f"s14-{u}.service", "ActiveState")["ActiveState"] in ("failed", "inactive") for u in ("keeper", "watch")), 200)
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
steps.D = steps.E + "/tests"
os.makedirs(steps.D)
os.mkdir(steps.E + "/state")
pr.pf.write_sync(pr.RUN + "/evidence", steps.E)
pr.pf.write_json_atomic(steps.E + "/state/control.json", {"controller": None})  # as `enter` begins them
pr.pf.write_json_atomic(steps.E + "/state/yields.json", {"list": []})
pr.pf.write_json_atomic(pr.pf.OWNER, {"state": "released"})
with open("/etc/systemd/system/prox-fan.service", "w") as f:  # a curve that only exists
    f.write("[Service]\nExecStart=/bin/sleep 1000\n[Install]\nWantedBy=multi-user.target\n")
with open("/etc/systemd/system/prox-fan-load@.service", "w") as f:
    f.write("[Service]\nExecStart=/bin/sleep 1000\n")
subprocess.run(["systemctl", "daemon-reload"], check=True)
for f in ("qm", "pct"):
    with open(f"/usr/local/bin/{f}", "w") as out:
        out.write("#!/bin/sh\necho none\n")
    os.chmod(f"/usr/local/bin/{f}", 0o755)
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
passed("enter")
rest = passed("baseline")
for what in ("watch", "keeper"):
    do("prove", what)
    ok("stock power kept", fixture.limits(ROOT) == [65, 175])
    do("review")
    ok(f"a new {what}, nothing inhibited", not os.path.exists(pr.pf.INHIBIT))
do("prove", "retire")


def cut():
    time.sleep(3)
    os.killpg(link.pid, signal.SIGKILL)
    time.sleep(40)
    globals()["link"] = attended()


threading.Thread(target=cut, daemon=True).start()
do("prove", "link")
do("capdemo")
ok("30 W by the units themselves", fixture.limits(ROOT) == [30, 30])
for i, limits in ((1, [30, 175]), (0, [65, 175])):  # after either write
    open(f"{pr.RUN}/hold-{i}", "w").close()
    side = subprocess.Popen([sys.executable, pr.HERE + "/steps.py", "run", "restore"])
    held = steps.wait(lambda: os.path.exists(f"{pr.RUN}/held-{i}"), 60, 0.05)
    phase, mode = pr.rj(steps.PHASE()) or {}, pr.power_mode()
    ok(f"a restoration held after a write: {limits} W", held and fixture.limits(ROOT) == limits)
    ok("with its record and its token", phase.get("session") == steps.E and phase.get("invocation") == steps.show("s14-step.service", "InvocationID")["InvocationID"]
       and mode[0] == "moving" and all(pr.rj(f"{pr.RUN}/{x}.hb")["moving"] == mode[2] for x in steps.PROTECTORS))
    subprocess.run(["systemctl", "kill", "--signal=KILL", "--kill-whom=main", "s14-step"], check=True)
    t0 = time.monotonic()
    back = steps.wait(lambda: fixture.limits(ROOT) == [30, 30], 15, 0.1)
    ok(f"killed there, it is undone by the stop hook in {time.monotonic() - t0:.1f} s", back and time.monotonic() - t0 < 5)
    ok("and is a STOP", side.wait(60) == 1 and steps.history()[-1][:2] == ("restore", "STOP") and not os.path.exists(steps.PHASE()) and pr.power_mode()[0] == "capped")
    shutil.rmtree(steps.history()[-1][2])  # as if it had not been tried
    os.remove(f"{pr.RUN}/hold-{i}")
    steps.wait(lambda: not pr.duties() and not any(pr.rj(f"{pr.RUN}/{x}.hb")["owed"] for x in steps.PROTECTORS), 20)
    time.sleep(4)
    pr.pf.write_json_atomic(steps.E + "/state/demo.json", steps.Raise.emergency())  # nor the caps put back again: else 8 minutes at 30 W come first
do("restore")
ok("stock power back", fixture.limits(ROOT) == [65, 175] and not os.path.exists(steps.PHASE()))
steps.D = steps.E + "/tests"
time.sleep(5)
steps.sound(False)

os.killpg(link.pid, signal.SIGKILL)
steps.wait(lambda: steps.state()["unwell"] == "attendance lost", 40)
subprocess.run(["systemctl", "start", "prox-fan-load@4", "prox-fan"], check=True)
t0 = time.monotonic()
steps.wait(lambda: all(steps.show(u, "ActiveState")["ActiveState"] in ("failed", "inactive") for u in ("prox-fan.service", "prox-fan-load@4.service")), 30, 0.2)
ok(f"no attendance: curve and load stopped after {time.monotonic() - t0:.1f} s", time.monotonic() - t0 < 8)
steps.wait(lambda: not pr.duties(), 20)
ok("a stop is no trip", os.path.exists(pr.RUN + "/stopped") and not os.path.exists(pr.RUN + "/tripped") and not os.path.exists(pr.pf.INHIBIT))
subprocess.run(["systemctl", "reset-failed", "prox-fan-load@4"])
link = attended()
steps.wait(lambda: steps.state()["unwell"] is None, 30)
do("review")
steps.D = steps.E + "/tests"

pr.pf.set_inhibit("a")
steps.expect("x", ["a"])
rename = os.rename


def and_another(a, b):
    rename(a, b)
    subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {pr.HERE!r}); import protect; protect.pf.set_inhibit('late')"], check=True)


with mock.patch.object(steps.os, "rename", and_another):
    try:
        steps.review([])
        ok("the later reason stopped the review", False)
    except steps.Stop:
        ok("a reason that comes during a review stays in force, and those it had taken are back", steps.reasons() == ["late", "a"] and os.path.exists(pr.pf.INHIBIT) and pr.pf.inhibits() == [pr.pf.INHIBIT])
steps.reinstate(steps.D)
ok("putting them back twice changes nothing", steps.reasons() == ["late", "a"] and not os.path.exists(pr.pf.INHIBIT + steps.CLAIMED) and os.path.exists(steps.D + "/inhibit"))
for f in (pr.pf.INHIBIT, pr.RUN + "/expected.json", steps.D + "/inhibit"):
    os.remove(f)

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
steps.WATCHER = "keeper"
ok("the keeper alone does the watching", steps.wait(steps.fresh, 20) and not steps.established())
for n in (1, 2):  # a second loss after a recovery is answered again
    fan(on=False)
    steps.wait(lambda: open(steps.E + "/keeper.log").read().count("TRIP full-lost") == n and pr.override() is True, 30, 0.2)
    ok(f"loss {n} seen and answered by the keeper alone", open(steps.E + "/keeper.log").read().count("TRIP full-lost") == n and pr.override() is True)
    steps.aborts_done()
    steps.wait(lambda: steps.state()["full_since"] and not pr.duties(), 30)
steps.WATCHER = "watcher"
fresh("after the keeper's own watch")

shutil.rmtree(rest)  # so that a long step is due
side = subprocess.Popen([sys.executable, pr.HERE + "/steps.py", "run", "baseline"])
time.sleep(15)
subprocess.run(["systemctl", "kill", "--signal=KILL", "--kill-whom=main", "s14-step"], check=True)
ok("a killed step is a STOP", side.wait(60) == 1 and steps.history()[-1][:2] == ("baseline", "STOP"))
ok("after which only the way out is left", steps.missing(["baseline"]) and steps.missing(["on"]) and not steps.missing(["abandon"]))
steps.D = steps.E + "/tests"
with mock.patch.object(steps, "observe", lambda: ""), mock.patch.object(pr, "inhibited", mock.Mock(side_effect=[pr.inhibited(), "another"])):  # the watcher goes; the keeper sees another inhibit
    try:
        steps.finish("abandon")
    except steps.Stop:
        pass
ok("not as it was when it was asked: the keeper refuses and watches on", steps.WATCHER == "keeper" and steps.beating("keeper")["active"] and steps.wait(steps.fresh, 20) and not steps.established())
steps.WATCHER = "watcher"
do("abandon")
time.sleep(8)
ok("retired at the end without a trace", not os.path.exists(pr.pf.INHIBIT) and not os.path.exists(pr.RUN + "/tripped") and pr.rj(steps.E + "/session.json")["overall"] == "ABANDONED")
os.killpg(link.pid, signal.SIGKILL)
print(f"{N} of {N} unit checks passed", flush=True)
os._exit(0)
