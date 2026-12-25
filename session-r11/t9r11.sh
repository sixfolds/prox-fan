#!/bin/bash
# T9r11 close (r13 147, r14 157-158, r15 168-169; D3 order). Stop curve control (or take the last one) with every
# recovery verified; 5 min (monotonic) at the 30 W caps and full speed, every sample with caps, guard, watcher and
# no inhibit; guard-disarm; the pre-session configuration restored byte for byte; the recorded power limits and
# 0x1B2 (bound to the reviewed copies) validated BEFORE power is raised; full speed confirmed; the limits restored;
# every RAPL field and 0x1B2 compared; then 5 min (monotonic) at stock power and full speed as an observation.
# Operator's decision (2026-12-24): heat never lowers power; the fan answers it. The observation ends early, power
# kept, if the package holds STOCK_STOP_C (default 92) for 10 s. The 30 W caps go back only when the power state is
# not verified (from the first limit write until the RAPL comparison passes) or, at stock power, when full speed is
# not verified after a stop (a reading below full speed at the stop: at once; otherwise 3 consecutive plausible
# readings within 30 s). The watcher and the inhibit are checked before each limit write and before stock power is
# taken as verified, and to the end; then the watcher is closed and full speed checked once more.
STEP=T9; . ${R11_DIR:-/root/r11}/lib.sh
STOCK_STOP_C=${STOCK_STOP_C:-92}
PHASE=capped  # capped -> raising (power state unverified) -> stock (verified stock power)
caps_write() { { echo $CAP_UW > $Z/constraint_0_power_limit_uw; } 2>/dev/null; { echo $CAP_UW > $Z/constraint_1_power_limit_uw; } 2>/dev/null; }
CAPPED=0; COOL_LOST=0  # COOL_LOST: a stop because cooling was seen lost; never retried before the caps
die_first() {  # at once, before the abort, no logging; both writes always attempted
  case $PHASE in
  raising) caps_write; CAPPED=1 ;;
  stock) if [ $COOL_LOST = 1 ] || ! fullspeed_now; then caps_write; CAPPED=1; fi ;;
  esac
  return 0
}
die_hook() {
  case $PHASE in
  raising) ;;
  stock) if [ $CAPPED = 0 ]; then
      if fullspeed; then echo "full speed verified (3 readings); stock power kept"; return 0; fi
      caps_write
    fi ;;
  *) return 0 ;;
  esac
  if caps_ok; then echo "30/30 W caps reapplied and verified"
  else caps_write; echo "30 W CAPS NOT VERIFIED: PL1 $(cat $Z/constraint_0_power_limit_uw 2>/dev/null) PL2 $(cat $Z/constraint_1_power_limit_uw 2>/dev/null) uW"; fi
}

close_control() {
  local inv s lc
  lc=$(last_ctl) || die "no session guard invocation"
  s=$(unit_state prox-fan) || die "controller state unknown"
  if [ "$s" != inactive ] && [ "$s" != failed ]; then
    inv=$(systemctl show -p InvocationID --value prox-fan) && inv_ok "$inv" || die "no controller invocation"
    systemctl stop prox-fan || die "controller stop"
  elif [ ! -e "$lc" ]; then  # the 55 C gate expired before any resume: no controller to settle, everything else as usual
    caps_ok || die "caps not 30/30 W as recorded"; guard_ok || die "guard not fresh and healthy"; supervised
    nojob prox-fan.service || die "controller job queued or unknown"
    prox-fan writers-quiet || die "writers not quiet"; prox-fan owner-ok || die "ownership not released"
    [ ! -e $X/var/lib/prox-fan/handback-failed ] || die "unresolved handback"
    fullspeed || die "full speed not verified"
    echo "no controller ran in this session; override $(cat $O) fan $(fan)"; return 0
  else
    inv=$(cat "$lc") && inv_ok "$inv" || die "no recorded last controller invocation"
  fi
  settled "$inv" || die "controller $inv not settled"
  echo "control $inv ended; override $(cat $O) fan $(fan)"
}

