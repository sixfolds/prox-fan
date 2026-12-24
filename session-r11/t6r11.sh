#!/bin/bash
# T6r11: behind the 55 C gate, resume at the 30 W envelope and hold 1,800 s of verified curve control with caps,
# guard and watcher checked every 2 s; then take a fresh final status record as the boundary, wait (bounded) for
# the cycle log to reach it and judge records 1..boundary with r11.py t6 (r12 acceptance; r13 144; r14 154).
# Pass: numerical and provisional until the operator's attended listening is recorded; control left running for
# T8. Fail (exit 2): control stopped and every recovery verified first. Incomplete (exit 4): the cycle log never
# reached the status boundary; control stopped and recovery verified the same way. Not started (exit 3): gate not met.
# The verdict line (T6 VERDICT) is written last, after every check.
STEP=T6; . ${R11_DIR:-/root/r11}/lib.sh
DUR=1800; [ -n "$X" ] && DUR=${R11_T6_DUR:-1800}  # shorter only in the fixture tests

judge() {  # $1 controller invocation; 0 pass, 1 fail, 4 incomplete; every evidence step checked
  local inv=$1 b="" i rc kj
  for i in $(seq 5); do b=$(py status-ok $S $P "$inv") && break; b=""; nap 1; done
  [ -n "$b" ] || { echo "no fresh, valid final status record"; return 1; }
  echo "boundary: cycle seq $b"
  for i in $(seq 10); do
    cp $C $E/T6r11-cycles.jsonl || { echo "copy cycle log failed"; return 1; }
    py t6 $E/T6r11-cycles.jsonl "$inv" $DUR "$b" > $E/T6r11-summary.txt; rc=$?
    [ $rc = 4 ] || break; nap 1
  done
  cat $E/T6r11-summary.txt || return 1
  [ $rc = 4 ] && { echo "cycle log never reached the boundary"; return 4; }
  [ $rc = 0 ] || return 1
  journalctl -u prox-fan --since "$SINCE" --no-pager > $E/T6r11-journal.txt || { echo "journal read failed"; return 1; }
  journalctl -k --since "$SINCE" --no-pager > $E/T6r11-kernel.txt || { echo "kernel journal read failed"; return 1; }
  kj=$(grep -c "SMM call took" $E/T6r11-kernel.txt); num "$kj" || { echo "kernel journal not readable"; return 1; }
  echo "slow SMM calls since start: $kj" | tee -a $E/T6r11-summary.txt || return 1
  [ "$kj" = 0 ]
}

main() {
  arm
  [ "$(unit_state prox-fan)" = active ] && die "controller already running"
  fullspeed || die "full speed not verified"
  prox-fan owner-ok || die "ownership not released"
  review_inhibit || die "inhibit present"
  cool 55 1200; local rc=$?
  [ $rc = 0 ] || { [ $rc = 1 ] && { DONE=1; echo "T6 NOT STARTED: resume gate (55 C) not met in 20 min"; exit 3; }; die "cooling wait"; }
  SINCE=$(date '+%F %T')
  local inv; inv=$(resume_ok) || die "resume"
  echo "T6 start $(date -u +%FT%T) controller $inv guard $(cat $E/guard-invocation.txt)"
  echo "$inv" > $E/T6r11-invocation.txt || die "record invocation"
  local start=$(date +%s) verified=""
  while :; do
    [ "$(unit_state prox-fan)" = active ] && [ "$(systemctl show -p InvocationID --value prox-fan)" = "$inv" ] || die "controller ended or restarted"
    caps_ok || die "caps not 30/30 W as recorded"
    guard_ok || { nap 1; guard_ok || die "guard not fresh and healthy"; }
    watch_ok || die "watcher heartbeat lost"
    [ ! -e $I ] || die "inhibit present"
    if [ -z "$verified" ]; then
      prox-fan load-ok && verified=$(date +%s)
      [ -z "$verified" ] && [ $(( $(date +%s) - start )) -gt 60 ] && die "not verified within 60 s"
    else
      prox-fan load-ok || { nap 1; prox-fan load-ok || die "curve control no longer verified"; }
    fi
    [ -n "$verified" ] && [ $(( $(date +%s) - verified )) -ge $((DUR + 5)) ] && break
    nap 2
  done
  judge "$inv"; local j=$?
  if [ $j = 0 ] && running_ok "$inv"; then
    echo "T6 VERDICT: PASS (numerical; provisional until the attended listening is recorded)" | tee -a $E/T6r11-summary.txt || die "evidence write"
    pass "(control left running for T8)"
  fi
  local v=FAIL code=2; [ $j = 4 ] && { v=INCOMPLETE; code=4; }
  systemctl stop prox-fan || die "stop after a $v assessment"
  settled "$inv" || die "recovery after a $v assessment not verified"
  echo "T6 VERDICT: $v" >> $E/T6r11-summary.txt
  DONE=1; echo "T6 $v: control stopped; recovery, ownership, writers and full speed verified"; exit $code
}
[ -n "${R11_SOURCE_ONLY:-}" ] || main "$@"
