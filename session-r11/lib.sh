#!/bin/bash
# Revision 11 session: shared by every step script in /root/r11 on prox (sourced, never run).
# A step sets STEP, sources this file and calls arm. Every stop runs prox-fan abort (full speed, verified; it also
# ends any test load) before it reports; an exit that is neither pass() nor a reported stop is a stop. A step may
# define die_first, run before the abort with no logging (T9: the 30 W limit writes), and die_hook, run after it
# (T9: their verification). Signals are ignored once a stop has begun.
# R11_ROOT (a fixture root, marked by .r11-fixture) exists only for the offline script tests in test_lib.sh.
set -u
X=${R11_ROOT:-}; R=${R11_DIR:-/root/r11}
if [ -n "$X" ] && { [ "$X" = / ] || [ ! -f "$X/.r11-fixture" ]; }; then echo "R11_ROOT $X is not a fixture root"; exit 1; fi
E=$X/root/prox-fan-evidence
O=$X/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value
Z=$X/sys/class/powercap/intel-rapl:0; NT=$X/sys/devices/system/cpu/intel_pstate/no_turbo
G=$X/run/prox-fan/guard.json; S=$X/run/prox-fan/status.json; I=$X/var/lib/prox-fan/inhibit
C=$X/run/prox-fan/cycles.jsonl; HB=$X/run/r11-watch.hb; MSR=$X/dev/cpu/0/msr; P=$X/proc
RETIRE=$X/run/r11-watch.retire; RETIRED=$X/run/r11-watch.retired
T2B=$E/T2b-rapl-pre-write.json; CFG=$X/etc/prox-fan.json
T2B_REF=$R/fixtures/T2b-rapl-pre-write.json  # the reviewed copy (start and T9 require it equal to T2B): caps_ok needs no evidence storage
CAP_W=30; CAP_UW=30000000; GUARD_W=35; FULL_RPM=4500
STEP=${STEP:-r11}; DONE=0
nap() { sleep $1; }
py() { python3 $R/r11.py "$@"; }

