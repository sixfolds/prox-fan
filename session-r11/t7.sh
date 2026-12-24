#!/bin/bash
# T7r11 (r13 145, r14 155). `t7.sh start`: from stopped control (after T8d), behind the 55 C gate, resume.
# `t7.sh N` (N = 4, 8, 16): prox-fan-load@N (about 290 s) on running, verified curve control at the 30 W envelope.
# Every 2 s: power on monotonic time with every reading validated (over 75 W aborts), caps, guard, watcher.
# Outcomes: (a) PASS: this load's start was recorded, its own journal says "load complete", it ran >= 290 s and the
# same controller is still verified; (b) PASS: the load's own journal shows "workers started" after its start and the
# controller's journal its hot_c trip after that, the trip ended control, every recovery
# finished with exactly that inhibit, then the gate and resume; "protection lost" with control verified:
# INCOMPLETE (exit 3), allowed once per stage; anything else stops.
STEP=T7-${1:-}; . ${R11_DIR:-/root/r11}/lib.sh

start_control() {
  [ "$(unit_state prox-fan)" = active ] && die "controller already running"
  fullspeed || die "full speed not verified"; prox-fan owner-ok || die "ownership not released"
  prox-fan writers-quiet || die "writers not quiet"; review_inhibit || die "inhibit present"
  cool 55 1200; local rc=$?
  [ $rc = 0 ] || { [ $rc = 1 ] && { DONE=1; echo "T7 NOT STARTED: resume gate (55 C) not met in 20 min"; exit 3; }; die "cooling wait"; }
  local inv; inv=$(resume_ok) || die "resume"
  for i in $(seq 40); do prox-fan load-ok && break; nap 1; done
  prox-fan load-ok || die "not verified after resume"
  pass "(control $inv)"
}

monitor() {  # while the load unit runs; sets PK (C), PW (peak mW) and PWDT (its interval, cs), PG (guard mW), PGW
  local s c e0 e1 t0 t1 dt de w t gw
  e0=$(cat $Z/energy_uj) && t0=$(uptime_cs) && num "$e0" && [ $e0 -lt $MAXE ] || die "first energy reading invalid"
  PK=0; PW=0; PWDT=0; PG=0; PGW=""
  while :; do
    s=$(unit_state $U) || die "manager query for $U failed"
    case $s in active|activating|deactivating|reloading) ;; *) break;; esac
    nap 2
    e1=$(cat $Z/energy_uj) && t1=$(uptime_cs) || die "energy or clock unreadable"
    num "$e1" && [ $e1 -lt $MAXE ] && num "$t1" || die "energy or clock reading invalid"
    dt=$((t1 - t0)); [ $dt -ge 100 ] && [ $dt -le 1000 ] || die "monitor interval ${dt}0 ms out of range"
    de=$((e1 - e0)); [ $de -lt 0 ] && de=$((de + MAXE))
    w=$(( de / (dt * 10) )); e0=$e1; t0=$t1   # mW
    [ $w -gt $PW ] && { PW=$w; PWDT=$dt; }
    t=$(pkg) || die "package temperature unreadable"; [ $t -gt $PK ] && PK=$t
    [ $w -gt 75000 ] && die "operator abort: $((w / 1000)) W over ${dt}0 ms"
    c=$(unit_state prox-fan) || die "controller state unknown"
    if [ "$c" != inactive ] && [ "$c" != failed ]; then  # a hot trip ends control: from then on only power and heat count
      caps_ok || die "caps not 30/30 W as recorded"; watch_ok || die "watcher heartbeat lost"
      guard_ok || { nap 1; guard_ok || die "guard not fresh and healthy"; }
      read gw gws <<<"$(py guard-watts $G)" && num "$gw" || die "guard power reading missing"
      [ $gw -gt $PG ] && { PG=$gw; PGW=$gws; }
    fi
  done
  END_CS=$t0
}

