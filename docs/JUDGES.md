# For judges: claim → action → what you should see

Category: **Developer Tooling & Host Tools**. Unsnarl has a target-side analyser for QNX 8.0 and a host-side verifier and dashboard.

| # | Criterion / claim | Do this | You should see | Proof lives in |
|---|---|---|---|---|
| 1 | Runs on QNX 8.0 and uses QNX APIs | `make qnx && make deploy TARGET=root@<ip>`, then on the target `./unsnarl snap` | A pidin-style report with `source=procfs` and a real `capture=…us` | `src/capture_qnx.c`, `src/unsnarl.c`, demo video |
| 2 | Native QNX integration, not just POSIX | On the target: `./unsnarl watch -d -p knot- &` then `cat /dev/unsnarl` | The current report served by Unsnarl's resource manager | `src/unsnarl.c` (`resmgr_attach`, `io_read`) |
| 3 | Finds a real deadlock | `sh run-scenario.sh deadlock 20` | Verdict `DEADLOCK`: cycle `knot-planner/t1 → knot-logger/t1 → knot-logger/t2`, plus `knot-ui` `STUCK_BEHIND` | `evidence/deadlock.ndjson` |
| 4 | **Warns before the deadlock** | `python3 host/unsnarl.py stats evidence/deadlock.ndjson` | `warning lead  N s between the first latent-cycle warning and the deadlock` | `stats` output; the x86_64 run shows 7.06 s (warning at 0.58 s, deadlock at 7.64 s) |
| 5 | Finds priority inversion, and shows inheritance as the fix | `sh run-scenario.sh inversion 20`, then `sh run-scenario.sh inherit 20` | `INVERSION` then `OK`. In `*.lab.log`, the worst-case latency for the prio-40 client is far higher in `inversion` | `evidence/inversion.lab.log` vs `inherit.lab.log` |
| 6 | Finds a lost `MsgReply()` | `sh run-scenario.sh lostreply 15` | `LOST_REPLY` on `knot-fusion → knot-lidar` after 2 s, and `LONG_BLOCK` up the chain | `evidence/lostreply.ndjson` |
| 7 | Verdicts can be checked without trusting the target | `python3 host/unsnarl.py verify evidence/<scenario>.ndjson` | `recomputed on host and identical to target: N/N` | `host/unsnarl.py` (independent implementation) |
| 8 | Tampering is caught | `make test` | 4/4 tamper drills `caught: yes` | `cmd_selftest` |
| 8b | Usable as a CI gate | `python3 host/unsnarl.py check evidence/deadlock.ndjson --junit out.xml; echo $?` | `FAIL DEADLOCK … first at 7.64 s`, exit code 1 (0 clean, 2 bad evidence) | `cmd_check`; `make test` drills all three codes |
| 8c | Points at the line of code | `python3 host/unsnarl.py sites evidence/deadlock.ndjson --bin build/qnx-x86_64 -o d.sites.json` | `knot-logger +0x… server() knotlab.c:161`, the call that closes the deadlock | `call_site()` in `src/capture_qnx.c`; Threads tab on the site |
| 9 | Correct on edge cases | `make test` | 18/18 fixtures pass, including `idle_kernel`, `deferred` and `kernel_io` (three false alarms found on a real QNX system, kept as regressions), `noinherit`, `condvar`, `pool` (a free server thread prevents a deadlock but the latent cycle is still reported), `external`, `mutex_unknown` (`INCOMPLETE`, never `OK`) and `malformed` input | `tests/expected.json` |
| 9b | Catches waits too short to sample | `python3 host/unsnarl.py trace evidence/trace/flash.kev -p knot-` (SDP env sourced) | Sampler: 1000/1000 `OK`. Trace: `LATENT_CYCLE` at 0.95 s | `host/kevtrace.py`, site "Kernel trace" tab |
| 9c | Kernel trace, live | `ssh root@<ip> sh /tmp/unsnarl/trace-live.sh 1 \| python3 host/unsnarl.py tracelive -p knot- \| python3 host/unsnarl.py live` | Windows arrive about once a second; each untraced gap is printed | `scripts/trace-live.sh`, `cmd_tracelive` |
| 10 | Usable UI | `python3 host/unsnarl.py live --replay docs/samples/deadlock.ndjson` | Dashboard: verdict, hierarchy graph (a downward arrow is a violation), findings and timeline | `docs/img/*.png`, `docs/site/` |

## One-minute path with no QNX install

```sh
make test
python3 host/unsnarl.py stats docs/samples/deadlock.ndjson
open docs/samples/deadlock.html      # or any file in docs/samples/
```

## Not done / honest gaps

- Sampling can miss waits shorter than the interval. Kernel trace mode closes that for message passing only (the trace has no priorities or mutex owners); live trace leaves 70–220 ms gaps between windows.
- Both targets are virtual machines. The Arm one is emulated (QEMU `virt`), not a physical board. Arm call sites (via the link register) compile but have not been run.
- The fixtures are synthetic. Target captures are recorded with `scripts/run-scenario.sh`; any number taken from a QNX run is quoted from `evidence/` only.
- Mutex owner decoding is best-effort and reports `OWNER_UNKNOWN` when it cannot be read.
