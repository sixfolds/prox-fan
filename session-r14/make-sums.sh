#!/bin/bash
# The reviewed manifest of the package that goes to prox: every file it consists of. Run after any change to one of them.
set -eu -o pipefail
cd "$(dirname "$0")/.."
PARTS="bin boot systemd dkms tests session-r11 session-r14 install.sh uninstall.sh SHA256SUMS"
out=session-r14/SHA256SUMS
git ls-files -z --cached --others --exclude-standard -- $PARTS | grep -zv __pycache__ | LC_ALL=C sort -z | grep -zvxF -e "$out" -e "$out.new" | xargs -0 sha256sum | tr -d '\r' | sed 's/ \*/  /' > $out.new
mv $out.new $out
echo "$out: $(wc -l < $out) files"