supervised() {  # the watcher fresh and no inhibit (operator or watcher abort)
  watch_ok || die "watcher heartbeat lost"
  [ ! -e $I ] || die "inhibit present (kept in $I)"  # read only after the protective writes: review_inhibit
}

capped_stability() {  # 180 s to settle (r12 session: residual test heat cooled 3.1 C), then 300 s by the monotonic
  # clock; a sample with every check each 10 s throughout; first and last minute means of the 300 s within 2.0 C
  local t f now t0 el fs=0 fn=0 ls=0 ln=0
  t0=$(uptime_cs) || die "clock unreadable"
  while :; do
    caps_ok || die "caps not 30/30 W as recorded"; guard_ok || die "guard not fresh and healthy"; supervised
    t=$(pkg) || die "temperature unreadable"; f=$(fan) || die "fan unreadable"; now=$(uptime_cs) || die "clock unreadable"
    [ "$(cat $O)" = Enabled ] && [ $f -ge $FULL_RPM ] || die "full speed lost (${f} RPM)"
    [ $t -lt 80 ] || die "package ${t}C at the test caps"
    el=$((now - t0 - 18000))
    [ $el -ge 0 ] && [ $el -lt 6000 ] && { fs=$((fs + t)); fn=$((fn + 1)); }
    [ $el -ge 24000 ] && [ $el -lt 30000 ] && { ls=$((ls + t)); ln=$((ln + 1)); }
    [ $el -ge 30000 ] && break
    nap 10
  done
  [ $fn -ge 3 ] && [ $ln -ge 3 ] || die "too few samples ($fn first, $ln last minute)"
  local a=$((fs * 10 / fn)) b=$((ls * 10 / ln)) d
  d=$((b - a)); echo "first-minute mean $a dC, last-minute mean $b dC, $((el / 100)) s"
  [ ${d#-} -le 20 ] || die "not stable at the test caps (${d} dC)"
}

restore_power() {  # sets L S W1B2
  local nt now1b2 rc
  cmp -s $T2B $R/fixtures/T2b-rapl-pre-write.json || die "T2b record differs from the reviewed copy"
  cmp -s $E/T9-1b2.txt $R/fixtures/T9-1b2.txt || die "0x1B2 record differs from the reviewed copy"
  read L S nt <<<"$(python3 -c 'import json,sys;r=json.load(open(sys.argv[1]));z=r["zones"]["intel-rapl:0"];print(z["long_term"]["power_limit_uw"],z["short_term"]["power_limit_uw"],r["no_turbo"])' $T2B)"
  for v in "$L" "$S"; do num "$v" && [ $v -ge $CAP_UW ] && [ $v -le 253000000 ] || die "recorded limit '$v' not valid"; done
  [ $S -ge $L ] || die "recorded short-term limit under long-term"
  [ "$(cat $NT)" = "$nt" ] || die "no_turbo differs from the record"
  W1B2=$(py rec-1b2 $E/T9-1b2.txt) || die "no single recorded 0x1B2 value"
  now1b2=$(py msr-1b2 $MSR) || die "0x1B2 read"
  [ "$now1b2" = "$W1B2" ] || die "0x1B2 $now1b2 differs from the record $W1B2 before raising power"
  fullspeed || die "full speed not verified before raising power"  # still capped: nothing to carry
  echo "restoring long_term $L short_term $S"
  PHASE=raising  # from here any stop puts the caps back before anything else
  supervised
  echo $S > $Z/constraint_1_power_limit_uw || die "PL2 write (partial restore)"
  supervised
  echo $L > $Z/constraint_0_power_limit_uw || die "PL1 write (partial restore)"
  prox-fan rapl > $E/T9r11-rapl-after.json || die "rapl read"
  py rapl-cmp $T2B $E/T9r11-rapl-after.json > $E/T9r11-rapl-compare.txt; rc=$?
  cat $E/T9r11-rapl-compare.txt; [ $rc = 0 ] || die "RAPL differs from the T2b record"
  now1b2=$(py msr-1b2 $MSR) || die "0x1B2 read"
  [ "$now1b2" = "$W1B2" ] || die "0x1B2 $now1b2 differs from the record"
  supervised; fullspeed_now || die "full speed lost while raising power"
  supervised  # again after that reading: a stop during it is still a stop in the unverified transition
  PHASE=stock
  echo "0x1B2=$now1b2 recorded $W1B2" | tee $E/T9r11-1b2.txt || die "evidence write"
}

stock_observation() {  # 300 s by the monotonic clock, a sample every 2 s; sets STOCK_END
  local t f o now t0 hot="" lo=200 hi=0 vf=""
  t0=$(uptime_cs) || die "clock unreadable at stock power"
  STOCK_END=complete
  while :; do
    supervised
    t=$(pkg) || t=""; f=$(fan) || f=""; o=$(cat $O 2>/dev/null) || o=""; now=$(uptime_cs) || now=""
    { num "$f" && [ "$o" = Enabled ] && [ $f -ge $FULL_RPM ]; } \
      || { COOL_LOST=1; die "cooling lost at stock power (fan ${f:-?} override ${o:-?})"; }
    num "$t" && num "$now" || die "a reading lost at stock power (pkg ${t:-?} clock ${now:-?})"
    vf=$f
    [ $t -lt $lo ] && lo=$t; [ $t -gt $hi ] && hi=$t
    if [ $t -ge $STOCK_STOP_C ]; then
      hot=${hot:-$now}
      if [ $((now - hot)) -ge 1000 ]; then STOCK_END="ended early: ${t}C for 10 s; fan full, stock power kept"; break; fi
    else hot=""; fi
    [ $((now - t0)) -ge 30000 ] && break
    nap 2
  done
  echo "stock power, full speed, $(( (now - t0) / 100 )) s: package ${lo}-${hi} C, last validated fan $vf, override Enabled; $STOCK_END" \
    | tee $E/T9r11-stock-observation.txt || die "evidence write"
}

main() {
  arm
  num "$STOCK_STOP_C" && [ $STOCK_STOP_C -ge 80 ] && [ $STOCK_STOP_C -le 99 ] || die "STOCK_STOP_C '$STOCK_STOP_C' not 80-99"
  close_control
  review_inhibit || die "inhibit present at close"
  echo "3 min to settle, then 5 min at the test caps and full speed"; capped_stability
  prox-fan guard-disarm; local rc=$?; echo "guard-disarm exit $rc"; [ $rc = 0 ] || die "guard-disarm exit $rc"
  systemctl show prox-fan-guard -p ActiveState -p Result --no-pager
  cp -p $E/r11-pre-config.json $CFG && cmp -s $E/r11-pre-config.json $CFG || die "pre-session config not restored"
  cat $CFG; prox-fan validate || die "validate after restore"
  restore_power
  echo "5 min at stock power and full speed (observation; ends early at ${STOCK_STOP_C} C for 10 s, power kept)"; stock_observation
  [ "$(systemctl is-enabled prox-fan 2>/dev/null)" = disabled ] || die "prox-fan not disabled at boot"
  echo "prox-fan at boot: disabled"
  handback
}
handback() {
  supervised
  watch_retire || die "watcher close"
  [ ! -e $I ] || die "inhibit after the watcher close"
  fullspeed || { COOL_LOST=1; die "full speed not verified at the handback"; }
  [ ! -e $I ] || die "inhibit at the handback"
  pass "(stock power restored and kept; $STOCK_END; no stock-power qualification claimed)"
}
[ -n "${R11_SOURCE_ONLY:-}" ] || main "$@"
