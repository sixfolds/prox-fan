#!/bin/bash
# prox-fan install, run as root on prox from this folder. Stages the controller and its units first (so the
# recovery helper exists before any driver change), then the DKMS driver. It writes no module option, reloads
# no module and starts nothing: SCOPE.md T3 onward do that. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")"
PKG=dell-smm-hwmon-fanctl
VER=7.0.14.1
KVER=$(uname -r)
STOCK_SRCVERSION=8458A40D2AFB98EBD7A8045  # stock dell_smm_hwmon of 7.0.14-33-pve, read on prox 2026-12-23
UNITS="prox-fan.service prox-fan-probe.service prox-fan-calibrate.service prox-fan-guard.service prox-fan-load@.service prox-fan-watch.service prox-fan-boot.service"
die() { echo "install: $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run as root"
model=$(cat /sys/class/dmi/id/product_name)
[[ "$model" == "OptiPlex Micro Plus 7010" ]] || die "not prox's model ($model)"
[[ "$KVER" == 7.0.14-33-pve ]] || die "kernel $KVER is not the 7.0.14-33-pve this was prepared for"
sb=$(mokutil --sb-state 2>&1) || true
[[ "$sb" == *"SecureBoot disabled"* ]] || die "Secure Boot state '$sb': an unsigned module would not load"

# Quiescent: no prox-fan unit in any running state, no prox-fan process.
active=$(systemctl list-units --all --no-legend --plain --state=active,activating,deactivating,reloading 'prox-fan*')
[[ -z "$active" ]] || die "prox-fan units running: $active"
rc=0
pgrep -f /usr/local/sbin/prox-fan >/dev/null || rc=$?
case $rc in 0) die "a prox-fan process is running";; 1) ;; *) die "pgrep failed ($rc)";; esac

sha256sum --quiet -c SHA256SUMS || die "build inputs differ from SHA256SUMS"
initrd=$(lsinitramfs "/boot/initrd.img-$KVER")
[[ "$initrd" != *dell-smm-hwmon* ]] || die "initramfs contains dell-smm-hwmon; not handled"

# Stock identity, before anything changes.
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
stock=$(stock_location) || die "no verified stock dell-smm-hwmon ($STOCK_SRCVERSION) for rollback"
registered=""
if command -v dkms >/dev/null; then registered=$(dkms status -m "$PKG" -v "$VER"); fi
[[ "$stock" != archived* || -n "$registered" ]] || die "stock module archived by DKMS but $PKG $VER not registered: not handled"

# Session state left by an earlier run: shown, never removed (SCOPE.md T1 reviews it).
for f in /var/lib/prox-fan/inhibit /var/lib/prox-fan/manual-owner /var/lib/prox-fan/handback-failed /run/prox-fan/resume-auth; do
    if [[ -e "$f" ]]; then echo "install: existing $f: $(cat "$f")"; fi
done

apt-get install -y --no-install-recommends dkms build-essential "proxmox-headers-$KVER" proxmox-default-headers
[[ -d "/lib/modules/$KVER/build" ]] || die "headers for $KVER missing after apt"

# Recovery helper and units first.
install -m0755 bin/prox-fan /usr/local/sbin/prox-fan
if [[ -e /usr/local/sbin/fan ]] && ! grep -qs '^"""fan: see what the fan is doing' /usr/local/sbin/fan; then
    die "/usr/local/sbin/fan exists and is not this project's"
fi
install -m0755 bin/fan /usr/local/sbin/fan
# The permanent watcher's own copy, apart from the helper it calls. Its units are installed, not enabled.
for f in bin/prox-fan session-r11/r11.py session-r11/fixtures/T2b-rapl-pre-write.json session-r11/fixtures/T9-1b2.txt session-r14/protect.py; do
    install -D -m0644 "$f" "/usr/local/lib/prox-fan/$f"
done
for u in $UNITS; do install -m0644 "systemd/$u" /etc/systemd/system/; done
install -d -m0755 /var/lib/prox-fan
[[ -e /etc/prox-fan.json ]] || echo '{}' > /etc/prox-fan.json
systemctl daemon-reload
# Verify the installed units with their real executables, before any driver change.
vdir=$(mktemp -d)
cp systemd/prox-fan-load@.service "$vdir/prox-fan-load@4.service"
systemd-analyze verify --man=no /etc/systemd/system/prox-fan.service /etc/systemd/system/prox-fan-probe.service \
    /etc/systemd/system/prox-fan-calibrate.service /etc/systemd/system/prox-fan-guard.service \
    /etc/systemd/system/prox-fan-watch.service /etc/systemd/system/prox-fan-boot.service \
    "$vdir/prox-fan-load@4.service" || die "systemd-analyze verify failed"
