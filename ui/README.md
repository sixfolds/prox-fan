# Local page for prox-fan

A web page on your own computer that shows the fan and the CPU temperature live, and lets you work on the fan curve.
Python 3 standard library only (3.11 or later) and the `ssh` command. Nothing is installed on the machine with the fan.

## Start

1. Once: copy `ui.example.json` to a folder **outside this repository**, name it `ui.json` and fill it in. The page looks for
   `.tmp/proxfan/ui-data/ui.json` in the folders above the repository; any other place works with `--config FILE`.
   The machine must already be in your SSH `known_hosts`.
2. `py -3 ui/fanui.py` (Windows) or `python3 ui/fanui.py`. It prints the address, normally <http://127.0.0.1:8790/>. Ctrl+C stops it.

| Setting | Meaning |
|---|---|
| `host`, `key` | `user@address` of the machine, and the SSH key file |
| `data` | folder for the readings, curves and the list of changes; without it, the folder of `ui.json` |
| `history` | older logs to show in the graph: CSV files with `utc,cpu_c,fan_rpm,power_w,cpu_busy_pct,override` |
| `port` | 8790 if not given |
| `listen`, `allow` | optional: one more address of this computer to listen on, and the list of the only other devices (IPv4 addresses) that get an answer there |

`--host`, `--key`, `--data` and `--port` replace the same setting. `--fake --data FOLDER` starts the page with a pretend machine:
use another folder than the real one.

## What it does

- One SSH connection sends a reading every 3 s (`host.py` runs there from standard input). Unit states come every 15 s, the
  journal every 30 s. A lost connection opens again by itself. A reading older than 10 s is shown as **not live**.
- Readings are added to `samples-YYYY-MM-DD.csv` (UTC days). They are recorded only while the program runs, and are never deleted.
- The draft line in the graph is the controller's own code run over the recorded temperatures. It shows the speed that would have
  been **asked for**; it cannot show how much cooler the CPU would have been.
- The page records only while it is open. For a log that never stops, install the logger on the machine: `host.py` as `/usr/local/lib/fan-log/host.py`,
  `fan-log.service` in `/etc/systemd/system`, then `systemctl enable --now fan-log`. It only reads, and writes `/var/log/fan-log/fan-YYYY-MM-DD.csv`.
  When the page connects it fills its own holes of the last day from there.
- The line at the top says who has the fan, why, and what happens next. "Full speed" is said only while the fan itself runs at 4,500 RPM or more.
- `curves.json` holds the presets, `changes.jsonl` every change that was sent to the machine and its answer. The draft is kept in each browser.
- Quiet is the slowest curve the software allows, Balanced its default, Cool speeds up about 6 C earlier.

## What it can change on the machine

| Control | What it runs |
|---|---|
| Full speed, Dell automatic | writes `Enabled` or `Disabled` to `FanCtrlOvrd` and reads it back; refused while any prox-fan unit is active, or if systemd does not answer |
| Save curve | `fan curve T:RPM ...`; used from the next start of the software |
| After too much heat | `fan return on` or `fan return off`; used from the next start of the software |
| Stop curve: full speed | `fan off`, only if the machine's `fan` has it (revision 14) |

Start curve and Start at boot are locked until use without anybody watching is approved; the server refuses a start too. `fan on` would run the curve saved here, or the
everyday default if none was. It is never slower than the preset Quiet.

There is nothing here for safety limits, calibration, power limits or the inhibit file, and nothing that starts a unit directly.

## Safety of the page itself

It listens on 127.0.0.1 only, unless `listen` and `allow` are set. Then the devices in `allow` can do everything the page can, without a
password and unencrypted: use it on a trusted home network only, with a firewall rule for the same devices. Every request must name the address (Host), and every change must also come from the page (Origin and a
token made at each start). Only the commands listed in `Ssh.command` can be sent. Any program that runs on this computer can still
open the page, so start it only on a computer you trust.

## Tests

`python3 -m unittest ui/test_fanui.py`: a pretend machine, nothing leaves the computer.
