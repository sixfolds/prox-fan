#!/bin/bash
# Watcher preflight (review 16 section 3; review 18 corrections 190-194). Proves on the host, with a private
# harmless transient unit, what the r11 watcher relies on: NotifyAccess=all, WatchdogSec=90, an ExecStopPost run as
# /bin/bash <script>, an advancing watchdog timestamp that stops when notification stops, and a natural watchdog
# kill (SIGABRT) that runs the post-stop script with SERVICE_RESULT=watchdog. Touches no production unit or script,
# no power limit, fan setting, configuration, module or the inhibit, and runs no production executable. Nothing is
# left running. PASS is printed only if every check, the cleanup and the after-state check succeed. It grants no
# permission to begin the supervised session.
# Run as root: bash /root/r11/preflight.sh   (about 2.5 minutes)
set -u
umask 077
if [ "${1:-}" != inner ]; then  # the outer shell owns the log: tee's own status is checked, PASS is written last
  [ "$(id -u)" = 0 ] || { echo "PREFLIGHT FAIL: run as root"; exit 1; }
  OUT=/root/prox-fan-evidence/preflight-$(date -u +%Y%m%dT%H%M%SZ)
  mkdir -m 700 "$OUT" || { echo "PREFLIGHT FAIL: evidence folder $OUT"; exit 1; }
  PF_OUT=$OUT bash "$0" inner 2>&1 | tee "$OUT/preflight.txt"
  st=("${PIPESTATUS[@]}"); rc=${st[0]}; trc=${st[1]}
  if [ $rc = 0 ] && [ $trc = 0 ] && [ "$(tail -n 1 "$OUT/preflight.txt")" = "INNER COMPLETE" ]; then
    echo "PREFLIGHT PASS (evidence $OUT)" | tee -a "$OUT/preflight.txt" && exit 0
    echo "PREFLIGHT FAIL: the PASS line could not be recorded"; exit 1
  fi
  echo "PREFLIGHT FAIL (inner exit $rc, log exit $trc; evidence $OUT)" | tee -a "$OUT/preflight.txt"; exit 1
fi

OUT=$PF_OUT
I=/var/lib/prox-fan/inhibit
O=/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value
Z=/sys/class/powercap/intel-rapl:0
CG=/sys/fs/cgroup
FULL_RPM=4500
# production units whose cgroups must hold no process (the load slice covers every load instance)
CGROUPS="system.slice/prox-fan.service system.slice/prox-fan-probe.service system.slice/prox-fan-calibrate.service
 system.slice/prox-fan-guard.service system.slice/r11-watch.service system.slice/system-prox\x2dfan\x2dload.slice"
d=""; u=""; OWNED=0; CREATING=0; UCG=""; BEFORE=""; FS_RPM=""; CLEANED=0; FAILING=0
trap '' PIPE  # a lost terminal or log pipe makes writes fail, never kills the cleanup

