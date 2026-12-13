#!/bin/bash
# Run every knotlab scenario and a whole-system watch on QNX 8.0 aarch64le under
# QEMU (emulated Cortex-A57), with no disk and no network: the binaries travel
# inside the boot image, a FAT RAM disk provides /tmp, and the evidence comes
# back over the serial console.
#
#   needs: SDP 8.0 with the "BSP for QEMU virt" package (startup-qemu-virt),
#          qemu-system-aarch64, `make qnx ARCH=aarch64le` already run.
#   usage: scripts/arm/run-arm.sh            (from the repo root, SDP env sourced)
#   output: evidence/arm/*.ndjson, *.lab.log; then verify with host/unsnarl.py
set -e
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
B=$ROOT/build/qnx-aarch64le
W=${WORK:-/tmp/unsnarl-arm}
mkdir -p "$W" && cd "$W"
[ -f output/build/ifs.build ] || mkqnximage --noprompt --type=qemu --arch=aarch64le --cpu=4 --ram=1G \
    --ssh-ident=none --data-size=200 --sys-size=400 --graphics=no >/dev/null || true
test -f output/build/ifs.build || { echo "mkqnximage did not produce output/build/ifs.build"; exit 1; }
mkdir -p unsnarl
tr -d '\r' < "$ROOT/scripts/arm/startup.sh" > unsnarl/startup.sh
cp "$ROOT/lab/ranks.conf" unsnarl/
sed 's|^startup.sh=output/build/startup.sh|startup.sh=unsnarl/startup.sh|' output/build/ifs.build > unsnarl/ifs.build
{
  echo; echo "### Unsnarl aarch64 run"
  for f in unsnarl knotlab knot-ui knot-planner knot-fusion knot-lidar knot-logger knot-hog knot-cam; do
    echo "[perms=0755] $f=$B/$f"; done
  echo "ranks.conf=unsnarl/ranks.conf"
  printf '%s\n' sbin/devb-ram sbin/mkdosfs sbin/pipe bin/kill bin/ln \
    '[type=link] mkdir=toybox' '[type=link] head=toybox' '[type=link] tail=toybox' '[type=link] /bin/sh=/proc/boot/ksh'
} >> unsnarl/ifs.build
mkifs unsnarl/ifs.build unsnarl/ifs-unsnarl.bin
rm -f unsnarl/serial.log
qemu-system-aarch64 -machine virt-4.2 -cpu cortex-a57 -smp 4 -m 1G -nographic -monitor none \
  -kernel unsnarl/ifs-unsnarl.bin -serial file:unsnarl/serial.log -pidfile unsnarl/qemu.pid \
  -object rng-random,filename=/dev/urandom,id=rng0 -device virtio-rng-device,rng=rng0 </dev/null >/dev/null 2>&1 &
echo "booted; waiting for the run to finish (a few minutes)"
until grep -q UNSNARL_ARM_DONE unsnarl/serial.log 2>/dev/null; do sleep 10; done
kill "$(cat unsnarl/qemu.pid)"
python3 "$ROOT/scripts/arm/extract.py" unsnarl/serial.log "$ROOT/evidence/arm"
grep -a -e "CPU:AARCH64" -e "Processor[0-9]" unsnarl/serial.log | tr -d '\r' > "$ROOT/evidence/arm/target-info.txt"
for f in "$ROOT"/evidence/arm/*.ndjson; do echo "$(basename "$f"): $(python3 "$ROOT/host/unsnarl.py" verify "$f" | grep -o 'identical to target: [0-9/]*')"; done
