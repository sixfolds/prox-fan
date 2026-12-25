#!/bin/bash
# Workstation: regenerate SHA256SUMS.session (prox paths) from the reviewed files; fails on any missing file or
# failed hash. Run from anywhere. The file set must match FILES in start-r11.sh.
set -eu -o pipefail
cd "$(dirname "$0")/.."
out=session-r11/SHA256SUMS.session.new
: > $out
for f in bin/prox-fan bin/fan tests/test_prox_fan.py tests/test_fan.py install.sh SHA256SUMS systemd/prox-fan.service systemd/prox-fan-guard.service \
         systemd/prox-fan-load@.service systemd/prox-fan-probe.service systemd/prox-fan-calibrate.service; do h=$(sha256sum "$f" | cut -d' ' -f1); [[ $h =~ ^[0-9a-f]{64}$ ]]; echo "$h  /root/prox-fan/$f" >> $out; done
for f in watch-post.sh caps.sh lib.sh r11.py test_r11.py test_lib.sh start-r11.sh watch-r11.sh t6r11.sh t8.sh t7.sh t9r11.sh \
         fixtures/T2b-rapl-pre-write.json fixtures/caps-30-rapl.json fixtures/T9-1b2.txt; do
  h=$(sha256sum "session-r11/$f" | cut -d' ' -f1); [[ $h =~ ^[0-9a-f]{64}$ ]]; echo "$h  /root/r11/$f" >> $out
done
[ $(wc -l < $out) = 26 ]
mv $out session-r11/SHA256SUMS.session
echo "SHA256SUMS.session: 26 files"
