<p align="center"><img src="docs/img/mark.svg" width="96" alt=""></p>

# Unsnarl

**A live wait-for graph for QNX 8.0 message passing. It finds deadlocks, lost replies and priority inversions, and it warns about send cycles before they lock up.**

QNX's own architecture guide gives one rule for avoiding IPC deadlock: *never have two threads send to each other; arrange them in a hierarchy and only send up the tree.* Nothing on a running system checks that rule. A rule break is also invisible until two sends collide at the wrong moment. That can happen hours into a test run, or in the field.

Unsnarl reads every thread's kernel blocking state through QNX procfs (the same interface `pidin` uses) and builds the wait-for graph. It then answers three questions continuously:

1. **Is anything stuck for good?** It finds deadlock cycles and the threads stuck behind them. These are proven stuck, not guessed.
2. **Is anything about to be?** It tracks a *latent cycle*: process A has been seen waiting on B, and B on A, even though never at the same moment. That breaks the send hierarchy, and Unsnarl reports it before the deadlock happens.
3. **Is anything waiting on the wrong priority?** A high-priority client waiting on a server that runs at low priority and is being preempted means priority was not inherited.

![Deadlock report: the planner/logger cycle drawn as a red ring](docs/img/deadlock-report.png)
<sub>Report rendered from the `deadlock` fixture (synthetic snapshots, see "What is verified where").</sub>

## What it detects

| Finding | Meaning | Severity |
|---|---|---|
| `DEADLOCK` | Threads in a cycle whose every target is also blocked. None can ever run. | critical |
| `STUCK_BEHIND` | Blocked on a deadlocked set without being in the cycle. | critical |
| `INVERSION` | A waiter outranks the busy thread at the end of its blame chain. | critical |
| `LOST_REPLY` | REPLY-blocked on a server whose threads have all gone back to RECEIVE. The server received the message and never called `MsgReply()`. | warning |
| `LATENT_CYCLE` | The send graph accumulated over time contains a cycle (send-hierarchy violation). Sends made by `procnto` itself are left out: it calls file systems to load programs while they call it for memory, by design. | warning |
| `RANK_VIOLATION` | A send goes down or sideways in a declared hierarchy (`lab/ranks.conf`). | warning |
| `NO_INHERIT` | A client was seen calling a server on a `_NTO_CHF_FIXED_PRIORITY` channel while outranking it. The kernel will not lift the server, so any mid-priority load can starve the client. Read from the channel's flags (`DCMD_PROC_CHANNELS`) and remembered once seen, so it does not depend on catching the starvation in a sample. | warning |
| `LONG_BLOCK` | Blocked on the same target for longer than a threshold (`-l`, default 2 s). REPLY waits on a channel created with `_NTO_CHF_UNBLOCK` (resource managers that hold requests on purpose, like a console read) are exempt. With `-c ms`, CONDVAR and SEM waits longer than that are reported too (off by default: idle worker pools wait on condvars forever). | warning |
| `OWNER_UNKNOWN` | A mutex wait whose owner could not be read. The verdict becomes `INCOMPLETE`, never `OK`. | info |

The model is in [docs/ANALYSIS.md](docs/ANALYSIS.md). In short, the deadlocked set is the greatest fixed point of "waiting, and every target is also in the set". A server process with even one free thread breaks the cycle (OR-model), and a wait on a process outside the snapshot counts as free. So Unsnarl can miss a deadlock it cannot see, but it never reports one it cannot prove.

## Quick verify (no QNX needed, about 1 minute)

```sh
make test                                              # build the portable analyser, run 18 fixtures + 4 tamper drills
python3 host/unsnarl.py verify docs/samples/deadlock.ndjson   # recompute every verdict independently
python3 host/unsnarl.py live --replay docs/samples/deadlock.ndjson   # open http://127.0.0.1:8765
```

`make test` runs the C analyser (`src/analyse.c`) and a **second, independent implementation** in Python (`host/unsnarl.py`, standard library only, no shared code) on every fixture. It checks that they agree record by record and that each verdict matches `tests/expected.json`. It then forges, deletes or edits evidence and checks that `verify` rejects each one. Expected output:

```
18/18 fixtures pass
tamper drill                 caught
  verdict forged to OK       yes
  one finding deleted        yes
  thread table edited        yes
  record truncated           yes
```

## Build and run on QNX 8.0

Windows users: see [docs/SETUP-WSL.md](docs/SETUP-WSL.md) for running the QEMU target under WSL2.