hwdir() { local f; for f in $X/sys/class/hwmon/hwmon*/name; do [ "$(cat $f 2>/dev/null)" = "$1" ] && { dirname $f; return 0; }; done; return 1; }
num() { [[ ${1:-} =~ ^[0-9]+$ ]] && [ ${#1} -le 18 ]; }
fan() { local d v; d=$(hwdir dell_smm) && v=$(cat $d/fan1_input 2>/dev/null) && num "$v" && [ $((10#$v)) -le 20000 ] && echo $((10#$v)); }  # 20,000: the controller's plausibility ceiling
pkg() { local d v; d=$(hwdir coretemp) && v=$(cat $d/temp1_input 2>/dev/null) && num "$v" && [ $((10#$v)) -gt 0 ] && echo $((10#$v / 1000)); }
uptime_cs() { local u r; read u r < $P/uptime || return 1; [[ $u =~ ^[0-9]+\.[0-9][0-9]$ ]] || return 1; u=${u/./}; echo $((10#$u)); }
sess() { local g; g=$(cat $E/guard-invocation.txt) && inv_ok "$g" && echo "$g"; }  # this session: its guard invocation (start-r11.sh)
slow_smm() {  # no slow SMM call since the driver was loaded: it warns once per load, so an earlier warning hides later ones
  local n rc
  journalctl -k -b --no-pager > $E/$1 || { echo "kernel journal read failed"; return 1; }
  grep -q "dell_smm_hwmon: Forcing automatic/manual fan control commands" $E/$1 || { echo "kernel journal does not reach the driver load"; return 1; }
  n=$(grep -c "SMM call took" $E/$1); rc=$?; [ $rc -le 1 ] && num "$n" || { echo "kernel journal not readable"; return 1; }
  echo "slow SMM calls since the driver load: $n"; [ "$n" = 0 ]
}
last_ctl() { local g; g=$(sess) && echo "$E/r11-last-controller-$g.txt"; }  # never an earlier session's record
inv_ok() { [[ ${1:-} =~ ^[0-9a-f]{32}$ ]]; }
unit_state() { local s; s=$(systemctl show -p ActiveState --value "$1") && [ -n "$s" ] && echo "$s"; }

pass() { DONE=1; echo "$STEP PASS${1:+ $1}"; exit 0; }
die() {
  trap '' INT TERM HUP; DONE=1
  if declare -F die_first >/dev/null; then die_first; fi
  echo "$STEP STOP: $*"
  prox-fan abort "$STEP stop: $*"; local rc=$?
  echo "abort exit $rc; override $(cat $O 2>/dev/null || echo unreadable) fan $(fan || echo unreadable)"
  if declare -F die_hook >/dev/null; then die_hook; fi
  exit 1
}
_on_exit() { local rc=$?; [ $DONE = 1 ] && return; die "unexpected exit (status $rc)"; }
arm() { trap _on_exit EXIT; trap 'die "signal"' INT TERM HUP; }

fullspeed() {  # FanCtrlOvrd Enabled and 3 consecutive plausible full-speed readings >= 1 s apart, the third
  # completed within 30 s (monotonic) of the start, as the controller verifies; an unreadable clock or failed sleep fails
  local f n=0 t0 now last=""
  t0=$(uptime_cs) || return 1
  while :; do
    [ "$(cat $O 2>/dev/null)" = Enabled ] || return 1
    f=$(fan) || f=0
    now=$(uptime_cs) || return 1
    [ $((now - t0)) -le 3000 ] || return 1
    [ -z "$last" ] || [ $((now - last)) -ge 100 ] || return 1
    last=$now
    if [ $f -ge $FULL_RPM ]; then n=$((n + 1)); [ $n -ge 3 ] && return 0; else n=0; fi
    nap 1 || return 1
  done
}
fullspeed_now() { local f; [ "$(cat $O 2>/dev/null)" = Enabled ] && f=$(fan) && [ $f -ge $FULL_RPM ]; }  # one reading
caps_ok() {  # every RAPL field as T2b recorded it except the package limits, which are exactly 30/30 W
  local f rc
  f=$(mktemp) || return 1
  prox-fan rapl > $f 2>/dev/null && py rapl-cmp $T2B_REF $f $CAP_W > /dev/null && prox-fan rapl-check $CAP_W $CAP_W > /dev/null 2>&1
  rc=$?; rm -f $f; return $rc
}
guard_ok() {  # the recorded guard invocation, its live MainPID in the guard's cgroup, monotonic-fresh, healthy, 35 W
  local inv pid
  inv=$(systemctl show -p InvocationID --value prox-fan-guard) && pid=$(systemctl show -p MainPID --value prox-fan-guard) || return 1
  py guard-ok $G $P "$(cat $E/guard-invocation.txt 2>/dev/null)" "$inv" "$pid" $GUARD_W > /dev/null
}
watch_ok() {  # the recorded watcher invocation is active and wrote its heartbeat within 6 s (monotonic)
  local inv h hinv hcs now
  [ "$(unit_state r11-watch)" = active ] || return 1
  inv=$(systemctl show -p InvocationID --value r11-watch) || return 1
  inv_ok "$inv" && [ "$inv" = "$(cat $E/watch-invocation.txt 2>/dev/null)" ] || return 1
  read hinv hcs < $HB 2>/dev/null || return 1
  now=$(uptime_cs) || return 1
  [ "$hinv" = "$inv" ] && num "$hcs" && [ $((now - hcs)) -ge 0 ] && [ $((now - hcs)) -le 600 ]
}
recovered_by() {  # the controller invocation $1 ended with recovery verified: status record and its journal
  local j rc
  inv_ok "$1" && py recovered $S "$1" > /dev/null || return 1
  j=$(mktemp) || return 1
  journalctl _SYSTEMD_INVOCATION_ID="$1" --no-pager -o cat > $j && grep -qE '^recover: full speed verified \([0-9]+ RPM\); release ok; FanCtrlOvrd True; OK$' $j
  rc=$?; rm -f $j; return $rc
}
watch_retire() {  # acknowledged close after the handback: control ended, the watcher exits 0, no abort, no inhibit
  local inv s="" i
  s=$(unit_state prox-fan) && { [ "$s" = inactive ] || [ "$s" = failed ]; } || { echo "control not ended"; return 1; }
  inv=$(cat $E/watch-invocation.txt) && inv_ok "$inv" || { echo "no recorded watcher invocation"; return 1; }
  watch_ok || { echo "watcher not running fresh before its close"; return 1; }
  echo "$inv" > $RETIRE || { echo "cannot write the close request"; return 1; }
  for i in $(seq 30); do s=$(unit_state r11-watch) || s=""; [ "$s" = inactive ] || [ "$s" = failed ] && break; nap 1; done
  [ "$s" = inactive ] || { echo "watcher not ended cleanly (${s:-unknown})"; return 1; }
  [ "$(cat $RETIRED 2>/dev/null)" = "$inv" ] || { echo "watcher did not record its close"; return 1; }
  nap 2; [ ! -e $I ] || { echo "inhibit after the watcher close: $(cat $I)"; return 1; }
  echo "watcher $inv closed"
}
nojob() { local j; j=$(systemctl list-jobs --no-legend "$1") || return 1; [ -z "$j" ]; }
settled() {  # controller invocation $1 ended: unit terminal, every recovery (its own, then ExecStopPost) finished
  local i s=""
  for i in $(seq 60); do s=$(unit_state prox-fan) || s=""; [ "$s" = inactive ] || [ "$s" = failed ] && break; nap 1; done
  [ "$s" = inactive ] || [ "$s" = failed ] || { echo "controller not ended (${s:-unknown})"; return 1; }
  nojob prox-fan.service || { echo "controller job queued or unknown"; return 1; }
  for i in $(seq 30); do prox-fan writers-quiet && break; nap 1; done
  prox-fan writers-quiet || { echo "writers not quiet"; return 1; }
  recovered_by "$1" || { echo "recovery not verified for $1"; return 1; }
  prox-fan owner-ok || { echo "ownership not released"; return 1; }
  fullspeed || { echo "full speed not verified"; return 1; }
}
review_inhibit() {  # exactly the expected reasons (full-match regexes, one line each), then moved aside atomically
  local copy=$E/inhibit-$STEP-$(date -u +%Y%m%dT%H%M%SZ).txt
  if [ ! -e $I ]; then [ $# = 0 ] && return 0; echo "no inhibit, but $# reasons expected"; return 1; fi
  [ $# -gt 0 ] || { echo "unexpected inhibit: $(cat $I)"; return 1; }
  cp $I $copy || return 1
  py inhibit-review $copy "$@" || return 1
  mv $I $copy.cleared || return 1
  if ! cmp -s $copy $copy.cleared; then
    prox-fan inhibit "$STEP: inhibit changed during review: $(tr '\n' ';' < $copy.cleared)"; echo "inhibit changed during review"; return 1
  fi
  [ ! -e $I ] || { echo "inhibit present again after clearing: $(cat $I)"; return 1; }
  echo "inhibit cleared (kept as $copy.cleared)"
}
cool() {  # bounded wait at full speed: package at or under $1 C for 3 samples 10 s apart, within $2 s
  local max=$1 end=$(( $(date +%s) + $2 )) n=0 t=""
  while [ $(date +%s) -lt $end ]; do
    fullspeed || { echo "cool: full speed lost"; return 2; }
    t=$(pkg) || { echo "cool: temperature unreadable"; return 2; }
    if [ $t -le $max ]; then n=$((n + 1)); else n=0; fi
    [ $n -ge 3 ] && { echo "cool: ${t}C, held 3 samples"; return 0; }
    nap 10
  done
  echo "cool: not at or under ${max}C within $2 s (last ${t:-?}C)"; return 1
}
resume_ok() {  # caps, guard, watcher, no inhibit, then prox-fan resume; prints the new controller invocation
  local rc inv
  caps_ok || { echo "caps not 30/30 W" >&2; return 1; }
  guard_ok || { echo "guard not fresh and healthy" >&2; return 1; }
  watch_ok || { echo "watcher not running fresh" >&2; return 1; }
  [ ! -e $I ] || { echo "inhibit present" >&2; return 1; }
  local lc; lc=$(last_ctl) && echo pending > "$lc" || { echo "cannot record the resume" >&2; return 1; }  # T9: missing = never resumed
  prox-fan resume >&2; rc=$?; [ $rc = 0 ] || { echo "resume exit $rc" >&2; return 1; }
  inv=$(systemctl show -p InvocationID --value prox-fan) && inv_ok "$inv" || { echo "no valid controller invocation" >&2; return 1; }
  echo "$inv" > "$lc" || { echo "cannot record the controller invocation" >&2; return 1; }
  echo "$inv"
}
running_ok() {  # $1 controller invocation still running verified curve control, with every protection fresh
  [ "$(unit_state prox-fan)" = active ] && [ "$(systemctl show -p InvocationID --value prox-fan)" = "$1" ] \
    && caps_ok && guard_ok && watch_ok && [ ! -e $I ] && prox-fan load-ok
}
