#!/bin/bash
# Revision 11 session start (prox, as root): T0r11 (exact reviewed file set, unit tests and script fixture tests
# with no skip, install), the recorded inhibit reviewed exactly, 30/30 W caps checked against the T2b record, the
# session configuration pinned, a fresh guard, the watcher running with a fresh heartbeat.
# Nothing here starts curve control. Exit 0 only with every check passed.
STEP=START; . /root/r11/lib.sh; arm
PF=/root/prox-fan
cd $PF || die "no $PF"
FILES="/root/prox-fan/bin/prox-fan /root/prox-fan/bin/fan /root/prox-fan/tests/test_fan.py /root/prox-fan/tests/test_prox_fan.py /root/prox-fan/install.sh /root/prox-fan/SHA256SUMS
/root/prox-fan/systemd/prox-fan.service /root/prox-fan/systemd/prox-fan-guard.service
/root/prox-fan/systemd/prox-fan-load@.service /root/prox-fan/systemd/prox-fan-probe.service
/root/prox-fan/systemd/prox-fan-calibrate.service /root/r11/watch-post.sh /root/r11/caps.sh /root/r11/lib.sh
/root/r11/r11.py /root/r11/test_r11.py /root/r11/test_lib.sh /root/r11/start-r11.sh /root/r11/watch-r11.sh
/root/r11/t6r11.sh /root/r11/t8.sh /root/r11/t7.sh /root/r11/t9r11.sh /root/r11/fixtures/T2b-rapl-pre-write.json
/root/r11/fixtures/caps-30-rapl.json /root/r11/fixtures/T9-1b2.txt"
[ "$(awk '{print $2}' $R/SHA256SUMS.session | sort)" = "$(echo $FILES | tr ' ' '\n' | sort)" ] || die "manifest file set differs"
sha256sum --strict --quiet -c $R/SHA256SUMS.session || die "files differ from the reviewed hashes"
python3 -m unittest tests/test_prox_fan.py > $E/T0r11-unittest.txt 2>&1 || { tail -5 $E/T0r11-unittest.txt; die "unit tests"; }
python3 -m unittest tests/test_fan.py > $E/T0r11-fan.txt 2>&1 || { tail -5 $E/T0r11-fan.txt; die "fan command tests"; }
(cd $R && python3 -m unittest test_r11.py) > $E/T0r11-r11py.txt 2>&1 || { tail -5 $E/T0r11-r11py.txt; die "r11.py tests"; }
bash $R/test_lib.sh > $E/T0r11-scripts.txt 2>&1 || { tail -5 $E/T0r11-scripts.txt; die "script fixture tests"; }
tail -1 $E/T0r11-unittest.txt; tail -1 $E/T0r11-r11py.txt; tail -1 $E/T0r11-scripts.txt
grep -q skipped $E/T0r11-unittest.txt $E/T0r11-fan.txt $E/T0r11-r11py.txt; rc=$?; [ $rc = 1 ] || die "tests skipped on prox (or the check failed: $rc)"
grep -Eqx '([0-9]+) of \1 script fixture checks passed' $E/T0r11-scripts.txt || die "script fixture summary"
# the exact totals of the reviewed revision (CI and the workstation ran the same files)
grep -Eq '^Ran 292 tests in ' $E/T0r11-unittest.txt && grep -qx OK $E/T0r11-unittest.txt || die "controller tests: not 292 run, all OK"
grep -Eq '^Ran 31 tests in ' $E/T0r11-fan.txt && grep -qx OK $E/T0r11-fan.txt || die "fan command tests: not 31 run, all OK"
grep -Eq '^Ran 21 tests in ' $E/T0r11-r11py.txt && grep -qx OK $E/T0r11-r11py.txt || die "helper tests: not 21 run, all OK"
grep -qx '150 of 150 script fixture checks passed' $E/T0r11-scripts.txt || die "script fixtures: not 150 of 150"
cmp -s $E/T2b-rapl-pre-write.json $R/fixtures/T2b-rapl-pre-write.json || die "T2b record differs from the reviewed copy"
cmp -s $E/T9-1b2.txt $R/fixtures/T9-1b2.txt || die "0x1B2 record differs from the reviewed copy"
for u in prox-fan prox-fan-guard r11-watch; do
  s=$(unit_state $u) && { [ "$s" = inactive ] || [ "$s" = failed ]; } || die "$u is ${s:-unknown}, not ended"
