#!/bin/sh
# Run one knotlab scenario on the QNX target and record Unsnarl's evidence.
#   usage (on the target):  sh /tmp/unsnarl/run-scenario.sh <scenario> [seconds]
# Writes /tmp/unsnarl/evidence/<scenario>.ndjson  (snapshots + target verdicts)
#        /tmp/unsnarl/evidence/<scenario>.snap    (raw snapshot recording, for replay)
#        /tmp/unsnarl/evidence/<scenario>.lab.log (knotlab output, latency figures)
S=${1:?usage: run-scenario.sh <scenario> [seconds]}
T=${2:-20}
D=/tmp/unsnarl
cd $D || exit 1
mkdir -p evidence
export PATH=$D:$PATH
echo "== $S: running for $T s"
./knotlab $S > evidence/$S.lab.log 2>&1 &
LAB=$!
sleep 1
./unsnarl watch -j -i 100 -p knot- -r ranks.conf -n $((T * 10)) -o evidence/$S.snap > evidence/$S.ndjson
kill -INT $LAB 2>/dev/null
sleep 1
echo "== last report:"
./unsnarl replay evidence/$S.snap -r ranks.conf -t | tail -n 12
echo "== knotlab:"
cat evidence/$S.lab.log
