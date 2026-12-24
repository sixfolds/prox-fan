#!/bin/bash
# T8r11 a|b|c|d failure tests (r13 146, r14 156). a: SIGKILL, b: SIGSTOP until the watchdog, c: clean stop,
# d: broken config at start. Each requires its expected end for that invocation, bound to the test's own time
# interval; every recovery finished (settled: unit terminal, writers quiet, recovery verified in status and
# journal, ownership released, full speed); no inhibit; not restarted. a and b then resume behind the 55 C gate.
STEP=T8${1:-}; . ${R11_DIR:-/root/r11}/lib.sh; arm
T=${1:?a|b|c|d}; SV=prox-fan.service
show() { systemctl show $SV -p ActiveState -p Result -p ExecMainStatus -p ExecMainCode -p NRestarts -p InvocationID --no-pager; }
wait_end() { local i s; for i in $(seq 120); do s=$(unit_state prox-fan) || s=""; [ "$s" = inactive ] || [ "$s" = failed ] && return 0; nap 1; done; return 1; }
ended_clean() {  # $1 invocation
  settled "$1" || die "not settled after T8$T"
  echo "override $(cat $O) fan $(fan)"
  review_inhibit || die "inhibit after T8$T"
  nap 3; [ "$(unit_state prox-fan)" = active ] && die "restarted"; nojob $SV || die "queued or unknown job"
}
again() {  # bounded 55 C gate at full speed, then resume
  systemctl reset-failed $SV 2>/dev/null
  cool 55 1200; local rc=$?
  [ $rc = 0 ] || { [ $rc = 1 ] && { DONE=1; echo "T8$T PASS, NOT RESUMED: resume gate (55 C) not met in 20 min"; exit 3; }; die "cooling wait"; }
  local inv2; inv2=$(resume_ok) || die "resume"; echo "resumed: controller $inv2"
}
echo "== T8$T $(date -u +%FT%T)"
caps_ok || die "caps not 30/30 W as recorded"; guard_ok || die "guard not fresh and healthy"; watch_ok || die "watcher heartbeat lost"
case $T in
a|b|c) [ "$(unit_state prox-fan)" = active ] || die "controller not running"
   prox-fan load-ok || die "curve control not verified before the test"
   inv=$(systemctl show -p InvocationID --value $SV) && inv_ok "$inv" || die "no controller invocation"
   pid=$(systemctl show -p MainPID --value $SV) && num "$pid" && [ "$pid" -gt 1 ] || die "MainPID ${pid:-unknown}"
   echo "invocation $inv MainPID $pid"
   since=$(date '+%F %T')
   case $T in a) kill -KILL $pid || die "kill";; b) kill -STOP $pid || die "kill";; c) systemctl stop $SV || die "stop";; esac
   wait_end || die "controller did not end"
   show > $E/T8$T-r11-unit.txt || die "unit query"; cat $E/T8$T-r11-unit.txt
   journalctl _SYSTEMD_INVOCATION_ID=$inv --no-pager > $E/T8$T-r11-journal.txt || die "journal read"
   case $T in
   a) [ "$(systemctl show -p InvocationID --value $SV)" = "$inv" ] || die "unit record is not invocation $inv"
      grep -qx 'Result=signal' $E/T8a-r11-unit.txt && grep -qx 'ExecMainStatus=9' $E/T8a-r11-unit.txt || die "not ended by SIGKILL" ;;
   b) [ "$(systemctl show -p InvocationID --value $SV)" = "$inv" ] || die "unit record is not invocation $inv"
      grep -qx 'Result=watchdog' $E/T8b-r11-unit.txt || die "not ended by the watchdog"
      journalctl -u $SV --since "$since" --no-pager > $E/T8b-r11-manager.txt || die "journal read"
      grep -q 'prox-fan.service: Watchdog timeout' $E/T8b-r11-manager.txt || die "no watchdog timeout record since the SIGSTOP" ;;
   c) grep -qx 'ActiveState=inactive' $E/T8c-r11-unit.txt || die "clean stop not recorded" ;;
   esac
   ended_clean "$inv"
   [ $T = c ] || again ;;
d) [ "$(unit_state prox-fan)" = active ] && die "controller running"
   fullspeed || die "full speed not verified"
   B=$E/T8d-r11-config-backup.json
   cp -p $CFG $B && cmp -s $B $CFG || die "config backup not verified"
   RESTORED=0
   restore_cfg() {  # one restoration path, idempotent; the handlers are disarmed once it is verified
     [ $RESTORED = 1 ] && return 0
     cp -p $B $CFG && cmp -s $B $CFG || { echo "CONFIG RESTORE FAILED"; return 1; }
     RESTORED=1; arm; echo "config restored"
   }
   trap 'restore_cfg; die "signal"' INT TERM HUP
   trap 'restore_cfg; _on_exit' EXIT
   pre=$(systemctl show -p InvocationID --value $SV) || die "unit query"
   lc=$(last_ctl) && echo pending > "$lc" || die "cannot record the start"  # T9 must not take T8c's controller for this one
   echo '{"levels": "broken"' > $CFG || die "write broken config"
   systemctl start $SV; src=$?; echo "start exit $src (failure expected)"
   wait_end || die "start did not end"
   restore_cfg || die "config not restored byte for byte"
   [ $src != 0 ] || die "start with a broken config reported success"
   inv=$(systemctl show -p InvocationID --value $SV) && inv_ok "$inv" || die "no invocation for the failed start"
   [ "$inv" != "$pre" ] || die "no new invocation for the failed start"
   show > $E/T8d-r11-unit.txt || die "unit query"; cat $E/T8d-r11-unit.txt
   journalctl _SYSTEMD_INVOCATION_ID=$inv --no-pager > $E/T8d-r11-journal.txt || die "journal read"
   grep -qx 'Result=exit-code' $E/T8d-r11-unit.txt && grep -qx 'ExecMainStatus=6' $E/T8d-r11-unit.txt || die "not ended with status 6"
   ended_clean "$inv"
   echo "$inv" > "$lc" || die "cannot record the controller invocation"
   systemctl reset-failed $SV || die "reset-failed"
   s=$(unit_state prox-fan) && [ "$s" = inactive ] || die "unit not inactive after reset-failed (${s:-unknown})"
   prox-fan validate || die "config not valid after restore" ;;
*) die "unknown test $T" ;;
esac
pass
