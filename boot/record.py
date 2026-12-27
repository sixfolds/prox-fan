#!/usr/bin/python3
"""Keeps on the disk what a restart would lose: the versions of the records of prox-fan, its cycles, when somebody wrote to the fan or the power limits, and
readings of its own, from before the watcher starts until after it has ended. It only reads; its unit gives it no way to write to /sys or anywhere else.

A folder per start in OUT:
  files.jsonl    each version of a file in TREES that was still there when it was read, with its text; also when one was renamed or deleted
  *.tail         what was appended to each .jsonl file in TREES, byte for byte
  writes.jsonl   that somebody wrote to the fan's mode, state or override or to a power limit: not who or what, and several at once may be one line
  cpu.jsonl, fan.jsonl   readings every 2 s, apart, for a driver that hangs may hold up only its own
  facts.jsonl    the machine, the programs and the units: at the start, two minutes later, at the end
  notes.jsonl    what is missing from the above, as far as it is known; the watcher's reserve and when it ended; at the very end what was lost, if all else is on the disk
"at" is the monotonic clock of the machine, as in the records themselves."""
import ctypes
import glob
import hashlib
import json
import os
import queue
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

OUT = os.environ.get("STATE_DIRECTORY", "/var/lib/fan-boot-record")
TREES = ("/run/prox-fan", "/run/prox-fan-watch", "/run/s14", "/var/lib/prox-fan")
UNITS = ["fan-boot-record.service", *(f"prox-fan{u}.service" for u in ("-watch", "-guard", "", "-boot"))]
NEEDED = ("/pwm1_enable", "/cur_state", "/FanCtrlOvrd/current_value", "/intel-rapl:0/constraint_0_power_limit_uw", "/intel-rapl:0/constraint_1_power_limit_uw")
PROGRAMS = ("/usr/local/sbin/fan", "/usr/local/sbin/prox-fan", "/usr/local/lib/prox-fan/**", "/usr/local/lib/fan-boot-record/*", "/etc/systemd/system/prox-fan*", "/etc/systemd/system/fan-boot-record.service", "/etc/prox-fan.json")
MODIFY, ATTRIB, CLOSED, MOVED_FROM, MOVED_TO, CREATE, DELETE, OVERFLOW, IGNORED, ISDIR = 0x2, 0x4, 0x8, 0x40, 0x80, 0x100, 0x200, 0x4000, 0x8000, 0x40000000
MIN_FREE, LARGE, EVERY_S = 2_000_000_000, 1 << 20, 2
clock = time.monotonic
stop = threading.Event()