stage() {
  local N=$1 cinv linv st0 rc
  U=prox-fan-load@$N.service
  case $N in 4|8|16) ;; *) die "stage $N not approved";; esac
  echo "== stage $N $(date -u +%FT%T)"
  [ "$(unit_state prox-fan)" = active ] || die "controller not running"
  cinv=$(systemctl show -p InvocationID --value prox-fan) && inv_ok "$cinv" || die "no controller invocation"
  prox-fan loads-quiet || die "loads-quiet before"
  running_ok "$cinv" || die "control, caps, guard or watcher not ready"
  MAXE=$(cat $Z/max_energy_range_uj) && num "$MAXE" && [ $MAXE -gt 0 ] || die "max_energy_range_uj unreadable"
  systemctl reset-failed $U 2>/dev/null
  st0=$(uptime_cs) || die "clock"
  systemctl start $U || die "start $U"
  systemctl show $U -p InvocationID -p ActiveState -p ExecMainStartTimestampMonotonic > $E/T7-$N-r11-start.txt || die "unit query"
  linv=$(sed -n 's/^InvocationID=//p' $E/T7-$N-r11-start.txt); inv_ok "$linv" || die "no load invocation"
  local lst; lst=$(sed -n 's/^ExecMainStartTimestampMonotonic=//p' $E/T7-$N-r11-start.txt)
  num "$lst" && [ $lst -gt 0 ] || die "no load start time"
  echo "load invocation $linv"
  monitor
  systemctl show $U -p InvocationID -p Result -p ExecMainStatus --no-pager > $E/T7-$N-r11-unit.txt || die "unit query"
  journalctl _SYSTEMD_INVOCATION_ID=$linv --no-pager -o cat > $E/T7-$N-r11-journal.txt || die "journal read"
  journalctl _SYSTEMD_INVOCATION_ID=$linv --no-pager -o json > $E/T7-$N-r11-journal.json || die "journal read"
  tail -2 $E/T7-$N-r11-journal.txt
  local ran=$(( (END_CS - st0) / 100 ))
  echo "stage $N: observed ${ran} s; peak package ${PK}C; peak power $((PW / 1000)).$(( (PW % 1000) / 100 )) W (over ${PWDT}0 ms); peak guard reading $((PG / 1000)).$(( (PG % 1000) / 100 )) W over ${PGW:-?} s" \
    | tee $E/T7-$N-r11-peak.txt || die "evidence write"
  prox-fan loads-quiet || die "loads-quiet after"
  grep -qx 'not safe to start' $E/T7-$N-r11-journal.txt && die "load was refused at admission"
  # a successful unit may be unloaded at once (empty InvocationID); a failed one stays, with this invocation
  local uinv lrun; uinv=$(sed -n 's/^InvocationID=//p' $E/T7-$N-r11-unit.txt)
  if lrun=$(py load-done $E/T7-$N-r11-journal.json "$lst") \
     && { [ -z "$uinv" ] || { [ "$uinv" = "$linv" ] && grep -qx 'Result=success' $E/T7-$N-r11-unit.txt; }; } \
     && running_ok "$cinv"; then
    pass "outcome (a): load complete ${lrun} s after its start, curve control still verified ($cinv)"
  fi
  local cs i
  for i in $(seq 60); do  # a hot trip ends the load before the controller's own recovery and ExecStopPost finish
    cs=$(unit_state prox-fan) || die "controller state unknown"
    case $cs in active|inactive|failed) break ;; esac; nap 1
  done
  case $cs in active|inactive|failed) ;; *) die "controller still $cs 60 s after the load ended" ;; esac
  if [ "$cs" = inactive ] || [ "$cs" = failed ]; then
    [ "$(systemctl show -p InvocationID --value prox-fan)" = "$cinv" ] || die "controller record is not invocation $cinv"
    journalctl _SYSTEMD_INVOCATION_ID=$cinv --no-pager -o json > $E/T7-$N-r11-controller.json || die "controller journal read"
    py admitted $E/T7-$N-r11-journal.json $E/T7-$N-r11-controller.json "$lst" $N || die "no admission (workers started $N) before the hot_c trip"
    settled "$cinv" || die "control ended without every recovery finished"
    review_inhibit '[0-9]+C >= hot_c: full speed' || die "inhibit is not exactly the hot_c trip"
    echo "stage $N outcome (b): hot_c trip, every recovery verified"
    systemctl reset-failed $U prox-fan 2>/dev/null
    cool 55 1200; rc=$?
    [ $rc = 0 ] || { [ $rc = 1 ] && { DONE=1; echo "T7-$N PASS (b), NOT RESUMED: 55 C gate not met in 20 min"; exit 3; }; die "cooling wait"; }
    local inv; inv=$(resume_ok) || die "resume"; pass "outcome (b); resumed as $inv"
  fi
  if grep -qx 'protection lost; ending load' $E/T7-$N-r11-journal.txt && running_ok "$cinv"; then
    local mark; mark=$(sess) || die "no session guard invocation"; mark=$E/T7-$N-r11-incomplete-$mark
    [ -e "$mark" ] && die "stage $N incomplete a second time"
    date -u +%FT%T > "$mark" || die "evidence write"
    systemctl reset-failed $U; DONE=1
    echo "T7-$N INCOMPLETE: the load saw protection lost while control stayed verified (one retry allowed)"; exit 3
  fi
  die "stage $N: unexpected outcome"
}

main() {
  arm
  case ${1:?start, 4, 8 or 16} in start) start_control ;; *) stage "$1" ;; esac
}
[ -n "${R11_SOURCE_ONLY:-}" ] || main "$@"
