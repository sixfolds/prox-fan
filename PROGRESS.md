# Progress

Times in UTC. Reviews are by gpt-6.3-astra (read-only, xhigh). No hardware test runs until a review approves.

## Where it stands (2026-12-24)

- **Installed on the host:** revision 10 (first commit of this repository). The BIOS override holds the fan at
  full speed (about 5,600 RPM); nothing of this project is running.
- **In progress:** revision 11 (second commit onward): measured-speed feedback, thermal priority, write safety,
  telemetry, and a rebuilt supervised test session.
- **Last review:** review 21, APPROVE WITH CONDITIONS: the watcher preflight (`session-r11/preflight.sh`, sha256
  5d35b76f9d34662f92a54d37345f204b3091a3bb7eaafa4723716b37542ebb57) may be put to the operator; no further offline
  correction round is required. The supervised session still needs its own approval and entry conditions.
- **`fan` command (operator request, 2026-12-24):** `bin/fan` shows the status and changes curve settings. It is
  separate from the reviewed files: the 24-file session manifest and the preflight hash are unchanged. 18 tests,
  passing with revisions 10 and 11. Installed on the host 2026-12-24 with the
  operator's yes; `fan` and `fan settings` read the real hardware correctly with revision 10 (reviews 22-24). No `fan set` until the supervised session is complete.
- **Offline results (review 20 fixes):** 159 controller tests, 21 session helper tests, 128 script fixture
  checks, all passing on the workstation (19 POSIX-only controller tests skipped there) and in CI on Linux with
  no test skipped. T0 on the host requires exactly these
  totals. The earlier intermittent workstation failures were the fake guard record ageing in real time; fixed in
  the fixture.

## Hardware test history

Watcher preflight, 2026-12-24 11:36 UTC, reviewed hash verified on the host: **PASS**. systemd ended the test unit
90.1 s after its last notification (SIGABRT, result `watchdog`), the stop hook ran for the same invocation, cleanup
was complete, and the inhibit, power limits, override and fan speed were unchanged.

Revision 10, supervised session 2026-12-24 (30 W power caps, the host's workstation VM running):

| Step | Result |
|---|---|
| T2d firmware fan baseline | PASS: 1,910 RPM |
| T4a probe, T4b calibration | PASS: state 1 = 1,188 RPM, state 2 = 4,017 RPM, handback to the firmware in 10-11 s |
| T5 configuration | PASS |
| T6 curve, 30 min | FAIL: the fan hunted (median 30 s swing about 714 RPM; worst 5-min tracking 15.2 %, limit 15 %) |
| T8a-d failure tests | PASS: SIGKILL, SIGSTOP (watchdog), clean stop, broken config; recovery verified every time |
| T7 load 4/8/16 threads | PASS (functional): peak 70 C at about 30 W |
| T9 restore stock power | FAIL (thermal): at stock 65/175 W and full fan the host ran 71-90 C and the guard tripped; recovery PASS |

Findings: the fan follows the duty of the last 15-20 s, answers 1-2 s late and slews about 220 RPM/s, so
open-loop switching between its two levels hunts. Revision 11 adds measured-speed feedback with an integral.

## Fan-model simulation (revision 11, session settings)

Worst rolling 5-min tracking error, feedback P + I 30 s vs none: 52 C 11.5 % vs 12.3; 60 C 10.0 vs 16.2;
63 C 7.5 vs 13.4; 67 C 4.1 vs 11.6; 69 C 2.3 vs 4.8; 58-66 C wander 4.4 vs 9.2. A 64-71 C wander trips the
70 C hot limit in every variant. Review 15: the 30 s swing median may still exceed 300 RPM at 60-63 C, so T6
is a real qualification attempt that may fail.

## Review rounds

| Review | Verdict | Main points |
|---|---|---|
| 1-7 | CHANGES REQUIRED | design, recovery, guard, calibration safety |
| 8 | APPROVED (revision 8) | T0-T2a ran |
| 9 | CHANGES REQUIRED | power-limit zone handling, test criteria |
| 10 | APPROVED (revision 10) | 2026-12-24 session ran |
| 12 | CHANGES REQUIRED | session results corrected; curve hunting; feedback spec |
| 13 | CHANGES REQUIRED | thermal state, reassertion checks, cycle log, anti-windup |
| 14 | CHANGES REQUIRED | start freshness, release timing, session scripts |
| 15 | CHANGES REQUIRED | guard identity at start, ownership-write stall, watcher close, T7 admission, T9 cap handling, fixture isolation |
| 16 | CHANGES REQUIRED | fixture setup errors, staging manifest, T7 journal format and delayed recovery, CI failure propagation, inhibit during the locked read, T9 transition and full-speed checks; defined the watcher preflight |
| 17 | CHANGES REQUIRED | approved putting the watcher preflight to the operator; T9 decision points, full-speed deadline, carried cooling loss, fixture hygiene |
| 18 | CHANGES REQUIRED | handback carried loss, cooling vs other reading failures, test hardening; preflight script cleanup, state, quiescence and termination evidence |
| 19 | CHANGES REQUIRED | approved the T6 close procedure; preflight interruption and quiescence, PL1 sample at injection |
| 20 | CHANGES REQUIRED | preflight cleanup must keep the stop hook on any contradictory manager evidence; heartbeat record; grep status |
| 21 | APPROVE WITH CONDITIONS | preflight may go to the operator; supervised session after its own approval and entry checks |
| 22 | APPROVE WITH CONDITIONS | `fan` command only: status may be used once installed; concurrent and racing changes, status age, uninstall ownership |
| 23 | APPROVE WITH CONDITIONS | `fan` fixes confirmed; queued-start race and one status wording left |
| 24 | APPROVE WITH CONDITIONS | `fan`: no defects left; status once installed with the operator's yes, `fan set` after the supervised session |

## Decisions

- 2026-12-24, operator: when hot, the fan speeds up and stock power is kept; heat never lowers the power limit.
  The test caps go back only when full fan speed (or the power state itself) cannot be verified.
- Unattended operation stays out of scope until a supervised session passes.

## Next

1. The supervised session (needs the operator's separate yes and the review 21 entry conditions): start, T6 (30 min, attended listening), T8a-d, T7, T9.
2. Results recorded here.