num() { [[ ${1:-} =~ ^[0-9]+$ ]] && [ ${#1} -le 18 ]; }
mono_cs() { local a r; read -r a r < /proc/uptime || return 1; [[ $a =~ ^[0-9]+\.[0-9][0-9]$ ]] || return 1; a=${a/./}; echo $((10#$a)); }
snooze() { sleep "$1" || fail "sleep $1 failed"; }
fan() { local f v n=0 r=""
  for f in /sys/class/hwmon/hwmon*/name; do [ "$(cat "$f" 2>/dev/null)" = dell_smm ] || continue; n=$((n + 1))
    v=$(cat "${f%/name}/fan1_input" 2>/dev/null) && num "$v" && [ $((10#$v)) -le 20000 ] && r=$((10#$v)); done
  [ $n = 1 ] && [ -n "$r" ] && echo "$r"; }
fullspeed() {  # Enabled and 3 consecutive plausible full-speed readings >= 1 s apart, the third within 30 s (monotonic)
  local f n=0 t0 now last=""
  t0=$(mono_cs) || return 1
  while :; do
    [ "$(cat $O 2>/dev/null)" = Enabled ] || return 1
    f=$(fan) || f=0
    now=$(mono_cs) || return 1
    [ $((now - t0)) -le 3000 ] || return 1
    [ -z "$last" ] || [ $((now - last)) -ge 100 ] || return 1
    last=$now
    if [ $f -ge $FULL_RPM ]; then n=$((n + 1)); FS_RPM=$f; [ $n -ge 3 ] && return 0; else n=0; fi
    sleep 1 || return 1
  done
}
state() {  # every read checked and validated; any failure fails the call
  local b h p1 p2 o
  b=$(cat /proc/sys/kernel/random/boot_id) && [[ $b =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || return 1
  [ -s $I ] && h=$(sha256sum < $I) && h=${h%% *} && [[ $h =~ ^[0-9a-f]{64}$ ]] || return 1
  p1=$(cat $Z/constraint_0_power_limit_uw) && num "$p1" || return 1
  p2=$(cat $Z/constraint_1_power_limit_uw) && num "$p2" || return 1
  o=$(cat $O) && [ "$o" = Enabled ] || return 1
  printf 'boot %s\ninhibit %s\nlimits %s/%s\noverride %s\n' "$b" "$h" "$p1" "$p2" "$o"
}
quiet() {  # no prox-fan or r11 unit active, queued or holding processes; no prox-fan or r11 session process
  local l n a j rc c e names
  l=$(systemctl list-units --all --no-legend --plain 'prox-fan*' 'r11-*') || { echo "unit list failed"; return 1; }
  names=$(awk '{ print $1 }' <<<"$l") || { echo "unit name extraction failed"; return 1; }
  [ "$(grep -c . <<<"$l")" = "$(grep -c . <<<"$names")" ] || { echo "unit name extraction incomplete"; return 1; }
  for n in $names; do
    a=$(systemctl show -p ActiveState --value "$n") && [ -n "$a" ] || { echo "state of $n unreadable"; return 1; }
    case $a in inactive|failed) ;; *) echo "$n is $a"; return 1 ;; esac
  done
  j=$(systemctl list-jobs --no-legend) || { echo "job list failed"; return 1; }
  rc=0; grep -E 'prox-fan|r11-' <<<"$j" > /dev/null || rc=$?
  case $rc in 0) echo "queued job: $j"; return 1 ;; 1) ;; *) echo "job grep failed"; return 1 ;; esac
  [ -e $CG/cgroup.controllers ] || { echo "cgroup v2 unreadable"; return 1; }
  for c in $CGROUPS; do
    if [ -e "$CG/$c" ]; then
      e=$(grep '^populated ' "$CG/$c/cgroup.events") || { echo "$c unreadable"; return 1; }
      [ "$e" = "populated 0" ] || { echo "$c holds processes"; return 1; }
    fi
  done
  # any launch form: absolute, relative (./caps.sh, caps.sh), the installed or staged controller (a false match
  # such as a reader of a prox-fan log only fails safe)
  rc=0; pgrep -f '(^|[/ ])((watch-r11|watch-post|start-r11|t6r11|t7|t8|t9r11|caps|lib)\.sh|r11\.py|prox-fan)( |$)' > /dev/null || rc=$?
  case $rc in 0) echo "a prox-fan or r11 session process is running"; return 1 ;; 1) return 0 ;; *) echo "pgrep failed"; return 1 ;; esac
}
show() { systemctl show "$u" "$@" --no-pager; }
val() { show -p "$1" --value; }
owned() { local x; x=$(val ExecStart) && [[ $x == *"argv[]=/bin/bash $d/ping.sh"* ]]; }

gone_now() {  # one positive, consistent view that the test unit is gone; prints why not; any failed query is "not gone"
  local ls l j e
  ls=$(val LoadState) || { echo "LoadState query failed"; return 1; }
  [ "$ls" = not-found ] || { echo "LoadState $ls"; return 1; }
  l=$(systemctl list-units --all --no-legend --plain "$u") || { echo "unit list failed"; return 1; }
  [ -z "$l" ] || { echo "still listed"; return 1; }
  j=$(systemctl list-jobs --no-legend) || { echo "job list failed"; return 1; }
  [[ $j != *"$u"* ]] || { echo "a job remains"; return 1; }
  if [ -e "$CG$UCG" ]; then
    e=$(grep '^populated ' "$CG$UCG/cgroup.events") || { echo "cgroup unreadable"; return 1; }
    [ "$e" = "populated 0" ] || { echo "cgroup populated"; return 1; }
  fi
  return 0
}
cleanup() {  # once, not interruptible. The scripts and directory are removed only on a positive, consistent view
  # that the test unit is gone (gone_now, the same decision whether or not ownership was established); otherwise
  # they are kept for a unit that may still need its stop hook. Returns 0 only if everything succeeded.
  trap '' INT TERM HUP
  [ $CLEANED = 0 ] || return "$CLEANED_RC"
  CLEANED=1; CLEANED_RC=1
  local ok=0 i f why remove=0 kept=""
  if [ -n "$u" ] && [ $OWNED = 0 ] && [ $CREATING = 1 ]; then  # creation may have happened: reconcile first
    for i in 1 2 3 4 5; do owned && { OWNED=1; break; }; gone_now > /dev/null && break; sleep 1 || break; done
  fi
  if [ -n "$u" ] && [ $OWNED = 1 ]; then
    systemctl stop "$u" || { echo "CLEANUP: stop $u failed"; ok=1; }
    why=$(gone_now) || { systemctl reset-failed "$u" || { echo "CLEANUP: reset-failed $u failed"; ok=1; }; }
    for i in $(seq 30); do why=$(gone_now) && break; sleep 1 || { echo "CLEANUP: sleep failed"; break; }; done
  fi
  if [ -z "$u" ] || [ $CREATING = 0 ]; then remove=1  # no unit was ever started
  elif why=$(gone_now); then remove=1
  else echo "CLEANUP: $u not positively gone ($why)"; ok=1
  fi
  if [ -n "$d" ]; then
    if [[ $d == /run/r11-preflight-* ]] && [ -d "$d" ] && [ -O "$d" ] && [ ! -L "$d" ]; then
      for f in heartbeat post-result; do
        [ ! -e "$d/$f" ] || cp -p "$d/$f" "$OUT/" || { echo "CLEANUP: evidence copy of $f failed; original kept"; ok=1; kept="$kept $f"; }
      done
      if [ $remove = 1 ]; then
        for f in ping.sh post.sh heartbeat heartbeat.new post-result; do
          [[ " $kept " == *" $f "* ]] && continue
          [ ! -e "$d/$f" ] || rm -f -- "$d/$f" || { echo "CLEANUP: rm $f failed"; ok=1; }
        done
        [ -n "$kept" ] || rmdir -- "$d" || { echo "CLEANUP: $d not removed"; ok=1; }
      else echo "CLEANUP: $d kept (the test unit may still need its scripts)"; fi
    else echo "CLEANUP: $d is not this script's directory; left"; ok=1; fi
  fi
  CLEANED_RC=$ok; return $ok
}
after_check() {  # the production state as before; prints what differs
  local a q ok=0
  [ -n "$BEFORE" ] || return 1
  a=$(state) || { echo "AFTER: state unreadable or not as required"; return 1; }
  echo "$a"
  [ "$a" = "$BEFORE" ] || { echo "AFTER: boot, inhibit, limits or override changed"; ok=1; }
  fullspeed && echo "fan $FS_RPM" || { echo "AFTER: full speed not verified"; ok=1; }
  q=$(quiet) || { echo "AFTER: not quiet: $q"; ok=1; }
  return $ok
}
fail() {
  trap '' INT TERM HUP
  [ $FAILING = 0 ] || exit 1
  FAILING=1
  echo "FAIL: $*"
  cleanup || echo "FAIL: cleanup did not complete"
  after_check || echo "FAIL: the after-state check did not pass"
  exit 1
}
trap 'fail "signal"' INT TERM HUP
trap '[ $FAILING = 1 ] || [ "${COMPLETE:-0}" = 1 ] || fail "unexpected exit"' EXIT

echo "== preflight $(date -u +%FT%TZ)"
# Preconditions: the inhibit present and kept byte for byte, full speed verified, everything of this project stopped.
BEFORE=$(state) || { BEFORE=""; fail "state unreadable, inhibit missing or override not Enabled"; }
echo "$BEFORE"
fullspeed || fail "full speed not verified"; echo "fan $FS_RPM"
q=$(quiet) || fail "not quiet: $q"

# The test unit: private directory under /run, a unit name not in use, harmless scripts.
d=$(mktemp -d /run/r11-preflight-XXXXXXXX) || { d=""; fail "mktemp"; }
l=$(ls -A "$d") || fail "listing $d"
[[ $d == /run/r11-preflight-* ]] && [ -d "$d" ] && [ -O "$d" ] && [ ! -L "$d" ] && [ -z "$l" ] || fail "private directory $d"
u=${d##*/}.service
[ "$(val LoadState)" = not-found ] || { x=$u; u=""; fail "unit name $x already in use"; }
UCG=/system.slice/$u  # where a transient system service's cgroup is; confirmed against the manager below
cat > "$d/ping.sh" <<'EOF' || fail "ping.sh"
#!/bin/bash
set -eu
: "${NOTIFY_SOCKET:?}" "${INVOCATION_ID:?}"
d=${0%/*}
for i in {1..8}; do
    systemd-notify WATCHDOG=1
    read -r up rest < /proc/uptime
    printf '%s %s\n' "$INVOCATION_ID" "$up" > "$d/heartbeat.new"
    mv -f "$d/heartbeat.new" "$d/heartbeat"
    sleep 2
done
echo "withholding watchdog notifications"
exec /usr/bin/sleep 150
EOF
cat > "$d/post.sh" <<'EOF' || fail "post.sh"
#!/bin/bash
set -eu
d=${0%/*}
printf '%s %s %s %s\n' "$INVOCATION_ID" "$SERVICE_RESULT" "$EXIT_CODE" "$EXIT_STATUS" > "$d/post-result"
EOF
CREATING=1  # from here a signal or failure reconciles ownership in cleanup
if ! systemd-run --unit="$u" -p NotifyAccess=all -p WatchdogSec=90 -p RuntimeMaxSec=180 \
     -p "ExecStopPost=/bin/bash $d/post.sh" /bin/bash "$d/ping.sh"; then
  fail "systemd-run"  # cleanup stops or resets the unit only if it is positively this script's
fi
owned || fail "the started unit is not this script's"
OWNED=1
t0=$(mono_cs) || fail "clock"

hb() { local i h; for i in 1 2 3; do h=$(cat "$d/heartbeat" 2>/dev/null) && [ -n "$h" ] && { echo "$h"; return 0; }; sleep 0.3 || return 1; done; return 1; }
g() { sed -n "s/^$1=//p" <<<"$2"; }
# While notifying: two observations about five seconds apart.
snooze 3
s1=$(show -p ActiveState -p MainPID -p InvocationID -p ControlGroup -p NotifyAccess -p WatchdogUSec \
  -p RuntimeMaxUSec -p WatchdogTimestampMonotonic -p ExecStopPost) || fail "show 1"
h1=$(hb) || fail "heartbeat 1"
snooze 5
s2=$(show -p ActiveState -p MainPID -p InvocationID -p WatchdogTimestampMonotonic) || fail "show 2"
h2=$(hb) || fail "heartbeat 2"
echo "$s1"; echo "heartbeat $h1"; echo "$s2"; echo "heartbeat $h2"
inv=$(g InvocationID "$s1")
[[ $inv =~ ^[0-9a-f]{32}$ ]] || fail "invocation '$inv'"
[ "$(g ControlGroup "$s1")" = "$UCG" ] || fail "control group '$(g ControlGroup "$s1")', not $UCG"
[ "$(g ActiveState "$s1")" = active ] && [ "$(g ActiveState "$s2")" = active ] || fail "not active while notifying"
p1=$(g MainPID "$s1"); num "$p1" && [ $p1 -gt 0 ] && [ -d /proc/$p1 ] && [ "$(g MainPID "$s2")" = "$p1" ] || fail "MainPID"
[ "$(g InvocationID "$s2")" = "$inv" ] || fail "invocation changed"
[ "$(g NotifyAccess "$s1")" = all ] || fail "NotifyAccess"
[ "$(g WatchdogUSec "$s1")" = "1min 30s" ] || fail "WatchdogUSec"
[ "$(g RuntimeMaxUSec "$s1")" = "3min" ] || fail "RuntimeMaxUSec"
[[ $(g ExecStopPost "$s1") == *"path=/bin/bash ; argv[]=/bin/bash $d/post.sh ;"* ]] || fail "ExecStopPost"
hre='^[0-9a-f]{32} [0-9]+\.[0-9]{2}$'  # the whole record, one line: nothing before, after or below it
[[ $h1 =~ $hre ]] && [[ $h2 =~ $hre ]] || fail "malformed heartbeat ('$h1', '$h2')"
read -r hi1 hu1 <<<"$h1"; read -r hi2 hu2 <<<"$h2"
[ "$hi1" = "$inv" ] && [ "$hi2" = "$inv" ] || fail "heartbeat of another invocation"
awk -v a="$hu1" -v b="$hu2" 'BEGIN { exit !(b > a) }' || fail "heartbeat not advancing"
w1=$(g WatchdogTimestampMonotonic "$s1"); w2=$(g WatchdogTimestampMonotonic "$s2")
num "$w1" && num "$w2" && [ $w1 -gt 0 ] && [ $w2 -gt $w1 ] || fail "watchdog timestamp not advancing ($w1, $w2)"

# After notification stops (8 notifications, 2 s apart): the timestamp must stop advancing.
snooze 15
w3=$(val WatchdogTimestampMonotonic) || fail "show 3"; snooze 6; w4=$(val WatchdogTimestampMonotonic) || fail "show 4"
echo "after notification: $w3 $w4"
num "$w3" && [ $w3 -ge $w2 ] && [ "$w4" = "$w3" ] || fail "watchdog timestamp still moving after notification stopped"
[ "$(val ActiveState)" = active ] || fail "ended before the watchdog interval"

# Natural expiry, about 90 s after the last accepted notification. This script sends no signal.
while :; do
  a=$(val ActiveState) || fail "show during the wait"
  case $a in inactive|failed) break ;; esac
  now=$(mono_cs) || fail "clock"
  [ $((now - t0)) -le 20000 ] || fail "still $a 200 s after start"
  snooze 2
done
s5=$(show -p ActiveState -p Result -p InvocationID -p ExecMainCode -p ExecMainStatus -p MainPID -p ControlPID) || fail "show 5"
echo "$s5"
[ "$(g InvocationID "$s5")" = "$inv" ] || fail "terminal record is not invocation $inv"
[ "$(g Result "$s5")" = watchdog ] || fail "Result is not watchdog"
[ "$(g ExecMainStatus "$s5")" = 6 ] || fail "ended by signal $(g ExecMainStatus "$s5"), not SIGABRT (6)"
case $(g ExecMainCode "$s5") in 2) want=killed ;; 3) want=dumped ;; *) fail "ExecMainCode $(g ExecMainCode "$s5")" ;; esac
[ "$(g MainPID "$s5")" = 0 ] && [ "$(g ControlPID "$s5")" = 0 ] || fail "a process remains"
pr=$(cat "$d/post-result") || fail "no post-stop result"; echo "post-result $pr"
read -r pi ps pc px <<<"$pr"
[ "$pi" = "$inv" ] && [ "$ps" = watchdog ] && [ "$pc" = "$want" ] && [ "$px" = ABRT ] || fail "post-stop result '$pr' (want $inv watchdog $want ABRT)"
journalctl -b -u "$u" -o json --no-pager > "$OUT/journal.json" || fail "journal"
journalctl -b -u "$u" -o short-monotonic --no-pager || fail "journal text"
b=$(sed -n 's/^boot //p' <<<"$BEFORE")
wt=$(python3 - "$OUT/journal.json" "$u" "$inv" "${b//-/}" <<'EOF'
import json, re, sys
path, unit, inv, boot = sys.argv[1:]
msg = re.compile(r"(?:" + re.escape(unit) + r": )?Watchdog timeout \(limit ")  # the manager prefixes the unit name
hits = []
for line in open(path):
    e = json.loads(line)
    if (e.get("_PID") == "1" and e.get("UNIT") == unit and e.get("_BOOT_ID") == boot
            and e.get("INVOCATION_ID") == inv and msg.match(str(e.get("MESSAGE", "")))):
        hits.append(int(e["__MONOTONIC_TIMESTAMP"]))
if len(hits) != 1:
    sys.exit(f"{len(hits)} manager watchdog-timeout records for {unit} invocation {inv}")
print(hits[0])
EOF
) || fail "manager watchdog-timeout record"
num "$wt" || fail "watchdog-timeout timestamp '$wt'"
gap=$((10#$wt - w3))
echo "watchdog timeout ${gap} us after the last accepted notification"
[ $gap -ge 88000000 ] && [ $gap -le 95000000 ] || fail "timeout $gap us after the last notification, not 88-95 s"

# Cleanup, then the production state as before.
cleanup || fail "cleanup did not complete"
after_check || fail "after-state check"
COMPLETE=1
echo "INNER COMPLETE"
