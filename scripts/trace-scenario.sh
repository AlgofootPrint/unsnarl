#!/bin/sh
# Run one knotlab scenario under both of Unsnarl's inputs at once, on the target:
#   the 20 ms procfs sampler for T seconds, and a kernel trace (tracelogger,
#   needs the instrumented procnto-smp-instr) for K seconds in the middle of it.
#   usage (on the target, as root):  sh /tmp/unsnarl/trace-scenario.sh <scenario> [T] [K]
# Writes evidence/<scenario>.sampled.{snap,ndjson} and evidence/<scenario>.kev;
# on the host: python3 host/unsnarl.py trace evidence/<scenario>.kev -p knot-
S=${1:?usage: trace-scenario.sh <scenario> [seconds] [trace-seconds]}
T=${2:-20}
K=${3:-5}
D=/tmp/unsnarl
cd $D || exit 1
mkdir -p evidence
rm -f evidence/$S.kev
./knotlab $S > evidence/$S.trace.lab.log 2>&1 &
LAB=$!
sleep 1
./unsnarl watch -j -i 20 -p knot- -r ranks.conf -n $((T * 50)) -o evidence/$S.sampled.snap > evidence/$S.sampled.ndjson &
W=$!
sleep $(((T - K) / 2))
tracelogger -n 0 -s $K -f evidence/$S.kev > evidence/$S.tracelogger.log 2>&1
wait $W
kill -INT $LAB 2>/dev/null
sleep 1
chmod 644 evidence/$S.*
echo "== $S: sampler"
./unsnarl replay evidence/$S.sampled.snap -r ranks.conf -t | tail -n 6
ls -la evidence/$S.kev
