# Progress

Times in UTC. Reviews are by gpt-6.3-astra (read-only, xhigh). No hardware test runs until a review approves.

## Where it stands (2026-12-25)

- **Installed on the host:** revision 13, stopped and disabled at boot. The BIOS override holds the fan at full speed (about
  5,600 RPM); nothing of this project is running.
- **Revision 12** (control rebuilt on the fan's real behaviour: a state is a direction, not a speed) ran its supervised session:
  30 min of curve control without a fault, but T6 failed one of its limits (below).
- **Revision 13** (one-second temperature blips no longer surge the fan) passed every numerical and functional check of its supervised
  session at 30 W (below). **T6 stays provisional until the operator's attended listening is recorded.**
  Review 30 approved it for that one session: commit 3667511c5fba9f14b45d498dce1c497edd584000, session manifest
  sha256 965992474849fe01258c62001ee81e97d96f150d75009022ff484ac582e954a8. That approval is used up.
- **Not qualified:** curve control at stock power (65/175 W), and unattended use. The session ran the curve only under the 30 W caps.
- **Revision 14** (branch `revision-14`, not installed): the four older review items are done offline: waves and exact orbit in the simulation
  and tests (217, 218), heat alternating around 70 C (222), T9's last-minute window (223). Review 31 confirmed 217, 218 and 223, and
  asked for a stricter 222 test and T9 fixtures (238, 239), made since.
- **Everyday use at stock power** (same branch): written and tested offline with the changes of review 31, with a manual return to the curve
  (`fan on`). Reviews 32 to 35 of the code required changes; 240-287 are made, 288-295 stay open for unattended use. Review 36 approved the code for planning one attended session, with one small change (296), made. Not installed, never run. An automatic return is the operator's choice and not written.
- **Watched run at stock power, 2026-12-26 04:32-05:11 UTC** (approved by review 44 for one attended run): the curve ran 12 min at 3,978 RPM and 57.5 C on average
  (21-39 W, 65/175 W limits), then yielded at 99 C by the old rule of two readings at 95 C; full speed was verified 6 s later. It did not start again: the
  machine was busier than that run's limit allowed. It ended clean at full speed. Short spikes to 95-100 C come at every fan speed.
- **About 80 C, always on** (branch `always-on`, not installed): the curve reaches full speed at 86 C, short spikes no longer end it, and it returns by itself.
  Review 45 accepted these settings for an attended evaluation, set the return at a mean of 72 C, and required changes 293-295, 371, 372 and 379-392. They are
  made; no review has seen them. Unattended use is not approved.
- **Watched run of up to 8 h at stock power, since 2026-12-26 06:59 UTC** (approved by review 47): the curve holds a steady 65 W at 82-84 C with the fan near 4,010 RPM. In the first hour
  bursts of 95-100 C sent it to full speed four times; it came back by itself every time, about 5 min later, without a fault. Two of the first five were the guard's: spikes over 90 C less than 5 s apart passed for one long heat.
- **Always on, reviews 47 and 48** (branch `unattended`, not installed): both required changes. Those of review 48 are made: critical heat now means 5 s at 95 C instead of three readings, a reserve process keeps the watcher's
  deadlines when it is gone, and 371, 394-399, 401 and 403-408. A heat now ends for guard and watcher after 3 s of cooler readings, not 5: the recorded busy quarter of an hour then asks once instead of four times. The new heat rule needs a watched run of its own first. Unattended use is not approved.
- **Review 49** approved one more watched run of up to 8 h, with critical heat after 5 s at 95 C, 3 s of cooler readings and the return at a mean of 78 C instead of 72: at a steady 65 W the fifth
  heat of the run above kept the fan at full speed for more than an hour, at 73-78 C. For unattended use it requires more changes (371, 399, 403, 406-408, 410-413). They are
  written, with tests; 407 is a session around the installed controller in GitHub Actions, over its stall, kill and stop, the review and a fresh start. No review has seen them, and they are not part of that watched run.
- **All tests run in GitHub Actions only** (operator, 2026-12-26), also those that a session used to repeat on the host. The simulation there still has the session settings of revision 13, not these.
- **Watcher preflight** (review 21, passed): the script (`session-r11/preflight.sh`, sha256
  5d35b76f9d34662f92a54d37345f204b3091a3bb7eaafa4723716b37542ebb57) is
  unchanged and its result still stands for this boot.
- **`fan` command (operator request, 2026-12-24):** `bin/fan` shows the status and changes curve settings. It is
  separate from the reviewed files: the 24-file session manifest and the preflight hash are unchanged. 18 tests,
  passing with revisions 10 and 11. Installed on the host 2026-12-24 with the
  operator's yes; `fan` and `fan settings` read the real hardware correctly with revision 10 (reviews 22-24). No `fan set` until the supervised session is complete.
- **Offline results (revision 13):** 182 controller tests, 21 session helper tests, 141 script fixture
  checks, all passing on the workstation (19 POSIX-only controller tests skipped there) and in CI on Linux with
  no test skipped. T0 on the host requires exactly these
  totals. The earlier intermittent workstation failures were the fake guard record ageing in real time; fixed in
  the fixture.

## Hardware test history

Revision 13, supervised session 2026-12-25 03:25-04:31 UTC (30 W caps, the workstation VM running, light load):

| Step | Result |
|---|---|
| T0 on the host, session start | PASS: 24 hashes, 182/21/141 tests, no skips; caps, guard and watcher verified |
| T6 curve, 30 min | PASS, provisional (listening not yet recorded): 30 s swing median 59 RPM (limit 300), p95 246 (600), worst 5-min tracking 3.5 % (15 %); 40-74 C, mean fan 2,809 RPM; no fault, no slow SMM call |
| T8a-d failure tests | PASS: SIGKILL, SIGSTOP (watchdog), clean stop, broken config; full speed and recovery verified every time |
| T7 load 4/8/16 threads | PASS: peak 57/58/57 C at 30.5 W or less; curve control verified throughout |
| T9 close, first run | PASS: drift 0.4 C; stock power 37-62 C over 5 min (light load), full fan; limits and configuration restored |

Finding: T6 saw six single one-second readings of 70-74 C, none consecutive. None triggered thermal priority; revision 12 would have
surged the fan on each. No two-second heat spike occurred, so thermal priority itself was not exercised on the hardware in this session.

Revision 12, supervised session 2026-12-25 00:56-01:50 UTC (30 W caps, the workstation VM busy):

| Step | Result |
|---|---|
| T0 on the host, session start | PASS: 24 hashes, 176/21/141 tests, no skips; caps, guard and watcher verified |
| T6 curve, 30 min | FAIL on one limit: 30 s swing p95 1,045 RPM (limit 600). Within limits: median swing 88.5 RPM (300), worst 5-min tracking 5.9 % (15 %). No fault; recovery verified |
| T7, T8 | not run (a T6 FAIL skips them) |
| T9 close, first run | STOP before any power change: the package cooled 3.1 C in the stability window (limit 2.0 C either way) |
| T9 close, second run (review 29, operator's yes) | PASS: drift 1.0 C; stock power 41-88 C in T9's samples over 5 min (independent peak 90 C), full fan; limits and configuration restored; curve control inhibited |

Finding: eight single one-second readings of 70-74 C, with 50-56 C before and after, each triggered thermal priority and surged the
fan by about 1,000 RPM. Every window over 600 RPM contains or follows one; all others are at most 431. Revision 13 asks for two in a row.
No attended listening was recorded.

Revision 11, supervised session 2026-12-24 12:49-13:07 UTC (30 W caps, the workstation VM running):

| Step | Result |
|---|---|
| T0 on the host, session start | PASS: 24 hashes, 159/21/128 tests, no skips; caps, guard and watcher verified |
| T6 curve | FAIL: ended by its own fault after 105 s of curve control (fan 1,313 RPM, about 2,178 expected); full speed verified 16 s later |
| T7, T8 | not run |
| T9 close (review 25) | PASS: capped at 30 W, then at stock power 54-72 C over 5 min, full fan; limits and configuration restored; curve control inhibited |

Finding: while the two states alternate the fan holds whatever speed it has; every extra second in one state moves it
about 335 RPM and it stays there. Averaging the states cannot set a speed. Revision 12 controls the ramp instead.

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

## Fan-model simulation (revision 11; its fan model was wrong, see revision 12)

Worst rolling 5-min tracking error, feedback P + I 30 s vs none: 52 C 11.5 % vs 12.3; 60 C 10.0 vs 16.2;
63 C 7.5 vs 13.4; 67 C 4.1 vs 11.6; 69 C 2.3 vs 4.8; 58-66 C wander 4.4 vs 9.2. A 64-71 C wander trips the
70 C hot limit in every variant. Review 15: the 30 s swing median may still exceed 300 RPM at 60-63 C, so T6
is a real qualification attempt that may fail.

## Fan-model simulation (revision 13, session settings)

Fifteen fans (the response fitted to the records and a plain ramp, each with variations) at ten plateaus from 44 to 69 C,
a 62-68 C wave, a replay of the temperatures recorded in the revision 12 T6 and two assumed heat loops: 210 of 210 within the T6 limits; worst 5-min tracking 10.1 % (limit 15), 30 s swing median
at most 170 RPM (limit 300), p95 at most 524 (limit 600). The heat loops are illustrations, not predictions. An
exploratory case (60 C with 5 s at 70 C every 2 min) mostly exceeds the limits: thermal priority must surge the fan. `session-r11/rampsim.py`.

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
| 25 | CHANGES REQUIRED | close script after the T6 fault: two defects, fixed as given; the close then passed |
| 26 | CHANGES REQUIRED | revision 12's first draft: its speed estimate mistimed the fan and could swing for ever; shortfall ratio, combined reading deadline, tests, session records |
| 27 | CHANGES REQUIRED | estimate confirmed; the fan sinks near the top and would be stepped up for ever; deadline, late writes, T8d record, slow-SMM check |
| 28 | APPROVE WITH CONDITIONS | supervised revision 12 session may be put to the operator; three P2 and two P3, none blocking |
| 29 | APPROVE WITH CONDITIONS | close script after the T9 stop; hashes checked before anything is sourced; needed the operator's yes |
| 30 | APPROVE WITH CONDITIONS | supervised revision 13 session may be put to the operator; two P2 and three P3, none blocking |
| 31 | DESIGN AGREED WITH CHANGES | stock-power design: seven P1, all as changes to make; 217, 218, 223 closed, 222 needed a stricter test |
| 32-35 | CHANGES REQUIRED | revision 14's everyday code: guard deadlines, proof of a yield, late readings; 288-295 left open for unattended use |
| 36 | APPROVED WITH CHANGES | revision 14's code for planning a session; wrote the requirements of the stock-power session |
| 37 | CHANGES REQUIRED | stock-power scripts: eleven P1, among them caps that waited for a read, stock power restored without a last safety check, the order of the close; all reworked offline |
| 38 | CHANGES REQUIRED | session scripts at stock power: ten P1 (a healthy start could cap the power, blocked or exhausted threads, restoration and retirement gaps), twelve P2 (319-341); all made offline |
| 39 | CHANGES REQUIRED | the same scripts: nine P1, twelve P2 (342-364), many of them about bringing the machine back to its everyday state |
| 40 | DESIGN AGREED WITH CHANGES | what counts as a hazard, a simpler design and a closed list of conditions; all made offline |
| 41 | CHANGES REQUIRED | the code against that list: 13 of 23 points met, ten open, and two new (365, 366); all made offline |
| 42 | CHANGES REQUIRED | the same list: 4 of those 12 met, eight open and one new (367, a stop that waited for the log); all made offline |
| 43 | CHANGES REQUIRED; WATCHED RUN APPROVED WITH CONDITIONS | seven of nine met, 360 and 366 open, new 368-370; and one watched run of the everyday curve, ten minutes at most, one start |
| 44 | CHANGES REQUIRED; WATCHED RUN APPROVED WITH CONDITIONS; three designs agreed with changes | session: 366, 368, 371-375; an hour of the everyday curve with at most six starts; settings for about 80 C; the return after heat; always on. The first three are built, with 292-295 |
| 45 | CHANGES REQUIRED | the 80 C settings accepted, a return at a mean of 72 C at most; 379-392 in the return, its record and the script of the longer run |
| 46 | CHANGES REQUIRED | three verdicts: return code, longer attended run, unattended use; attended points made, unattended ones 394-402 made on branch `unattended` |
| 47 | RETURN CODE APPROVED FOR ATTENDED USE; WATCHED RUN APPROVED | up to eight hours with ordinary work, returns by the software itself; what is left of 294, 371, 383, 386, 391 and new 403 made on branch `unattended` |
| 48 | CHANGES REQUIRED | unattended use: 371, 394-399, 401-403 and new 404-408; critical heat to be 5 s at 95 C; made |
| 49 | WATCHED RUN APPROVED WITH CHANGES; unattended use: CHANGES REQUIRED | a heat ends after 3 s of cooler readings, return at a mean of 78 C, both made; 371, 399, 403, 406-408 left and new 410-413 |
| 50 | CHANGES REQUIRED | unattended use: 371, 403, 406, 407, 411 met; 399, 408, 410, 412, 413 left and new 414, all made; lists what a clean watched run and a boot must show |
| 51 | CHANGES REQUIRED | unattended use: no P0 or P1 left; 399, 410, 412, 414 met; 408, 413 left and new 415, 416, all made; the attended run of the earlier commit may count for the physical qualification |
| 52 | CHANGES REQUIRED | unattended use: no P0 or P1; 415, 416 met; 408, 413 left and new 417-419, all made |
| 53 | CHANGES REQUIRED | unattended use: no P0 or P1; 413, 417-419 met; 408 left and new 420-422, all made |
| 54 | CHANGES REQUIRED | unattended use: no P0 or P1; 408, 420, 422 met; 421 left for the reserve and new 423, both made |
| 55 | CHANGES REQUIRED | unattended use: no P0 or P1; 421, 423 met; new 424-426, all made |
| 56 | CHANGES REQUIRED | unattended use: 425, 426 met; 424 not wholly, new 427-433 (427 and 430 P1); a simpler rule for duties that are taken over agreed with the reviewer, all made |
| 57 | CHANGES REQUIRED | unattended use: no P0 or P1; 424, 428, 429, 431-433 met; 427 and 430 not fully, new 434-437, all made |
| 58 | CHANGES REQUIRED | unattended use: no P0 or P1; 427, 434, 435 met; what was left of 430, 436 and 437, and new 438, all made |
| 59 | CHANGES REQUIRED | unattended use: no P0 or P1; 430, 436-438 met; new 439 and 440, both made |
| 60 | CHANGES REQUIRED | unattended use: no P0 or P1; 439 and 440 not fully, new 441 and 442, all made |
| 61 | CHANGES REQUIRED | unattended use: no P0 or P1; 439 to 442 met, new 443 and 444, both made |
| 62 | CHANGES REQUIRED | unattended use: no P0 or P1; 443 met, 444 not fully, new 445 to 447, all made |
| 63 | CHANGES REQUIRED | unattended use: no P0 or P1; 444 to 447 met, new 448 to 450, all made |
| 64 | CHANGES REQUIRED | unattended use: no P0 to P2; 449 and 450 met, the rest of 448 and new 451, all made |
| 65 | CHANGES REQUIRED | unattended use: 451 met, the rest of 448, new 452 (P1) and 453, all made |
| 66 | CHANGES REQUIRED | unattended use: no P0 to P2; 452 met, the rest of 448 and 453, new 454 and 455, all made |
| 67 | CHANGES REQUIRED | unattended use: no P0 to P2; 453 to 455 met, the last of 448, new 456 and 457, all made |
| 68 | CHANGES REQUIRED | unattended use: no P0 to P2; 448, 457 met, only U8 open: new 458 and 459, both made |
| 69 | CHANGES REQUIRED | unattended use: no P0 to P2; 456, 458 met, the rest of 459, new 460 and 461, all made |
| 70 | CHANGES REQUIRED | unattended use: no P0 to P2; 459 to 461 met, only U4 open: new 462, made |
| 71 | CHANGES REQUIRED | unattended use: no P0 to P2; only U4 open: the rest of 462 and new 463, both made |
| 72 | CHANGES REQUIRED | the smoother curve is approved for an attended run; unattended use: no P0 to P2, 462 met; the rest of 463 and new 464, both made |
| 73 | CHANGES REQUIRED | unattended use: no P0 to P2; 463 and 464 met; only U4 open: new 465, made |
| 74 | CHANGES REQUIRED | the next attended run approved with conditions; unattended use: no P0 to P2, 465 met; only U4 open: new 466, made |
| 75 | CHANGES REQUIRED | the next attended run approved with conditions; unattended use: no P0 to P2, 466 met; only U4 open: new 467, made |
| 76 | CHANGES REQUIRED | unattended use: no P0 to P2, 467 met; only U4 open: new 468, made |
| 77 | CHANGES REQUIRED | unattended use: no P0 to P2, 468 met, damaged records out of scope; only U4 open: new 469, made |
| 78 | CHANGES REQUIRED | unattended use: no P0 to P2, 469 met; only U4 open: new 470, made |
| 79 | CHANGES REQUIRED | unattended use: no P0 to P2; a rest of 470 and new 471 (experiments), both made |
| 80 | CHANGES REQUIRED; a second, shorter attended run APPROVED WITH CONDITIONS | unattended use: no P0 to P2, 470 and 471 met; new 472 and 473 (experiments and loads only), both made |
| 81 | unattended use APPROVED AFTER A CLEAN ATTENDED RUN | nothing open in the closed list; a start at boot needs a separate qualification over real restarts |
| 82 | attended run APPROVED WITH CONDITIONS | the wider hold band and the slower smoothing; no P0 to P3 |
| 83, 84 | the recorder for the restarts: CHANGES REQUIRED, then APPROVED | branch `restart-recorder`; permanent control may begin by hand without a restart |
| 85 | attended run APPROVED WITH CONDITIONS | five readings; run 4 judged: quiet operation not met, protection met; 474 (wording), made; 475 (script of a run), not needed any more |
| 86 | PERMANENT CONTROL ON THE CURRENT BOOT APPROVED | without another attended run; not yet for a start at boot |
| 24 | APPROVE WITH CONDITIONS | `fan`: no defects left; status once installed with the operator's yes, `fan set` after the supervised session |

## First watched run of revision 14 (2026-12-26)

The everyday curve ran for 40 s at stock power with ordinary work on the machine: about 56 C at 3,080 RPM, close to its target. It then ended
itself, by its own rules and with full speed verified 7 s later: the guard asked for it after two readings at or above 85 C (90, then 84 to 85).
Such spikes of one or two seconds also come at full fan speed (31 times in an hour, 25 of them a single reading 5 s apart), so they say nothing about the
curve. Hence: the guard asks after 10 s of heat, `crit_c` needs two readings in a row, and the curve is faster and can be set by the operator.

## Second watched run of revision 14 (2026-12-27)

Two hours at a constant 65 W, begun and ended with full speed verified. The curve ran five times (66 min, 19 min, then 14 to 62 s), gave up five times after 10 s of heat without an answer, and came back
four times by itself after 5 to 9 minutes at full speed. The fourth return was the last that is allowed in an hour, so the run ended itself. Both independent answers to every end came within 7.1 s of 30; no cycle was lost;
in 30 s the fan mostly moved 11 RPM. The review accepted the handback and all four returns. Not shown: thirty minutes at lower speeds, everyday work that varies, and the sound.

Much of the heat came from the session's own watcher and keeper, which read a growing folder over and over: at full fan speed the processor fell from 87 C to 49 C and from 66 W to 29 W within 18 s, in which they ended.
The newer revision lists that folder once; the next run measures it. A stuck program on a guest had been closed during the run.

## Third watched run of revision 14 (2026-12-27)

Ended after 34 minutes, because nobody confirmed being there: the fan was handed back cleanly, but the run does not count as a watched one. What it measured counts. The watcher and the keeper now use 3 % and 0.6 % of a core.
On a quiet machine (about 29 W, 65 C) the fan ran mostly at 1,800 to 2,600 RPM, but swung too much: 368 RPM in 30 s, median, of 300 allowed. Hence a wider hold band at middle speeds and a slower smoothing, tested
on the recorded temperatures. One or two busy cores alone reach 100 C for some seconds, also at full fan speed; the heat rules stay as they are.

## Fourth watched run of revision 14 (2026-12-28)

Two hours, attended, ended by its time; everything was handed back and the original settings restored byte for byte. The virtual machine answered every ping. The curve ran four times: 6, 7 and 2 minutes while the
machine was used, each ended by heat (twice the guard saw 90 C and no lasting answer to it for 10 s, with cooler readings in between; once 5 s at 95 C), then 88 minutes without a break at about 2,080 RPM and 64 C. It came back three times by itself after 5 minutes at full speed.
Between bursts of heat the fan now swings by 65 RPM in 30 s, median, so the wider hold band works. The bursts themselves, 2 to 4 s of one busy core, sent it to the top 28 times: too often for the limits. Such bursts
were also seen at full fan speed, though under another load. Hence five hot readings instead of two before the top state. Not shown: thirty minutes within the limits, and the sound.

## Fifth watched run of revision 14 (2026-12-29)

Begun with the operator there; ended by the supervising session after 45 of 65 minutes, for want of an answer in between. The machine worked at its power limit of 65 W all the time. The curve ran three times, 34 minutes together, at 80 to 82 C on
average (single readings up to 100 C) and about 4,000 RPM, moving 11 to 13 RPM in 30 s, median. The guard ended the first two for heat; both times the curve came back by itself after 5 minutes at full speed. Every answer came within 7 s of 30, and
the original settings were restored byte for byte. The operator called the sound steady and not too loud, but many devices in the room make it hard to tell them apart. Not shown: lower speeds with five readings.

The operator arranges no more quiet time: the machine is used as it is. Review 86 finds that what is missing concerns comfort and qualification, and approved permanent control for the current boot, begun by hand with the operator there for the start; the quiet half
hour is then taken from the ordinary records. It has not begun at the time of writing. Starting at boot still needs its own qualification over real restarts.

## Decisions

- 2026-12-24, operator: when hot, the fan speeds up and stock power is kept; heat never lowers the power limit.
  The test caps go back only when full fan speed (or the power state itself) cannot be verified.
- 2026-12-26, operator: ignore short spikes; the curve is the operator's to set and aims at about 80 C under load to begin with; it comes back by itself after heat;
  the software should always run and always log.
- 2026-12-27, operator: a smoother curve that gives up less often: 55:1500 65:2000 77:3650 80:4017, a return that begins warm, and no sudden drop after thermal priority. It needs a watched run of its own.
- 2026-12-29, operator: no work is paused for a test; the software is finished on the machine as it is.
- Unattended operation stays out of scope until the review has approved it (its closed list U1-U11 in review 44): approved for the current boot in review 86, not yet for a start at boot.

## Next

1. Record the operator's attended listening for the revision 13 T6.
2. The attended run of up to eight hours approved by review 47, begun 2026-12-26: temperatures at the new low speeds, returns after heat, sound.
3. Review of the stock-power session scripts (`session-r14/`, written and tested offline), then that session with the operator's own yes.
4. Unattended use, built on branch `always-on` (SCOPE.md revision 14, point 10): 288-291 and 345, the permanent watcher, start at boot, the calibration over boots and the order of shutdown,
   with a test of the installed units over simulated boots, shutdowns and losses under a real systemd (`tests/test_system.py`). The points of reviews 46 to 80 are made on branch `unattended`; review 81 left none open and approved unattended use after a clean attended run, with a separate qualification over a real restart.