def rd(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read().strip()


def attempt(fn):
    try:
        return fn()
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as e:
        return f"? {e!r}"


class Keeper(threading.Thread):
    """The only one that writes. A slow disk holds up it alone; what waits for it is on the disk at most a second after it answers."""

    def __init__(self, folder):
        super().__init__(daemon=True)
        self.folder, self.q, self.files, self.full, self.lost, self.whole = folder, queue.SimpleQueue(), {}, False, 0, False

    def line(self, name, **kw):
        self.q.put((name + ".jsonl", (json.dumps(dict({"at": clock(), "wall": time.time()}, **kw)) + "\n").encode()))

    def lack(self, what):
        print(what, flush=True)  # the journal has it too
        self.line("notes", lack=what)

    def write(self, batch):
        full = shutil.disk_usage(self.folder).free < MIN_FREE
        if full != self.full:
            self.full = full
            print("the disk is nearly full: nothing is kept" if full else "there is room again", flush=True)
        if full:
            self.lost += len(batch)
            return
        new = False
        for name, data in batch:
            if name not in self.files:
                self.files[name], new = open(f"{self.folder}/{name}", "ab", buffering=0), True
            if isinstance(data, bytes):
                while data:
                    data = data[self.files[name].write(data):]
            else:  # a large file that was open already
                with data:
                    shutil.copyfileobj(data, self.files[name], 1 << 20)
        for name in {n for n, _ in batch}:
            os.fsync(self.files[name].fileno())
        if new:
            sync_folder(self.folder)

    def run(self):
        """Any entry that is not surely on the disk counts as lost for good; `whole` only if there was none and the last line says so on the disk."""
        last = False
        while not last:
            batch = [self.q.get()]
            while not self.q.empty():
                batch.append(self.q.get())
            last = None in batch
            batch = [b for b in batch if b]
            try:
                self.write(batch)
                if last:
                    self.write([("notes.jsonl", (json.dumps({"at": clock(), "wall": time.time(), "end": True, "lost": self.lost}) + "\n").encode())])
            except Exception as e:
                self.lost += max(1, len(batch))
                print(f"{len(batch)} entries are not kept, or not surely: {e!r}", flush=True)
            if not last:
                stop.wait(1)
        self.whole = self.lost == 0


def sync_folder(path):
    fd = os.open(path, os.O_RDONLY)
    os.fsync(fd)
    os.close(fd)


def commands():
    """The files of the fan's mode, state and override, and of the power limits, as far as they are there yet."""
    fans = [os.path.dirname(f) + "/cur_state" for f in glob.glob("/sys/class/thermal/cooling_device*/type") if attempt(lambda: rd(f)).startswith("dell-smm")]
    return [*glob.glob("/sys/class/hwmon/hwmon*/pwm1_enable"), *fans, "/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value",
            *glob.glob("/sys/class/powercap/intel-rapl*/constraint_*_power_limit_uw")]


class Watch:
    """inotify on TREES and on the commands. Several writes of one file at once may be one line."""

    def __init__(self, keep):
        self.keep, self.libc, self.names, self.last, self.tails, self.reserves = keep, ctypes.CDLL(None, use_errno=True), {}, {}, {}, {}
        self.fd = self.libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "no inotify")

    def add(self, path, mask):
        wd = self.libc.inotify_add_watch(self.fd, path.encode(), mask)
        if wd > 0:
            self.names[wd] = path
        return wd > 0

    def look(self):
        """Watches what has appeared since."""
        known = set(self.names.values())
        if "/run" not in known:  # for the first record in a folder that is made there
            self.add("/run", CREATE | MOVED_TO)
        for d in TREES:
            if d not in known and os.path.isdir(d):
                self.tree(d)
        for f in commands():
            if f not in known and os.path.exists(f):
                if not self.add(f, MODIFY):
                    self.keep.lack(f"writes to {f} are not seen")
                    continue
                st = os.stat(f)
                self.keep.line("writes", file=f, watched=True, dev=st.st_dev, ino=st.st_ino)

    def needed(self):
        """By now each of these should be watched."""
        for end in NEEDED:
            if not any(p.endswith(end) for p in self.names.values()):
                self.keep.lack(f"no {end} is watched")

    def tree(self, d):
        """Watched first, read after: a file that comes meanwhile may be there twice."""
        if not self.add(d, CLOSED | ATTRIB | MOVED_FROM | MOVED_TO | CREATE | DELETE):
            return self.keep.lack(f"{d} is not watched")
        try:
            found = sorted(os.listdir(d))
        except OSError:  # gone again: that comes as a change
            return
        for name in found:
            path = f"{d}/{name}"
            self.tree(path) if os.path.isdir(path) and not os.path.islink(path) else self.file(path, "there")

    def file(self, path, what):
        if path.endswith((".tmp", ".new")):  # renamed or linked at once to what is kept
            return
        rec = {"file": path, "what": what}
        try:
            if not stat.S_ISREG(os.stat(path).st_mode):
                return
            if path.endswith(".jsonl"):
                self.tails.setdefault(path, None)
                return
            f = open(path, "rb")
            st = os.fstat(f.fileno())  # of what is read, not of what is there by then
            rec["changed"] = st.st_mtime  # 0: its writer took it back
            if st.st_size > LARGE and what == "there":  # later ones are the rotated cycles, which are in the tail
                rec["size"] = st.st_size
                self.keep.q.put((path.strip("/").replace("/", "-"), f))
            else:
                with f:
                    if st.st_size > LARGE:
                        rec["size"] = st.st_size
                    else:
                        text = f.read().decode(errors="replace").strip()
                        rec.update({"same": True} if self.last.get(path) == text else {"text": text})
                        self.last[path] = text
                        if path.endswith("/reserve.json"):
                            self.reserve(text)
        except FileNotFoundError:
            rec["gone"] = True  # before it could be read
        except OSError as e:
            rec["error"] = repr(e)
        self.keep.line("files", **rec)

    def reserve(self, text):
        """The watcher's reserve outlives the end of its unit: its own end is looked for."""
        try:
            pid = json.loads(text)["pid"]
            if pid not in self.reserves:
                self.reserves[pid] = os.pidfd_open(pid)
                self.keep.line("notes", reserve=pid, started=rd(f"/proc/{pid}/stat").rpartition(")")[2].split()[19])
        except (OSError, ValueError, KeyError, TypeError, IndexError) as e:
            self.keep.line("notes", reserve=text, error=repr(e))

    def ended(self, most=0):
        """Each reserve that has ended, once; waits up to `most` s for the others."""
        end = clock() + most
        while True:
            for pid, fd in list(self.reserves.items()):
                if fd is not None and select.select([fd], [], [], 0)[0]:
                    os.close(fd)
                    self.reserves[pid] = None
                    self.keep.line("notes", reserve=pid, ended=True)
            left = [pid for pid, fd in self.reserves.items() if fd is not None]
            if not left or clock() >= end:
                return left
            time.sleep(0.1)

    def events(self):
        while True:
            try:
                data = os.read(self.fd, 1 << 16)
            except BlockingIOError:
                return
            i = 0
            while i < len(data):
                wd, mask, _, n = struct.unpack_from("iIII", data, i)
                name, i = data[i + 16:i + 16 + n].rstrip(b"\0").decode(errors="replace"), i + 16 + n
                self.event(wd, mask, name)

    def event(self, wd, mask, name):
        if mask & OVERFLOW:
            self.keep.lack("too many changes at once: some are missing; all files are read again")
            self.names = {w: p for w, p in self.names.items() if not p.startswith(TREES)}
            return
        path = self.names.get(wd)
        if path is None:
            return
        if path == "/run":
            if f"/run/{name}" in TREES and f"/run/{name}" not in self.names.values():
                self.tree(f"/run/{name}")
            return
        if mask & IGNORED:  # it is gone; look() finds the next one of the same name
            del self.names[wd]
            if not path.startswith(TREES):
                self.keep.lack(f"{path} is gone, or another one: writes in between are not seen")
        elif mask & MODIFY:
            self.keep.line("writes", file=path)
        elif mask & ISDIR:
            if mask & (CREATE | MOVED_TO):
                self.tree(f"{path}/{name}")
        elif mask & (DELETE | MOVED_FROM):
            if not name.endswith((".tmp", ".new")):
                self.last.pop(f"{path}/{name}", None)
                self.keep.line("files", file=f"{path}/{name}", what="deleted" if mask & DELETE else "renamed")
        elif name:
            self.file(f"{path}/{name}", "written" if mask & CLOSED else "touched" if mask & ATTRIB else "came")

    def appended(self):
        """What was added to the .jsonl files; a rotated one is read to its end first."""
        for path, f in self.tails.items():
            name = path.strip("/").replace("/", "-") + ".tail"
            try:
                if f is not None and (not os.path.exists(path) or os.stat(path).st_ino != os.fstat(f.fileno()).st_ino):
                    self.keep.q.put((name, f.read()))
                    f.close()
                    f = self.tails[path] = None
                if f is None and os.path.exists(path):
                    f = self.tails[path] = open(path, "rb")
                data = f.read() if f is not None else b""
                if data:
                    self.keep.q.put((name, data))
            except OSError as e:
                self.keep.lack(f"{path}: {e!r}")


