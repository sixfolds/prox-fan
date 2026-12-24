#!/bin/bash
# r11-watch ExecStopPost. Any end of the watcher runs prox-fan abort, except the acknowledged close (watch_retire in
# lib.sh): exit 0, result success, and the watcher recorded its own invocation as closed.
X=${R11_ROOT:-}; PF=/usr/local/sbin/prox-fan
if [ -n "$X" ]; then { [ "$X" != / ] && [ -f "$X/.r11-fixture" ]; } || { echo "R11_ROOT $X is not a fixture root"; exit 1; }; PF=prox-fan; fi
if [ "${SERVICE_RESULT:-}" = success ] && [ "${EXIT_CODE:-}" = exited ] && [ "${EXIT_STATUS:-}" = 0 ] \
   && [ -n "${INVOCATION_ID:-}" ] && [ "$(cat $X/run/r11-watch.retired 2>/dev/null)" = "$INVOCATION_ID" ]; then
  echo "watcher closed on request; no abort"; exit 0
fi
exec $PF abort "watcher ended (${SERVICE_RESULT:-?} ${EXIT_CODE:-?} ${EXIT_STATUS:-?})"
