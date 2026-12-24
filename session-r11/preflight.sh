#!/bin/bash
# Watcher preflight (review 16 section 3; kept unchanged by review 17). Proves on the host, with a private harmless
# transient unit, what the r11 watcher relies on: NotifyAccess=all, WatchdogSec=90, an ExecStopPost run as
# /bin/bash <script>, an advancing watchdog timestamp, and a natural watchdog kill that runs the post-stop script
# with SERVICE_RESULT=watchdog. Touches no production unit or script, no power limit, fan setting, configuration,
# module or the inhibit. Nothing is left running. It grants no permission to begin the supervised session.
# Run as root: bash /root/r11/preflight.sh   (about 2.5 minutes)
set -u
umask 077
I=/var/lib/prox-fan/inhibit
O=/sys/class/firmware-attributes/dell-wmi-sysman/attributes/FanCtrlOvrd/current_value
Z=/sys/class/powercap/intel-rapl:0
E=/root/prox-fan-evidence
FULL_RPM=4500
d=""; u=""; OUT=""

num() { [[ ${1:-} =~ ^[0-9]+$ ]] && [ ${#1} -le 18 ]; }
fan() { local f v; for f in /sys/class/hwmon/hwmon*/name; do [ "$(cat $f 2>/dev/null)" = dell_smm ] || continue
  v=$(cat ${f%/name}/fan1_input 2>/dev/null) && num "$v" && [ $((10#$v)) -le 20000 ] && { echo $((10#$v)); return 0; }; done; return 1; }
fullspeed() { local i f n=0; for i in $(seq 10); do [ "$(cat $O 2>/dev/null)" = Enabled ] || return 1
  if f=$(fan) && [ $f -ge $FULL_RPM ]; then n=$((n + 1)); [ $n -ge 3 ] && return 0; else n=0; fi; sleep 1 || return 1; done; return 1; }
state() {  # everything that must be the same before and after
  echo "boot $(cat /proc/sys/kernel/random/boot_id)"
  echo "inhibit $(sha256sum < $I | cut -d' ' -f1)"
  echo "limits $(cat $Z/constraint_0_power_limit_uw)/$(cat $Z/constraint_1_power_limit_uw)"
  echo "override $(cat $O)"
}
quiet() {  # no production unit running or queued, no prox-fan process
  local a j rc=0
  a=$(systemctl list-units --all --no-legend --plain --state=active,activating,deactivating,reloading 'prox-fan*' 'r11-*') || return 1
  j=$(systemctl list-jobs --no-legend 2>&1 | grep -E 'prox-fan|r11-') && return 1
  [ -z "$a" ] || return 1
  pgrep -f /usr/local/sbin/prox-fan > /dev/null || rc=$?
  [ $rc = 1 ]
}
show() { systemctl show "$u" "$@" --no-pager; }
val() { show -p "$1" --value; }

cleanup() {  # stop the test unit if still there, keep the evidence, remove only what this script created
  trap '' INT TERM HUP
  if [ -n "$u" ]; then
    systemctl stop "$u" 2>/dev/null; systemctl reset-failed "$u" 2>/dev/null
    [ -z "$(systemctl list-jobs --no-legend 2>/dev/null | grep -F "$u")" ] || echo "CLEANUP: a job for $u remains"
    [ -z "$(systemctl list-units --all --no-legend --plain "$u" 2>/dev/null)" ] || echo "CLEANUP: $u still listed"
    [ ! -d "/sys/fs/cgroup/system.slice/$u" ] || echo "CLEANUP: cgroup of $u remains"
  fi
  if [ -n "$d" ] && [[ $d == /run/r11-preflight-* ]] && [ -d "$d" ] && [ -O "$d" ]; then
    [ -n "$OUT" ] && cp -p "$d"/heartbeat "$d"/post-result "$OUT"/ 2>/dev/null
    rm -f -- "$d/ping.sh" "$d/post.sh" "$d/heartbeat" "$d/post-result"; rmdir -- "$d" || echo "CLEANUP: $d not empty"
  fi
}
fail() { echo "PREFLIGHT FAIL: $*"; cleanup; exit 1; }
trap 'fail "signal"' INT TERM HUP
trap cleanup EXIT  # an unexpected exit still stops the test unit (RuntimeMaxSec=180 is the independent backstop)

[ "$(id -u)" = 0 ] || { echo "PREFLIGHT FAIL: run as root"; exit 1; }
OUT=$E/preflight-$(date -u +%Y%m%dT%H%M%SZ); mkdir "$OUT" || { echo "PREFLIGHT FAIL: evidence folder"; exit 1; }
exec > >(tee "$OUT/preflight.txt") 2>&1
echo "== preflight $(date -u +%FT%TZ)"

# Preconditions: the inhibit present (kept byte for byte), full speed verified, everything of this project stopped.
[ -s $I ] || fail "no inhibit to keep"
fullspeed || fail "full speed not verified"
quiet || fail "a prox-fan or r11 unit, job or process is present"
before=$(state) || fail "state unreadable"; echo "$before"; echo "fan $(fan)"

# The test unit: private directory under /run, unique name, harmless scripts.
d=$(mktemp -d /run/r11-preflight-XXXXXXXX) || fail "mktemp"
[[ $d == /run/r11-preflight-* ]] && [ -d "$d" ] && [ -O "$d" ] && [ -z "$(ls -A "$d")" ] || fail "private directory $d"
u=${d##*/}.service
cat > "$d/ping.sh" <<'EOF' || fail "ping.sh"
#!/bin/bash
set -eu
: "${NOTIFY_SOCKET:?}" "${INVOCATION_ID:?}"
d=${0%/*}
for i in {1..8}; do
    systemd-notify WATCHDOG=1
    read -r up rest < /proc/uptime
    printf '%s %s\n' "$INVOCATION_ID" "$up" > "$d/heartbeat"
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
systemd-run --unit="$u" -p NotifyAccess=all -p WatchdogSec=90 -p RuntimeMaxSec=180 \
  -p "ExecStopPost=/bin/bash $d/post.sh" /bin/bash "$d/ping.sh" || fail "systemd-run"
t0=$(date +%s)

# While notifying: two observations about five seconds apart.
sleep 3
s1=$(show -p ActiveState -p MainPID -p InvocationID -p ControlGroup -p NotifyAccess -p WatchdogUSec \
  -p WatchdogTimestampMonotonic -p ExecStopPost) || fail "show 1"; h1=$(cat "$d/heartbeat") || fail "heartbeat 1"
sleep 5
s2=$(show -p ActiveState -p MainPID -p InvocationID -p WatchdogTimestampMonotonic) || fail "show 2"
h2=$(cat "$d/heartbeat") || fail "heartbeat 2"
echo "$s1"; echo "heartbeat $h1"; echo "$s2"; echo "heartbeat $h2"
g() { sed -n "s/^$1=//p" <<<"$2"; }
inv=$(g InvocationID "$s1")
[[ $inv =~ ^[0-9a-f]{32}$ ]] || fail "invocation '$inv'"
[ "$(g ActiveState "$s1")" = active ] && [ "$(g ActiveState "$s2")" = active ] || fail "not active while notifying"
p1=$(g MainPID "$s1"); num "$p1" && [ $p1 -gt 0 ] && [ -d /proc/$p1 ] && [ "$(g MainPID "$s2")" = $p1 ] || fail "MainPID"
[ "$(g InvocationID "$s2")" = "$inv" ] || fail "invocation changed"
[ "$(g NotifyAccess "$s1")" = all ] || fail "NotifyAccess"
[ "$(g WatchdogUSec "$s1")" = "1min 30s" ] || fail "WatchdogUSec"
grep -q "path=/bin/bash ; argv\[\]=/bin/bash $d/post.sh" <<<"$(g ExecStopPost "$s1")" || fail "ExecStopPost"
read hi1 hu1 <<<"$h1"; read hi2 hu2 <<<"$h2"
[ "$hi1" = "$inv" ] && [ "$hi2" = "$inv" ] || fail "heartbeat of another invocation"
awk -v a="$hu1" -v b="$hu2" 'BEGIN { exit !(b > a) }' || fail "heartbeat not advancing"
w1=$(g WatchdogTimestampMonotonic "$s1"); w2=$(g WatchdogTimestampMonotonic "$s2")
num "$w1" && num "$w2" && [ $w1 -gt 0 ] && [ $w2 -gt $w1 ] || fail "watchdog timestamp not advancing ($w1, $w2)"

# After notification stops (8 pings, 2 s apart): the timestamp must stop advancing.
sleep 15
w3=$(val WatchdogTimestampMonotonic) || fail "show 3"; sleep 6; w4=$(val WatchdogTimestampMonotonic) || fail "show 4"
echo "after notification: $w3 $w4"
num "$w3" && [ $w3 -ge $w2 ] && [ "$w4" = "$w3" ] || fail "watchdog timestamp still moving after notification stopped"
[ "$(val ActiveState)" = active ] || fail "ended before the watchdog interval"

# Natural expiry, about 90 s after the last accepted notification. No signal is sent by this script.
while :; do
  a=$(val ActiveState) || fail "show during the wait"
  case $a in inactive|failed) break ;; esac
  [ $(( $(date +%s) - t0 )) -le 200 ] || fail "still $a 200 s after start"
  sleep 2
done
s5=$(show -p ActiveState -p Result -p ExecMainCode -p ExecMainStatus -p MainPID -p ControlPID) || fail "show 5"
echo "$s5"
journalctl -b -u "$u" -o short-monotonic --no-pager > "$OUT/journal.txt" || fail "journal"
cat "$OUT/journal.txt"
pr=$(cat "$d/post-result") || fail "no post-stop result"; echo "post-result $pr"
[ "$(g Result "$s5")" = watchdog ] || fail "Result is not watchdog"
case $(g ExecMainCode "$s5") in 2|3) ;; *) fail "main process not ended by a signal (ExecMainCode $(g ExecMainCode "$s5"))" ;; esac  # killed or dumped (SIGABRT)
[ "$(g MainPID "$s5")" = 0 ] && [ "$(g ControlPID "$s5")" = 0 ] || fail "a process remains"
read pi ps pc px <<<"$pr"
[ "$pi" = "$inv" ] && [ "$ps" = watchdog ] && { [ "$pc" = killed ] || [ "$pc" = dumped ]; } || fail "post-stop result '$pr'"
wt=$(grep -m1 -i 'watchdog timeout' "$OUT/journal.txt" | sed -n 's/^\[ *\([0-9]*\)\.\([0-9]*\)\].*/\1\2/p')
num "$wt" || fail "no manager watchdog-timeout record"
gap=$(( (10#$wt - w3) / 1000000 ))
echo "watchdog timeout ${gap} s after the last accepted notification"
[ $gap -ge 88 ] && [ $gap -le 95 ] || fail "timeout ${gap} s after the last notification, not about 90 s"

# Cleanup, then everything as it was.
cleanup; u=""; d=""
after=$(state) || { echo "PREFLIGHT FAIL: state unreadable after"; exit 1; }
echo "$after"
[ "$after" = "$before" ] || { echo "PREFLIGHT FAIL: boot, inhibit, limits or override changed"; exit 1; }
fullspeed || { echo "PREFLIGHT FAIL: full speed not verified after"; exit 1; }
quiet || { echo "PREFLIGHT FAIL: a prox-fan or r11 unit, job or process is present after"; exit 1; }
echo "PREFLIGHT PASS (evidence $OUT)"
