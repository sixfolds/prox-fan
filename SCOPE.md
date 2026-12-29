# prox-fan: scope of work (revision 13)

Host: prox, Dell OptiPlex Micro Plus 7010, i9-13900, BIOS 1.37.0, PVE 9.3, kernel 7.0.14-33-pve,
systemd 257.13, python3 3.13, Secure Boot disabled, stock `dell_smm_hwmon` srcversion 8458A40D2AFB98EBD7A8045.
Revision 8, 2026-12-23, after
gpt-6.3-astra reviews 1-7 (review r1, `-r2-result.md`,
`-r3-result.md`, `-r4.md`, `-r5.md`, `-r6.md`, `-r7.md`, all CHANGES REQUIRED; review 7 found no P0 and one
test-plan P1). Review 8 (`-r8.md`) approved revision 8 with four P2s. T0, T1 and T2a then passed on prox; T2b
found `intel-rapl-mmio:0` disabled with 0 W limits (finding 123's case). Revision 9 leaves such a zone as found
and closes P2s 121, 122 and 124. Review 9 (`-r9.md`, CHANGES REQUIRED, no P0) agreed with leaving the zone;
revision 10 fixes its P1s 125-127 (a test, the T2a and T2b criteria) and P2s 128-131. Goal (operator): a fan controller with a smooth fan curve that
works on Proxmox/Debian. No test runs until gpt-6.3-astra approves.

**Revision 12 (2026-12-24).** The supervised revision 11 session (T0 and start passed) ended in T6 105 s after
verification with the controller's own fault "fan below expected speed (1313 RPM, expected about 2178)"; recovery
verified, then a reviewed close (review 25): T9 PASS, stock power restored, curve control inhibited.
- **Cause.** The averaging fan model was wrong. In both T6 records the fan holds a constant speed while the states
  alternate, whatever that speed is; each extra second in state 2 adds about 335 RPM and each extra second in state 1
  takes about 330 off, and it stays there (cycles
  that the first record's 1 s poll missed read as exceptions). Under 2,000 RPM alternating also drifts up, 5-37 RPM/s. So a
  state is a direction, not a speed: the duty sets how fast the speed changes, not where it settles. Under 50 % duty
  the fan runs down to its low end (seen at 1,070 RPM with a 1,700 RPM target); over it, up. The feedback of revision
  11 is limited to 500 RPM of demand, which is under 18 % of duty, so it could not hold the balance.
- **Identified response** (review 26's fit, checked again here on both records). With +1 for state 2 and -1 for state 1,
  the speed changes in a second by about 91, 191, 54 and 9 RPM times the last four commands: 345 RPM/s while a state is
  held, 55 RPM of ripple while the states alternate. From any cycle at 2,000-3,500 RPM it predicts the speed 4 s later
  within 36 RPM (rms, revision 10's record, 293 cases) and 67 (revision 11's, 14 cases). Outside that range it is only
  approximate: alternating drifts up about 33 RPM/s under 2,000 RPM and down about 20 RPM/s over 3,500.
- **Control** (`modulation` "ramp", replacing "sigma_delta" and every `fb_*` key; needs `tick_s` 1): each tick the speed
  the fan is heading for is the measured speed plus what the states held in the last three seconds have still to deliver
  (`RAMP_PENDING`, the share of `ramp_rpm_s` 345 left after 1, 2 and 3 s; each state counts for the time it really held, from
  the moment its write returned). A state is kept for at least half a tick, and missed cycle slots are skipped, not made up. The states alternate while the mean of that alternation is within
  `ramp_hold_rpm` 220 of the target; otherwise the state toward the target is commanded. At or beyond an end that end is
  held. Nothing is accumulated, so nothing has to be unwound.
- **High band:** from a target of `ramp_high_rpm` 3,650 up, the top state is held until the target is under 3,550. Review 27
  showed why: over 3,500 RPM the fan sinks 20-30 RPM/s while the states alternate, so a target of 3,730-3,950 needed a 345
  RPM step about every 11 s for ever. The fan then runs about 13.2 % over the target at most (calibrated high).
- **Review 26** (CHANGES REQUIRED, no P0). Its P1: the first draft's estimate (a ramp with a 3 s lag, corrected by 0.4 of
  the error) could repeat a 400 RPM swing for ever at a constant target, because it mistimed the real response. Its
  suggested lag of 1.5 s still swung in some simulated cases, so the lag model was dropped for the estimate above. A search over
  every session target with random starts (21,840 runs: end drift 0-40 RPM/s, rate +/-20 %, high band included) leaves no
  30 s swing median over 66 RPM and no mean error over 13.2 %; without drift a 30 % faster fan swings in 6 % of runs. The other findings: `valid_timeout_s` 5 (no complete
  valid cycle, whichever readings fail in turn, is a fault); session `shortfall_ratio` 0.75; tests of the T6 limits
  themselves; session records bound to the guard invocation; a T9 close when no controller ever resumed.
- **Review 27** (CHANGES REQUIRED, no P0): the high band above; the valid-cycle deadline is checked before each write, so a
  late success cannot clear it; the state record follows the real write times; T8d's own controller is recorded for
  T9; the slow-SMM check covers the kernel journal back to the driver load (the driver warns once per load) at start and T6.
- **Expected speed** for the shortfall fault: a fan ramping toward the demand at the same rate, with the 5 s lag of the
  measured average. It never uses the measured speed. A fan that stays slower than expected, but over
  `shortfall_ratio` of it, is not a fault: at the session's 0.75 up to 25 % fewer RPM than asked (0.6 by default: 40 %)
  is left to the temperature limits, which do not depend on it. Stuck at the firmware's 1,910 RPM it is found only while
  more than about 2,550 RPM is asked (about 50 C on the session curve).
- **Revision 13** (after the revision 12 session; the only controller changes):
  - **Thermal priority needs `thermal_enter_n` 2 consecutive readings** at or above `thermal_high_c` (an unreadable temperature, a
    lower reading or a gap over 2.5 ticks restarts the count). In T6 eight single 1 s readings of 70-74 C, each with 50-56 C on both
    sides, surged the fan by about 1,000 RPM and alone caused the p95 failure (1,045 RPM; without the windows they touch, 431 at
    most). Heat over consecutive readings takes priority one second later; heat alternating just over and
    under 70 C does not take it, and only the curve speeds the fan up (from 55 C the top state after about 35 s; review 30, 222). The curve, `hot_c`, `crit_c` (one reading), the guard and recovery are unchanged.
  - The final deadline check runs after every normal return of a cycle, startup verification included (review 28, 219).
  - T9 settles for 3 min, with every check running, before its unchanged 5 min stability window (limit 2.0 C).
- **Unchanged since revision 11:** hot, critical, floor, reading timeouts, write-safety, recovery, guard, probe and
  calibration code; the driver; the units. T6 criteria unchanged.
- **Session curve:** a straight line 45 C 2,200 RPM to 70 C 4,017 RPM with `ema_tau_s` 30, in place of the steep
  65-70 C segment, which turned 1.7 C of reading noise into large target movement. The low end is 2,200 because the fan
  drifts under 2,000 (at 1,570-1,790 RPM the simulated drifting fan exceeds the 300 RPM median); the firmware itself runs
  1,910 at idle. A quieter low end would need its own qualification.
- **Simulation** (`session-r11/rampsim.py`, the real controller class, results in `rampsim-results.txt`): fifteen fans
  (the fitted response with +/-10 %, +20 % rate and end drift of 20 and 30 RPM/s; a plain ramp with rate, skew, lag, jitter and
  drift variations) at ten plateaus from 44 to 69 C, a 62-68 C wave, the temperatures recorded in the revision 12 T6 and two heat
  loops: all 210 within the T6 limits. The replay with the old single-reading rule gives p95 1,072 RPM (measured: 1,045), with the
  new rule 55; it takes the temperatures as recorded, whatever the simulated fan does. One
  exploratory case, 60 C with 5 s at 70 C every 2 min, mostly exceeds them (medians up to 372 RPM): thermal priority must surge
  the fan each time. If the host does that at 30 W, T6 fails. The heat loops are
  illustrations only: assumed time constant, no power input, one noise seed; they do not predict the host's temperature.
  One extra step is 345-415 RPM peak to peak, so 30 s windows with a step exceed 300; T6 fails if 26 of the 50 have one (at 25 the two middle values decide).
- **Known smoothness limits** (review 28, simulated, not blocking): a temperature swinging 62-68 C with a period of 105-115 s
  crosses the high band often enough to fail the 300 RPM median; a target just under the band can repeat a 400 RPM step for
  one exact drift and rate. If the hardware shows either, `ema_tau_s` 40 and `ramp_hold_rpm` 230 are the candidates to test
  offline first.

**Revision 11 (2026-12-24, superseded control law).** Review 10 approved revision 10; the 2026-12-24 session (`RESULTS-20261224.md`) and
review 12 (`-r12.md`, CHANGES REQUIRED, no P0) showed the curve hunting (median 30 s swing about 714 RPM; worst
rolling 5-min tracking 15.24 %). The T6 record shows why: between the levels the fan follows the duty of the
last 15-20 s (correlation 0.7), answers a command 1-2 s late, and slews about 220 RPM/s, so it partly integrates
any duty error. Revision 11 (`bin/prox-fan`; driver, probe and calibration unchanged; of the units only the test load changed,
to log `workers started <n>` once every worker exists):
- **Measured-speed feedback** (r12 spec 1-3): demand = target + correction, the correction being
  `fb_gain` 0.5 times the error between target and the 5 s measured-RPM EMA beyond a +/-`fb_deadband_rpm` 100
  deadband, plus an integral of that term over `fb_int_s` 30 s, together limited to +/-`fb_limit_rpm` 500
  (anti-windup), demand clamped to the levels. The integral is an addition to r12's spec: in the T6-based fan
  model proportional-only feedback left up to 15.6 % mean error at low speed; with the integral the worst
  rolling 5-min error was 1.3-5.3 % in that earlier model (fixed temperatures, verification time included;
  superseded by the session simulation below) (`fb_int_s` 0 restores proportional only). The modulator integrates the
  previous demand against the commanded level and uses the current demand for both candidates; the published
  `target_rpm` stays the original curve target.
- **Thermal priority** (spec 4; two readings since revision 13): at raw temperature >= `thermal_high_c` 70 the top state at once, modulation
  error and integral cleared, held until <= `thermal_release_c` 67 for `thermal_release_s` 5 s. hot_c, crit_c,
  the guard and recovery are unchanged and independent of it.
- **Write safety** (spec 5, r10 finding 130): observation ages are checked again inside the hardware lock
  immediately before each operating write (`guarded_write(pre=)`); the heat and fan-speed timers and the
  zero-RPM count advance once per observation (`_check`), the deadline-only check (`_check_ages`) elsewhere.
- **Telemetry** (spec 6): each record adds `meas_ema_rpm`, `demand_rpm`, `err`, `fb_i`, `transitions`,
  `thermal_high`; every controller cycle is appended to `/run/prox-fan/cycles.jsonl` (`cycle_log`, rotated at
  20 MB, failures logged once and never end control).
- **Guard** (r10 finding 133): the full-speed-loss timer starts at the low reading itself (`rpm_ok_at`).
- Tests: 154 (23 new; `test_fan_stopped` now requires one count per observation); session helpers 19
  (`session-r11/test_r11.py`, on the recorded T2b, capped and 0x1B2 records) and 37 script fixture checks
  (`session-r11/test_lib.sh`: fake sysfs, /run and /proc with fake prox-fan, systemctl and journalctl).
- **Review 14** (`-r14.md`, CHANGES REQUIRED, no P0) fixes: start takes the guard invocation before the lock
  and, under the lock, checks inhibit, reading age and a fresh healthy guard of that invocation before the
  override write and again before taking ownership, with the reading time taken before the reads (149); the
  thermal release is timed on the temperature reading's own time, restarts after a missing reading or a gap over
  2.5 ticks, and entry on an invalid cycle clears modulation state (150); a cycle log that cannot be created is
  logged, flagged `cycle_log_unavailable` in status and never ends control (151). Simulation (152, `slewsim2.py`, replaced by
  `rampsim.py` in revision 12): session settings (hot_c 70 for 10 s, crit_c 80, start under 65 C), only verified
  curve operation counted, 1,800 s and 50 windows. Worst 5-min tracking error, P + I 30 s: 11.5 % at 52 C, 10.0 at
  60, 7.5 at 63, 4.1 at 67, 2.3 at 69, 4.4 under a 58-66 C wander; no feedback: 12.3, 16.2, 13.4, 11.6, 4.8, 9.2.
  A 64-71 C wander trips hot_c at 113 s in every variant, so the session ends there (the hot_c 88 counterfactual
  is labelled as such). The 30 s swing median exceeds T6's 300 RPM at steady 60 C (318-357) and 63 C (391-431)
  and under the 58-66 C wander (530-564), and its p95 reaches about 1,000 RPM under a wander: T6 is a real
  qualification attempt that may fail and end the session (review 15, criteria unchanged).
- **Review 15** (`-r15.md`, CHANGES REQUIRED, no P0) fixes: start refuses a failed guard-identity lookup instead
  of letting a second lookup replace it (160); acquisition is re-checked after the synchronous ownership write,
  immediately before manual control, and the inhibit and age checks follow the guard-record read (161); a
  regression drives `run()` with a cycle log that cannot be created (151). Tests: 158 controller, 21 helper,
  72 script fixture checks (a marked private fixture root that lib.sh, caps.sh and watch-post.sh require; a
  fake `sleep` as the controlled clock; independent failure switches; RAPL that follows the simulated limits).
- **Review 13** (`-r13.md`, CHANGES REQUIRED, no P0) fixes: thermal state updated from every observation before
  verification, invalid-cycle returns and reassertion, an unreadable temperature breaking the release run, a
  reassertion under thermal priority writing the top state directly (136); the reassertion re-checks
  observation ages and the inhibit between its two SMM calls, and start re-reads temperature and fan under the
  lock right before the override write (137); forced-high cycles carry the top state as the effective demand,
  so release starts with no modulation debt (138); the cycle log goes through a bounded queue to a daemon
  writer, with `seq`, and `cycle_seq`, `cycle_dropped`, `cycle_errors` in every status record (139); conditional
  integration never winds further into saturation of the correction or the levels (140). Status publication
  (`status.json`, fsync) stays synchronous: the guard, load units and resume read it for freshness.

## Revision 14: everyday use at stock power (written and tested offline; NOT approved, NOT installed, never run)

**Why.** Revision 13 passed its session, but only under 30 W caps. At stock power (65/175 W) the host was recorded at 71-97 C with the
fan at full speed, so there the curve's heat limits are normal, not faults. In the test configuration `hot_c`, `crit_c` and the
guard's temperature rules end control with an inhibit: safe, but the first real load would end the curve until a review.
The operator's rule stands: heat never lowers power, the fan answers it.

**What.** Heat ends control through the existing end of control, at verified full speed, without an inhibit (a *yield*). The fan stays there
until the CPU has been cool for long enough (point 9), or with `fan return off` until an operator types `fan on`. Every real fault still inhibits. All of it hangs on one key, `heat_yields` (default false): without it
controller and guard keep revision 13's rules (the exceptions are listed below). Review 31 agreed the design with changes (227-237); reviews 32 to 35 read the code and required more (240-287 built since; 288-295 open, below). Review 36 approved the code for planning the session, with one more change (296, built).

**Return after heat.** The operator asked for it on 2026-12-26 (review 44 agreed the design with changes: point 9). The stock-power session runs without it.

1. **One configuration.** `heat_yields` is accepted only with exactly `everyday()`: this calibration, revision 13's session control settings
   (shortfall 0.75; ramp 345) but for `ema_tau_s` 45 and, from 2,000 up to 3,000 RPM, a hold band of 275 instead of 220 (below), thermal priority 85/81 C (five readings, below),
   `start_max_c` 75, `hot_c` 90 for 10 s, `crit_c` 95 for 5 s (`crit_hold_s`; a test configuration allows one reading only), a mandatory guard and no guard power limit (235). Both processes publish the hash of
   what they run (`policy`); control starts and continues only with a guard of the same policy. Probe and calibration refuse it.
   The curve is the operator's (`fan curve`), by default 55 C 1,500, 65 C 2,000, 77 C 3,650 and 80 C 4,017 RPM (operator, 2026-12-27; 70 C 2,000, 80 C 3,200 and 86 C 4,017 before): about 80 C under load is its aim, not a promise, since
   at high power even full speed cannot hold it. At no temperature is it slower than 60 C the lower level, 75 C 2,000 RPM, 86 C the top (review 44). It is part of the policy hash.
   **Smoother** (operator, 2026-12-27; no limit is changed by it): while thermal priority holds the top state the target is the top speed too, so afterwards the speed comes down from there at `slew_down_rpm_s` instead of in one drop. A return
   begins with a smoothed temperature of 86 C (`WARM_C`), or the reading if that is higher, so that work that goes on does not find the fan slowed down. Each return records what admitted it: its temperature, the times of full speed, the record of the guard that allowed it and the last one before the override went off.
2. **Yield** (`Controller._heat`): `crit_c` for 5 s by readings that follow each other (at most 2.5 s apart, none lower or missing; review 48), `hot_c` held for `hot_hold_s`, complete observations without a break at or above 85 C for 30 s
   with the top state written (236, 250), or the guard's request. Only from verified control and a complete valid observation, and only after every fault of the same
   observation was judged, the guard's included (227, 241); otherwise it is a fault. `run` then ends with status 8 (`SuccessExitStatus`).
3. **The end of a run** (242): an everyday start records its invocation and nonce before the override goes off, or refuses (249); its end is recorded when its own
   recovery is over. `ExecStopPost` (`run-ended`) restores as always and inhibits any everyday end that is not such a recorded stop, yield or refusal: a kill or a watchdog.
   Only this hook confirms an end, with full speed verified again and no inhibit, and only then does `fan` show heat as the reason. `resume` does not abort a start whose own confirmed end
   is a refusal, a yield or a stop from outside, once the stop hook has left (265, 275). A stop signal is only noted and looked at between two cycles and before each step of a start, so it cannot replace a fault and a start asked to stop takes no further control (263, 283). A test run ends as in revision 13.
4. **Guard** (`Guard._answer`) replaces the two temperature rules. Two obligations, each 30 s from its first observation, never restarted (228, 229):
   - *heat* at or above 90 C: answered by verified full speed or 3 s of cooler readings without a gap (`HEAT_COOL_S`, for the watcher as well; it was 5 s, and spikes a few seconds apart passed for one long heat). A reading that is still hot 10 s after the first makes it ask the controller to yield.
   - *no curve control* (two observations without a live record of a starting or running controller): answered only by verified full speed, three readings at
     4,500 RPM or more, each followed by the override read Enabled. Cooling or a returning controller does not clear it.
   An answer after its 30 s is an emergency all the same (240). Once answered, full speed must stay (233): the override read Disabled is an emergency at once, a slower
   fan after 5 s, an unreadable override after 10 s. The controller publishes its record before it turns the override off, and an `ending` record as soon as it ends.
5. **Health and readiness** (234, 247, 248): with nobody in control, `healthy` needs the full speed of this very observation, so one bad reading ends a start or a disarm.
   Heat at verified full speed is neither an emergency nor pending, and does not keep a guard from starting; `healthy` still needs under 90 C. The controller faults when
   its guard has an emergency or its records are 5 s apart by their own time, the start included (276). Test and everyday mode refuse each other's guard, whether or not they require one: a guard unit that is not
   known to be down must show its mode by a fresh record of its own (253, 269, 282).
6. **Power caps as the last resort** (233, 243-246): `cap_power` lowers both limits of every enabled package zone to 30 W. It lowers only what it could read, so it cannot raise
   anything, one bad zone does not stop the others, and it counts as applied only when sysfs and MSR 0x610 both say so. When: 30 s after a recovery began or last
   verified cooling, by itself or by the guard, its own aborts included (`full_at`, 274, 285); and at the end of every recovery that fails, again if the first attempt was not verified. `CapFallback` does it from a thread of its own that makes
   no fan, SMM or BIOS call: a hung driver does not hold up the caps, hung caps do not hold up the recovery, and without a thread the recovery's own loops do it (257, 261). No deadline is shared between processes (259, 260): the guard gives
   its abort what is already due, publishes the abort's own deadline before and during it for its stop hook (273), keeps it due if the abort achieved neither full speed nor caps, and goes on watching the fan whatever
   the abort could confirm (278). It also watches itself: an observation that takes 15 s caps the power before the watchdog kills it at 20 s and is an emergency (258, 279). An attempt is claimed under a lock against the deadline of that
   moment, so none begins after a verified recovery (272). A recovery during which caps were tried is not a clean one, even if the fan came back. Never for heat alone; an operator restores the limits.
7. **`fan on` / `fan off`** hold one admission lock from their first look to their last (231, 251); protection never takes it. On = everything that could refuse the start is
   checked first, then the everyday configuration is saved, the guard started and healthy, `resume`. "Already on" only for the verified everyday curve. Off = stop, then the
   acknowledged guard-disarm, or without a guard the ordinary recovery; success only with verified full speed (252). The guard takes a disarm itself, at the end of an observation
   that allows it and while the asking process holds the lock of this one request (281); otherwise it goes on, and `fan off` says that the curve is off and the guard stays (262, 264). Its stop hook verifies full speed once more before it acknowledges, with its own caps armed first (277).
8. **After a reboot** the calibration of this boot is gone and `fan on` refuses. The override is expected to be Enabled then, but a reset while the
   curve runs may leave it Disabled with the firmware's own fan control: check with `fan` (237).
9. **The boost** (`Run`, `Rest`; `auto_return`, by default on). After a yield the same process goes through the same recovery, but does not end: `recovering` is published before control is
   released and `boost` only after full speed was verified. In the boost it owns nothing and commands nothing; heat is no fault there. Lost full speed, a silent or changed guard, unreadable
   sensors or an inhibit are faults as in control. It takes control again, with a new `Controller` and every check of an ordinary start, when at least 5 minutes at verified full speed without a gap, by its own readings and by the guard's (393), have passed, the time-weighted
   mean of the last complete minute is at or under 78 C (review 49; it was 72 C, which a steady 65 W never reaches, not even at full speed), the last two readings are under `start_max_c`, and neither the guard nor, with `always`, the watcher waits for anything (`Cooling`, 382). Right before the
   override goes off, full speed is read once more: anything else there is lost cooling, a fault (379). The return is reserved first: at most 4 in any hour and 24 in any day, kept on disk over restarts and boots. A
   return of an earlier boot is counted as old as this boot, never older; no calendar is asked. Only `prox-fan returns begin`, by hand, begins that record; missing or damaged, it allows nothing (383). Refused for heat, it tries again a minute
   later; any other refusal (no allowance left, 384, without `always`; changed settings; an unusable record of returns) ends the run as an ordinary yield at full speed, until somebody turns it on. A stop ends it at any stage, also between two
   commands of one cycle (385). Nothing returns after the process has died. `fan on` gives a machine at work to the curve by the same rule, as the running guard has seen it; one at or under 65 C at once.
   An attended run has a **lease** (`lease.json` in the run folder, 387, 391): a controller that began with one reads it in every cycle, before every operating write and before a return, and stops when it is over, taken back or gone, or when the attendance that it names was not renewed. A start that was submitted with one never runs without it. The watcher takes it back with every trip and stop.
   Each start has a number (`gen`), published with every record, so that guard and watcher owe every one of its ends their 30 s, also of a start they never saw or that systemd was already stopping (294); the last word of a run, `stopped`, names its start too (review 47). Each such duty names its start (392).

10. **Always on** (`always`, off by default; `fan always on`). For use with nobody there. NOT approved, not installed.
   - **A permanent watcher**, `prox-fan-watch.service`: `session-r14/protect.py watch always` from its own copy in `/usr/local/lib/prox-fan`, with its own readings, judgement, 30 s deadlines, abort and
     power caps, as in the attended session, but without attendance, keeper and session. A silent guest, a busy host or a power state other than stock lowers no power there: with control running the last is a trip to full speed,
     with an inhibit. It runs whether the curve is on or not, so somebody still looks after the guard has died (243) or a recovery command was killed (290).
   - **Each supervises the other.** With `always` the controller takes no control unless this watcher reported in the last 3 s and waits for nothing, by a reading of the power limits that began in those 3 s as well (406), and ends as a fault when it was silent for 8 s; the guard raises an emergency when control goes
     on 4 s longer. The watcher trips on a silent guard or controller. When it dies, its stop hook goes on with its deadlines, and systemd starts it again (396): only the watcher, never the curve, which its
     end has inhibited. A duty that nobody answered yet stays on the disk and the next watcher takes it over by its own deadline; a hook that still owes something asks for that watcher itself.
   - **A reserve** (397, 405): the permanent watcher keeps a second process beside it with every thread already started. It does nothing until the watcher is gone, however that happens; from that moment it keeps the deadlines, the old ones
     on the disk included, and lowers the power when one passes. It aborts and inhibits nothing, which is the stop hook's, and it stays until nothing is owed or a later watcher has a reserve of its own. Without it no start is admitted. The command that
     retires the watcher waits only as long as the watcher lives.
   - **Stock power is a condition of a start** (review 46): with `always` neither the first start nor a return is admitted unless the watcher reads the stock limits just then. Other limits lower no power and restore none; the start waits.
   - **What the watcher owes is told to its reserve** (410): at once and every second through the reserve's own input, so that no deadline depends on a disk. The reserve counts as there only while it answers for every duty, not older than 6 s. When the watcher is
     gone it goes on with what it was told, by the old deadlines, and a later reserve relieves it only when that one holds all of it.
   - **Changes of review 49:** a failed temperature reading is no cooler one for the watcher (411) and begins the 10 s at 90 C of the controller anew (412); every age at an acquisition is judged by one clock at the end, after whatever may wait for a disk (406);
     a return is tried again only if the guard's own good record says that it is not cool enough, and is refused when that record is missing or inconsistent (413); a session counts as left while a job, a process or a restoration of it is there (399); every
     automatic yield is in the cycle log once, also one that a stop cuts short (403); an end whose start is not named gets its name from the controller's record of its run, for the same deadline (408); a start without a name proves nothing (371).
   - **Changes of review 50:** the reserve keeps the deadlines it took over from its first moment on; whether the watcher retired, and whether a later one is there, is read
     beside that and holds up nothing (414), and only a later reserve that spoke within the last seconds relieves it (410). A duty that was answered before its start was
     known by its whole name gets that name afterwards and is not owed again (408). A start is worth another try only when nothing but the heat stands against it (413). The
     10 s at 90 C count by the times of the temperatures, over complete observations without a gap, in the controller and in the evidence alike (412). Whatever keeps the
     units of a session from being listed or read counts as a session that is still there (399).
   - **Changes of reviews 51 and 52:** the last word of a resting controller that does not say after which start it was is owed for at once, by the time it was seen, and so it is
     with the reserve as well (418); the record of its run may name it later, whoever is in control by then, or show that it was the one owed for before: then it is withdrawn
     (408). The first record of a duty never replaces one that is there (416). A start reads the guard's record once for its first decision: one that cannot be read, or is of
     other settings, is a refusal and no heat (413). An unusable record of returns ends the authority to return at once, also while it is warm (415). The nonce of a run is the one
     that was used up under the lock (417). A cycle that a failed write made invalid begins the 10 s at 90 C anew (419).
   - **Changes of review 53:** no duty is ever withdrawn, which replaces the withdrawal above: an end that turns out to be the one owed for before is one more proof of it, by its own
     deadline, and the full speed that was established goes on being watched meanwhile (420). In permanent use a duty that was answered leaves no file, whatever was still on its way to
     the disk (421); the last eight answers whose start is not known yet are kept in memory, and the journal says the name, the duty and its answer when it is known (408). An emergency of
     the guard at any look during a return is a fault, by that look alone, whatever else refuses or was asked for (422, 423). The reserve that owes nothing any more
     clears up like the watcher and the hook before it ends (421, review 54).
   - **Changes of review 55:** the files of answered duties go away at once when a process of the permanent watch ends, before it waits for its own writes, and a write that was prepared
     earlier cannot bring one back (424). A duty that is gone again between the look at the folder and at the file was answered by another process, and is no unreadable one (425). Every
     look at the guard's record on the way back to the curve goes through no_emergency(), the one of the boost as well (426).
   - **Changes of review 56,** the first by a design agreed with the reviewer beforehand, which replaces what reviews 53 to 55 added about the files of answered duties. Without the death of
     a protecting process every deadline holds as before. **When one dies, the others enforce what it owed no later than 6 s after the original deadline.** So a duty about cooling that was
     taken over leaves at least 6 s for three readings of one's own, and one that was answered already ends there and not in caps (424, 428, 429). The files are best effort: a file of an
     answered duty that comes back is removed again. The end of a watcher counts from its last complete round of judgement, which its reserve and its heartbeat know (427). A damaged duty,
     from a file or the pipe, is an unreadable one, due at once, and holds up no other (430). An emergency in any record of the expected guard counts, whatever else is wrong with it (431).
     Every age before a start is judged after the last lookup (432). A return asks the guard again after its reservation, and once more at the very end (433).
   - **Changes of review 57:** what the watcher tells its reserve counts from the first reading of a loss that it has not concluded yet (434). Heat that the guard reports after the
     reservation of a return hides no other refusal (435). The watcher is ready only once it has read what others left on the disk, and an old duty that is found later is answered by the full
     speed that this process has seen since that duty began (436). Each duty in the pipe names one file, and no other duty does (437).
   - **Changes of review 58:** a duty folder that cannot be read is not an empty one: no start and no retirement until it was read (436). A name in the pipe is the exact path of its
     file (437). A loss is owed from the first sign of it, whichever sign is confirmed first (438).
   - **Changes of review 59:** the reserve keeps every deadline that it is told of from then on, by its own readings and while the watcher is still there: a watcher that stands still delays
     nothing, and its end begins no new time for what the reserve holds already (439). What the watcher answered is taken back at once, and no start is admitted until the reserve owes
     nothing either. A damaged time in the pipe or in a record is no time: the last sound one stands (440).
   - **Changes of review 60:** every line of the pipe carries a digest. One that is not just as the watcher wrote it says nothing and ends nothing, and what came before it stands: this replaces
     every check of single fields there (430, 437, 440 to 442). Every change of what the watcher owes is counted, and the reserve counts as there only while its last answer is to the count
     of just then (439).
   - **Changes of review 61:** what the watcher tells its reserve and its heartbeat is all of one moment: the duties, their count and the judgement (443). Before the override goes off, and at
     every look of `fan on`, the reserve's own last answer is read as well: by the same watcher's reserve, alive, to the same count, holding nothing and under 6 s old by the clock of the end; and
     the watcher must have judged a whole round since the guard is well (444).
   - **Changes of review 62:** a process that has ended counts as gone although its parent has not taken note yet (444). Each decision reads the guard once, after the watcher and its reserve, and
     takes everything from that one record: an emergency first, then the temperature, the rest and since when it is well (445, 446). A judgement counts only from before the watcher's own report
     (447).
   - **Changes of review 63:** before a start is submitted, one record of the guard decides, read after the watcher and its reserve. The heat is worth another try at boot only if these are at rest
     and that same record shows nothing else (448). `fan on` waits for the watcher also when the guard is not healthy any more, 45 s at most. In permanent use the first start, too, goes on only
     from full speed that is still there, else it is a fault with an inhibit (449); and a reading of the power limits counts only from before the watcher's own report (450).
   - **Changes of review 64:** that record of the guard must also say itself whether the machine is cool, must not be healthy and hot at once, and it and the watcher's must still be fresh after the last
     lookup and the temperature reading; else the start is refused for good (448). The second wait of `fan on` ends 45 s after it began, a new start of the watcher included. In permanent use the start's own
     readings must show full speed before heat is any reason to try again (451).
   - **Changes of review 65:** the emergency caps have their threads for both power interfaces of this machine from the start, also for one that is not there yet when the watcher or its reserve begins, and look for
     nothing when they are due (452). A deadline that the permanent watcher itself saw late is an inhibit, tried until it is on the disk: a cooling failure wants a review although the cooling came back, after the
     next boot too (453). The record of the guard must be whole and fresh for a cold start as well, and the second wait of `fan on` asks for nothing once its 45 s are over (448).
   - **Changes of review 66:** a guard's record that says healthy at 90 C or more counts nowhere, neither for a start nor at any later look on the way to control (448, 454). A deadline of the permanent watcher
     that is answered late, by caps that were due for another one, is an inhibit of its own as well (453). An inhibit counts as written once its name is on the disk too; else the next way to write it is tried (455).
   - **Changes of review 67:** in permanent use every look at the guard on the way to control wants its whole record, with nothing pending or owed (457); once control has begun it may owe something. A watcher that
     is asked to retire tries at once to write the reason of a missed deadline, and every 3 s from then on (456).
   - **Changes of review 68:** what is still owed and what is still to be written are looked at in one moment before the watcher retires, and the reasons in force once more after that (458). The reason of a missed deadline
     stays in the inhibit until the operator has read it, once, however many others come after it (459).
   - **Changes of review 69:** the last look at the reasons in force comes before the ages are judged, and no duty may have come or been answered since before it (460). An inhibit that cannot be read is never replaced (461);
     an open run, an unfinished review or a failed handback that cannot be looked for counts as there.
   - **Change of review 70:** the 5 minutes at full speed begin anew, for the controller and for the guard, when either had no reading of the fan for `rpm_timeout_s`, also when that was between the decision to return and
     the check under the lock (462).
   - **Changes of review 71:** the 5 minutes begin with the first reading of the boost itself (462). The guard's word that the machine is cool counts only while it saw full speed less than `rpm_timeout_s` ago, however new its
     record is: too long ago is worth another try, as heat is; a record that does not say so is a refusal, and after the return is published either is (463).
   - **Changes of review 72:** a record in which the guard calls the machine cool must give the times at full speed that this is about, wherever a guard is asked for: a warm machine hides that no more,
     and after the return is published only a null says that the guard has seen the start, not a missing word (463). The guard's word on heat and full speed counts only while its record is still
     fresh after the lookup of its process: one that grew too old meanwhile is a refusal, not worth another try (464). The smoother curve was accepted for an attended run.
   - **Changes of review 73:** such a record must show all that the rule itself asks for: 5 minutes between its two times of full speed, the fan at full speed, the temperature under 75 C and the mean of the
     minute at or under 78 C. Otherwise it is no record of this guard, for the boost too (465).
   - **Changes of review 74:** the same for all that a record of an everyday guard concludes: a time at full speed needs both its times and a fan at full speed, health needs a temperature under 90 C and a
     fan speed that a guard accepts. So heat is worth another try only by a record that shows the full speed it speaks of (466). The attended run was approved, with conditions.
   - **Changes of review 75:** before a start or a return is published, a healthy guard must also count full speed at that moment: it sees no control, so it has nothing else to be healthy by. Otherwise
     that is a refusal, also when the machine is warm (467). The attended run was approved with the commit of review 75.
   - **Changes of review 76:** a temperature, a mean or a fan speed that the reading of the sensors would refuse makes the guard's record none of this guard; both ask the same limits (468).
   - **Changes of review 77:** the guard also tells since when every single observation of it fitted a cool machine at full speed (`rest`), and goes on with that when it sees the start. The last look of a
     return, before the override goes off, wants that row of observations to be the one that allowed the return; a reading that was missed or slow in between ends it (469). Records that only a damaged
     memory or a forger could write are out of scope from here on, by the word of the reviewer.
   - **Changes of review 78:** a guard or a permanent watcher that cannot publish what it saw takes back its record before that: the file stays, for all that protects, but its time becomes 0, and by such a record nothing starts
     and nothing returns, until the next one is there (470). A record that could not be written leaves no file behind.
   - **Changes of review 79:** a guard that can neither renew its record nor take it back ends, for a record counts only while its writer lives (470); the permanent watcher then trips, which asks for full
     speed. The limit of that is accepted: a `/run` that turns read-only between the publication of a start and the next second. A record that was taken back starts no experiment and no load either (471).
   - **Changes of review 80:** an experiment asks for the inhibit and the guard once more after the look for the file of its first command (472), and a load that is about to start looks for the inhibit before it
     reads the records, not after, and judges their age last (473). U4 is met since this review; both points are of test commands that everyday use refuses.
   - **Found in the attended run of 2026-12-27:** the watcher and the keeper each used most of a CPU core, to look twice a second for the answer to every deadline that was ever answered in a session, one
     look at the whole folder for each. Now it is one look for all of them. In permanent use there was no such cost: there an answered deadline leaves no file.
   - **Fewer corrections at middle speeds** (watched run 7, 2026-12-27): at targets of 1,500 to 2,650 RPM the median swing in 30 s was 368 RPM, over the limit of 300. A correction is a whole second of a
     state, 345 RPM, and the small wandering of target and fan asked for one in half of all windows. Everyday use now smooths the temperature over 45 s instead of 30, and holds a speed within 275 RPM of a
     target from 2,000 up to 3,000 RPM; elsewhere, and in tests, 220 stays. Over the recorded temperatures with the recorded leftovers of the fan, simulated: all ten medians within 300 (three with 220 and 30 s,
     four with 275 alone), and the 600 for p95 met in six of ten; with its single readings over 94 C not cut, one median is 302. The price: after a step from 65 to 80 C the top speed is asked for after 73 s instead of 49. Thermal priority was as fast
     as before.
   - **Short bursts no longer take thermal priority** (watched run 8, 2026-12-28): on a quiet machine one busy core reaches 85 to 100 C for 2 to 4 s; such bursts were also seen at full fan speed, under another load. Two such readings sent the fan from 2,000 to
     4,017 RPM, 28 times in 88 minutes, and alone made the swing miss its limits; between them it was 65 RPM, median, and in the later half hours the median was within its limit even with them. Everyday use now asks for `thermal_enter_n` 5 readings in a row, the most that is accepted: 2 of those 28
     are left. Under heavy work (run 4 and 6) the share of time with thermal priority falls, by the complete recorded readings, from 95 to 91 % and from 80 to 59 %; the curve asks for the top state there nearly always by itself. The price: heat that lasts gets the top state nominally 3 s later, about 1,000 RPM behind for
     as long. The heat rules are unchanged and do not wait for it: 5 s at 95 C and 10 s at 90 C still end control at full speed, and so do 30 s at 85 C in the top state, which now begin up to 3 s later.
     Simulated over the 88 minutes with three fans: 18 half hours, all with tracking and median within the limits, 14 with the 600 for p95; the other four are of the first half hour, just after the machine had been used (3), and one with the
     recorded leftovers of the fan (704).
     The policies are new: `43feae96d36dfedc` by hand, `de84a07f477847c9` attended with its own return, `e7ef19dbcbe2f0e4` permanent.
   - **An allowance that is used up is waited for** (U4 as amended by review 46): with `always` the run stays in the boost, writes and reserves nothing, and asks again when both limits, 4 in an hour and 24 in a day, let it; then
     everything is checked afresh. `fan` shows why and until when. An attended run ends there, as before (384).
   - **A run is open on the disk** (`everyday-open.json`, 400) from before the override goes off until its own stop hook has confirmed its end. After a power cut or a reset it is still there: `settle` inhibits, and no start is admitted until
     somebody has looked and cleared it (`prox-fan clear-inhibit`). The same goes for a review of reasons that was not finished (399): its reasons are shown and cleared with the others, once no supervised session is left; and nothing starts for permanent use beside such a session. In a session the review of a fault closes exactly the run that ended in it (407).
   - **No thread, no start** (291, 345): guard and watcher end before their first reading if a protecting thread cannot be had. The watcher has two started threads for every kind of protecting write, so that a second attempt does not
     wait for a hung first one, and what no thread can take never runs in the caller's loop. A stop hook without any thread caps the power before it does anything that may wait for the disk, and a guard whose watching thread cannot be replaced ends, so that its hook protects (397). The guard has a fresh time limit for every observation, also after one that hung and after a resolved emergency (288), and an abort that reached
     neither cooling nor caps comes again by the deadline that is still ahead (289), which is kept to the second even if the observation in between hangs (395).
   - **A boot.** (a) The watcher's unit runs `prox-fan settle` first: full speed by the BIOS, whatever driver is there; control that was never released, or a run that is still open, means the machine went down in it, and inhibits. It writes the override and nothing else: no fan command, and it does not even look for the driver, which may
     hang (401). The release is made up for by the next `fan on`, after the review.
     (b) The watcher proves full speed. (c) `prox-fan-boot.service` runs `fan boot`: `fan on` with all its checks, tried again every minute only while the CPU is too hot, as the controller or the guard itself says so (398); any other refusal ends it, at full speed; so does `fan off` while it waits, and a changed setting (404).
     It does not run with an inhibit.
   - **The calibration over boots.** `prox-fan carry`, once by the operator on the calibration's own boot, binds it to the hashes of the calibration and the probe, the machine, its board and its BIOS version and date.
     Kernel, driver, command pair and the driver's capability are compared afresh at every start. Without `carry` a calibration ends with its boot, as before.
   - **A shutdown.** By the order of the units the controller ends first (released, full speed verified), then the guard, whose `ExecStop` asks for its clean end only when systemd says the machine is stopping, then the watcher, which retires at rest.
     Whatever is not at rest goes through its stop hook, which protects and inhibits.
   - **Records.** The watcher writes every change, else a line every 10 s, into the journal; the controller's cycle records, with the reading that decided each yield (403), are limited to 40 MB; the independent logger (`ui/host.py log`) writes a line every 3 s, for 400 days at most and never into the last 2 GB.
   - The two units are installed but not enabled; enabling them is the operator's.

**Changed in the test configuration too:** the power caps of 6 and their 30 s; the admission lock; the disarm is taken by the running guard instead of its stop signal handler, needs its live requester and ends with one more look at the fan; any `systemctl stop` of the guard aborts; a stop of the
controller is looked at between two cycles; the guard's 8 h limit moved from the
unit into the guard, its start limit is 45 s, and it loads the `msr` module; the guard also counts an override unreadable for 10 s after an abort as lost monitoring; `policy`, `everyday` and three more guard fields in the records.

**Known and accepted:** starting the probe or calibration unit by hand while the curve runs still stops the curve, because `Conflicts=` acts before any check the unit could make. That is a
clean stop at verified full speed; the experiment then refuses and leaves this boot's results alone (253).

**Needed before unattended use** (reviews 34 and 35): the permanent watcher and the rest of 10, built after review 44 against its closed list U1-U11. Reviews 45 to 48 required changes; those of review 48 (371, 394-399, 401-408) are made and not reviewed yet. Built since review 44 as well: 292 (a disarm is taken aside and judged again), 293 (faults before the stop, which is looked at once more between the last two writes), 294 (a start that was over when first seen) and 295 (the guard is judged once more under the hardware lock). 

**Not in this revision:** any change to the driver, the control law or the T6 limits. For 217 and 218 the
candidate `ema_tau_s` 40 (and `ramp_hold_rpm` 230) removes the demonstrated cases in the simulation; the hardware passed the test configuration with 30 and 220, which keeps them. Everyday use has its own (45; 275 at middle speeds) since watched run 7.

**Qualification, after a code review and the operator's own yes (scripts not written):** one attended session at stock power, as outlined by reviews 31 and 32: exact files and configuration; a watcher
that knows stock power, stays to the end and has its own caps; `fan on`; idle on the curve 30 min with the T6 limits and listening; 4, then 16 threads for at most the existing load time each, each classified as completed, yielded,
ended by the load protection, or fault; for a yield: status 8 confirmed, full speed within 30 s, no inhibit, stock power unchanged, no return by itself, then `fan on` after cooling; SIGKILL (now leaves an inhibit), watchdog, clean stop, loss of the
guard; the caps path shown separately at full cooling; `fan off`. `session-r11/lib.sh` has a shell function named `fan`: new scripts must call the command by its path.

## Stock-power session (`session-r14/`; written and tested offline; needs its review and the operator's own yes)

One supervised session that runs the revision 14 curve at 65/175 W, after the requirements of review 36, the findings of reviews 37 to 39 and the design agreed in review 40. Nothing
continues by itself: every step is one command of the operator, run on the host as the unit `s14-step`.

**The protection does not depend on the product.** `protect.py` has its own readings, judgement and 30 W caps; it uses `bin/prox-fan` only for paths,
record formats, killing test loads, the inhibit and as the command `prox-fan abort`.

**What counts as a hazard** (review 40). N is this machine on any other day: the BIOS holds full speed, 65/175 W, no curve. While a controller exists or may exist, the
full protection below applies. To bring stock power back with nothing of prox-fan left, and to end the session, lead from a safer state to N: a failure there is an error
to report, not an emergency. A restoration that could still write keeps every later curve and load from starting.

| Process | What it does | When it dies or hangs |
|---|---|---|
| `s14-watch` (`Type=notify`, watchdog 10 s) | reads temperature, fan, override, power limits, critical status, systemd, VM 100 and the host, each in its own thread; judges; trips; caps | its stop hook and the keeper both abort and cap; the keeper then does all the watcher did |
| `s14-keeper` (the same) | watches the watcher; reads the fan and the temperature only while something is owed; caps; the full monitor once the watcher is gone or retired | its stop hook and the watcher both abort and cap |
| stop hooks | any end but an acknowledged retirement: kill loads, inhibit, abort, stay up to 150 s until the cooling or the caps are verified | the other process |

- **What is owed is kept in each process's own memory**, and shared as `duty/*.json` so that the others take it over. It is due 30 s after the first
  evidence. Neither the disk nor another process can discharge it: each process needs its own three full-speed readings (at least 4,500 RPM, each followed by
  Enabled), begun after what they answer and complete in time; heat may also be answered by 5 s below 90 C. A missed deadline means the caps. The disk is read in a thread of its own: one that
  hangs holds up no deadline that is known. What the guard waits for is taken over by kind (`owes` in its record): cooler readings answer heat, nothing else.
- **Without a curve there is always either established full speed or a duty to establish it.** A controller that has turned the override off must report a valid
  cycle within 5 s, whatever the override does meanwhile.
- **The caps read nothing first.** Every limit is lowered by its own thread, every 3 s again until sysfs and the MSR verify them; the verification runs
  beside it. A register, a zone or a disk that hangs stops neither the other limits nor the next attempt. Every limit and every other kind of work has its own
  thread, started beforehand; what has none, and can get none, is done by the caller. A late recovery is met only with the caps verified too.
- **Heat never lowers power.** 30 W comes only when the cooling is not verified in time or the power state itself is wrong or unreadable.
- **A loss is a trip each time it begins**, however soon after the last one, and every minute while it stays. A loss during an abort is followed by another abort.
- **Stops without a trip** (curve and load end normally, full speed): attendance silent for 15 s, VM 100's guest agent silent for 25 s, the host's memory and
  pressure unreadable for 10 s, under the memory limit, the VM's CPU pressure too high in three samples, or 90 C for 15 s while control goes on (the heat's own 30 s run on
  beside it). Not obeyed within 15 s: a trip; that time runs on over a new controller, a queued load and workers that nobody can see, until readings that began after the
  request show the controller ended with no job and no process of either left. The watcher's own record names that controller
  before the stop is made, and no end of it counts as a yield under load any more, whether or not the note about the stop could be written.
- **Stock power comes back only by the operator's `restore`**: no process of prox-fan may be left (a guard after an emergency included), and
  both protecting processes must have taken note of this restoration. Before each write and before it is accepted come the checks that take time (units, registers, fan), then,
  immediately before the write, those that do not: heartbeats, guest, host, attendance, duties, trips, inhibit and 20 s in all, by the clock of that moment. PL2
  first, then PL1. The mode stays `moving`, and trips, inhibit and token must be unchanged, until the last check is done. Any failure, up to 4 s after, puts both caps back and verifies them; a restoration that is killed is undone by its stop hook before anything else; watcher and
  keeper cap after 20 s. After an emergency (or anything that tripped, inhibited or capped since `capdemo`) it needs 180 s of settling and 300 s within 2.0 C at 30 W first;
  whether there was one is compared again right before the mode becomes `moving`.

**Steps, in this order and once each**: `enter <manifest sha256>`, `baseline`, `prove watch|keeper|retire|link`, `capdemo`, `restore`, `on`, `t6`, `listen steady`, `load 4`,
`load 16`, `fault guard|stall|kill|stop`, `close`. After a FAIL or a STOP only `abandon` (and `restore`) is left. `review` archives and clears exactly the inhibit
reasons a step expects; a reason that arrives meanwhile stays in force. `t6` runs again only when the operator could not listen,
on a new start of the curve; a load stage runs once. What passed is never repeated. A command that is refused is no attempt, and a start that is too warm or too late by the
readings of that moment is NOT STARTED. After an interrupted `review` only `abandon` is left; it puts the reasons back, from the claim or from that attempt's own copy,
together with those in force by then, in one replacement of the file; until both are verified there, neither source is removed. A reason that could not get the inhibit's lock has a file of its own beside it (`inhibit.late-*`): it replaces nothing,
counts as in force, and goes only once the one file is seen to hold it.

- Before the curve or a load is submitted, everything that may wait for systemd or a process comes first; the last look is at the records alone (heartbeats, guest, host, attendance, duties, trips, inhibit, and for a load the controller's and the guard's own).

- `on` starts the guard alone (`fan on guard`), and the curve only once the guard, the watcher and the keeper have each verified full speed and wait for nothing. The watcher and
  the keeper show it by answering a challenge, each by its own readings and its own reading of the duties, both begun after it.
- `enter` takes only the files of the approved manifest, the end of revision 13 by the hashes of its records, and the calibration and settings in `everyday.json`. Until its last
  check it changes nothing, an unresolved earlier session is refused, and no failure before it has become the session ends anything.
- A load stage passes by completing at stock power, or by a yield whose recorded reason the measurements up to the deciding observation confirm: consecutive
  valid cycles with none missing and no gap over 2.5 s, from before the workers' start. The load says each second, and before its own end, that every worker is there.
  A yield counts as one under load only if it was decided after the workers' start and before any last line of the load, and if every
  one of the original processes (number and start time) was found alive in the load's cgroup between the decision and that kill, and a kill is what ended the load. The controller looks from a thread of its own, so the kill never waits for evidence. A yield decided after the load's end is one at idle and a failure, whichever step finds it; anything else is INCOMPLETE.
  A load starts only if the last minute's mean power is at most 35 W: never on top of a busy guest.
  The cycle log must be without a loss or an error in every record and after the recovery.
- Every curve that ends between two steps is accounted for before the next one starts: a yield counts as one of the last load only by the same evidence and in the same start of the curve, any other yield is one at idle and a failure, any other end a stop.
- After `fault guard` the controller's two extra reasons count as the abort's doing only if it found the override off, wrote it, read it on, and the write was done before the controller's own reading began (unrounded times); otherwise they stay in force.
- Every attempt has its own evidence folder and its verdict is written last. Evidence is complete only with real readings of every channel before the start, after the end and at their normal spacing between; else INCOMPLETE. A step that is killed or takes too long is a STOP, and its stop
  hook ends control.
- `close` and `abandon` put the original settings back and observe 300 s; the watcher retires first, the keeper last. The keeper goes only by its own
  readings after it was asked (full speed, stock power, VM, host, the inhibit unchanged, nothing owed) and otherwise watches on, so no check is left for a time when nobody watches.
  `session.json` is written last, over the hashes of everything else but the log still being written, and is the only mark of a finished session. The session is PASS only with every step passed, a yield seen under load and every yield's manual return.

**Offline tests.** `test_protect.py` and `test_steps.py` (127, no skips on Linux, also as root); `test_units.py` runs the real units and steps with their
watchdogs and stop hooks under systemd on a throwaway CI machine with fake hardware files and `/run` as another filesystem; `.github/breakages.py` puts in deliberate faults one at a time, and each
must fail an assertion of the test that is there for it (`breakages.json`), with every test run, none skipped and no error. Not testable offline: the real driver, the real limits register and the real `prox-fan abort` together with these units. The session proves them first,
in that order, before the curve is started.

## 1. Research findings (unchanged)

| Path | Finding | Usable? |
|---|---|---|
| ACPI embedded controller (0x930/0x934) | Fields `EC00`..`ECB0`, no fan semantics. | No |
| Intel DPTF fans | TFN1..TFN3 defined in SSDT4, never created. | No |
| Super I/O | Serial port only. | No |
| BIOS `FanCtrlOvrd` (dell-wmi-sysman) | Enabled = full speed (about 5,600 RPM) in about 10 s. Writes BIOS NVRAM. | Yes, as the safe state |
| Dell SMM (`dell_smm_hwmon`) | States 0..2, rejected while the EC is in auto. Manual/auto commands only for whitelisted models; this one is not listed. | Yes, with a patched driver |
| RAPL (intel-rapl:0) | PL1 65 W / 80 s, PL2 175 W, writable. | Yes, temporarily |

## 2. Design

- **Curve control** is the only operating state: manual SMM states 1 and 2 (never 0), a smooth target from the
  curve, ramp (or stepped) modulation. It runs only as `prox-fan.service`.
- **Full speed** is the only safe state (`protect` + `recover`): release manual control if prox-fan may hold it,
  then `FanCtrlOvrd` Enabled with readback, then >= 4,500 RPM verified and `FanCtrlOvrd` re-read.
- **Every end of curve control is the same** (`end_of_control`): `STOPPING=1` (its running watchdog ends),
  inhibit on a fault, SIGKILL the test load and wait up to 3 s for its cgroup to empty, then recovery. A load
  still present fails the recovery result and inhibits. `Restart=no`. Only `prox-fan resume` starts it again.
- **One hardware lock** (`/run/prox-fan/hw.lock`) serialises every SMM write, every ownership change and every
  `FanCtrlOvrd` transaction (read, decision, blind-write spacing, write, readback) between prox-fan processes.
  Operating writes (controller start, modulation, manual re-assertion, experiment state changes and handback)
  take it within 2-5 s or fail (`LockBusy`, a fault), and under it re-check the inhibit file and read
  `FanCtrlOvrd` Disabled immediately before writing. Protective writes wait at most 5 s; without the lock they
  write only `FanCtrlOvrd` and read no fan speed (a holder hung inside the driver could block any SMM call on the
  driver and hwmon mutexes), and never count manual control as released: `abort` kills the holder and protects
  again under the lock. An unsuccessful experiment's cleanup without the lock does the same and leaves ownership
  `held` and the pending marker for that recovery. The guard's
  abort writes the inhibit file before it protects, so an owner holding the lock sees it at its next write.
- **Manual ownership** is a file, `/var/lib/prox-fan/manual-owner`, written (fsync) under the lock before any
  manual command: `held` until EC auto is acknowledged under the lock and `released` is saved (a release that
  cannot be saved is not a release), then `released`; any other value counts as `held`; removed only when an
  experiment has proven the EC took the fan back. Without it, `protect` sends no SMM command, so before T4a the
  only protective write is `FanCtrlOvrd`. The highest state is only a fallback in case auto fails: the EC rejects
  state commands once in auto, so release rests on the acknowledged auto command.
- **Experimental handback is pending from acquisition**: an experiment writes `handback-failed` ("manual control
  taken, EC handback not proven", fsync) under the lock before the ownership file and before its first manual
  command. Only proven physical handback removes it, in one locked transaction with the ownership file. Any other
  end (cleanup sent but not proven, fan stopped, low speed, signal, crash, failed write) leaves it, rewritten with
  the reason where possible; acknowledged cleanup auto still marks ownership `released`, but the marker stays. It
  is removed without proof only when ownership was never recorded, so no SMM command was sent. It blocks
  experiments, `resume`, the controller and uninstall until the operator reconciles it (section 4).

### Driver: `dkms/` (dell-smm-hwmon-fanctl 7.0.14.1)
Mainline v7.0.14 (sha256 `703b92df...612`) plus a 15-line patch: unsafe parameter `fan_control`, readable (mode
0444, `/sys/module/dell_smm_hwmon/parameters/fan_control`), 1 = 0x30a3/0x31a3, 2 = 0x34a3/0x35a3.
`SHA256SUMS` pins the three build inputs. Loading sends no manual/auto command; unloading does not restore auto.

### Controller: `bin/prox-fan` (Python 3 standard library)
- **Capability** is exact: `manual` = `pwm1_enable` mode 0200 and `fan_control` 1 or 2; `stock` = mode 0644 and no
  command pair; anything else `unknown`, which recovery never treats as resolved.
- **`protect`**: under the lock, with an ownership file and a manual driver, highest state then EC auto;
  `release_ok` needs the lock, a known capability and, for `held`, a manual driver, an acknowledged auto and the
  saved `released` record. Then `FanCtrlOvrd`: no write if already Enabled; write with readback; if unreadable, no
  blind write while the fan runs >= 4,500 RPM (read only under the lock), and blind writes at most every 30 s
  otherwise (by a stamp in `/var/lib/prox-fan` and one in `/run/prox-fan`, shared by every process, and in memory
  when neither can be saved). The blind-write decision and its reservation are one step under
  `/run/prox-fan/blind-write.lock` (1 s) for every caller, locked or not. Temporary files have unique names. Inhibit history updates are serialised by
  `/run/prox-fan/inhibit.lock` (1 s); without it the reason is still written.
- **`recover`**: `protect`, 3 readings >= 4,500 RPM within 30 s (a reading after the deadline does not count),
  then `FanCtrlOvrd` re-read Enabled. Otherwise inhibit and exit 4. Writes a `stopped` status record.
- **`restore`** (CLI and every ExecStopPost): if a manual owner still holds the owner lock (an operator call),
  writes the inhibit file first; then `recover`.
- **Qualification** (`qualify`, shared by `run`, `resume` and `validate`, read-only): no `handback-failed`; levels
  configured; kernel, srcversion and command pair equal to the qualified ones; `calibration.json` passing for this
  boot, kernel, srcversion and command pair, with levels and `ec_auto_rpm` equal to the configuration;
  `probe.json` passing, for the same boot, kernel, srcversion, command pair and `ec_auto_rpm`, with its `run` equal
  to the calibration's `probe_run`; capability manual; `max_state` 2. A reboot therefore needs a new probe and
  calibration.
- **`run`** (only in `prox-fan.service`): owner lock; qualification; then refuses before any write unless not
  inhibited, guard healthy (`require_guard`, default true), CPU <= `start_max_c`, fan >= 800 RPM. Then one locked
  transaction: inhibit re-check, the one-use authorisation from `resume` (< 60 s, consumed, its nonce kept),
  `FanCtrlOvrd` Disabled with readback (failure is a fault), ownership `held`, manual mode, state 2. READY=1 only
  after 15 s of consecutive readings >= max(800, 0.6 (session: 0.75) x state-2 RPM), a gap over 3 s between them restarting the
  15 s; fault at 30 s. Each cycle's sensor timestamps are taken at each read's completion, and the cycle's checks
  and startup verification use the time the observation completed (integration uses the cycle start). A
  verifying reading must also be clearly the high state: at or above the EC-auto band (`high_min`) and the
  midpoint of the calibrated low and high speeds, so an ignored manual acquisition cannot verify. Observation
  ages are checked again before every operating write and after the cycle's writes (a blocking write that
  leaves them past their deadlines is a fault); the record carries `obs_mono`, the observation's completion.
- **Each 1 s cycle** first advances the expected-speed filter over the interval just
  ended (also on cycles that may not write), then reads temperature, fan speed and `FanCtrlOvrd`; with any of them
  missing or invalid it makes no hardware write that cycle. Faults: temperature unreadable 3 s, fan speed 5 s,
  override 3 s, override Enabled, inhibit, 95 C, 88 C for 10 s, 2 zero readings, < 800 RPM for 3 s, measured
  < 0.6 x expected for 20 s (0.75 in the session), 5 s without one complete valid cycle. Missing samples never clear a timer. The status record (every cycle) carries mode,
  this cycle's validity, override state, PID, InvocationID, the authorisation nonce and a CLOCK_MONOTONIC stamp.
- **Modulation**: EMA tau 10 s on measured dt; curve clamped to the levels; slew 500 up / 50 down RPM/s; stepped
  mode hysteresis under half the separation; manual re-asserted every 30 s. If the override cannot be read under
  the lock at a write (re-assertion or state change), the whole cycle becomes invalid: no further write that
  cycle, the record shows `valid` false and the override unknown (so `load-ok` fails), and the running state stays
  the one integrated. Write-time checks failing for `ovr_timeout_s` (3 s) without a success are a fault.
- **`resume`**: no hardware write of its own. Refuses if inhibited, unqualified, guard unhealthy, CPU >
  `start_max_c` - 10 or the service not inactive/failed. Then it installs a signal handler (a signal raises),
  writes the authorisation with a fresh nonce and runs `systemctl start` (90 s) inside one exception-safe block.
  Success needs, within one absolute 5 s deadline (manager calls get the remaining time, an answer after it does
  not count, and the record is judged after the manager answered): the unit active, no inhibit, and a record
  from the current invocation, < 3 s old by
  CLOCK_MONOTONIC from a live PID, with mode `curve`, this cycle valid, the override read Disabled and this nonce.
  Any other end once submission was possible (failure, timeout, signal, Ctrl-C, exception) removes the
  authorisation, ignores further signals and runs `abort` (exit 1 if the abort verified full speed, 4 if not).
- **`abort`** (no owner lock): sets a 60 s deadline first; inhibit (earlier reasons kept); SIGKILL the load;
  `protect`; SIGKILL probe, calibration and controller; then waits until systemd reports none of them active and
  no job queued, and none of their cgroups holds a process. Each systemctl call gets min(5 s, the true remaining
  time); no call starts once the deadline has passed; sleeps are clamped to the remaining time; an answer after
  the deadline does not count; no answer or unknown cgroups count as failure. Then `protect` again (always),
  verify full speed, re-read the override. A `progress` callback runs around every blocking step. Exit 4 unless
  all of that holds.
- **Cgroups** (`busy_cgroups`): reads known paths only, no directory scans: the load slice's own
  `cgroup.events` (its `populated` covers every instance) and each owner unit's. A cgroup that does not exist is
  empty; one that exists without a readable `cgroup.events`, or without exactly `populated 0` or `populated 1`,
  makes the answer unknown. No cgroup query or optional manager query starts after abort's deadline; its two
  kill requests always get at least 1 s.
- **Experiments** (`prox-fan-probe.service`, `prox-fan-calibrate.service`): the result file is deleted before any
  check. Refuse before any write if inhibited, `handback-failed` exists, guard unhealthy, capability not manual,
  `max_state` not 2, command pair not the configured `qualified_fan_control` (when set), override Enabled, no
  `ec_auto_rpm`, CPU > 60 C or fan < 800 RPM. Acquisition is one locked transaction (inhibit and override
  re-check, ownership `held`, manual, state 2); SMM cleanup runs only if the ownership file was written.
  Every reading (immediately after each state change, then each second) checks inhibit, override, 85 C, a rise
  >= 3 C/s over >= 3 s at >= 75 C, zero RPM at once and < 800 RPM after 4 s. A sample is timestamped when its
  fan-speed read completes; one completed after a deadline never counts; a gap over 3 s restarts a run of
  consecutive readings; a segment's final 5 s needs at least 3 readings.
  - Probe: state 2 for 20 s; must run >= `ec_auto_rpm` x 1.3 + 200 (clearly above the EC-auto band).
  - Calibration: needs a passing probe from the same boot, kernel, srcversion, command pair and `ec_auto_rpm`,
    under a day old. States 2, 1, 2, 1 for 20 s each; each state-2 segment is judged as soon as it ends (above the
    band and within 15 % of the probe's), so no state-1 command follows a bad one; each state must repeat within
    10 %; levels must validate.
  - Handback (both): state 2 confirmed by 5 consecutive readings above the band (within 20 s); EC auto must
    bring 5 consecutive readings within 30 % of `ec_auto_rpm` (within 60 s). Only then are the ownership file and
    the pending marker removed, together under the lock, and the run passed (`handback_pending` false in the
    record; it stays true on every unproven end).
  - Unsuccessful runs: highest state, then EC auto, under the lock; ownership becomes `released` only on an
    acknowledged auto under the lock; the pending marker stays. A termination signal raises inside the experiment; cleanup runs with
    signals ignored; exit code 2. The units skip `restore` only for `SERVICE_RESULT=success`,
    `EXIT_CODE=exited`, `EXIT_STATUS=0` and `prox-fan result-ok` (record names this invocation, handback proven).
  - Worst-case duration plus 40 s must fit the units' 240 s (probe 140 s, calibration 200 s at defaults).
- **Guard** (`prox-fan-guard.service`, Type=notify, WatchdogSec 20): temperature, then fan speed, each second;
  with `guard_max_w` set, also package power (`intel-rapl:0` energy, timestamped at read completion, positive
  wrap range checked) over a 5 s window; a failed energy read clears the power value without ending the guard,
  and a failed read (energy or temperature) is judged at its completion, so a slow failure counts in full.
  Health and, after a confirmed abort, the lost and blind rules are judged at the completed observation's time.
  `energy_age_s` is the age of the last real sample (null before one); the post-abort grace period is separate.
  An invalid configuration stops the guard from starting (its stop hook protects); `guard.json` shows the
  effective `guard_max_w` and the age of the last energy sample. The configuration is read once at start. Emergency on 85 C, fast
  rise, < 700 RPM for 5 s, temperature unreadable 3 s, fan speed unreadable 5 s, power above `guard_max_w` or
  energy unreadable 5 s. An emergency never clears in that invocation: `abort` is retried every 30 s until it
  succeeds. A confirmed abort starts a fresh observation (its duration is not read as lost monitoring). After it,
  the guard re-escalates at once if `FanCtrlOvrd` reads Disabled or the fan stays < 4,500 RPM for 5 s, also while
  a monitoring-loss retry is pending, and, with the 30 s spacing, if temperature or fan speed become unreadable.
  READY=1 is sent once; current health (`healthy`) is per cycle: no emergency and a valid, safe temperature and
  fan-speed pair in that cycle. Abort pings the watchdog around every step and every sleep of its verification.
  Blocking hardware and filesystem calls have no enforced bound; a call that blocks past 20 s ends in the
  watchdog kill and the unit's abort hook. The stop handler refuses a clean exit during an emergency.
- **`guard_healthy`**: the record is < 3 s old by CLOCK_MONOTONIC, its PID alive, its invocation the guard unit's
  current InvocationID, `healthy` true and no emergency; the manager is asked first and the record judged after.
- **`guard-disarm`**: refuses unless no owner or load unit is active, queued or left in a cgroup, the guard unit is
  active and healthy for its current invocation, and `recover` verifies full speed; then checks quiescence, health
  and the same invocation again, immediately before authorising. Writes an authorisation with
  that invocation and a nonce; the guard's stop handler, only on a match, hands the nonce to ExecStopPost, whose
  clean branch (`success`, `exited`, 0) runs `prox-fan guard-ack` to acknowledge it. Succeeds only with a
  successful stop, that acknowledgement and `is-active` inactive. Unit garbage collection cannot hide the result.
- **`load-ok`**: no inhibit, healthy guard, and a record from the controller's current invocation, < 3 s old,
  with mode `curve`, this cycle valid and the override read Disabled; both manager calls come first, and both
  records and the inhibit are judged after them. The load re-checks it every second and
  ends at once when it fails.
- **`writers-quiet`**: exit 0 only if no owner or load unit is active or queued and their cgroups are empty.
- **`loads-quiet`**: exit 0 only if no load instance is active, transitioning or queued and the load slice is
  empty; the controller and guard may run. T7 admits each stage with it. Unavailable evidence fails.
- **`owner-ok`**: exit 0 only for no ownership record or one decoding as `released` (uninstall's gates).
- **`inhibit REASON`**: the serialised inhibit update (uninstall uses it).
- **`rapl [seconds]`** (read-only): MSR 0x606/0x610 decoded (each read must return 8 bytes; PL1 and PL2 watts,
  enable, clamp, window, lock; needs `modprobe msr`), the package zones chosen by their `name` (`intel-rapl:N`
  and `intel-rapl-mmio:N`, never subzones or psys) with every constraint by name (an attribute the kernel cannot
  report, such as the Raptor Lake `peak_power` window, ENODATA, is shown as unavailable), `no_turbo`, and with
  seconds the measured package power.
- **`rapl-check PL1 PL2`** (read-only): exit 0 only if the MSR shows PL1 and PL2 both enabled at or under those
  watts (unrounded, no allowance) and every package zone is either enabled with `long_term` and `short_term` at
  or under them (integer microwatts, no allowance), or disabled with both limits readable and at or under them,
  0 included. A disabled zone is left as found: a further limit interface can only lower package power, the MSR
  carries the caps, and leaving it avoids an enable write that T9 might not reverse exactly.
- **`status`**: marks a record stale unless it is the current invocation's, < 3 s old, from a live PID.
- Known limit: `FanCtrlOvrd` turned on by someone outside prox-fan is detected at the next read (each cycle,
  and again under the lock before each write), not atomically. The test plan never does this on purpose.

### Units: `systemd/`
- `prox-fan.service`: Type=notify, NotifyAccess=main, WatchdogSec 15, TimeoutStartSec 60, TimeoutAbortSec 20,
  Restart=no, ExecStopPost `restore`, ConditionPathExists=!inhibit. Not enabled at boot in this run.
- `prox-fan-probe.service` (`Conflicts=` controller and calibration, `After=` controller and guard) and
  `prox-fan-calibrate.service` (`Conflicts=` controller and probe, `After=` controller, probe and guard): acyclic.
  `Requisite=prox-fan-guard.service`. Type=exec, RuntimeMaxSec 240, conditional `restore` as above.
- `prox-fan-guard.service`: WatchdogSec 20, Restart=no, RuntimeMaxSec 8 h, TimeoutAbortSec 10; ExecStopPost runs
  `guard-ack` after a clean exit 0, and `abort` on any other end or a failed acknowledgement.
- `prox-fan-load@.service`: sizes 4, 8, 16 only; `Requisite=` guard and controller; holds
  `flock -n /run/prox-fan-load.lock` for its whole run; starts workers only after `load-ok` and re-checks it every
  second; planned clean exit 0 at 290 s, exit 1 on lost protection; RuntimeMaxSec 300 ceiling;
  KillMode=control-group.

### Install and removal
- **Stock rollback copy** (`stock_location`, in both scripts): exactly one verified stock module, srcversion
  8458A40D2AFB98EBD7A8045, a supported suffix (none, .xz, .zst, .gz), either in place in `kernel/drivers/hwmon/`,
  or where Debian DKMS 3.2.2 `do_install` moves it (`mv`): `/var/lib/dkms/dell-smm-hwmon-fanctl/original_module/
  $KVER/x86_64/`, with the adjacent `<file>.origin` naming exactly its original path (DKMS writes the full path;
  `dkms remove` moves the file back to it). No `collisions/` folder. Checked before install, after install and
  before DKMS removal; after removal it must be in place.
- `install.sh` (re-runnable): refuses unless root, this model, kernel 7.0.14-33-pve, Secure Boot disabled, no
  prox-fan unit running, no prox-fan process (a `pgrep` error also refuses), `SHA256SUMS` matching, the initramfs
  without the driver, and a verified stock rollback copy (archived only if this package is registered). Prints, never removes, any existing inhibit, ownership, failed-handback or
  authorisation file. Installs the controller and units, then `systemd-analyze verify` on all five (the template as
  `@4`) with the real executables; a failure stops the install before any driver change. A registered source
  folder must be identical and is left untouched; otherwise the three files are staged in a temporary sibling
  folder, compared, and moved into place whole (replacing any interrupted copy) before `dkms add`. Then the DKMS
  module (skipped if already installed exactly); exact `installed` status, optionally with ` (Original modules
  exist)`; path (one `depmod` refresh for the pinned kernel if it does not resolve to the DKMS module, for an
  install interrupted between DKMS's link and its depmod), vermagic, the parameter, a non-stock srcversion equal to the built module's, the stock rollback
  copy, and the initramfs again. Writes no module option; reloads and starts nothing.
- `uninstall.sh` (re-runnable): no-op only if no DKMS entry, helper, unit file, source folder or module option is
  left. Refuses after an unresolved handback, checked at start, after stopping experiments and before driver
  removal. Inhibit (earlier reasons kept); stop load, probe, calibration, controller; `writers-quiet`; with a
  driver loaded, `restore` must succeed; with none loaded, ownership must be absent or released. Disarm the
  guard (or, with `--abnormal-guard` after an emergency, stop it through its abort hook, then `writers-quiet` and
  `restore` again). Ownership absent or released; stock rollback copy verified. Remove option and DKMS module;
  the stock copy must be back in place; the module must resolve to the stock file with the stock srcversion;
  ownership gates use `prox-fan owner-ok`;
  reload only if the loaded module is not already that one; wait for binding; loaded srcversion must be stock;
  `restore` again. Then remove units and source, and the helper last. `FanCtrlOvrd` stays Enabled.

### Tests: `tests/test_prox_fan.py` (offline)
FakeHw with an ordered write log (systemctl calls too, where patched), firmware options (EC ignoring auto, EC
rejecting state commands in auto, override that will not turn off, writes that succeed but do nothing) and fault
injection per operation; fake clock. Covers the revision-4 cases plus: an emergency landing between the
controller's read and its write (no write after the guard's protection); inhibit appearing before the start
transaction; refusal on unresolved handback, missing or mismatched calibration; release by acknowledged auto with
a rejected state write; a busy hardware lock (protection acts, nothing counted released; operating writes
refused); restore while an owner runs; inhibit history; abort with processes left in a cgroup, unreadable cgroups,
an answer after the deadline, and progress calls; guard health per cycle, re-escalation on lost monitoring with
spacing; `guard_healthy` and `load_ok` freshness, validity and invocation; a degraded calibration state 2 with no
state-1 command after it; the fan stopping after auto (failed marker); no SMM command when ownership cannot be
recorded; interrupted cleanup followed by independent restore on an EC that rejects states in auto; cgroup
detection. Revision 6 adds: the pending marker from acquisition (an ineffective cleanup leaves the EC in manual,
and neither an independent restore, a new experiment nor the controller gets past it; no marker when nothing was
sent; marker and ownership cleared on proof); a failed write-time override check at re-assertion and at an upward
transition (cycle invalid, no further write, fault when sustained); a 12 s successful guard abort followed by
valid telemetry and a Disabled override; lost protection while a monitoring retry is pending; the guard power
limit; unknown ownership values; an unsaved release; blind-write spacing without the stamp; no SMM command
without the lock; no abort query after the deadline; a sample completed after the handback deadline; the probe
and boot linkage; `resume` interrupted during the start, unverified and verified, and every condition of its
success check; `rapl` zone selection by name, an ENODATA `peak_power` window, missing caps and a short MSR read;
cgroups read from known paths with malformed or unreadable events. Not covered offline: systemd itself, `run()`
and `guard()` loops, `guard-disarm`, the shell scripts. Revision 7 adds: separate fixtures for the override and inhibit calibration aborts; specific refusal reasons
after an ineffective handback; exact cap boundaries (one MSR unit and one microwatt over each cap); an injected
`no_turbo` path; a failed energy read after a full window, recovery, 5 s of failures and a counter wrap; a startup
gap; no fan-speed read and no SMM command without the lock (protection and experiment cleanup); `owner-ok` on
empty, malformed and substring-only records; no cgroup query after abort's deadline; confirmation answers after
the deadline; `loads-quiet` with a running controller, an active, queued or populated load and missing evidence.
Revision 10 adds: the EC-auto-band startup test with a matching calibration and curve (no fault in 20 s);
unmasked enabled-zone zero limits and an unreadable `enabled`; a 4 s blocking write leaving stale observations
(fault); a slow energy read after a confirmed abort (unresolved, 30 s spacing kept); no energy-sample age after
an abort when no sample ever arrived.
Revision 9 adds: a disabled zone left as found (0 W and under-cap limits pass, over-cap fails, an enabled zone
at 0 fails); startup at an EC-auto-band speed (refused) and at the high speed (verified); guard health after slow
successful energy and fan-speed reads (unhealthy, temperature-age emergency); the recorded power window.
Revision 8 adds: a stall inside the decisive startup reading (gap, and past the deadline); a slow failed energy
read; `load-ok` without either invocation; blind-write suppression by the shared stamp alone; `handback_pending`
in passing and failing records; abort with a manager answer that uses the remainder (no later optional query)
and with the first protection overrunning the deadline (both kills still get at least 1 s).
The steps below exercise those.

## 3. Test plan (only after astra approval)

Every step: 1-minute load under 2 and package under 60 C first (50 C before any `resume` with `start_max_c` 60).
A workstation watcher logs temperature, fan speed, `FanCtrlOvrd` and package power (`energy_uj`) every 2 s
throughout. `prox-fan abort` at any time. Stop the run on any unexpected fault, guard emergency, inhibit or failed
check; never clear an unexpected inhibit without reporting it. A kernel hang is beyond any software path (power
cycle). Abandoning the run at any point: stop loads, `prox-fan abort`, verified full speed, and only then restore
the recorded power limits; keep the temporary limits if cooling is not verified.

| Step | Action | Pass |
|---|---|---|
| T0 | Copy the folder to `/root/prox-fan`; `sha256sum -c SHA256SUMS`; `python3 -m unittest tests/test_prox_fan.py -v` on prox, and on the workstation | Checksums match; all tests pass on prox, none skipped; the workstation passes with only the POSIX tests (fcntl, `/proc`, `os.pread`, POSIX file names) skipped; no errors on either |
| T1 | Read `/var/lib/prox-fan` and `/run/prox-fan` first: any `manual-owner`, `handback-failed`, `inhibit` or `resume-auth` stops the run for reconciliation (a fresh session has none). `/etc/prox-fan.json` absent or `{}` (session defaults), else review every key. `install.sh`; keep the DKMS `make.log` and the script output; record `dkms status`, the archived original (`ls -l /var/lib/dkms/dell-smm-hwmon-fanctl/original_module/$(uname -r)/x86_64/`) and its `.origin` | Every install check passes, unit verification and the stock rollback copy included; the `.origin` names `kernel/drivers/hwmon/dell-smm-hwmon.ko*`; srcversion recorded. A rerun of `install.sh` also passes: it re-copies the helper and units with the same contents and leaves the DKMS source and module untouched |
| T2a | `FanCtrlOvrd` Enabled (now): 5 min of temperature and fan speed. Read `journalctl -k` since boot for thermal and throttling events. Record every coretemp `*_crit_alarm` without clearing it (coretemp shows the sticky critical-temperature log, bit 5). Read live critical status (bit 4) of IA32_PACKAGE_THERM_STATUS (0x1B1) and IA32_THERM_STATUS (0x19C) on every CPU, read-only. Record the entry conditions: load average, running guests, package power and temperature | Stable full speed; live critical status clear on the package and every CPU (an asserted live bit stops the run); a sticky log bit alone is recorded as a past event of unknown time, not a pass or a stop; no current or repeated kernel thermal event left unexplained; entry conditions recorded. Every later step's load stages add to that recorded baseline |
| T2b | `modprobe msr`; `prox-fan rapl` and record all of it before any write (if any of the following cannot be read, stop): MSR PL1/PL2 watts, enable, clamp, window and lock; every package zone's `enabled` and its `long_term` and `short_term` limits and windows; the limit of a `peak_power` (PL4) constraint where one is exposed (its window may be unavailable, ENODATA, as on Raptor Lake: record it as unavailable and leave PL4 untouched); `no_turbo`. Write `power_limit_uw` 45 W to `long_term` and 65 W to `short_term` on every enabled package zone only where it differs, and never `enabled`: a zone that is disabled is left exactly as found (no write of any kind) and must read both limits at or under the caps, 0 included, or stop for the operator (on prox `intel-rapl-mmio:0` is disabled at 0 W, so only `intel-rapl:0` is written); `prox-fan rapl` again. Then set `guard_max_w` 70 in `/etc/prox-fan.json` (the guard reads it at start, T2c) | `prox-fan rapl-check 45 65` exits 0 (exact, no allowance). Both MSR limits enabled at or under 45/65 W (on prox, writing only the two wattage fields gives MSR 0x610 = `0x42820800618168`; any other value stops). Every enabled package zone has positive limits at or under the caps. Every zone that started disabled is unchanged, with both limits readable and within the caps, 0 included. Enable, clamp, lock, windows, PL4 and `no_turbo` as recorded. If it cannot be made to pass, stop the plan and report; `no_turbo` is not a substitute (a capped configuration qualified separately is the operator's decision). Re-run `rapl-check 45 65` before T4a, T6 and each T7 stage |
| T3 | Override Enabled, guard not armed: `modprobe -r dell_smm_hwmon && modprobe dell_smm_hwmon fan_control=2`; wait up to 30 s for binding | dmesg "Forcing ... 0x34a3/0x35a3"; `pwm1_enable` 0200; parameter reads 2; one fan; `max_state` 2; srcversion = T1's; full speed unchanged. Interface only |
| T2c | `systemctl start prox-fan-guard`; check READY and that `guard.json` is healthy for the unit's InvocationID, shows `guard_max_w` 70, a measured `watts` with its `power_window_s` (5 s or more) after its first 5 s and `energy_age_s` under 2. Then `systemctl kill -s KILL prox-fan-guard`: its abort must run and exit 0 | No ownership file existed, so the abort sent zero SMM control commands (fan-speed reads only) and wrote nothing (override already Enabled); full speed verified. Review the expected inhibit, `prox-fan clear-inhibit`, start a fresh guard and check it the same way (health, 70 W, live power) |
| T2d | `FanCtrlOvrd` Disabled (readback) under the guard; 10 min EC-auto baseline; Enabled and time full speed; Disabled; wait for the baseline again. Write `ec_auto_rpm` and `qualified_fan_control` 2 to `/etc/prox-fan.json` | Repeatable baseline; full speed within 30 s; config written before T4a |
| T4a | Record the guard's InvocationID; `systemctl start prox-fan-probe`; record the probe's InvocationID while active; wait until it is inactive | Unit result success; `probe.json` ok, its `run` equal to that InvocationID, state 2 clearly above the band, handback proven; no ownership and no `handback-failed` file; guard still healthy (same InvocationID). A failure ends manual testing (section 4: `handback-failed` stays after any unproven end) |
| T4b | Only after T4a passes: the same with `prox-fan-calibrate` | Unit result success; `calibration.json` ok, bound to its invocation, this boot and T4a's `run`; levels repeatable; state-2 runs match the probe; handback proven; no ownership or `handback-failed` file. A failure ends the run; no try of `fan_control=1` |
| T5 | Write `levels`, `qualified_kernel`, `qualified_srcversion` and a curve within the levels; `prox-fan validate`; persist `options dell_smm_hwmon fan_control=2` in `/etc/modprobe.d/dell-smm-fanctl.conf`; `modprobe -c \| grep fan_control`; initramfs still without the driver | Validate passes against `calibration.json` |
| T6 | `FanCtrlOvrd` Enabled first (verified full speed); `prox-fan rapl-check 45 65`; `prox-fan resume`; 30 min, with `prox-fan status` logged every second | Resume exits 0 (active unit, fresh valid record of the current invocation, override Disabled, its nonce); every logged record valid; 5-minute mean RPM within 15 % of the mean target; no fault; guard healthy throughout; listen for pulsing; `journalctl -k` since T3 without "SMM call took" |
| T8a | Current InvocationID and `systemctl show -p MainPID` (must be > 1), then `kill -KILL` that PID | ExecStopPost restore verified full speed; the service stays inactive or failed, no job, no restart; then `prox-fan resume` exits 0 |
| T8b | Current InvocationID and MainPID (> 1), then `kill -STOP` | The journal shows the watchdog timeout; systemd sends its watchdog signal (SIGABRT by default) together with SIGCONT, so the process continues and ends; a final SIGKILL appears only if it survives TimeoutAbortSec 20 s. Record which happened. Restore verified full speed; stays stopped, no restart or job; then `resume` exits 0 |
| T8c | `systemctl stop prox-fan` on the running controller | Release, then override, then full speed verified; inactive; no queued job; empty cgroup |
| T8d | Override Enabled; invalid `/etc/prox-fan.json`; `systemctl start prox-fan` | `ExecMainStatus=6`, restore ran, no restart, no job; config restored; `systemctl reset-failed prox-fan` |
| T7 | Set `hot_c` 70 and `start_max_c` 60; cool to <= 50 C; `resume`. Stages `prox-fan-load@4`, `@8`, `@16`, each started only when: `prox-fan loads-quiet` exits 0 (no load instance active, queued or with processes; the controller runs); guard healthy with `guard_max_w` 70 and a live power value; `prox-fan rapl-check 45 65` exits 0; `load-ok` passing (controller running and verified) | The guard trips automatically (guard emergency, stopping the run) when its package-power average over its last 5 s or longer window exceeds 70 W, hot-trip stages included. Separately, the operator aborts on a workstation 2 s reading above 75 W. Each reported peak names its interval (the guard's recorded `power_window_s`, watcher 2 s). Per stage, one of two outcomes. (a) Load exits 0 at 290 s with curve control still verified: record the stage's peak temperature and power; keep the running controller for the next stage. (b) Hot trip (70 C for 10 s): the inhibit names `hot_c`, the load was killed (`loads-quiet` exits 0), release then override, full speed verified, no guard emergency; `systemctl reset-failed` the load instance; review and clear only that inhibit; cool to <= 50 C; `resume` exits 0; then the next stage. A load ending with "protection lost" while the controller stayed verified is recorded and that stage may be repeated once. Anything else stops the run. After each stage `loads-quiet` exits 0 before anything else. Thresholds restored afterwards |
| T9 | `systemctl stop prox-fan` (full speed on); `prox-fan writers-quiet` exits 0; ownership `released`; restore the recorded power limits (only the values T2b changed) and `no_turbo` under the guard, which keeps its 70 W policy until it is disarmed; `prox-fan rapl` and compare every field with the T2b record, with the same availability (a PL4 window unavailable at T2b is unavailable here too; `package_watts`, a measurement, is not compared); 5 min of stable temperature; then `prox-fan guard-disarm`; only then remove `guard_max_w` from `/etc/prox-fan.json` | Override Enabled, ownership released, every RAPL field (MSR enable, clamp, lock, window; zone enabled; each constraint's limit and window) and `no_turbo` as recorded, temperature stable, guard-disarm exits 0 (fresh health, acknowledged, inactive) |

The run ends at full speed with curve control stopped and not enabled at boot. Unattended curve control, at full
power and at boot, is a separate decision for the operator after these results.

### 3a. Revision 13 session (scripts of revision 11; supervised, 30 W envelope; r12, r13, r14)
Same boot, kernel, driver and calibration as 2026-12-24 (T2d, T4a, T4b, T5 stand; `qualify()` must pass; no old
experiment script is used). Scripts in `session-r11/` (copied to `/root/r11`, hashes in `SHA256SUMS.session`),
sharing `lib.sh`: any exit that is not a pass or a reported stop runs `prox-fan abort`; every stop aborts first.
- **Watcher** (`watch-r11.sh`, transient unit `r11-watch`, `WatchdogSec` 90, `NotifyAccess=all`; its own exit
  and `ExecStopPost` (`watch-post.sh`) run `abort`): logs every 2 s, pings the watchdog and writes a heartbeat
  (its invocation, uptime); a failed ping or heartbeat write ends it (and so aborts). While curve control runs, or
  its state cannot be read, it aborts at once on caps differing from the recorded 30 W record (every field but the
  two limits equal to T2b), package >= 85 C or power > 75 W, and on the guard or any reading lost for 6 s by the
  monotonic clock (or 4 loops if the clock itself is lost), naming what was lost. Energy and its time are read
  together and an invalid reading is never a baseline. Every later step requires the watcher active, its
  recorded invocation and a heartbeat under 6 s old. Its only clean end is the acknowledged close at the end of
  T9 (`watch_retire`: control ended, the watcher exits 0 and records its invocation, `watch-post.sh` then runs no
  abort, no inhibit afterwards). Start checks the watchdog is 90 s and its ping timestamp advances; a protected
  preflight on prox proves the watchdog kill and the stop hook before the session (review 15 section 4).
- **Start** (`start-r11.sh`): reviewed hashes; unit tests on prox (all pass, none skipped); units inactive,
  writers quiet, ownership released, full speed; `install.sh`; installed helper equals the reviewed file;
  pre-session config kept; inhibit exactly the one recorded reason, moved aside atomically and compared; MMIO
  zone recorded; caps exactly 30/30 W (sysfs and `rapl-check 30 30`); session config pinned in full (curve
  45 -> 2,200, 70 -> 4,017, `ema_tau_s` 30; `require_guard`, `start_max_c` 65, `hot_c` 70 for 10 s,
  `crit_c` 80, guard abort 85 C and rise rule from 75 C, `guard_max_w` 35, ramp 345 RPM/s with a 220 hold band and
  3,650 high band, `tick_s` 1, shortfall 0.75 for 20 s, combined validity 5 s,
  thermal 70 (2 readings)/67/5 s, cycle log on); fresh guard: recorded invocation, live MainPID, record under 3 s old, 35 W
  policy, current energy; the watcher started and its invocation recorded. The 24 files (controller, tests,
  install.sh and its DKMS input manifest, the five units, the session scripts and fixtures) are checked against the manifest exactly (no
  extra, no missing, `--strict`); the three test sets run with no skip (the helper tests from their own folder,
  a failed skip check is a failure); the T2b and 0x1B2 records equal their reviewed copies; every unit is
  positively inactive or failed.
- **Gates** (r13 148): curve control starts or resumes only at or under 55 C held for 3 samples 10 s apart, at
  full speed, waiting at most 20 min (not met: the step ends unstarted, exit 3). Running steps have no gate.
  Every resume, load stage and capped period first checks caps exactly 30/30 W, a fresh guard and no inhibit.
- **T6r11** (`t6r11.sh`): 1,800 s of verified curve control (fixed); caps, guard (one retry) and watcher every
  2 s. The status record's `cycle_seq` is the boundary: the log must reach it (a bounded wait, else INCOMPLETE,
  exit 4) and the journal reads must succeed. From this invocation's cycle log: sequence continuous from 1, none dropped or failed, every curve-phase record valid, observation gaps
  <= 2.5 s, span >= 1,800 s; every complete rolling 5-min window within 15 % of the original target; every 30 s
  window after a 5-min warm-up holds >= 27 observations, at least 50 windows, fan peak-to-peak median <= 300 RPM and nearest-rank p95
  <= 600 (target peak-to-peak reported beside it); no slow SMM call. A pass is provisional until the operator's
  attended listening is recorded. A fail (exit 2) or incomplete (exit 4) stops control and verifies recovery
  before reporting. The verdict line is written last, after every check; the helper reports only the numerical
  criteria.
- **After a T6 FAIL or INCOMPLETE** (review 18, condition 6): T8 and T7 are skipped. `t6r11.sh` has already stopped
  control and verified every recovery; the guard and the watcher are not disarmed or retired by it (a failed
  final `running_ok` can itself be the FAIL), so T9 must establish their continued health. The supervised close is then
  `t9r11.sh` alone: it takes the last controller invocation as recorded, requires it settled and no inhibit, holds
  3 min to settle and 5 min at the 30/30 W caps and full speed, disarms the guard (its acknowledged retirement), restores the
  pre-session configuration and the recorded power limits as verified above, observes stock power and retires the
  watcher through the acknowledged close. Any stop on that path (an unexpected inhibit, a recovery not verified, a
  guard emergency) is the abnormal stop: T9 runs `prox-fan abort`, the caps rule above applies, and the handback
  follows the guard-emergency and failed-handback procedures below with the operator.
- **T8r11** (`t8.sh a|b|c|d`): a SIGKILL (Result=signal, status 9), b SIGSTOP (Result=watchdog and the timeout
  record), c clean stop, d broken config (backup verified first, restored byte for byte on any exit, status 6).
  Each: recovery verified for that invocation (status record and journal), no inhibit, ownership released,
  writers quiet, not restarted, full speed; a and b resume behind the gate. T8d requires a new failed-start
  invocation and a failing start, restores the config through one idempotent path that disarms its handlers once
  verified, and ends with a successful `reset-failed` and the unit inactive.
- **T7r11** (`t7.sh start`, then `t7.sh N`, N = 4, 8, 16): `start` resumes behind the gate after T8d. Each stage
  records the load unit's InvocationID and start time; 2 s monitor on monotonic time (energy within its wrap
  range, interval 1-10 s), caps, watcher and guard (power and window peak) every sample while control runs; over
  75 W aborts; an unknown controller state stops. Journals kept as text and JSON. (a) the load's own invocation
  logged `load complete` >= 289 s after its (non-zero) start and the unit succeeded, with control still verified;
  (b) the load's journal shows `workers started` after its start and the controller's journal its hot_c trip
  after that, then verified recovery with exactly that inhibit, the gate and resume; `protection lost` with
  control verified is INCOMPLETE (exit 3, one retry); anything else stops. Peak package, peak power with its
  actual interval, and guard reading recorded.
- **T9r11** (`t9r11.sh`): `STOCK_STOP_C` validated (80-99) first; stop (or take the last recorded invocation)
  with recovery verified; ownership released, writers quiet, no inhibit; 180 s to settle, then 300 s, by the monotonic clock at 30 W and
  full speed with caps, guard, watcher and no inhibit every sample (readable, under 80 C, last-minute mean within
  2.0 C of the first, in tenths); `guard-disarm` exit 0; pre-session config restored byte for byte, validate; the
  T2b and 0x1B2 records equal their reviewed copies; recorded limits checked (30-253 W, PL2 >= PL1, no_turbo as
  recorded) and 0x1B2 equal to the record BEFORE power is raised, with the watcher fresh and no inhibit; full
  speed confirmed; limits restored; every RAPL field equal to T2b; 0x1B2 again; then 300 s (monotonic) at stock
  power and full speed as an observation, watcher and inhibit checked every sample. **Operator's decision
  (2026-12-24): heat never lowers power; the fan answers it.** Package >= 92 C for 10 s ends the observation
  early with stock power kept and the fan full. The 30/30 W caps go back only when the power state is not
  verified (from the first limit write until the RAPL and 0x1B2 comparison passes: both writes attempted at once,
  before the abort and without logging, then verified) or, at stock power, when full speed is not verified after
  a stop. Signals are ignored once a stop has begun. prox-fan disabled at boot; then the watcher's acknowledged
  close and no inhibit.
- Unattended operation stays out of scope (r12 section 3).

## 4. Rollback
`prox-fan abort` at any time. Full removal: `uninstall.sh`.

**Unresolved experimental handback** (`/var/lib/prox-fan/handback-failed` exists): the EC may still be in manual
mode. Keep `FanCtrlOvrd` Enabled. Keep the patched driver loaded with `fan_control=2` and do not remove the
module option or run `uninstall.sh`: the auto command can only be sent through it. Report to the operator. The
operator decides whether to send EC auto again (`prox-fan restore`), check the fan with `FanCtrlOvrd` briefly
Disabled under the guard, or power-cycle (a cold boot returns the EC to its own control); only after that is the
file removed by hand and removal allowed.

**After a guard emergency** the guard cannot be disarmed cleanly (its emergency is permanent for that invocation,
and its stop handler refuses a clean exit). Removal then uses `uninstall.sh --abnormal-guard`: it stops the
owners and the load, checks `writers-quiet`, runs `restore`, stops the guard so that its ExecStopPost runs
`abort`, checks `writers-quiet` and `restore` again, requires the guard inactive or failed, and repeats the
handback check before removing anything. Before using it: the emergency reviewed, full speed and cooling
verified, no `handback-failed`.

**Interrupted DKMS transaction.** `install.sh` refreshes depmod once when the installed module does not resolve.
Other interruptions inside DKMS (for example the original archived while the replacement is not yet active)
fail the identity checks and stop with the recovery helper in place; reconcile by hand with `dkms status`, the
archive folder and its `.origin`, then re-run.

Otherwise, if the module cannot be removed: delete `/etc/modprobe.d/dell-smm-fanctl.conf`; the next boot loads
the patched module without the option, which behaves like stock. RAPL limits set through sysfs revert at reboot.

## 5. Risks
- The kernel doc warns the manual/auto commands cause "severe sideeffects" on some machines. T4a is the first
  time this model receives them (before it, recovery sends no SMM control command): state 2 only, guard armed,
  power capped, override available.
- Alternating between the two states may pulse audibly; `modulation: "step"` is the fallback.
- `FanCtrlOvrd` NVRAM wear is undocumented; this run makes about 15 writes.
- SMM calls stall all cores briefly; the controller makes about 2 per second.
