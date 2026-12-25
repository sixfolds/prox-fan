#!/bin/bash
# Offline fixture tests for the session scripts (r14 requirement 3, r15 162 and 170). Runs the real lib.sh and step
# functions against a private temporary fixture root (fake sysfs, /run, /proc, /dev, evidence; marked .r11-fixture,
# which lib.sh, caps.sh and watch-post.sh require of any R11_ROOT) with fake prox-fan, systemctl, journalctl and
# sleep first in PATH. The fake sleep is the clock: it advances the fixture's uptime (and package energy) by the
# requested time, so every timing rule runs on controlled simulated time. Nothing outside the fixture root is
# written. Usage: bash test_lib.sh   (exit 0 = all pass; the last line is "N of N script fixture checks passed")
HERE=$(cd "$(dirname "$0")" && pwd) || exit 2
FAILS=0; N=0; ORIG_PATH=$PATH
unset NOTIFY_SOCKET INVOCATION_ID R11_ROOT
ok() { N=$((N + 1)); echo "ok   $1"; }
bad() { N=$((N + 1)); FAILS=$((FAILS + 1)); echo "FAIL $1"  # evidence for an intermittent failure, fixture data only
  [ -n "${FX:-}" ] && [ -f "$FX/.r11-fixture" ] || return 0
  [ -f "$FX/out" ] && sed 's/^/  out| /' "$FX/out" | tail -n 15
  [ -f "$FX/proc/uptime" ] && echo "  uptime| $(cat "$FX/proc/uptime")"
  [ -f "$FX/run/prox-fan/guard.json" ] && echo "  guard| $(cat "$FX/run/prox-fan/guard.json")"
  [ -f "$FX/fake/calls" ] && sed 's/^/  calls| /' "$FX/fake/calls" | tail -n 5
  return 0; }
check() { local name=$1; shift; if "$@"; then ok "$name"; else bad "$name"; fi; }
checkno() { local name=$1; shift; if "$@"; then bad "$name"; else ok "$name"; fi; }
setup_fail() {  # ends the whole run (or the subshell a setup self-test runs in)
  echo "SETUP FAILED: $*"
  if [ -n "${FX:-}" ] && [ "$FX" != / ] && [ -f "$FX/.r11-fixture" ] && [ -O "$FX" ]; then rm -rf -- "$FX"; fi
  echo "0 of 1 script fixture checks passed"; exit 2
}
GINV=eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee; CINV=cccccccccccccccccccccccccccccccc; WINV=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa

unit() { local d=$FX/fake/units/$1; mkdir -p $d && echo $2 > $d/ActiveState && echo $3 > $d/InvocationID && echo $4 > $d/MainPID; }
fresh_guard() {  # $1: age offset in s (negative = older)
  python3 -c 'import json,sys,time;json.dump(dict(pid=int(sys.argv[2]),invocation=sys.argv[3],mono=time.monotonic()+float(sys.argv[4]),wall=time.time(),ready=True,healthy=True,emergency=None,guard_max_w=35,watts=20.0,energy_age_s=0.5,power_window_s=10.0),open(sys.argv[1],"w"))' \
    $FX/run/prox-fan/guard.json $$ $GINV ${1:-0}
}
limits() { echo $1 > $FX/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw; echo $2 > $FX/sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw; }
lim_is() { [ "$(cat $FX/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw)" = $1 ] && [ "$(cat $FX/sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw)" = $2 ]; }
calls() { grep -q -- "$1" $FX/fake/calls 2>/dev/null; }

setup() {  # a fresh fixture: capped RAPL, full speed, a fresh guard, running controller and watcher records
  FX=$(mktemp -d) || setup_fail "mktemp"
  local ls; ls=$(ls -A "$FX") || setup_fail "fixture dir '$FX' unreadable"
  { [ -n "$FX" ] && [ "$FX" != / ] && [ -d "$FX" ] && [ -O "$FX" ] && [ -z "$ls" ]; } || setup_fail "fixture dir '$FX'"
  touch "$FX/.r11-fixture" || setup_fail "marker"
  local F=$FX/fake
  ( set -e
    [ -z "${FX_BREAK:-}" ] || false  # setup self-test: an intermediate failure must end the run
    mkdir -p $F/bin $F/units $FX/sys/class/hwmon/hwmon0 $FX/sys/class/hwmon/hwmon1 $FX/sys/class/powercap/intel-rapl:0 \
      $FX/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd $FX/sys/devices/system/cpu/intel_pstate \
      $FX/run/prox-fan $FX/var/lib/prox-fan $FX/root/prox-fan-evidence $FX/proc/$$ $FX/dev/cpu/0 $FX/etc
    echo coretemp > $FX/sys/class/hwmon/hwmon0/name; echo 50000 > $FX/sys/class/hwmon/hwmon0/temp1_input
    echo dell_smm > $FX/sys/class/hwmon/hwmon1/name; echo 5600 > $FX/sys/class/hwmon/hwmon1/fan1_input
    echo Enabled > $FX/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value
    Z=$FX/sys/class/powercap/intel-rapl:0
    echo 1 > $Z/enabled; echo 1000000 > $Z/energy_uj; echo 262143328850 > $Z/max_energy_range_uj
    limits 30000000 30000000
    echo 0 > $FX/sys/devices/system/cpu/intel_pstate/no_turbo
    echo "5000.00 1.00" > $FX/proc/uptime
    printf '0::/system.slice/prox-fan-guard.service /system.slice/prox-fan.service\n' > $FX/proc/$$/cgroup
    cp $HERE/fixtures/T2b-rapl-pre-write.json $HERE/fixtures/T9-1b2.txt $FX/root/prox-fan-evidence/
    python3 -c 'import struct,sys;open(sys.argv[1],"wb").write(b"\0"*0x1B2+struct.pack("<Q",0x2000003))' $FX/dev/cpu/0/msr
    echo $GINV > $FX/root/prox-fan-evidence/guard-invocation.txt; echo $WINV > $FX/root/prox-fan-evidence/watch-invocation.txt
    echo $CINV > $FX/root/prox-fan-evidence/r11-last-controller-$GINV.txt
    echo $WINV > $F/winv; echo 20 > $F/watts; echo 0.01 > $F/realsleep
    echo "kernel: dell_smm_hwmon: Forcing automatic/manual fan control commands 0x34a3/0x35a3" > $F/journal.kernel
    unit prox-fan-guard active $GINV $$; unit prox-fan active $CINV $$; unit r11-watch active $WINV 1
    echo "$WINV 500000" > $FX/run/r11-watch.hb
    fresh_guard
    cat > $F/bin/systemctl <<'EOF'
#!/bin/bash
# fake systemctl; failure switches: fake/fail.show.<unit> (every show of that unit), fake/fail.state.<unit>
D=$R11_ROOT/fake/units; F=$R11_ROOT/fake
[ -x $F/on_systemctl ] && $F/on_systemctl "$@"
# the guard record ages by the real monotonic clock (r11.py fresh()): refreshed here too, since every guard
# check queries the manager first, so a slow workstation between fake-clock steps cannot make it stale
[ -e $F/guard.live ] && $F/guard-refresh
case $1 in
show) shift; unit=""; props=(); value=0
  while [ $# -gt 0 ]; do case $1 in -p) props+=("$2"); shift 2;; --value) value=1; shift;; --no-pager) shift;; *) unit=$1; shift;; esac; done
  u=${unit%.service}; [ -e $F/fail.show.$u ] && exit 1
  for p in "${props[@]}"; do
    [ "$p" = ActiveState ] && [ -e $F/fail.state.$u ] && exit 1
    v=$(cat $D/$u/$p 2>/dev/null); [ "$p" = ActiveState ] && v=${v:-inactive}
    if [ $value = 1 ]; then echo "$v"; else echo "$p=$v"; fi
  done ;;
list-jobs) exit 0 ;;
is-enabled) echo disabled ;;
*) echo "systemctl $*" >> $F/calls ;;
esac
EOF
    cat > $F/bin/prox-fan <<'EOF'
