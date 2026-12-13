#!/bin/sh
# Pull evidence from the target, re-verify it on the host and render reports.
#   usage (on the host):  sh scripts/collect.sh root@<target-ip>
set -e
T=${1:?usage: collect.sh root@<target-ip>}
mkdir -p evidence
scp "$T:/tmp/unsnarl/evidence/*" evidence/
for f in evidence/*.ndjson; do
  n=$(basename "$f" .ndjson)
  python3 host/unsnarl.py verify "$f"
  python3 host/unsnarl.py stats "$f" > "evidence/$n.stats.txt"
  python3 host/unsnarl.py report "$f" -o "evidence/$n.html" --label "QNX 8.0 target: $n"
done