def hwmon(name, item):
    return next((f"{os.path.dirname(p)}/{item}" for p in glob.glob("/sys/class/hwmon/hwmon*/name") if attempt(lambda: rd(p)) == name), f"/no {name}")


def cpu():
    label = next((f for f in glob.glob(hwmon("coretemp", "temp*_label")) if attempt(lambda: rd(f)) == "Package id 0"), "/no package_label")
    throttle = {f.split("/")[5] + " " + f.rsplit("/", 1)[1].split("_")[0]: attempt(lambda: int(rd(f))) for f in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/thermal_throttle/*_throttle_total_time_ms")}
    return {"temp_c": attempt(lambda: int(rd(label[:-5] + "input")) / 1000), "energy_uj": attempt(lambda: int(rd("/sys/class/powercap/intel-rapl:0/energy_uj"))), "throttled_ms": throttle,
            "limits_uw": {f[len("/sys/class/powercap/"):]: attempt(lambda: int(rd(f))) for f in sorted(glob.glob("/sys/class/powercap/intel-rapl*/constraint_*_power_limit_uw"))},
            "guests": sorted(os.path.basename(f)[:-4] for f in glob.glob("/run/qemu-server/[0-9]*.pid") if f.count(".") == 1 and os.path.exists("/proc/" + attempt(lambda: rd(f))))}