#!/bin/bash
# fake prox-fan; `rapl` reports the record matching the fixture's limit files (T2b, the 30 W record, or neither)
F=$R11_ROOT/fake; Z=$R11_ROOT/sys/class/powercap/intel-rapl:0; echo "prox-fan $*" >> $F/calls
case $1 in
abort) echo "abort-limits $(cat $Z/constraint_0_power_limit_uw 2>/dev/null)/$(cat $Z/constraint_1_power_limit_uw 2>/dev/null)" >> $F/calls
       echo Enabled > $R11_ROOT/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value
       [ -e $F/abort.fail ] && exit 1; exit 0 ;;
rapl) [ -e $F/rapl.stopwatch ] && { rm $F/rapl.stopwatch; echo failed > $F/units/r11-watch/ActiveState; }
      l=$(cat $Z/constraint_0_power_limit_uw 2>/dev/null)/$(cat $Z/constraint_1_power_limit_uw 2>/dev/null)
      case $l in 30000000/30000000) cat $F/caps.json;; 65000000/175000000) cat $F/t2b.json;;
      *) python3 -c 'import json,sys;r=json.load(open(sys.argv[1]));r["zones"]["intel-rapl:0"]["long_term"]["power_limit_uw"]=-1;print(json.dumps(r))' $F/caps.json;; esac ;;
rapl-check) [ "$(cat $Z/constraint_0_power_limit_uw 2>/dev/null)" = $(($2 * 1000000)) ] && [ "$(cat $Z/constraint_1_power_limit_uw 2>/dev/null)" = $(($3 * 1000000)) ] ;;
writers-quiet) n=$(cat $F/wq.fail 2>/dev/null || echo 0); [ $n -gt 0 ] && { echo $((n - 1)) > $F/wq.fail; exit 1; }; exit 0 ;;
inhibit) shift; echo "T $*" >> $R11_ROOT/var/lib/prox-fan/inhibit ;;
*) exit $(cat $F/$1.rc 2>/dev/null || echo 0) ;;
esac
EOF
    cat > $F/bin/journalctl <<'EOF'