**Target configuration:** QNX SDP 8.0 (QNX Everywhere, non-commercial licence), `qcc` with the `gcc_ntox86_64` variant, target x86_64 QEMU image built with `mkqnximage`. An `aarch64le` build (for example a Raspberry Pi 4 running the QNX 8.0 quick-start image) uses the same commands with `ARCH=aarch64le`.

```sh
# host: Linux or Windows (WSL/Git Bash) with SDP 8.0 installed
source ~/qnx800/qnxsdp-env.sh
make qnx                         # -> build/qnx-x86_64/{unsnarl, knotlab, knot-*}

# boot a QEMU target (once)
mkdir -p ~/qnxvm && cd ~/qnxvm && mkqnximage --type=qemu --arch=x86_64 --clean --run
# note the IP it prints, then back in the repo:
make deploy TARGET=root@<target-ip>
```

On the target (`ssh root@<target-ip>`):

```sh
cd /tmp/unsnarl
./unsnarl snap                                   # one-shot report for the whole system
./knotlab deadlock &                             # start a failure scenario
./unsnarl watch -p knot- -r ranks.conf -d &      # continuous analysis + /dev/unsnarl
cat /dev/unsnarl                                 # the current report, from any shell
sh run-scenario.sh latent 20                     # record evidence for one scenario
```

Live dashboard on the host, fed straight from the target:

```sh
ssh root@<target-ip> /tmp/unsnarl/unsnarl watch -j -i 100 -p knot- -r /tmp/unsnarl/ranks.conf \
  | python3 host/unsnarl.py live              # http://127.0.0.1:8765
sh scripts/collect.sh root@<target-ip>        # pull evidence, re-verify, render reports
```

### Failure lab (`knotlab`)

One binary, many roles, all talking raw QNX IPC (`ChannelCreate`, `ConnectAttach`, `MsgSend`, `MsgReceive`, `MsgReply`). The theme is a robot perception pipeline, `ui → planner → fusion → lidar`, plus a `logger`:

| Scenario | What happens | Expected verdict |
|---|---|---|
| `healthy` | sends go up the hierarchy | `OK` |
| `latent` | logger also queries planner from a second thread: a send cycle that has not locked up | `RISK` (`LATENT_CYCLE`, `RANK_VIOLATION`) |
| `deadlock` | same, plus a log-rotation handler that calls planner while planner waits on logger | `DEADLOCK` at the 40th logged request (about 10 s), after the latent warning |
| `inversion` | prio-40 client, server on a `_NTO_CHF_FIXED_PRIORITY` channel at prio 10, prio-25 CPU hog | `NO_INHERIT` from the first call, `INVERSION` whenever a sample catches the starvation |
| `inherit` | same load on a default channel: the kernel inherits priority | `OK` (contrast case) |
| `lostreply` | lidar drops request #6 without `MsgReply()` | `RISK` (`LOST_REPLY` + `LONG_BLOCK`s) |
| `mutex` | two threads take two mutexes in opposite order | `DEADLOCK` (or `INCOMPLETE` if the owner is unreadable) |
| `flash` | `latent`'s send cycle with no work anywhere, so every wait lasts microseconds | `OK` to the sampler; `LATENT_CYCLE` in kernel trace mode |

`knotlab` prints measured round-trip latency for each client every 5 s. Running `inversion` and then `inherit` gives a direct measurement of what priority inheritance buys.

## Where QNX is used (for reviewers)

| File | QNX-specific code |
|---|---|
| `src/capture_qnx.c` | `/proc/<pid>/ctl` + `devctl(DCMD_PROC_TIDSTATUS)` per thread; `devctl(DCMD_PROC_CHANNELS)` for each server channel's flags; `procfs_status.blocked.{connect,channel,join,sync}`; mutex owner read from `/proc/<pid>/as` (`sync_t.__owner`); `/proc/<pid>/exefile`; capture cost timed with `ClockCycles()` / `SYSPAGE_ENTRY(qtime)->cycles_per_sec` |
| `src/unsnarl.c` | sampling driven by a kernel timer delivering pulses (`ChannelCreate`, `ConnectAttach`, `SIGEV_PULSE_INIT`, `timer_create`, `MsgReceivePulse`); `/dev/unsnarl` resource manager (`resmgr_attach`, `iofunc_*`, `dispatch_*`, `MsgReply`); `PTHREAD_PRIO_INHERIT` report lock |
| `lab/knotlab.c` | Neutrino message passing, `_NTO_CHF_FIXED_PRIORITY`, `ThreadCtl(_NTO_TCTL_RUNMASK)` per-CPU hog, `ClockCycles()` busy work, `_syspage_ptr->num_cpu` |
| `Makefile` | `qcc -Vgcc_ntox86_64` / `-Vgcc_ntoaarch64le` cross build, `deploy` to a target |