done
slow_smm T0r11-kernel.txt || die "slow SMM call check"
rm -f /run/r11-watch.retire /run/r11-watch.retired /run/r11-watch.hb
prox-fan writers-quiet || die "writers-quiet"
prox-fan owner-ok || die "ownership not released"
[ -e $X/var/lib/prox-fan/handback-failed ] && die "handback-failed exists"
fullspeed || die "full speed not verified"
bash install.sh > $E/T0r11-install.txt 2>&1 || { tail -5 $E/T0r11-install.txt; die "install.sh"; }
cmp -s bin/fan /usr/local/sbin/fan || die "installed fan command differs from the reviewed file"
cmp -s bin/prox-fan /usr/local/sbin/prox-fan || die "installed helper differs from the reviewed file"
echo "installed $(sha256sum /usr/local/sbin/prox-fan | cut -c1-16)"
prox-fan validate || die "validate (qualify) before the session"
# the configuration before this session, kept once, restored exactly by T9r11
if [ -e $E/r11-pre-config.json ]; then cmp -s $E/r11-pre-config.json /etc/prox-fan.json || die "config differs from the kept pre-session copy"
else cp -p /etc/prox-fan.json $E/r11-pre-config.json && cmp -s $E/r11-pre-config.json /etc/prox-fan.json || die "keep pre-session config"; fi
review_inhibit 'revision 12 T6 smoothness fail - curve control blocked pending review' || die "inhibit review"
bash $R/caps.sh $CAP_W > $E/caps-30-r11.log 2>&1 || { tail -3 $E/caps-30-r11.log; die "caps"; }
caps_ok || die "caps not 30/30 W as recorded after caps.sh"
python3 - <<'PY' || die "session configuration"
import json
c = json.load(open("/etc/prox-fan.json"))
c.update(heat_yields=False, curve=[[45, 2200], [70, 4017]], ema_tau_s=30, require_guard=True, start_max_c=65, hot_c=70,
         hot_hold_s=10, crit_c=80, guard_abort_c=85, guard_rise_min_c=75, guard_max_w=35, modulation="ramp",
         ramp_rpm_s=345, ramp_hold_rpm=220, ramp_high_rpm=3650, shortfall_ratio=0.75, shortfall_s=20, valid_timeout_s=5, thermal_high_c=70, thermal_enter_n=2, thermal_release_c=67,
         thermal_release_s=5, cycle_log=True)
open("/etc/prox-fan.json", "w").write(json.dumps(c) + "\n")
print(json.dumps(c))
PY
cp /etc/prox-fan.json $E/r11-session-config.json || die "keep session config"
prox-fan validate || die "validate"
systemctl reset-failed prox-fan-guard prox-fan r11-watch 2>/dev/null
systemctl start prox-fan-guard || die "guard start"
ginv=$(systemctl show -p InvocationID --value prox-fan-guard) && inv_ok "$ginv" || die "no guard invocation"
echo "$ginv" > $E/guard-invocation.txt || die "record guard invocation"; echo "guard $ginv"
for i in $(seq 20); do guard_ok && break; nap 1; done
guard_ok || die "guard not fresh and healthy"
python3 -c 'import json,sys;g=json.load(open(sys.argv[1]));print(json.dumps(g));sys.exit(0 if (g["power_window_s"] or 0)>=5 else 1)' $G || die "guard power window"
systemd-run --unit=r11-watch -p NotifyAccess=all -p WatchdogSec=90 \
  -p "ExecStopPost=/bin/bash /root/r11/watch-post.sh" /bin/bash /root/r11/watch-r11.sh || die "watcher start"
winv=$(systemctl show -p InvocationID --value r11-watch) && inv_ok "$winv" || die "no watcher invocation"
echo "$winv" > $E/watch-invocation.txt || die "record watcher invocation"; echo "watcher $winv"
for i in $(seq 10); do watch_ok && break; nap 1; done
watch_ok || die "watcher heartbeat not fresh"
[ "$(systemctl show -p WatchdogUSec --value r11-watch)" = "1min 30s" ] || die "watcher watchdog is not 90 s"
w1=$(systemctl show -p WatchdogTimestampMonotonic --value r11-watch); nap 5
w2=$(systemctl show -p WatchdogTimestampMonotonic --value r11-watch)
num "$w1" && num "$w2" && [ $w1 -gt 0 ] && [ $w2 -gt $w1 ] || die "watcher watchdog pings not received (${w1:-?} ${w2:-?})"
echo "watcher watchdog 90 s, pings received"
caps_ok || die "caps changed"
pass "(curve control not started; watcher log: journalctl -fu r11-watch)"