#!/bin/bash
# fake journalctl; failure switches: fake/fail.journal.unit (-u), fake/fail.journal.kernel (-k), fake/fail.journal.inv
# journal.<kind> for text, journal.<kind>.json for -o json; an invocation query reads journal.inv.<id>[.json] first
F=$R11_ROOT/fake; k=inv; j=""; id=""
for a in "$@"; do case $a in -u) k=unit;; -k) k=kernel;; json) j=.json;; _SYSTEMD_INVOCATION_ID=*) id=${a#*=};; esac; done
[ -e $F/fail.journal.$k ] && exit 1
if [ -n "$id" ] && [ -e $F/journal.inv.$id$j ]; then cat $F/journal.inv.$id$j; else cat $F/journal.$k$j 2>/dev/null; fi; exit 0
EOF
    cat > $F/bin/sleep <<'EOF'
#!/bin/bash
# fake sleep = the fixture clock: uptime and package energy advance by the requested time (atomically), the
# heartbeat and the guard record follow it when fake/hb.live and fake/guard.live exist, then fake/on_sleep runs.
F=$R11_ROOT/fake; U=$R11_ROOT/proc/uptime; EN=$R11_ROOT/sys/class/powercap/intel-rapl:0/energy_uj
cs=$(awk -v s="${1:-0}" 'BEGIN { printf "%d", s * 100 }')
read u r < $U; u=${u/./}; u=$((10#$u + cs))
printf '%d.%02d 1.00\n' $((u / 100)) $((u % 100)) > $U.$$ && mv $U.$$ $U
e=$(cat $EN 2>/dev/null); [[ $e =~ ^[0-9]+$ ]] && { echo $((e + $(cat $F/watts) * 10000 * cs)) > $EN.$$ && mv $EN.$$ $EN; }
[ -e $F/hb.live ] && { echo "$(cat $F/winv) $u" > $R11_ROOT/run/hb.$$ && mv $R11_ROOT/run/hb.$$ $R11_ROOT/run/r11-watch.hb; }
[ -e $F/guard.live ] && $F/guard-refresh
[ -x $F/on_sleep ] && $F/on_sleep $u
exec /usr/bin/sleep $(cat $F/realsleep)
EOF
    cp $HERE/fixtures/caps-30-rapl.json $F/caps.json; cp $HERE/fixtures/T2b-rapl-pre-write.json $F/t2b.json
    printf '%s\n' '#!/bin/bash' 'G=$R11_ROOT/run/prox-fan/guard.json' 'python3 -c '\''import json,sys,time;g=json.load(open(sys.argv[1]));g["mono"]=time.monotonic();json.dump(g,open(sys.argv[2],"w"))'\'' $G $G.$$ && mv $G.$$ $G' > $F/guard-refresh
    chmod +x $F/bin/systemctl $F/bin/prox-fan $F/bin/journalctl $F/bin/sleep $F/guard-refresh
  )
  local rc=$?; [ $rc = 0 ] || setup_fail "fixture writes (status $rc)"
  export R11_ROOT=$FX R11_DIR=$HERE PATH=$F/bin:$ORIG_PATH
  local c; for c in prox-fan systemctl journalctl sleep; do
    [ "$(command -v $c)" = "$F/bin/$c" ] && [ -x "$F/bin/$c" ] || setup_fail "$c resolves to $(command -v $c)"
  done
  touch $F/calls || setup_fail "calls"
}
teardown() {
  export PATH=$ORIG_PATH; unset R11_ROOT
  if [ -n "${FX:-}" ] && [ "$FX" != / ] && [ -f "$FX/.r11-fixture" ] && [ -O "$FX" ]; then rm -rf -- "$FX"; fi
  FX=""
}
L() { bash -c ". $HERE/lib.sh; $1"; }  # a lib.sh expression in a fresh shell
W() { INVOCATION_ID=$WINV timeout $1 bash $HERE/watch-r11.sh > $FX/watch.log 2>&1; }

echo "== fixture isolation"
st=$( ( FX_BREAK=1 setup; echo "TESTS STARTED" ) 2>&1 ); sr=$?
check "an intermediate setup failure ends the run" [ $sr = 2 ]
check "the failure is the fixture writes" grep -q "^SETUP FAILED: fixture writes" <<<"$st"
checkno "no test starts after a setup failure" grep -q "TESTS STARTED" <<<"$st"
setup
U2=$FX/unmarked; mkdir -p $U2 && cp -r $FX/sys $FX/root $FX/run $FX/var $FX/fake $U2/ && rm -f $U2/fake/calls \
  || setup_fail "unmarked copy"  # complete, marker missing
snap() { ( set -o pipefail; cd $U2 && find . -type f -exec sha256sum {} + | sort ); }
before=$(snap) && [ $(wc -l <<<"$before") -ge 10 ] || setup_fail "unmarked snapshot"
bash -c "R11_ROOT=$U2; . $HERE/lib.sh; echo SOURCED" > $FX/out 2>&1; r1=$?
check "lib refuses an unmarked root" grep -qx "R11_ROOT $U2 is not a fixture root" $FX/out
check "lib refusal exits 1" [ $r1 = 1 ]
checkno "lib never sourced into an unmarked root" grep -q SOURCED $FX/out
env R11_ROOT=$U2 bash $HERE/caps.sh 30 > $FX/out 2>&1; r2=$?
check "caps.sh refuses an unmarked root" grep -qx "R11_ROOT $U2 is not a fixture root" $FX/out
check "caps.sh refusal exits 1" [ $r2 = 1 ]
env R11_ROOT=$U2 bash $HERE/watch-post.sh > $FX/out 2>&1; r3=$?
check "watch-post refuses an unmarked root" grep -qx "R11_ROOT $U2 is not a fixture root" $FX/out
check "watch-post refusal exits 1" [ $r3 = 1 ]
checkno "no logged fake command ran against the unmarked root" [ -e $U2/fake/calls ]  # abort, rapl, systemctl changes
after=$(snap) || setup_fail "unmarked snapshot after"
check "the unmarked root is unchanged" [ "$after" = "$before" ]
teardown

echo "== caps_ok"
setup
check "capped record accepted" L caps_ok
python3 -c 'import json,sys;c=json.load(open(sys.argv[1]));c["pl1"]["window_s"]=28.0;json.dump(c,open(sys.argv[1],"w"))' $FX/fake/caps.json
checkno "changed time window refused" L caps_ok
cp $HERE/fixtures/caps-30-rapl.json $FX/fake/caps.json; limits 65000000 175000000
checkno "stock limits refused as caps" L caps_ok
limits 30000000 45000000; checkno "partial caps refused" L caps_ok
teardown

echo "== guard_ok and watch_ok"
setup
check "fresh guard accepted" L guard_ok
fresh_guard -10; checkno "stale guard refused" L guard_ok
fresh_guard; printf '0::/system.slice/other.service\n' > $FX/proc/$$/cgroup
checkno "guard PID outside its cgroup refused" L guard_ok
printf '0::/system.slice/prox-fan-guard.service /system.slice/prox-fan.service\n' > $FX/proc/$$/cgroup
echo ffffffffffffffffffffffffffffffff > $FX/root/prox-fan-evidence/guard-invocation.txt
checkno "other guard invocation refused" L guard_ok
check "fresh watcher accepted" L watch_ok
echo "5007.00 1.00" > $FX/proc/uptime; checkno "heartbeat 7 s old refused" L watch_ok
echo "5000.00 1.00" > $FX/proc/uptime; echo failed > $FX/fake/units/r11-watch/ActiveState
checkno "ended watcher refused" L watch_ok
teardown

echo "== watcher actions (controlled clock)"
setup; touch $FX/fake/guard.live
limits 65000000 175000000; W 4  # caps lost while control runs
check "caps loss aborts" calls "abort watcher: caps not 30/30 W"
check "an end of the watcher aborts" calls "abort watcher: exited"
teardown
setup
fresh_guard -10; W 12  # only the guard lost: power is available on the advancing clock
check "guard loss alone aborts after 6 s" calls "abort watcher: lost for 6 s: guard$"
check "first guard-loss abort on the 4th loop (6 s)" [ "$(awk '/WATCHER ABORT/ { print n; exit } /pkg=/ { n++ }' $FX/watch.log)" = 4 ]
checkno "guard loss not reported as caps or power" calls "caps not\|lost for 6 s:.*power"
check "power was measured" grep -q 'mw=20000 ' $FX/watch.log
teardown
setup; touch $FX/fake/guard.live
touch $FX/fake/fail.state.prox-fan; limits 65000000 175000000; W 4  # controller state unknown, all else readable
check "unknown controller state counts as running" calls "abort watcher: caps not 30/30 W"
teardown
setup; touch $FX/fake/guard.live
: > $FX/sys/class/powercap/intel-rapl:0/energy_uj; W 12  # the energy reading lost
check "lost power reading aborts after 6 s" calls "abort watcher: lost for 6 s: power$"
check "first power-loss abort on the 4th loop (6 s)" [ "$(awk '/WATCHER ABORT/ { print n; exit } /pkg=/ { n++ }' $FX/watch.log)" = 4 ]
teardown
setup; touch $FX/fake/guard.live
echo inactive > $FX/fake/units/prox-fan/ActiveState; limits 65000000 175000000; W 3
checkno "no action while control is stopped" calls "abort watcher: caps"
teardown

echo "== watcher close"
setup; touch $FX/fake/guard.live; echo 0.2 > $FX/fake/realsleep
echo inactive > $FX/fake/units/prox-fan/ActiveState
( W 30; rc=$?
  echo inactive > $FX/fake/units/r11-watch/ActiveState
  SERVICE_RESULT=success EXIT_CODE=exited EXIT_STATUS=$rc INVOCATION_ID=$WINV bash $HERE/watch-post.sh >> $FX/watch.log 2>&1 ) &
wp=$!
L watch_retire > $FX/out 2>&1; rr=$?; wait $wp
check "acknowledged close passes" [ $rr = 0 ]
checkno "acknowledged close runs no abort" calls "prox-fan abort"
teardown
setup; touch $FX/fake/guard.live  # close requested while control runs: refused, the watcher keeps going
( W 6 ) &
wp=$!; /usr/bin/sleep 1; echo $WINV > $FX/run/r11-watch.retire; wait $wp
check "close refused while control runs" grep -q "close refused: control is active" $FX/watch.log
check "watcher killed later still aborts" calls "abort watcher: exited"
teardown
setup
SERVICE_RESULT=watchdog EXIT_CODE=killed EXIT_STATUS=ABRT INVOCATION_ID=$WINV bash $HERE/watch-post.sh > /dev/null 2>&1
check "watchdog end aborts" calls "abort watcher ended (watchdog"
: > $FX/fake/calls; echo $WINV > $FX/run/r11-watch.retired
SERVICE_RESULT=success EXIT_CODE=exited EXIT_STATUS=1 INVOCATION_ID=$WINV bash $HERE/watch-post.sh > /dev/null 2>&1
check "non-zero exit aborts even when marked closed" calls "abort watcher ended"
teardown

echo "== T7 monitor"
setup
( R11_SOURCE_ONLY=1; . $HERE/t7.sh; U=prox-fan-load@4.service; MAXE=262143328850
  : > $FX/sys/class/powercap/intel-rapl:0/energy_uj; monitor ) > $FX/out 2>&1
check "missing energy stops" grep -q "STOP: first energy reading invalid" $FX/out
check "missing energy abort recorded" calls "abort T7"
teardown
setup
touch $FX/fake/fail.state.prox-fan
( R11_SOURCE_ONLY=1; . $HERE/t7.sh; U=prox-fan-load@4.service; MAXE=262143328850; unit prox-fan-load@4 active x 1; monitor ) > $FX/out 2>&1
check "unknown controller state in the monitor stops" grep -q "STOP: controller state unknown" $FX/out
teardown

setup; touch $FX/fake/hb.live $FX/fake/guard.live
unit prox-fan-load@8 inactive dddddddddddddddddddddddddddddddd 0; echo 123456789 > $FX/fake/units/prox-fan-load@8/ExecMainStartTimestampMonotonic
echo signal > $FX/fake/units/prox-fan-load@8/Result
printf '{"MESSAGE": "workers started 8", "__MONOTONIC_TIMESTAMP": "123500000"}\n' > $FX/fake/journal.inv.dddddddddddddddddddddddddddddddd.json
printf 'workers started 8\nprotection lost; ending load\n' > $FX/fake/journal.inv.dddddddddddddddddddddddddddddddd
printf '{"MESSAGE": "ending: 71C >= hot_c: full speed", "__MONOTONIC_TIMESTAMP": "200000000"}\n' > $FX/fake/journal.inv.$CINV.json
echo "recover: full speed verified (5600 RPM); release ok; FanCtrlOvrd True; OK" > $FX/fake/journal.inv.$CINV
cat > $FX/fake/on_systemctl <<EOF
#!/bin/bash
D=$FX/fake/units
[ "\$1" = start ] && echo active > \$D/prox-fan-load@8/ActiveState
EOF
cat > $FX/fake/on_sleep <<EOF
#!/bin/bash
D=$FX/fake/units; u=\$1
if [ \$u -ge 501000 ] && [ "\$(cat \$D/prox-fan-load@8/ActiveState)" = active ]; then
  echo failed > \$D/prox-fan-load@8/ActiveState; echo deactivating > \$D/prox-fan/ActiveState
  echo 1 > $FX/fake/trip-at
fi
if [ -e $FX/fake/trip-at ] && [ \$u -ge 501800 ]; then
  rm $FX/fake/trip-at; echo failed > \$D/prox-fan/ActiveState
  echo '{"mode": "stopped", "recovered": true, "by": "$CINV"}' > $FX/run/prox-fan/status.json
  echo "T 71C >= hot_c: full speed" > $FX/var/lib/prox-fan/inhibit
  echo 50000 > $FX/sys/class/hwmon/hwmon0/temp1_input
fi
exit 0
EOF
chmod +x $FX/fake/on_systemctl $FX/fake/on_sleep
echo 50000 > $FX/sys/class/hwmon/hwmon0/temp1_input
( R11_SOURCE_ONLY=1; . $HERE/t7.sh; arm; stage 8 ) > $FX/out 2>&1
check "T7 hot trip with the controller terminal 8 s after the load: outcome (b)" grep -q "PASS outcome (b); resumed" $FX/out
check "T7 outcome (b) checked admission" grep -q "workers .* trip" $FX/out
teardown

echo "== settled: two recoveries in turn"
setup
echo failed > $FX/fake/units/prox-fan/ActiveState
echo "{\"mode\": \"stopped\", \"recovered\": true, \"by\": \"$CINV\"}" > $FX/run/prox-fan/status.json
echo "recover: full speed verified (5600 RPM); release ok; FanCtrlOvrd True; OK" > $FX/fake/journal.inv
echo 3 > $FX/fake/wq.fail; check "waits for the second recovery" L "settled $CINV"
echo 40 > $FX/fake/wq.fail; checkno "writers never quiet refused" L "settled $CINV"
echo 0 > $FX/fake/wq.fail; echo "recover: full speed NOT verified" > $FX/fake/journal.inv
checkno "unverified recovery refused" L "settled $CINV"
teardown

echo "== T6 judge"
setup
python3 - $FX/run/prox-fan/cycles.jsonl $CINV <<'PY'
import json, sys
c, inv = sys.argv[1], sys.argv[2]
with open(c, "w") as f:
    for i in range(1, 431):
        f.write(json.dumps(dict(invocation=inv, seq=i, mode="verifying" if i <= 10 else "curve", valid=True,
                                rpm=2000 + (100 if i % 2 else -100), target_rpm=2000, obs_mono=1000.0 + i,
                                temp_c=60, transitions=i, thermal_high=False, time=str(i))) + "\n")
PY
status() { python3 -c 'import json,sys,time;json.dump(dict(invocation=sys.argv[2],mode="curve",valid=True,pid=int(sys.argv[3]),mono=time.monotonic(),cycle_seq=int(sys.argv[4]),cycle_dropped=0,cycle_errors=0),open(sys.argv[1],"w"))' $FX/run/prox-fan/status.json $CINV $$ $1; }
J() { ( R11_SOURCE_ONLY=1 R11_T6_DUR=400; . $HERE/t6r11.sh; SINCE=now; judge $CINV ) > $FX/out 2>&1; }
status 430; check "judge passes complete evidence" J
check "numerical summary reports the criteria only" grep -qx "NUMERICAL CRITERIA PASS" $FX/root/prox-fan-evidence/T6r11-summary.txt
checkno "numerical summary names no verdict" grep -q "ACCEPTANCE\|VERDICT" $FX/root/prox-fan-evidence/T6r11-summary.txt
touch $FX/fake/fail.journal.unit; status 430; checkno "failed unit journal read fails" J
check "unit journal failure reported" grep -qx "journal read failed" $FX/out
rm $FX/fake/fail.journal.unit; touch $FX/fake/fail.journal.kernel; status 430; checkno "failed kernel journal read fails" J
check "kernel journal failure reported" grep -qx "kernel journal read failed" $FX/out
rm $FX/fake/fail.journal.kernel; cp $FX/fake/journal.kernel $FX/fake/k; echo "x: SMM call took 600 ms" >> $FX/fake/journal.kernel; status 430
checkno "slow SMM call fails" J
check "and is counted" grep -qx "slow SMM calls since the driver load: 1" $FX/root/prox-fan-evidence/T6r11-summary.txt
echo "other line" > $FX/fake/journal.kernel; status 430; checkno "a kernel journal without the driver load fails" J
mv $FX/fake/k $FX/fake/journal.kernel; status 440; J; jr=$?
check "log short of the boundary is incomplete (4)" [ $jr = 4 ]
teardown

echo "== T9 power restoration"
T9() { ( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; arm; "$@" && DONE=1 ) > $FX/out 2>&1; }  # DONE: a return is not a stop
setup; touch $FX/fake/hb.live
check "restore passes with the record" T9 restore_power
check "stock limits written" lim_is 65000000 175000000
teardown
setup; touch $FX/fake/hb.live
# the evidence directory becomes a file once PL2 is raised: no evidence or log file can be written from then on
printf '#!/bin/bash\nE=%s/root/prox-fan-evidence\n[ -d $E ] && [ "$(cat %s/sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw)" = 175000000 ] && { mv $E $E.gone; echo x > $E; }\nexit 0\n' $FX $FX > $FX/fake/on_systemctl
chmod +x $FX/fake/on_systemctl
T9 restore_power
check "evidence loss after raising stops" grep -q "T9 STOP: " $FX/out
check "no evidence destination was left" [ -f $FX/root/prox-fan-evidence ]
check "caps back despite the evidence failure" lim_is 30000000 30000000
check "caps verified" grep -q "30/30 W caps reapplied and verified" $FX/out
teardown
setup; touch $FX/fake/hb.live
rm $FX/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw; mkdir $FX/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw
T9 restore_power  # PL2 raised, PL1 write fails (and fails again on the way back)
check "partial restore stops" grep -q "T9 STOP: PL1 write" $FX/out
check "PL2 back at 30 W after a partial restore" [ "$(cat $FX/sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw)" = 30000000 ]
check "unverifiable caps reported" grep -q "30 W CAPS NOT VERIFIED" $FX/out
teardown
setup; touch $FX/fake/hb.live
python3 -c 'import struct,sys;open(sys.argv[1],"wb").write(b"\0"*0x1B2+struct.pack("<Q",0x3000003))' $FX/dev/cpu/0/msr
T9 restore_power
check "0x1B2 checked before raising" grep -q "differs from the record 0x2000003 before raising power" $FX/out
check "power not raised on that stop" lim_is 30000000 30000000
teardown
setup; touch $FX/fake/hb.live; echo x >> $FX/root/prox-fan-evidence/T2b-rapl-pre-write.json
T9 restore_power
check "T2b record bound to the reviewed copy" grep -q "T2b record differs from the reviewed copy" $FX/out
teardown
setup; touch $FX/fake/hb.live; echo "T x" > $FX/var/lib/prox-fan/inhibit
T9 restore_power
check "inhibit stops before raising" grep -q "T9 STOP: inhibit present" $FX/out
check "no raise with an inhibit" lim_is 30000000 30000000
teardown

setup; touch $FX/fake/hb.live
cat > $FX/fake/on_systemctl <<EOF
#!/bin/bash
Z=$FX/sys/class/powercap/intel-rapl:0
a=\$(cat \$Z/constraint_0_power_limit_uw) && b=\$(cat \$Z/constraint_1_power_limit_uw) || { echo "read failed" >> $FX/fake/pl1.log; exit 0; }
[[ \$a =~ ^[0-9]+\$ ]] && [[ \$b =~ ^[0-9]+\$ ]] || { echo "read failed (non-numeric)" >> $FX/fake/pl1.log; exit 0; }
echo "\$a" >> $FX/fake/pl1.log
[ "\$b" = 175000000 ] && { echo "inject \$a/\$b" >> $FX/fake/pl1.log; echo "T operator" > $FX/var/lib/prox-fan/inhibit; }
exit 0
EOF
chmod +x $FX/fake/on_systemctl
T9 restore_power  # an operator abort right after the PL2 write
check "inhibit after the first write stops the raise" grep -q "T9 STOP: inhibit present" $FX/out
check "the first sample at the injection is 30 W / 175 W" [ "$(grep -m1 '^inject ' $FX/fake/pl1.log)" = "inject 30000000/175000000" ]
rc=0; grep -q "read failed" $FX/fake/pl1.log || rc=$?
check "no failed or non-numeric limit read in the hook" [ $rc = 1 ]
rc=0; grep -qx 65000000 $FX/fake/pl1.log || rc=$?
check "PL1 was never raised" [ $rc = 1 ]
check "both limits back at 30 W" lim_is 30000000 30000000
check "caps written before the abort" calls "abort-limits 30000000/30000000"
teardown
setup; touch $FX/fake/hb.live $FX/fake/rapl.stopwatch  # the watcher ends during the comparison
T9 restore_power
check "watcher loss during the comparison stops" grep -q "T9 STOP: watcher heartbeat lost" $FX/out
check "watcher loss in the transition puts the caps back" lim_is 30000000 30000000
check "caps written before that abort" calls "abort-limits 30000000/30000000"
teardown

setup; touch $FX/fake/hb.live  # an inhibit after the first post-comparison check, before stock is taken as verified
cat > $FX/fake/on_systemctl <<EOF
#!/bin/bash
Z=$FX/sys/class/powercap/intel-rapl:0
[ "\$(cat \$Z/constraint_0_power_limit_uw)" = 65000000 ] || exit 0
n=\$(( \$(cat $FX/fake/n 2>/dev/null || echo 0) + 1 )); echo \$n > $FX/fake/n
[ \$n = 3 ] && echo "T operator" > $FX/var/lib/prox-fan/inhibit
exit 0
EOF
chmod +x $FX/fake/on_systemctl
( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; arm; restore_power && { DONE=1; echo "PHASE=$PHASE"; } ) > $FX/out 2>&1
check "inhibit before stock is verified stops in the transition" grep -q "T9 STOP: inhibit present" $FX/out
checkno "stock phase never entered" grep -q "PHASE=stock" $FX/out
check "caps back before that abort" calls "abort-limits 30000000/30000000"
check "both limits back at 30 W (transition)" lim_is 30000000 30000000
teardown
setup; touch $FX/fake/hb.live; limits 65000000 175000000; echo inactive > $FX/fake/units/prox-fan/ActiveState
printf '#!/bin/bash\necho "T operator" > %s/var/lib/prox-fan/inhibit\n' $FX > $FX/fake/on_sleep; chmod +x $FX/fake/on_sleep
( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; arm; PHASE=stock; STOCK_END=complete; watch_retire() { return 0; }; handback ) > $FX/out 2>&1
check "inhibit during the handback verification stops" grep -q "T9 STOP: inhibit at the handback" $FX/out
checkno "inhibit during the handback never reports PASS" grep -q "T9 PASS" $FX/out
teardown
FS() { ( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; fullspeed && echo FULL || echo NOTFULL ) > $FX/out 2>&1; }
setup  # third qualifying reading after the 30 s deadline (one slow sleep of 40 s)
printf '#!/bin/bash\nU=%s/proc/uptime; c=%s/fake/n; n=$(( $(cat $c 2>/dev/null || echo 0) + 1 )); echo $n > $c\n[ $n = 2 ] && { read u r < $U; u=${u/./}; u=$((10#$u + 4000)); printf "%%d.%%02d 1.00\\n" $((u / 100)) $((u %% 100)) > $U; }\nexit 0\n' $FX $FX > $FX/fake/on_sleep; chmod +x $FX/fake/on_sleep
FS; check "third reading past the 30 s deadline is not full speed" grep -qx NOTFULL $FX/out
teardown
setup  # good, good, then low from the third reading on
printf '#!/bin/bash\nc=%s/fake/n; n=$(( $(cat $c 2>/dev/null || echo 0) + 1 )); echo $n > $c\n[ $n -ge 2 ] && echo 1500 > %s/sys/class/hwmon/hwmon1/fan1_input; exit 0\n' $FX $FX > $FX/fake/on_sleep; chmod +x $FX/fake/on_sleep
FS; check "two good readings then low is not full speed" grep -qx NOTFULL $FX/out
teardown
setup  # three good readings in time
FS; check "three good readings in time is full speed" grep -qx FULL $FX/out
teardown
setup; limits 65000000 175000000  # cooling already seen lost: the caps go on at once, though the fan now reads full
( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; PHASE=stock; COOL_LOST=1; die_first; echo "after $(cat $Z/constraint_0_power_limit_uw)/$(cat $Z/constraint_1_power_limit_uw)" ) > $FX/out 2>&1
check "a seen cooling loss caps at once despite a full reading" grep -qx "after 30000000/30000000" $FX/out
teardown
LOWFAN='fan() { local c=$R11_ROOT/fake/fan.n n; n=$(( $(cat $c 2>/dev/null || echo 0) + 1 )); echo $n > $c; if [ $n -le $LOW_N ]; then echo 1500; else echo 5600; fi; }'
setup; touch $FX/fake/hb.live; limits 65000000 175000000  # observation reads 1,500 once, then 5,600 at once
( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; arm; LOW_N=1; eval "$LOWFAN"; PHASE=stock; stock_observation ) > $FX/out 2>&1
check "low then full at stock: stops on cooling" grep -q "T9 STOP: cooling lost at stock power (fan 1500" $FX/out
check "low then full at stock: caps written before the abort" calls "abort-limits 30000000/30000000"
teardown
setup; touch $FX/fake/hb.live; limits 65000000 175000000  # handback verification fails (32 low reads), then 5,600
( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; arm; LOW_N=32; eval "$LOWFAN"; PHASE=stock; STOCK_END=complete; watch_retire() { return 0; }; handback ) > $FX/out 2>&1
check "failed handback verification stops" grep -q "T9 STOP: full speed not verified at the handback" $FX/out
check "failed handback verification: caps before the abort" calls "abort-limits 30000000/30000000"
checkno "failed handback verification never reports PASS" grep -q "T9 PASS" $FX/out
teardown
setup; touch $FX/fake/hb.live; limits 65000000 175000000; rm $FX/sys/class/hwmon/hwmon0/temp1_input
( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; arm; PHASE=stock; stock_observation ) > $FX/out 2>&1  # temperature lost, cooling fine: a stop, stock power kept after verification
check "lost temperature at stock stops" grep -q "T9 STOP: a reading lost at stock power (pkg ?" $FX/out
check "lost temperature with cooling verified keeps stock power" lim_is 65000000 175000000
check "lost temperature: no caps at the abort" calls "abort-limits 65000000/175000000"
teardown

echo "== T9 stock observation (power kept on heat)"
stock() { ( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; arm; PHASE=stock; "$@" && { DONE=1; echo "END=$STOCK_END"; } ) > $FX/out 2>&1; }
hot_for() {  # package 93 C from uptime 5010 s for $1 s, then 80 C
  printf '#!/bin/bash\nT=%s/sys/class/hwmon/hwmon0/temp1_input\nif [ $1 -ge 501000 ] && [ $1 -lt %d ]; then echo 93000 > $T; else echo 80000 > $T; fi\n' $FX $((501000 + $1 * 100)) > $FX/fake/on_sleep
  chmod +x $FX/fake/on_sleep
}
setup; touch $FX/fake/hb.live; limits 65000000 175000000; hot_for 10
stock stock_observation
check "93 C over 8 s of samples: observation completes" grep -q "END=complete" $FX/out
check "full 300 s observed" grep -q "full speed, 30[0-9] s" $FX/out
teardown
setup; touch $FX/fake/hb.live; limits 65000000 175000000; hot_for 12
stock stock_observation
check "93 C over 10 s of samples: observation ends early" grep -q "END=ended early: 93C for 10 s; fan full, stock power kept" $FX/out
check "heat keeps stock power" lim_is 65000000 175000000
checkno "heat runs no abort" calls "prox-fan abort"
teardown
setup; touch $FX/fake/hb.live; limits 65000000 175000000
printf '#!/bin/bash\nT=%s/sys/class/hwmon/hwmon0/temp1_input\nif [ $1 -ge 501000 ]; then echo 92000 > $T; else echo 80000 > $T; fi\n' $FX > $FX/fake/on_sleep; chmod +x $FX/fake/on_sleep
stock stock_observation
check "exactly 92 C for 10 s ends the observation" grep -q "END=ended early: 92C for 10 s" $FX/out
teardown
setup; touch $FX/fake/hb.live; hot_for 60
( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; arm; restore_power && stock_observation && { DONE=1; echo "PHASE=$PHASE END=$STOCK_END"; } ) > $FX/out 2>&1
check "the restore itself enters the stock phase" grep -q "PHASE=stock END=ended early: 93C for 10 s" $FX/out
check "heat after the real restore keeps stock power" lim_is 65000000 175000000
teardown
setup; touch $FX/fake/hb.live
printf '#!/bin/bash\n[ $1 -ge 501000 ] && echo 2000 > %s/sys/class/hwmon/hwmon1/fan1_input; exit 0\n' $FX > $FX/fake/on_sleep; chmod +x $FX/fake/on_sleep
( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; arm; restore_power && stock_observation ) > $FX/out 2>&1
check "fan loss after the real restore stops" grep -q "T9 STOP: cooling lost at stock power" $FX/out
check "fan loss after the real restore puts the caps back" lim_is 30000000 30000000
check "caps written before that abort (cooling lost)" calls "abort-limits 30000000/30000000"
teardown
setup; touch $FX/fake/hb.live; limits 65000000 175000000
printf '#!/bin/bash\n[ $1 -ge 501000 ] && echo 2000 > %s/sys/class/hwmon/hwmon1/fan1_input; exit 0\n' $FX > $FX/fake/on_sleep; chmod +x $FX/fake/on_sleep
stock stock_observation
check "fan loss at stock power stops" grep -q "T9 STOP: cooling lost at stock power" $FX/out
check "fan loss puts the caps back" lim_is 30000000 30000000
teardown
setup; touch $FX/fake/hb.live; limits 65000000 175000000
printf '#!/bin/bash\n[ $1 -ge 501000 ] && echo "T operator" > %s/var/lib/prox-fan/inhibit; exit 0\n' $FX > $FX/fake/on_sleep; chmod +x $FX/fake/on_sleep
stock stock_observation
check "operator abort at stock power stops" grep -q "T9 STOP: inhibit present" $FX/out
check "full speed verified: stock power kept" lim_is 65000000 175000000
teardown
setup; limits 65000000 175000000  # no heartbeat updates: the watcher goes quiet
stock stock_observation
check "watcher loss at stock power stops" grep -q "T9 STOP: watcher heartbeat lost" $FX/out
teardown
setup; touch $FX/fake/hb.live; limits 65000000 175000000
( R11_SOURCE_ONLY=1; . $HERE/t9r11.sh; arm; PHASE=stock; stock_observation ) > $FX/out 2>&1 &
sp=$!; /usr/bin/sleep 1; kill -TERM $sp; wait $sp
check "signal at stock power stops" grep -q "T9 STOP: signal" $FX/out
check "signal with full speed verified keeps stock power" lim_is 65000000 175000000
teardown
setup; touch $FX/fake/hb.live; limits 65000000 175000000; echo "T operator" > $FX/var/lib/prox-fan/inhibit
printf '#!/bin/bash\nF=%s/sys/class/hwmon/hwmon1/fan1_input; if [ "$(cat $F)" = 5600 ]; then echo 1500 > $F; else echo 5600 > $F; fi\n' $FX > $FX/fake/on_sleep; chmod +x $FX/fake/on_sleep
stock stock_observation  # a stop with an intermittent fan: 5600, 1500, 5600, ...
check "intermittent fan speed is not full speed: caps back" lim_is 30000000 30000000
teardown
setup; touch $FX/fake/hb.live; limits 65000000 175000000; echo 30000 > $FX/sys/class/hwmon/hwmon1/fan1_input
stock stock_observation  # an implausible reading at stock power
check "implausible fan reading stops at stock power" grep -q "T9 STOP: cooling lost at stock power" $FX/out
check "implausible fan reading puts the caps back at once" calls "abort-limits 30000000/30000000"
teardown
setup; touch $FX/fake/hb.live $FX/fake/abort.fail; limits 65000000 175000000; echo "T operator" > $FX/var/lib/prox-fan/inhibit
stock stock_observation  # the abort itself fails for an unrelated reason; cooling verified on its own
check "abort failure with cooling verified keeps stock power" lim_is 65000000 175000000
check "cooling verified independently" grep -q "full speed verified (3 readings); stock power kept" $FX/out
teardown
setup
( R11_SOURCE_ONLY=1 STOCK_STOP_C=92C; . $HERE/t9r11.sh; main ) > $FX/out 2>&1
check "malformed stop temperature refused first" grep -q "STOCK_STOP_C '92C' not 80-99" $FX/out
teardown

echo "== T9 close without a controller; records of this session only"
LC=root/prox-fan-evidence/r11-last-controller-$GINV.txt
setup; touch $FX/fake/hb.live $FX/fake/guard.live; unit prox-fan failed $CINV 0; rm $FX/$LC
echo $CINV > $FX/root/prox-fan-evidence/r11-last-controller-ffffffffffffffffffffffffffffffff.txt
check "no resume in this session: close passes, an earlier record ignored" T9 close_control
check "and says so" grep -q "no controller ran in this session" $FX/out
echo 1 > $FX/fake/writers-quiet.rc; echo 40 > $FX/fake/wq.fail
checkno "no resume, writers busy refused" T9 close_control
teardown
setup; touch $FX/fake/hb.live $FX/fake/guard.live; unit prox-fan failed $CINV 0; echo pending > $FX/$LC
checkno "a resume without a recorded controller refused" T9 close_control
check "named as the reason" grep -q "no recorded last controller" $FX/out
teardown
setup; touch $FX/fake/hb.live $FX/fake/guard.live; echo 1 > $FX/fake/resume.rc
checkno "a failed resume is refused" L resume_ok
check "and leaves the pending record" grep -qx pending $FX/$LC
teardown

# T8c, then T8d's deliberate failed start (a new invocation), then T7's gate expires: T9 must follow T8d's
setup; touch $FX/fake/hb.live $FX/fake/guard.live; DINV=dddddddddddddddddddddddddddddddd
echo '{"ok": 1}' > $FX/etc/prox-fan.json; unit prox-fan inactive $CINV 0
cat > $FX/fake/on_systemctl <<EOF
#!/bin/bash
D=$FX/fake/units/prox-fan
case "\$1" in
start) grep -qx pending $FX/$LC && touch $FX/fake/was-pending
  echo failed > \$D/ActiveState; echo $DINV > \$D/InvocationID; echo exit-code > \$D/Result; echo 6 > \$D/ExecMainStatus
  echo '{"mode": "stopped", "recovered": true, "by": "$DINV"}' > $FX/run/prox-fan/status.json
  echo "recover: full speed verified (5600 RPM); release ok; FanCtrlOvrd True; OK" > $FX/fake/journal.inv.$DINV ;;
