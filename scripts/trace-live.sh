#!/bin/sh
# Stream the QNX kernel trace to the host in back-to-back windows, for live trace mode.
#   on the host:  ssh root@<target-ip> sh /tmp/unsnarl/trace-live.sh [window-seconds] \
#                   | python3 host/unsnarl.py tracelive -p knot- | python3 host/unsnarl.py live
# Needs root and the instrumented kernel (procnto-smp-instr, the default on the quick-start
# image). tracelogger writes a file the decoder can only read once it is complete, so each
# window is sent when it closes; the short restart between windows (about 70 ms on the
# x86_64 QEMU target) is not traced, and the host reports every such gap.
W=${1:-2}
D=${TMPDIR:-/tmp}/unsnarl-trace.$$
mkdir -p "$D" || exit 1
trap 'rm -rf "$D"' EXIT
trap 'exit 0' INT TERM HUP PIPE
i=0 sender=
while :; do
  tracelogger -n 0 -s "$W" -f "$D/w$i.kev" > /dev/null 2>&1 \
    || { echo "trace-live: tracelogger failed (run as root, on procnto-smp-instr, one tracelogger at a time)" >&2; exit 1; }
  if [ -n "$sender" ]; then wait "$sender" || exit 0; fi   # previous window sent; stop if the host has gone
  ( printf 'UNSNARL-KEV %d %d\n' "$i" "$(wc -c < "$D/w$i.kev" | tr -d ' ')" && cat "$D/w$i.kev"; s=$?; rm -f "$D/w$i.kev"; exit $s ) &
  sender=$!
  i=$((i + 1))
done
