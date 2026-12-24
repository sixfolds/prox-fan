#!/bin/bash
# Independent session watcher. Started by start-r11.sh as a transient unit:
#   systemd-run --unit=r11-watch -p NotifyAccess=all -p WatchdogSec=90 \
#     -p "ExecStopPost=/bin/bash /root/r11/watch-post.sh" /bin/bash /root/r11/watch-r11.sh
# so a hung watcher is killed by its watchdog (90 s: longer than one prox-fan abort; steps check the 6 s heartbeat)
# and any end of it (exit, kill, watchdog) runs prox-fan abort, except the acknowledged close (watch_retire).
# Every 2 s: one log line, the heartbeat (invocation, monotonic cs) that watch_ok checks, a watchdog ping; a failed
# ping or heartbeat write ends the watcher (and so aborts).
# Unless prox-fan.service is plainly inactive or failed (an unknown state counts as running), it aborts on caps
# not as recorded at 30/30 W, package at or over 85 C, package power over 75 W, or for 6 s: the guard not fresh
# and healthy, or any reading (package, fan, override, power) missing.
STEP=WATCH; . ${R11_DIR:-/root/r11}/lib.sh
trap 'prox-fan abort "watcher: exited"' EXIT
trap 'exit 143' TERM INT HUP
ME=${INVOCATION_ID:?not run as a unit}
[ -n "$X" ] || [ -n "${NOTIFY_SOCKET:-}" ] || { echo "no NOTIFY_SOCKET: the watchdog cannot be fed"; exit 1; }
MAXE=$(cat $Z/max_energy_range_uj); num "$MAXE" && [ $MAXE -gt 0 ] || { echo "max_energy_range_uj unreadable"; exit 1; }
bad_since=""; bad_n=0; e0=""; t0=""
while :; do
  if [ -n "${NOTIFY_SOCKET:-}" ]; then systemd-notify WATCHDOG=1 || { echo "watchdog ping failed"; exit 1; }; fi
  act=$(unit_state prox-fan) || act=unknown
  if [ -e $RETIRE ] && [ "$(cat $RETIRE 2>/dev/null)" = "$ME" ]; then
    if [ "$act" = inactive ] || [ "$act" = failed ]; then
      echo "$ME" > $RETIRED || { echo "cannot record the close"; exit 1; }
      rm -f $RETIRE; trap - EXIT; echo "watcher closed on request"; exit 0
    fi
    echo "close refused: control is $act"; rm -f $RETIRE
  fi
  t=$(pkg) || t=NA; f=$(fan) || f=NA; o=$(cat $O 2>/dev/null) || o=NA
  e1=$(cat $Z/energy_uj 2>/dev/null) || e1=NA; now=$(uptime_cs) || now=""  # energy and its time read together
  mw=NA
  if num "$e1" && [ $e1 -lt $MAXE ] && num "$now"; then
    if num "$e0" && num "$t0" && [ $now -gt $t0 ]; then
      de=$((e1 - e0)); [ $de -lt 0 ] && de=$((de + MAXE)); mw=$(( de / ((now - t0) * 10) ))
    fi
    e0=$e1; t0=$now
  else e0=""; t0=""; fi  # an invalid reading is never a baseline
  caps_ok && cp=ok || cp=BAD; guard_ok && gd=ok || gd=BAD
  echo "$(date -u +%FT%T) pkg=$t fan=$f ovr=$o mw=$mw caps=$cp guard=$gd ctl=$act"
  if [ "$act" != inactive ] && [ "$act" != failed ]; then
    why=""
    [ $cp = BAD ] && why="caps not 30/30 W as recorded"
    num "$t" && [ $t -ge 85 ] && why="package ${t}C"
    num "$mw" && [ $mw -gt 75000 ] && why="package $((mw / 1000)).$(( (mw % 1000) / 100 )) W"
    lost=""
    [ $gd = BAD ] && lost="$lost guard"; num "$t" || lost="$lost package"; num "$f" || lost="$lost fan"
    [ "$o" = Enabled ] || [ "$o" = Disabled ] || lost="$lost override"; num "$mw" || lost="$lost power"; num "$now" || lost="$lost clock"
    if [ -n "$why" ]; then
      prox-fan abort "watcher: $why"; echo "WATCHER ABORT: $why"; bad_since=""; bad_n=0
    elif [ -n "$lost" ]; then
      # 6 s by the monotonic clock, or 4 consecutive loops (each >= 2 s) if the clock itself is lost
      bad_n=$((bad_n + 1)); num "$now" && bad_since=${bad_since:-$now}
      if [ $bad_n -ge 4 ] || { num "$now" && [ $((now - bad_since)) -ge 600 ]; }; then
        prox-fan abort "watcher: lost for 6 s:$lost"; echo "WATCHER ABORT: lost for 6 s:$lost"; bad_since=""; bad_n=0
      fi
    else bad_since=""; bad_n=0; fi
  else bad_since=""; bad_n=0; fi
  num "$now" || { echo "clock unreadable: no heartbeat"; exit 1; }
  { echo "$ME $now" > $HB.tmp && mv $HB.tmp $HB; } || { echo "heartbeat write failed"; exit 1; }
  nap 2
done