def fan():
    return {"rpm": attempt(lambda: int(rd(hwmon("dell_smm", "fan1_input")))), "override": attempt(lambda: rd("/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value"))}


def readings(keep, name, read):
    while not stop.is_set():
        began = clock()
        try:
            keep.line(name, began=began, **read())
        except Exception as e:  # a reading less, never the end of all of them
            keep.lack(f"{name}: {e!r}")
        stop.wait(max(0.1, began + EVERY_S - clock()))


def out(*argv):
    r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=5, stdin=subprocess.DEVNULL)
    return (r.stdout + r.stderr).strip()


def facts(keep, when):
    def digest(path):
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    files = ["/proc/sys/kernel/random/boot_id", "/proc/version", "/proc/cmdline", "/proc/uptime", *(f"/sys/class/dmi/id/{x}" for x in ("product_name", "board_name", "bios_version", "bios_date")),
             "/sys/module/dell_smm_hwmon/srcversion", "/etc/prox-fan.json"]
    keep.line("facts", when=when, files={f: attempt(lambda: rd(f)) for f in files},
              programs={f: attempt(lambda: digest(f)) for p in PROGRAMS for f in sorted(glob.glob(p, recursive=True)) if os.path.isfile(f)},
              units=attempt(lambda: out("systemctl", "show", "-p", "Id,ActiveState,SubState,Result,UnitFileState,InvocationID,ExecMainStartTimestampMonotonic,ActiveEnterTimestampMonotonic,InactiveEnterTimestampMonotonic", *UNITS)))


def main():
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    folder = f"{OUT}/{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{rd('/proc/sys/kernel/random/boot_id')[:8]}"
    os.makedirs(folder, mode=0o700)
    sync_folder(OUT)
    keep = Keeper(folder)
    watch = Watch(keep)
    watch.look()
    keep.start()
    if os.environ.get("NOTIFY_SOCKET"):  # now the others may start
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(os.environ["NOTIFY_SOCKET"].replace("@", "\0", 1))
            s.send(b"READY=1")
    print(f"recording in {folder}", flush=True)
    for name, read in (("cpu", cpu), ("fan", fan)):
        threading.Thread(target=readings, args=(keep, name, read), daemon=True).start()

    def twice():
        facts(keep, "start")
        if not stop.wait(120):
            facts(keep, "after two minutes")
    threading.Thread(target=twice, daemon=True).start()
    ready, looked, began, checked = select.poll(), 0, clock(), False
    ready.register(watch.fd, select.POLLIN)
    while not stop.is_set() and keep.is_alive():
        ready.poll(200)
        watch.events()
        watch.appended()
        if clock() - looked >= 1:
            looked = clock()
            watch.look()
            watch.ended()
        if not checked and clock() - began >= 120:
            checked = True
            watch.needed()
    stop.set()
    facts(keep, "end")
    running = attempt(lambda: out("systemctl", "show", "-p", "ActiveState", "--value", "prox-fan-watch.service"))
    for pid in watch.ended(5 if running in ("inactive", "failed") else 0):  # with its watcher it goes on when only this one is stopped
        keep.line("notes", reserve=pid, ended=False, watcher=running)
    watch.look()
    watch.events()
    watch.appended()
    watch.needed()
    keep.q.put(None)
    keep.join(20)
    print("all is on the disk" if keep.whole else f"NOT all is on the disk: {keep.lost} entries lost" + (", and it does not answer" if keep.is_alive() else ""), flush=True)
    return 0 if keep.whole else 1


if __name__ == "__main__":
    sys.exit(main())
