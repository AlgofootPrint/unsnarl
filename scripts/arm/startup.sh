#!/bin/sh
# Unsnarl on QNX 8.0 aarch64le: self-contained boot run (no disk, no network).
slogger2
waitfor /dev/slog
devc-serpl011 -e -F 0x9000000,33
waitfor /dev/ser1
exec > /dev/ser1 2>&1
pipe
echo "=====INFO"
echo "arch: aarch64le (see pidin info)"
pidin info
echo "---> RAM disk for /tmp"
devb-ram ram capacity=262144 blk cache=2m
sleep 2

mkdosfs /dev/hd0; echo "mkdosfs rc=$?"
mount -t dos /dev/hd0 /ram; echo "mount dos rc=$?"
echo probe > /ram/probe.txt && echo "RAM_WRITABLE"
ln -sP /ram /tmp; echo "ln rc=$?"
cd /tmp || exit 1
mkdir ev; echo "mkdir rc=$?"
for S in healthy latent deadlock inversion inherit lostreply mutex; do
  echo "---> scenario $S"
  rm -rf /tmp/knotlab
  /proc/boot/knotlab $S > ev/$S.lab.log 2>&1 &
  LAB=$!
  sleep 1
  /proc/boot/unsnarl watch -j -i 20 -p knot- -r /proc/boot/ranks.conf -n 1000 -o ev/$S.snap > ev/$S.ndjson
  kill -INT $LAB
  sleep 2
done
echo "---> whole system"
/proc/boot/unsnarl watch -j -i 100 -n 300 -o ev/system.snap > ev/system.ndjson
echo "---> /dev/unsnarl check"
/proc/boot/unsnarl watch -d -i 200 -n 15 > /dev/null 2>&1 &
sleep 2
cat /dev/unsnarl | head -3
sleep 2
for f in ev/*.ndjson ev/*.lab.log; do
  echo "=====BEGIN $f"
  cat $f
  echo "=====END $f"
done
echo "UNSNARL_ARM_DONE"