reset-failed) echo inactive > \$D/ActiveState ;;
esac
exit 0
EOF
chmod +x $FX/fake/on_systemctl
mv $FX/fake/bin/systemctl $FX/fake/bin/systemctl.real
printf '#!/bin/bash\n%s/fake/bin/systemctl.real "$@"; r=$?; [ "$1" = start ] && exit 1; exit $r\n' $FX > $FX/fake/bin/systemctl; chmod +x $FX/fake/bin/systemctl
bash $HERE/t8.sh d > $FX/out 2>&1; dr=$?
check "T8d passes" [ $dr = 0 ]
check "the record was pending during its start" [ -e $FX/fake/was-pending ]
check "T8d's controller is recorded" grep -qx $DINV $FX/$LC
check "T9 closes after T8d without another resume" T9 close_control
teardown

echo "== T9 capped period (monotonic)"
setup; touch $FX/fake/hb.live $FX/fake/guard.live
T9 capped_stability; cr=$?
check "capped period passes (exit 0)" [ $cr = 0 ]
check "capped period ran 300 s" grep -q "last-minute mean 500 dC, 30[0-9] s" $FX/out
teardown
setup; touch $FX/fake/hb.live $FX/fake/guard.live
printf '#!/bin/bash\n[ $1 -ge 542000 ] && echo 53000 > %s/sys/class/hwmon/hwmon0/temp1_input; exit 0\n' $FX > $FX/fake/on_sleep; chmod +x $FX/fake/on_sleep
T9 capped_stability; cr=$?
check "capped period drifting 3 C fails" [ $cr = 1 ]
check "drift reported" grep -q "not stable at the test caps" $FX/out
teardown
t9_temps() {  # on_sleep sets the package temperature by the fixture clock (cs; the period starts at 500000)
  setup; touch $FX/fake/hb.live $FX/fake/guard.live
  { echo '#!/bin/bash'; echo "T=$FX/sys/class/hwmon/hwmon0/temp1_input"; echo "$1"; echo 'exit 0'; } > $FX/fake/on_sleep; chmod +x $FX/fake/on_sleep
}
t9_temps '[ $1 -ge 542000 ] && echo 53000 > $T; [ $1 -ge 548000 ] && echo 46000 > $T'
T9 capped_stability; cr=$?
check "the reading that ends the period does not hide a 3 C drift" [ $cr = 1 ]
check "and is outside the last minute" grep -q "last-minute mean 530 dC" $FX/out
teardown
t9_temps '[ $1 -ge 548000 ] && echo 30000 > $T'
T9 capped_stability; cr=$?
check "nor fails a stable period" [ $cr = 0 ]
check "which ran 480 s in all" grep -q '^5480\.00 ' $FX/proc/uptime
teardown
t9_temps '[ $1 -ge 548000 ] && echo 81000 > $T'
T9 capped_stability; cr=$?
check "80 C at the reading that ends the period still stops" [ $cr = 1 ]
teardown
t9_temps '[ $1 -lt 517000 ] && echo 56000 > $T || echo 50000 > $T'
T9 capped_stability; cr=$?
check "cooling while settling is not drift" [ $cr = 0 ]
teardown
t9_temps '[ $1 -ge 505000 ] && echo 81000 > $T'
T9 capped_stability; cr=$?
check "the checks run while settling: 80 C stops at once" [ $cr = 1 ]
check "for that reason" grep -q "package 81C at the test caps" $FX/out
check "50 s into the settling" grep -q '^5050\.00 ' $FX/proc/uptime
teardown

echo "== review_inhibit"
setup
I=$FX/var/lib/prox-fan/inhibit
printf 'T abort: guard ended: exit-code exited 7\nT abort: guard: temperature rising fast (84C)\n' > $I
check "exact set cleared" bash -c ". $HERE/lib.sh; review_inhibit 'abort: guard ended: exit-code exited 7' 'abort: guard: temperature rising fast \(84C\)' && [ ! -e $I ]"
printf 'T abort: guard ended: exit-code exited 7\nT other fault\n' > $I
check "extra reason refused, file kept" bash -c ". $HERE/lib.sh; ! review_inhibit 'abort: guard ended: exit-code exited 7' 'other' 2>/dev/null; [ -e $I ]"
checkno "unexpected inhibit refused" L review_inhibit
teardown

echo "$((N - FAILS)) of $N script fixture checks passed"
[ $FAILS = 0 ]
