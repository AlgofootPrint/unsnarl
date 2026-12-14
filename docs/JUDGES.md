# For judges: claim → action → what you should see

Category: **Developer Tooling & Host Tools**. Unsnarl has a target-side analyser for QNX 8.0 and a host-side verifier and dashboard.

| # | Criterion / claim | Do this | You should see | Proof lives in |
|---|---|---|---|---|
| 1 | Runs on QNX 8.0 and uses QNX APIs | `make qnx && make deploy TARGET=root@<ip>`, then on the target `./unsnarl snap` | A pidin-style report with `source=procfs` and a real `capture=…us` | `src/capture_qnx.c`, `src/unsnarl.c`, demo video |
| 2 | Native QNX integration, not just POSIX | On the target: `./unsnarl watch -d -p knot- &` then `cat /dev/unsnarl` | The current report served by Unsnarl's resource manager | `src/unsnarl.c` (`resmgr_attach`, `io_read`) |
| 3 | Finds a real deadlock | `sh run-scenario.sh deadlock 20` | Verdict `DEADLOCK`: cycle `knot-planner/t1 → knot-logger/t1 → knot-logger/t2`, plus `knot-ui` `STUCK_BEHIND` | `evidence/deadlock.ndjson` |
| 4 | **Warns before the deadlock** | `python3 host/unsnarl.py stats evidence/deadlock.ndjson` | `warning lead  N s between the first latent-cycle warning and the deadlock` | `stats` output; fixture shows 8.80 s |
| 5 | Finds priority inversion, and shows inheritance as the fix | `sh run-scenario.sh inversion 20`, then `sh run-scenario.sh inherit 20` | `INVERSION` then `OK`. In `*.lab.log`, the worst-case latency for the prio-40 client is far higher in `inversion` | `evidence/inversion.lab.log` vs `inherit.lab.log` |
| 6 | Finds a lost `MsgReply()` | `sh run-scenario.sh lostreply 15` | `LOST_REPLY` on `knot-fusion → knot-lidar` after 2 s, and `LONG_BLOCK` up the chain | `evidence/lostreply.ndjson` |
| 7 | Verdicts can be checked without trusting the target | `python3 host/unsnarl.py verify evidence/<scenario>.ndjson` | `recomputed on host and identical to target: N/N` | `host/unsnarl.py` (independent implementation) |
| 8 | Tampering is caught | `make test` | 4/4 tamper drills `caught: yes` | `cmd_selftest` |
| 9 | Correct on edge cases | `make test` | 18/18 fixtures pass, including `idle_kernel`, `deferred` and `kernel_io` (three false alarms found on a real QNX system, kept as regressions), `noinherit`, `condvar`, `pool` (a free server thread prevents a deadlock but the latent cycle is still reported), `external`, `mutex_unknown` (`INCOMPLETE`, never `OK`) and `malformed` input | `tests/expected.json` |
| 10 | Usable UI | `python3 host/unsnarl.py live --replay docs/samples/deadlock.ndjson` | Dashboard: verdict, hierarchy graph (a downward arrow is a violation), findings and timeline | `docs/img/*.png` |

## One-minute path with no QNX install

```sh
make test
python3 host/unsnarl.py stats docs/samples/deadlock.ndjson
open docs/samples/deadlock.html      # or any file in docs/samples/
```

## Not done / honest gaps

- Sampling-based: waits shorter than the interval can be missed (see README, Limitations). Kernel-trace input is the planned fix.
- The fixtures are synthetic. Target captures are recorded with `scripts/run-scenario.sh`; any number taken from a QNX run is quoted from `evidence/` only.
- Mutex owner decoding is best-effort and reports `OWNER_UNKNOWN` when it cannot be read.
