"""A fake prox for the offline tests: sysfs, records and a package limit register that follows the limit files. Never used on prox."""
import os
import time

W = 1_000_000
PRE = {"sys/class/hwmon/hwmon0/name": "coretemp", "sys/class/hwmon/hwmon0/temp1_input": "50000", "sys/class/hwmon/hwmon1/name": "dell_smm",
       "sys/class/hwmon/hwmon1/fan1_input": "5600", "sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value": "Enabled",
       "sys/devices/system/cpu/intel_pstate/no_turbo": "0", "proc/meminfo": "MemTotal: 64000000 kB\nMemAvailable: 14000000 kB",
       "sys/fs/cgroup/cgroup.controllers": "cpu", "sys/fs/cgroup/qemu.slice/100.scope/cpu.pressure": "some avg10=0.00 avg60=0.00 avg300=0.00 total=1"}
ZONES = {"intel-rapl:0": ("1", 65 * W, 175 * W), "intel-rapl-mmio:0": ("0", 0, 0)}


def put(root, rel, text):
    f = os.path.join(root, rel)
    os.makedirs(os.path.dirname(f), exist_ok=True)
    with open(f, "w") as out:
        out.write(str(text) + "\n")


def build(root):
    for rel, v in PRE.items():
        put(root, rel, v)
    cap = "sys/class/powercap/"
    for z, (on, pl1, pl2) in ZONES.items():
        put(root, f"{cap}{z}/name", "package-0")
        put(root, f"{cap}{z}/enabled", on)
        for i, (n, v) in enumerate((("long_term", pl1), ("short_term", pl2), ("peak_power", 260 * W))):
            put(root, f"{cap}{z}/constraint_{i}_name", n)
            put(root, f"{cap}{z}/constraint_{i}_power_limit_uw", v)
            put(root, f"{cap}{z}/constraint_{i}_time_window_us", 976)
    put(root, f"{cap}intel-rapl:0/energy_uj", 1000)
    put(root, f"{cap}intel-rapl:0/max_energy_range_uj", 262143328850)
    put(root, f"{cap}intel-rapl:0:0/name", "core")
    put(root, f"{cap}intel-rapl:0:0/enabled", "1")
    put(root, f"{cap}intel-rapl:0:0/constraint_0_name", "long_term")
    put(root, f"{cap}intel-rapl:0:0/constraint_0_power_limit_uw", 99 * W)
    for d in ("run/s14/duty", "run/prox-fan", "var/lib/prox-fan", "dev/cpu/0"):
        os.makedirs(os.path.join(root, d), exist_ok=True)


def limit_file(root, i, zone=0):
    return os.path.join(root, f"sys/class/powercap/{['intel-rapl', 'intel-rapl-mmio'][zone]}:0/constraint_{i}_power_limit_uw")


def limits(root):
    while True:
        try:
            return [int(open(limit_file(root, i)).read()) // W for i in (0, 1)]
        except ValueError:  # between truncation and write, which sysfs does not have
            time.sleep(0.01)


def register(root):
    """MSR 0x610 as the hardware would show the limit files (1/8 W units), all other fields as recorded on prox."""
    keep = 0x42857800618208 & ~(0x7FFF | 0x7FFF << 32)
    a, b = (int(open(limit_file(root, i)).read()) * 8 // W for i in (0, 1))
    return keep | a | b << 32
