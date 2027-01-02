#!/usr/bin/env bash
#
# Build Visualised for Linux on an OLD base (Ubuntu 22.04, glibc 2.35), so the result runs on older systems as
# well as new ones: Ubuntu 22.04+, Debian 12+, Mint 21+. (A program built on a new system only runs on new ones;
# tools/build-local.sh, run straight on this PC, makes one that needs this PC's glibc or newer.)
#
#   tools/build-old-base.sh            build in the 22.04 machine, check, install over ~/.local/opt/vml
#   tools/build-old-base.sh --no-install
#
# The 22.04 machine is a No-Stick library VHD (~/.no-stick/vhds/ubuntu-2204-build.img): an ordinary Ubuntu 22.04
# install with a user "steve", ssh switched on for this PC's key and sudo without a password. It is run with no
# window; this starts it if it is not running and leaves it running. Only this PC can reach it (port 2204).
# Shut it down (sudo poweroff inside, or close it) before opening it in a window from No-Stick.
# The same build script and smoke tests run inside it, with Python 3.12 from the deadsnakes PPA.
set -euo pipefail
cd "$(dirname "$0")/.."
INSTALL=1; [ "${1:-}" = "--no-install" ] && INSTALL=0
VHD="$HOME/.no-stick/vhds/ubuntu-2204-build.img"
KEEP="$HOME/.local/share/vml-build-2204"
OUT="$HOME/.cache/vml-build-2204"
FLOOR=35                                   # the newest glibc the result may ask for: 2.35
S=(-p 2204 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5 -o BatchMode=yes)
vm() { ssh "${S[@]}" steve@127.0.0.1 "$@"; }
VERSION=$(grep -m1 '__version__' vml/__init__.py | cut -d'"' -f2)
START=$(date +%s)
echo "==> Visualised $VERSION: Linux build on the old base (Ubuntu 22.04)"

mkdir -p "$KEEP"
[ -f "$VHD" ] || { echo "The build machine's disk is missing: $VHD"; exit 1; }
running=0
for p in $(pgrep -x qemu-system-x86 || true); do grep -qF "$VHD" "/proc/$p/cmdline" 2>/dev/null && running=1; done
if [ $running -eq 0 ]; then
    echo "==> Starting the 22.04 machine"
    half=$(( $(nproc) / 2 )); [ "$half" -ge 2 ] || half=2
    nohup setsid qemu-system-x86_64 -enable-kvm -cpu host -m 12288 -smp "$half" -name 'ubuntu-2204-build (No-Stick)' \
        -drive "file=$VHD,format=raw,if=virtio" \
        -nic user,hostfwd=tcp:127.0.0.1:2204-:22 -display none </dev/null >"$KEEP/vm.log" 2>&1 &
fi
for i in $(seq 1 60); do vm true 2>/dev/null && break; sleep 2; [ "$i" -lt 60 ] || { echo "The 22.04 machine did not answer."; exit 1; }; done
if ! vm 'test -x /usr/bin/python3.12'; then
    echo "==> First time in this machine: installing the build tools (a few minutes)"
    scp -q -P 2204 "${S[@]:2}" tools/build-old-base-setup.sh steve@127.0.0.1:build-setup.sh
    vm 'bash build-setup.sh' | grep -E '^E:|SETUP-DONE|newly installed' || { echo "Setting up the 22.04 machine failed."; exit 1; }
fi

echo "==> Sending the source"
rsync -a --delete -e "ssh ${S[*]}" --exclude .git --exclude __pycache__ --exclude '*.apk.tmp' ./ steve@127.0.0.1:vml-src/
echo "==> Building inside it"
vm 'cd vml-src && VML_BUILD_PYTHON=python3.12 tools/build-local.sh --no-install'
mkdir -p "$OUT" "$KEEP"
rsync -a -e "ssh ${S[*]}" --include 'vml-linux-x86_64.tar.gz' --include '*.deb' --include '*.AppImage' --exclude '*' \
    steve@127.0.0.1:.cache/vml-build/ "$OUT/"

echo "==> Checking what it asks of the system"
T=$(mktemp -d); tar xzf "$OUT/vml-linux-x86_64.tar.gz" -C "$T"
# (objdump complains about the few files that are not programs; that is not a failure)
worst=$( { find "$T" -type f \( -name '*.so*' -o -name vml \) -exec objdump -T {} + 2>/dev/null || true; } | grep -o 'GLIBC_2\.[0-9]*' | cut -d. -f2 | sort -n | tail -1)
rm -rf "$T"
echo "    newest glibc asked for: 2.$worst"
[ "${worst:-99}" -le $FLOOR ] || { echo "FAILED: the build asks for glibc 2.$worst, newer than 2.$FLOOR"; exit 1; }

if [ $INSTALL -eq 1 ]; then
    echo "==> Installing over ~/.local/opt/vml"
    rm -rf "$HOME/.local/opt/vml" && mkdir -p "$HOME/.local/opt/vml"
    tar xzf "$OUT/vml-linux-x86_64.tar.gz" -C "$HOME/.local/opt/vml" --strip-components=1
    mkdir -p "$HOME/.local/bin" && ln -sf "$HOME/.local/opt/vml/vml" "$HOME/.local/bin/vml"
fi
echo "==> Visualised $VERSION (old base) built in $(( ($(date +%s) - START) / 60 ))m $(( ($(date +%s) - START) % 60 ))s: $OUT/vml-linux-x86_64.tar.gz"
