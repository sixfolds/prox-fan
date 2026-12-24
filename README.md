# prox-fan

A fan controller with a smooth fan curve for a Dell OptiPlex Micro Plus 7010 running Proxmox VE 9 (Debian 13).
The firmware's own fan control runs the fan too slowly under sustained load. This project drives the fan from
Linux through a patched `dell_smm_hwmon` driver, with a temperature curve, measured-speed feedback and an
independent guard that returns the fan to full speed on any fault.

Status: under review, not yet qualified on hardware. See [PROGRESS.md](PROGRESS.md).

## Layout

| Path | What it is |
|---|---|
| `bin/prox-fan` | The controller, guard, probe, calibration and recovery (Python 3, standard library only) |
| `tests/test_prox_fan.py` | Controller unit tests (simulated hardware) |
| `systemd/` | Units: controller, guard, probe, calibration, test load |
| `dkms/`, `upstream/` | The `dell_smm_hwmon` patch (`fan_control=2`) as a DKMS module, and the upstream source it patches |
| `install.sh`, `uninstall.sh` | Install and full removal |
| `session-r11/` | The supervised hardware test session: step scripts, their helper (`r11.py`), offline tests, fan-model simulation |
| `SCOPE.md` | Scope of work, design, safety rules and test plan |

## How it is safe

- `FanCtrlOvrd` (BIOS full-speed override) stays Enabled whenever the controller is not running verified control.
- The guard unit runs beside the controller and aborts to full speed on high temperature, fast rise, lost fan
  speed or stale readings. Any end of the controller runs a verified recovery.
- An inhibit file stops every start until a person reviews it.

## Tests

CI runs on every push (`.github/workflows/ci.yml`):

- controller unit tests, session helper tests and the script fixture tests, all on Linux with no test skipped;
- syntax of every script;
- the reviewed hash manifest still matches the files;
- no private host details in the tree;
- the fan-model simulation, with its results as a build artifact.

Locally: `python3 -m unittest tests/test_prox_fan.py`, `(cd session-r11 && python3 -m unittest test_r11.py)`,
`bash session-r11/test_lib.sh`.

## Licence

GPL-2.0-or-later (the driver patch derives from the Linux kernel's `dell-smm-hwmon.c`). See [LICENSE](LICENSE).
