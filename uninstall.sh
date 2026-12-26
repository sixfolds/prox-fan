#!/bin/bash
# prox-fan removal, run as root on prox. Blocks new starts, stops every manual owner and the load, recovers
# (manual control released, FanCtrlOvrd Enabled, full speed verified), disarms the guard, removes the patched
# driver, loads the stock one and verifies full speed again. Stops at the first failure with the tools in place.
# Safe to re-run after an interruption. FanCtrlOvrd stays Enabled; turning it off is the operator's choice.
set -euo pipefail
PKG=dell-smm-hwmon-fanctl
VER=7.0.14.1
KVER=$(uname -r)
STOCK_SRCVERSION=8458A40D2AFB98EBD7A8045  # stock dell_smm_hwmon of 7.0.14-33-pve
PF=/usr/local/sbin/prox-fan
ST=/var/lib/prox-fan
UNITS="prox-fan.service prox-fan-probe.service prox-fan-calibrate.service prox-fan-guard.service prox-fan-load@.service prox-fan-watch.service prox-fan-boot.service"
die() { echo "uninstall: $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "run as root"
ABNORMAL=no  # --abnormal-guard: the guard handled an emergency and cannot be disarmed cleanly (SCOPE.md section 4)
if [[ "${1:-}" == --abnormal-guard ]]; then ABNORMAL=yes; elif [[ $# -gt 0 ]]; then die "usage: $0 [--abnormal-guard]"; fi
STOCK_DIR=/lib/modules/$KVER/kernel/drivers/hwmon
ARCH_DIR=/var/lib/dkms/$PKG/original_module/$KVER/x86_64
# Exactly one verified stock copy: in its own place, or moved by DKMS 3.2 into its archive with an adjacent
# .origin naming that place (dkms remove moves it back from there). Prints "in place FILE" or "archived FILE".
stock_location() {
    local f b o found="" n=0
    for f in "$STOCK_DIR"/dell-smm-hwmon.ko "$STOCK_DIR"/dell-smm-hwmon.ko.{xz,zst,gz}; do
        [[ -e "$f" ]] || continue
        [[ "$(modinfo -F srcversion "$f")" == "$STOCK_SRCVERSION" ]] || { echo "not the stock module: $f" >&2; return 1; }
        found="in place $f"; n=$((n + 1))
    done
    for f in "$ARCH_DIR"/dell-smm-hwmon.ko "$ARCH_DIR"/dell-smm-hwmon.ko.{xz,zst,gz}; do
        [[ -e "$f" ]] || continue
        b=${f##*/}
        [[ "$(modinfo -F srcversion "$f")" == "$STOCK_SRCVERSION" ]] || { echo "archived module is not stock: $f" >&2; return 1; }
        [[ -f "$f.origin" ]] || { echo "no $f.origin" >&2; return 1; }
        o=$(cat "$f.origin")
        [[ "$o" == */modules/$KVER/kernel/drivers/hwmon/"$b" && "$(realpath -m "${o%/*}")" == "$(realpath -m "$STOCK_DIR")" ]] \
            || { echo "$f.origin names '$o', not $STOCK_DIR/$b" >&2; return 1; }
        found="archived $f"; n=$((n + 1))
    done
    [[ ! -e "$ARCH_DIR/collisions" ]] || { echo "DKMS archived colliding modules in $ARCH_DIR/collisions" >&2; return 1; }
    [[ $n -eq 1 ]] || { echo "need exactly one stock copy, found $n" >&2; return 1; }
    echo "$found"
}

have_dkms=no
if command -v dkms >/dev/null; then have_dkms=yes; fi
dkms_status=""
if [[ $have_dkms == yes ]]; then dkms_status=$(dkms status -m "$PKG" -v "$VER"); fi
units_left=no
for u in $UNITS; do if [[ -e /etc/systemd/system/$u ]]; then units_left=yes; fi; done
if [[ -z "$dkms_status" && ! -e $PF && $units_left == no && ! -d /usr/src/$PKG-$VER && ! -e /etc/modprobe.d/dell-smm-fanctl.conf ]]; then
    echo "nothing installed; nothing to do"
    exit 0
fi
# The helper is removed last, so a missing helper with anything else left is not an interrupted removal.
[[ -x $PF ]] || die "$PF missing; run install.sh again to restore the recovery helper first"
hb_check() {
    if [[ -e $ST/handback-failed ]]; then
        die "experimental EC handback unresolved ($(cat $ST/handback-failed)); keep the patched driver and its option; see SCOPE.md section 4"
    fi
}
hb_check

install -d -m0755 $ST
$PF inhibit "uninstall in progress" || die "cannot write the inhibit file"  # serialised, earlier reasons kept

if [[ -e /etc/systemd/system/prox-fan-boot.service ]]; then systemctl disable --now prox-fan-boot.service; fi  # it starts the curve
systemctl stop 'prox-fan-load@*.service'
for u in prox-fan-probe prox-fan-calibrate prox-fan; do
    if [[ -e /etc/systemd/system/$u.service ]]; then systemctl stop "$u.service"; fi
done
if [[ -e /etc/systemd/system/prox-fan.service ]]; then systemctl disable prox-fan.service; fi
$PF writers-quiet || die "an owner or load unit is still active, queued or has processes left"
hb_check  # an experiment stopped just now may have left it

loaded=none
if [[ -e /sys/module/dell_smm_hwmon/srcversion ]]; then loaded=$(cat /sys/module/dell_smm_hwmon/srcversion); fi
if [[ $loaded == none ]]; then
    $PF owner-ok \
        || die "manual control may be held and no driver is loaded; modprobe dell_smm_hwmon fan_control=2, then re-run"
else
    $PF restore || die "restore did not verify release and full speed; driver and tools left in place"
fi

if systemctl is-active --quiet prox-fan-guard.service; then
    if [[ $ABNORMAL == no ]]; then
        $PF guard-disarm || die "guard-disarm failed; after an emergency see SCOPE.md section 4 (--abnormal-guard)"
    else  # its stop hook runs `abort`: full speed, everything killed, verified
        rc=0
        systemctl stop prox-fan-guard.service || rc=$?
        echo "uninstall: guard stopped through its abort hook (systemctl rc $rc)"
        $PF writers-quiet || die "an owner or load unit appeared during the guard stop"
        $PF restore || die "restore after the guard stop did not verify release and full speed"
    fi
fi
guard=$(systemctl show -p ActiveState --value prox-fan-guard.service)
[[ "$guard" == inactive || "$guard" == failed ]] || die "guard is $guard"

# The watcher is the last to go: it retires at rest, else its stop hook aborts.
if [[ -e /etc/systemd/system/prox-fan-watch.service ]]; then systemctl disable --now prox-fan-watch.service; fi
$PF writers-quiet || die "an owner or load unit appeared while the watcher ended"

hb_check
$PF owner-ok || die "ownership record not reconciled ($(cat $ST/manual-owner 2>/dev/null || echo unreadable))"
if [[ -n "$dkms_status" ]]; then
    stock=$(stock_location) || die "no verified stock module for rollback; patched driver left in place"
    echo "uninstall: rollback copy: $stock"
fi
rm -f /etc/modprobe.d/dell-smm-fanctl.conf
if [[ -n "$dkms_status" ]]; then
    dkms remove -m "$PKG" -v "$VER" --all
fi
if [[ $have_dkms == yes ]]; then
    dkms_status=$(dkms status -m "$PKG" -v "$VER")
    [[ -z "$dkms_status" ]] || die "dkms still lists: $dkms_status"
fi
stock=$(stock_location) || die "stock module not restored after DKMS removal"
[[ "$stock" == "in place "* ]] || die "stock module still $stock"
path=$(modinfo -n dell_smm_hwmon)
[[ "$path" == "/lib/modules/$KVER/kernel/drivers/hwmon/dell-smm-hwmon.ko"* ]] || die "dell_smm_hwmon resolves to $path"
stock_src=$(modinfo -F srcversion "$path")
[[ -n "$stock_src" ]] || die "no srcversion for $path"
if [[ "$KVER" == 7.0.14-33-pve ]]; then
    [[ "$stock_src" == "$STOCK_SRCVERSION" ]] || die "$path is $stock_src, not the stock $STOCK_SRCVERSION"
fi

if [[ "$loaded" != "$stock_src" ]]; then
    if [[ $loaded != none ]]; then modprobe -r dell_smm_hwmon; fi
    modprobe dell_smm_hwmon
fi
bound=no
for _ in $(seq 30); do
    if grep -qs '^dell_smm$' /sys/class/hwmon/hwmon*/name; then bound=yes; break; fi
    sleep 1
done
[[ $bound == yes ]] || die "stock dell_smm_hwmon did not bind"
now_src=$(cat /sys/module/dell_smm_hwmon/srcversion)
[[ "$now_src" == "$stock_src" ]] || die "loaded module $now_src is not stock $stock_src"
$PF restore || die "stock driver bound but full speed not verified"

for u in $UNITS; do rm -f "/etc/systemd/system/$u"; done
systemctl daemon-reload
rm -rf "/usr/src/$PKG-$VER"
# the optional shell command, only if that file is this project's
if grep -qs '^"""fan: see what the fan is doing' /usr/local/sbin/fan; then rm -f /usr/local/sbin/fan; fi
rm -rf /usr/local/lib/prox-fan
rm -f $PF  # last
echo "removed; dell_smm_hwmon now $path ($stock_src); FanCtrlOvrd Enabled"
echo "left in place: packages dkms build-essential proxmox-headers-*, /etc/prox-fan.json, $ST"