## What is verified where

Being exact about this matters more than sounding complete.

| Claim | Status |
|---|---|
| Analysis model is correct on the 12 modelled scenarios, and the C and Python implementations agree | **Verified** by `make test` (any Linux/macOS, and CI) |
| `verify` rejects forged, deleted, edited and truncated evidence | **Verified** by the tamper drills in `make test` |
| Builds for QNX 8.0 with `qcc` (SDP 8.0, gcc 12.2.0) for `gcc_ntox86_64` and `gcc_ntoaarch64le` with `-Wall -Wextra -Werror` | **Verified** with `make qnx` and `make qnx ARCH=aarch64le` |
| Reports and dashboard render at 1440 px and 390 px | **Verified** from headless-browser screenshots (`docs/img/`) |
| Fixtures in `tests/fixtures/` and `docs/samples/` | **Synthetic.** Hand-modelled thread tables labelled `source=fixture`, not target captures |
| Live capture, `/dev/unsnarl`, `knotlab` behaviour on QNX 8.0 | **Captured on target:** see `evidence/` once recorded with `run-scenario.sh` (frames are labelled `source=procfs` and carry real `capture_us`) |
| Lab scenarios on QNX 8.0 x86_64 (QEMU/KVM, 8 vCPU), 20 ms sampling, 1000 snapshots each | **Measured:** `healthy` and `inherit` 1000/1000 `OK`; `mutex` 1000/1000 `DEADLOCK`; `deadlock` raised `LATENT_CYCLE` at 0.6 s and `DEADLOCK` at 7.6 s; `inversion` raised `NO_INHERIT` in 1000/1000 snapshots and `INVERSION` in 137, and the UI's round trip was 116.6 ms against 20.2 ms with inheritance |
| Call sites on QNX 8.0 x86_64, same runs | **Measured:** every blocked thread in the seven lab runs resolved to a source line; in `deadlock` the three threads in the cycle wait at `knotlab.c:161` (the logger's log-rotation call), `:182` and `:158`. Recording them raised the median capture from about 2.3 ms to 3.6 ms per 7-thread snapshot |
| Call sites on aarch64le | **Built, not yet run:** the aarch64 path reads the link register through `DCMD_PROC_GETGREG`; it compiles with `-Werror` but has no recording yet |
| Same scenarios on QNX 8.0 **aarch64le** (QEMU `virt`, 4 emulated Cortex-A57), `scripts/arm/run-arm.sh` | **Measured:** same verdicts: `healthy`/`inherit` `OK`, `mutex` `DEADLOCK`, `deadlock` warned at 0.7 s and locked at 7.8 s, `inversion` `NO_INHERIT` 1000/1000 and `INVERSION` in 110 (UI 200.5 ms against 20.3 ms); `/dev/unsnarl` served a report |
| Unscoped watch of the whole QNX 8.0 x86_64 image, 60 s, under SSH copies and disk writes | **Measured:** 598 `OK` and 2 `INCOMPLETE` (a system mutex whose owner could not be read). Before three fixes the same system gave 594 false-alarm snapshots out of 600: procnto's prio-0 idle threads blamed for inversions, resource-manager reads timed as lost replies, and procnto's own program loading counted as a send cycle |
| Unscoped watch of the whole aarch64le system, 30 s | **Measured:** 300/300 `OK` |
| Deadlock planted among all system processes (about 269 threads) | **Measured:** `LATENT_CYCLE` at 3.2 s, `DEADLOCK` at 11.8 s; every finding pointed at lab processes. A later watch also found the planted processes still deadlocked after the run, because the cleanup had not killed them |
| All of the above | **Re-verified:** 15500/15500 snapshots re-derived identically by the host implementation. The evidence is in `docs/site/data/` and CI re-checks it |

## Where in the code

A thread blocked in `MsgSend()` or a mutex lock sits in a libc kernel-call stub. The stub is a leaf function, so the first return address on the thread's stack (on Arm, the link register) leads back to the code that made the call. Unsnarl reads it from `/proc/<pid>/as`, keeps it only if it lands in the process's own executable (from `DCMD_PROC_MAPINFO` and `DCMD_PROC_MAPDEBUG`), and records it as a file offset. On the host, `addr2line` turns it into a function and line, as long as you build with `-g` (the Makefile does):

```sh
python3 host/unsnarl.py sites evidence/deadlock.ndjson --bin build/qnx-x86_64 -o evidence/deadlock.sites.json
python3 host/unsnarl.py report evidence/deadlock.ndjson --sites evidence/deadlock.sites.json -o deadlock.html
```

```
  knot-logger    +0x3850  server() knotlab.c:161  <-  call() knotlab.c:134
  knot-planner   +0x3711  server() knotlab.c:158  <-  call() knotlab.c:134
```

The findings list and the thread table then say where each stuck thread is waiting. If no stack word points into the binary, the site is left empty rather than guessed.

Limits: only the process's own executable is resolved, not shared libraries, so a wait inside a library shows the program's call into that library. For `SEND` and `REPLY` the first stack word is the return address from the kernel-call stub. For mutex, condvar and join waits libc adds frames, so Unsnarl takes the first word (of 32) that points into the program, which can be a stale address left on the stack. On aarch64 the link register is read first; that path compiles but has not been run on Arm yet.

## Pass or fail a test run

`check` turns a recording, or a live stream, into an exit code for CI: 0 when clean, 1 when a finding at or above `--fail-on` (default `warning`) appeared, and 2 when the evidence does not re-verify. Every snapshot is re-derived on the host first, so a forged report cannot pass.

```sh
python3 host/unsnarl.py check evidence/deadlock.ndjson --junit unsnarl.xml
ssh root@<target-ip> /tmp/unsnarl/unsnarl watch -j -i 20 -p knot- -r /tmp/unsnarl/ranks.conf -n 1500 \
  | python3 host/unsnarl.py check - --stop          # stops the run at the first failing finding
```

```
unsnarl check: deadlock.ndjson, 1000 snapshots, 1000/1000 re-verified on the host
  FAIL  DEADLOCK        critical first at 7.64 s (snapshot 383): 3 threads wait on each other in a cycle; none can ever run
                                 knot-logger/t1 -> knot-logger/t2 -> knot-planner/t1
  FAIL  LATENT_CYCLE    warning  first at 0.58 s (snapshot 30): send cycle observed: knot-logger <-> knot-planner (violates the send hierarchy)
result: FAIL (fail on warning and above)
```

`make test` checks all three exit codes. Measured live on the x86_64 target: with `knotlab deadlock` running, `watch -j -i 20 … -n 1500 | check - --fail-on critical --stop` stopped at the deadlock 8.36 s in (snapshot 419, all 419 re-verified) and exited 1.

## Kernel trace mode: what sampling cannot see

Sampling only sees a thread that is still blocked when the snapshot is taken. A send cycle whose waits last microseconds is invisible to it, and it is exactly the kind that ships and deadlocks months later under a different load. QNX's instrumented kernel (`procnto-smp-instr`, the default on the quick-start image) can log every thread state change and message instead:

```sh
# on the target, as root: run a scenario under the sampler and a 5 s kernel trace at once
sh /tmp/unsnarl/trace-scenario.sh flash 20 5
# on the host (SDP env sourced for traceprinter): rebuild exact snapshots, then judge them twice
python3 host/unsnarl.py trace evidence/flash.kev -p knot- -r lab/ranks.conf     # writes flash.snap
./build/host/unsnarl replay evidence/flash.snap -r lab/ranks.conf > flash.trace.ndjson
python3 host/unsnarl.py verify flash.trace.ndjson
```

`host/kevtrace.py` replays `THREAD`, `COMM :SND_MESSAGE` and process-name events in time order (they arrive in per-CPU buffers) and writes one snapshot per send/reply transition in the sampler's own format. The C and Python analysers then judge them independently, exactly as for sampled captures. It also prints every send edge with its wait count, durations and how many of those waits a sampler of a given period would be expected to catch.

Measured on QNX 8.0 x86_64 with the `flash` scenario (the latent send cycle with no work anywhere):

| Input | Result |
|---|---|
| 20 ms sampler, 20 s, 1000 snapshots | `OK` in all 1000: the cycle was never observed |
| Kernel trace, 5 s of the same run | `LATENT_CYCLE` (logger ↔ planner) 0.95 s into the trace. Cycle waits lasted 3–256 µs; over those 5 s a 20 ms sampler would expect to catch 0.05 logger→planner waits and 0.02 planner→logger waits, and it needs both. C and Python agreed on 196/196 rebuilt snapshots |
| Same comparison on `latent` (waits of 15–90 ms) | Both find the cycle; the trace at 0.58 s |

### Live

The trace can also be judged while it runs. `scripts/trace-live.sh` (copied by `make deploy`) records back-to-back windows with `tracelogger` and streams each one as it closes; `tracelive` decodes it, rebuilds snapshots and feeds them to the C analyser, whose output goes to the dashboard or to `check`:

```sh
ssh root@<target-ip> sh /tmp/unsnarl/trace-live.sh 1 \
  | python3 host/unsnarl.py tracelive -p knot- -r lab/ranks.conf | python3 host/unsnarl.py live
```

`tracelogger` writes a file that `traceprinter` can read only once it is complete, so the dashboard runs about one window behind, and restarting the logger leaves short untraced gaps. `tracelive` prints each gap and forgets thread states across it rather than carrying over a state it did not see. Measured on the x86_64 QEMU target with `flash` and 1 s windows: 7 windows, gaps of 70–220 ms, 91.7% of 7.5 s traced, `LATENT_CYCLE` 0.53 s in, 284/284 snapshots re-verified (`check` on the stream). Before splitting `replay()` into a reusable rebuilder, its output on the recorded 5 s trace was saved; after the change it is byte-identical.

The kernel trace carries no thread priorities and no mutex owners, so trace mode judges message passing only: `INVERSION`, `NO_INHERIT` and mutex deadlocks stay with the sampler. A small hand-written trace (`tests/fixtures/trace-mini.txt`, events out of order across CPUs) is part of `make test`.

## Captured runs (site)

`docs/site/index.html` lists every recorded run for both targets; each opens the dashboard on the real snapshots. Rebuild it with `python3 scripts/build_site.py --import-evidence` after recording with `scripts/run-scenario.sh` (x86_64) and `scripts/arm/run-arm.sh` (aarch64le).

## Limitations

- **Sampling.** A wait shorter than the sampling interval (20 ms in the scripts) can be missed, so a clean sampled report does not prove the absence of short send cycles. Kernel trace mode removes that limit for message passing, for as long as the trace runs (traces are large: about 1.5 MB per second on the test image).
- **OR-model for servers.** Any free thread in a server process is assumed able to serve the request. A server that dedicates threads to channels can deadlock in ways Unsnarl under-reports, never over-reports.
- **Mutex owners** are read best-effort from the waiter's address space. An owner that cannot be read becomes `OWNER_UNKNOWN` / `INCOMPLETE`, never a guess. Condvars and semaphores have no owner and are not analysed for cycles.
- **Deferred replies.** Servers that hold requests on purpose are recognised by the `_NTO_CHF_UNBLOCK` flag on their channel and are not timed. The price: a genuinely lost reply inside such a resource manager is not reported either.
- **Condvars and semaphores** have no owner, so a stuck one cannot be blamed on anyone. `-c ms` reports how long a thread has waited and nothing more.
- **Needs root**, like `pidin`. Reading another process's thread states, channels and mutex words goes through `/proc/<pid>/ctl` and `/proc/<pid>/as`, which QNX only opens to root (or a process granted the matching procmgr abilities). This is the OS protecting other processes and is not worked around.
- **Arm was emulated, not real hardware.** The aarch64le run used QEMU's `virt` board with emulated Cortex-A57 cores (no disk or network driver, so the binaries ride in the boot image and the evidence leaves over the serial console). It has not been run on a physical Arm board.
- **Whole-system run.** On the QNX 8.0 QEMU quickstart image (34 processes, about 255 threads, 61 channels) a 60 s unscoped watch under SSH copies and disk writes gave 600/600 `OK` frames, and a deadlock planted among those threads was still found in the same run (see below). That is one image, not a field study.

## Layout

```
src/         analyser (portable C11) + QNX collector + CLI/resource manager
lab/         knotlab failure scenarios (QNX) and the declared send hierarchy
host/        independent Python implementation, verifier, report + live dashboard
tests/       fixture generator, fixtures, expected verdicts
scripts/     run-scenario.sh (target), collect.sh (host)
docs/        ANALYSIS.md, JUDGES.md, sample logs and rendered reports
```

MIT licensed. See [LICENSE](LICENSE).
