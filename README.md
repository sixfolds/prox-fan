# prox-fan

A fan controller with a smooth fan curve for a Dell OptiPlex Micro Plus 7010 running Proxmox VE 9 (Debian 13).
The firmware's own fan control runs the fan too slowly under sustained load. This project drives the fan from
Linux through a patched `dell_smm_hwmon` driver, with a temperature curve, control of the fan's ramp from its measured speed and an
independent guard that returns the fan to full speed on any fault.

Status: under review, not yet qualified on hardware. See [PROGRESS.md](PROGRESS.md).

## Layout

| Path | What it is |
|---|---|
| `bin/prox-fan` | The controller, guard, probe, calibration and recovery (Python 3, standard library only) |
| `bin/fan` | Shell command: current status, and changing curve settings |
| `ui/` | A local web page for a workstation: live graph, curve drafts, logs and the fan mode, over SSH. See [ui/README.md](ui/README.md) |
| `tests/` | Unit tests for the controller (simulated hardware) and the `fan` command |
| `systemd/` | Units: controller, guard, permanent watcher, start at boot, probe, calibration, test load |
| `dkms/`, `upstream/` | The `dell_smm_hwmon` patch (`fan_control=2`) as a DKMS module, and the upstream source it patches |
| `install.sh`, `uninstall.sh` | Install and full removal |
| `session-r11/` | The supervised hardware test session: step scripts, their helper (`r11.py`), offline tests, fan-model simulation |
| `SCOPE.md` | Scope of work, design, safety rules and test plan |

## The `fan` command

```
fan                      current status (temperature, fan speed, curve, guard, power, any block)
fan settings             the settings you can change, with their allowed range
fan set NAME VALUE       change one setting, for example: fan set ema_tau_s 15
fan curve T:RPM ...      your own everyday curve, for example: fan curve 55:1500 65:2000 77:3650 80:4017
fan return on|off        after heat, does the curve come back by itself?
fan always on|off        run with nobody watching, from the start of the machine? Needs its permanent watcher (not approved yet)
```

`watch fan` refreshes the status every 2 seconds. A change is checked by the controller's own validation before it
is saved, and is used from the next start of the controller. `fan set` refuses while any prox-fan unit runs, and it
cannot change safety limits or calibration results. It never writes to the hardware.

`install.sh` does not install it. As root, from this folder, once `install.sh` has run:
`install -m0755 bin/fan /usr/local/sbin/fan`. `uninstall.sh` removes it.

## How it is safe

- `FanCtrlOvrd` (BIOS full-speed override) stays Enabled whenever the controller is not running verified control.
- The guard unit runs beside the controller and aborts to full speed on high temperature, fast rise, lost fan
  speed or stale readings. Any end of the controller runs a verified recovery.
- An inhibit file, or a reason beside it, stops every start until a person reviews it.

## Tests

CI runs on every push (`.github/workflows/ci.yml`):

- controller, `fan` command and `ui/` unit tests, session helper tests and the script fixture tests, all on Linux with no test skipped;
- syntax of every script;
- the reviewed hash manifest still matches the files;
- no private host details in the tree;
- the fan-model simulation, with its results as a build artifact.

- the installed units over simulated boots, shutdowns and losses, under a real systemd with a pretend machine (`tests/test_system.py`).

The tests run on GitHub only, never on the machine itself or a workstation beside it.

## Licence

GPL-2.0-or-later (the driver patch derives from the Linux kernel's `dell-smm-hwmon.c`). See [LICENSE](LICENSE).
