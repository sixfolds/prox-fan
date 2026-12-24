#!/bin/bash
# Session caps: package limits on intel-rapl:0 to $1 W long and short term (20-45 W, never above T2b's 45/65 W).
# The MMIO zone is not written. Exit 0 only when every RAPL field equals the T2b record except the two limits,
# which read back exactly $1 W in sysfs and MSR 0x610. T9 restores the T2b record.
X=${R11_ROOT:-}; R=${R11_DIR:-/root/r11}
if [ -n "$X" ] && { [ "$X" = / ] || [ ! -f "$X/.r11-fixture" ]; }; then echo "R11_ROOT $X is not a fixture root"; exit 1; fi
W=${1:?watts}; E=$X/root/prox-fan-evidence; Z=$X/sys/class/powercap/intel-rapl:0
die() { echo "CAPS STOP: $*"; exit 1; }
[[ $W =~ ^[0-9]+$ ]] && [ $W -ge 20 ] && [ $W -le 45 ] || die "watts $W outside 20-45"
[ "$(cat $Z/enabled)" = 1 ] || die "intel-rapl:0 not enabled"
echo $((W * 1000000)) > $Z/constraint_0_power_limit_uw || die "PL1 write"
echo $((W * 1000000)) > $Z/constraint_1_power_limit_uw || die "PL2 write"
f=$E/caps-$W-rapl-$(date -u +%Y%m%dT%H%M%SZ).json
prox-fan rapl > $f || die "rapl read"
python3 $R/r11.py rapl-cmp $E/T2b-rapl-pre-write.json $f $W || die "RAPL not as recorded with $W W limits"
prox-fan rapl-check $W $W || die "rapl-check $W $W"
echo "CAPS $W PASS"
