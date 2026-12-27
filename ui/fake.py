"""A pretend machine for `fanui.py --fake` and the tests: host.py's own code over files in memory. Nothing leaves this process."""
import fnmatch
import importlib.util
import json
import math
import os
import time
from types import SimpleNamespace

HWMON = "/sys/class/hwmon"
HELP_13 = "fan: see what the fan is doing\n\n  fan                      current status\n  fan curve T:RPM ...      set your own everyday curve\n"
HELP_14 = HELP_13 + "  fan on                   quiet fan curve on\n  fan off                  curve and guard off\n  fan return on|off        after heat, does the curve come back by itself?\n"


class Fake:
    def __init__(self, help_text=HELP_13):
        spec = importlib.util.spec_from_file_location("fanui_host", os.path.join(os.path.dirname(os.path.abspath(__file__)), "host.py"))
        self.host = h = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(h)
        h.find, h.read, h.write, h.run = self.find, self.read, self.write, self.command
        self.help, self.active, self.systemd, self.stuck, self.dropped = help_text, [], True, False, False
        self.calls = []  # every program that was started
        self.files = {
            HWMON + "/hwmon1/name": "coretemp", HWMON + "/hwmon1/temp1_label": "Package id 0",
            HWMON + "/hwmon1/temp1_input": lambda: str(int(self.temp() * 1000)),
            HWMON + "/hwmon2/name": "dell_smm", HWMON + "/hwmon2/fan1_input": lambda: str(self.rpm()),
            h.RAPL + "/energy_uj": lambda: str(int(time.monotonic() * 25e6)), h.RAPL + "/max_energy_range_uj": str(2 ** 50),
            h.RAPL + "/constraint_0_power_limit_uw": "65000000", h.RAPL + "/constraint_1_power_limit_uw": "175000000",
            "/proc/stat": lambda: f"cpu {int(time.monotonic() * 10)} 0 0 {int(time.monotonic() * 90)} 0 0 0 0",
            h.OVR: "Disabled", h.CONF: json.dumps({"levels": [[1, 1188], [2, 4017]], "ec_auto_rpm": 1910})}

    def temp(self):
        return 60 + 12 * math.sin(time.time() / 60)

    def rpm(self):
        return 5600 if self.files.get(self.host.OVR) == "Enabled" else int(900 + 22 * (self.temp() - 25))

    def find(self, pattern):
        return sorted(p for p in self.files if fnmatch.fnmatch(p, pattern))

    def read(self, path):
        if path not in self.files:
            raise FileNotFoundError(2, "No such file", path)
        v = self.files[path]
        return v() if callable(v) else v

    def write(self, path, value):
        if not self.stuck:  # `stuck`: the write is accepted and has no effect
            self.files[path] = value

    def command(self, *argv, timeout=None):
        self.calls.append(argv)
        out, rc = "", 0
        if argv[0] == "systemctl":
            if not self.systemd:
                return None
            if argv[1] == "list-units":
                out = "".join(f"{u} loaded active running\n" for u in self.active)
            elif argv[1] == "show":
                out = "\n\n".join(f"Id={u}\nActiveState={'active' if u in self.active else 'inactive'}\nSubState=dead\nResult=success" for u in self.host.UNITS)
        elif argv[0] == "journalctl":
            out = json.dumps({"__REALTIME_TIMESTAMP": "1798172769000000", "UNIT": "prox-fan.service", "MESSAGE": "pretend <b>journal</b> line"})
        elif argv[1] == "help":
            out = self.help
        elif argv[1] in ("on", "off"):
            out = f"pretend: the fan curve is {argv[1]}\n"
        elif argv[1] == "return":
            out = f"auto_return: {argv[2]}\n"
            self.files[self.host.CONF] = json.dumps(dict(json.loads(self.files[self.host.CONF]), heat_yields=True, auto_return=argv[2] == "on"))
        elif argv[1] == "curve":
            out = f"curve: pretend -> {' '.join(argv[2:])}\nSaved. Used from the next start of the controller.\n"
            self.files[self.host.CONF] = json.dumps(dict(json.loads(self.files[self.host.CONF]),
                                                         curve=[[float(x) for x in a.split(":")] for a in argv[2:]]))
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")

    # the same three calls as fanui.Ssh

    def lines(self):
        self.dropped = False
        for item in self.host.stream():
            if self.dropped:
                raise OSError("the pretend connection ended")
            yield json.dumps(item)

    def drop(self):
        self.dropped = True

    def run(self, verb, *args):
        if verb in ("curve", "return"):
            r = self.command(self.host.FAN, verb, *args)
            return r.returncode, r.stdout, r.stderr
        return 0, json.dumps(self.host.VERBS[verb](*args)), ""