rm -rf "$vdir"

SRC=/usr/src/$PKG-$VER
registered=$(dkms status -m "$PKG" -v "$VER")
if [[ -n "$registered" ]]; then  # registered: must be identical, and is left untouched
    for f in dell-smm-hwmon.c Makefile dkms.conf; do
        cmp -s "dkms/$f" "$SRC/$f" || die "$SRC/$f missing or different; bump VER instead of overwriting"
    done
else  # not registered: any folder is an interrupted copy; replaced whole from a verified staging copy
    stage=$(mktemp -d "/usr/src/.$PKG-$VER.XXXXXX")
    install -m0644 dkms/dell-smm-hwmon.c dkms/Makefile dkms/dkms.conf "$stage/"
    for f in dell-smm-hwmon.c Makefile dkms.conf; do cmp -s "dkms/$f" "$stage/$f" || die "staging copy of $f differs"; done
    chmod 0755 "$stage"
    rm -rf "$SRC"
    mv "$stage" "$SRC"
fi
expected="$PKG/$VER, $KVER, x86_64: installed"
status=$(dkms status -m "$PKG" -v "$VER" -k "$KVER")
if [[ "$status" != "$expected"* ]]; then
    if [[ -z "$registered" ]]; then dkms add -m "$PKG" -v "$VER"; fi
    if [[ "$status" != *": built" ]]; then dkms build -m "$PKG" -v "$VER" -k "$KVER"; fi
    dkms install -m "$PKG" -v "$VER" -k "$KVER"
    status=$(dkms status -m "$PKG" -v "$VER" -k "$KVER")
fi
[[ "$status" == "$expected" || "$status" == "$expected (Original modules exist)" ]] || die "dkms status: $status"

# An install interrupted between DKMS's link and its depmod leaves a stale or missing index entry.
if ! path=$(modinfo -k "$KVER" -n dell_smm_hwmon) || [[ "$path" != /lib/modules/$KVER/updates/dkms/* ]]; then
    depmod "$KVER"
    path=$(modinfo -k "$KVER" -n dell_smm_hwmon) || die "dell_smm_hwmon unresolved after depmod"
fi
[[ "$path" == /lib/modules/$KVER/updates/dkms/* ]] || die "dell_smm_hwmon resolves to $path"
vermagic=$(modinfo -k "$KVER" -F vermagic "$path")
[[ "$vermagic" == "$KVER "* ]] || die "vermagic '$vermagic' is not $KVER"
params=$(modinfo -k "$KVER" -p "$path")
[[ "$params" == *fan_control:* ]] || die "built module lacks fan_control"
srcversion=$(modinfo -k "$KVER" -F srcversion "$path")
[[ -n "$srcversion" && "$srcversion" != "$STOCK_SRCVERSION" ]] || die "installed srcversion '$srcversion' is empty or stock"
built=""
for f in /var/lib/dkms/$PKG/$VER/$KVER/x86_64/module/dell-smm-hwmon.ko*; do
    if [[ -e "$f" ]]; then built=$f; break; fi
done
[[ -n "$built" ]] || die "built module not found under /var/lib/dkms"
built_src=$(modinfo -F srcversion "$built")
[[ "$built_src" == "$srcversion" ]] || die "installed module $srcversion is not the built $built_src"

# Rollback copy after install: DKMS 3.2 normally moves the stock module into its archive.
stock_after=$(stock_location) || die "no verified stock module for rollback after DKMS install"
initrd=$(lsinitramfs "/boot/initrd.img-$KVER")
[[ "$initrd" != *dell-smm-hwmon* ]] || die "initramfs now contains dell-smm-hwmon; not handled"

echo "installed $PKG $VER at $path (srcversion $srcversion, vermagic $vermagic)"
echo "stock module $STOCK_SRCVERSION: $stock_after"
echo "no module option written, module not reloaded, nothing enabled or started"
