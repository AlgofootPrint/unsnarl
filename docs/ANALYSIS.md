# The Unsnarl analysis model

Two implementations follow this document: `src/analyse.c` (runs on the QNX target) and `host/unsnarl.py` (runs anywhere). They share no code. `make test` checks that they agree on every record, and `unsnarl.py verify` re-derives a target log's verdicts from its raw thread tables.

## Input: one snapshot

For each thread: `pid`, `tid`, process `name`, current `prio`, base `rprio`, `state`, and the blocked-on fields from `procfs_status.blocked`:

| state | blocked-on | waits on |
|---|---|---|
| `SEND`, `REPLY` | `connect.pid`, `connect.chid` | the server **process** `on_pid` |
| `MUTEX` | `sync.sync`, plus owner tid read from the `sync_t` | the owner **thread**, if readable |
| `JOIN` | `join.tid` | that thread |
| `RECEIVE` | `channel.chid` | nothing: the thread is free to take work |
| anything else | none | not analysable as a wait (`CONDVAR`, `SEM`, `NANOSLEEP`, ...) |

A thread is **waiting** if its state is `SEND`, `REPLY`, `MUTEX` or `JOIN`.

`targets(t)`:
- `SEND`/`REPLY`: every thread of process `on_pid` that is in the snapshot (in snapshot order);
- `MUTEX`/`JOIN`: the single owner thread, if `on_tid > 0` and that thread is in the snapshot;
- otherwise empty.

## Deadlock

`D` is the greatest set such that every `t` in `D` is waiting, `targets(t)` is non-empty, and `targets(t)` is a subset of `D`. It is computed by starting from all waiting threads with targets and repeatedly removing any thread that has a target outside the set.

Consequences, all deliberate:
- **OR-model.** A client of a server process with *one* thread outside `D` (for example in `RECEIVE`, running or sleeping) is not deadlocked.
- **Unknown means free.** A target outside the snapshot (another node, a filtered process, `procnto`), or a mutex owner that cannot be read, removes the waiter from `D`. Unsnarl never reports a deadlock it cannot prove.

Findings: one `DEADLOCK` per strongly connected component of `D` (restricted to edges inside `D`) that has two or more threads or a self-edge. The chain is sorted by `(pid, tid)`. Every other member of `D` gets `STUCK_BEHIND`.

## Per-waiter checks (waiting threads not in `D`, in snapshot order)

1. `MUTEX` with no readable owner: `OWNER_UNKNOWN` (info). Skip the remaining checks for this thread.
2. **Blame path.** Breadth-first search from the waiter over `targets`, visiting neighbours in snapshot order. The root is the first non-waiting, non-`RECEIVE` thread reached (busy work). If none is reached, the root is the first `RECEIVE` thread reached (idle server). The path is truncated to 16 hops.
3. **Inversion.** If the path has 2 or more entries, the root's `prio` is below the waiter's `prio`, and the root is `READY` or `RUNNING`: `INVERSION` (critical), with chain = path. The waiter's priority was not inherited by the work it waits on (for example a `_NTO_CHF_FIXED_PRIORITY` channel, or a mutex without priority inheritance).
4. **Duration.** The time the thread has been continuously waiting with the same `(state, on_pid, on_tid)` across snapshots. If it is at or above the threshold (default 2000 ms): `LOST_REPLY` if the state is `REPLY` and every thread of the server process is in `RECEIVE`, otherwise `LONG_BLOCK`. The chain is `[waiter, (on_pid, on_tid if MUTEX/JOIN else 0)]`.

## Across snapshots

**Send edges.** Every `SEND`/`REPLY` wait adds a process-level edge `pid → on_pid` (self-sends excluded), with names captured when the edge is first seen.

- `LATENT_CYCLE` (warning): one per strongly connected component of size 2 or more in the accumulated edge set. The chain is the pids, sorted. Two sends that never happened at the same moment still form a cycle. The QNX send-hierarchy guidance exists to rule this out, because the collision that turns it into a deadlock is only a matter of timing.
- `RANK_VIOLATION` (warning): for each edge where both process names have a declared rank and `rank(to) <= rank(from)`.

## Verdict

`DEADLOCK` > `INVERSION` > `RISK` (any of `LOST_REPLY`, `LATENT_CYCLE`, `RANK_VIOLATION`, `LONG_BLOCK`) > `INCOMPLETE` (`OWNER_UNKNOWN` only) > `OK`.

`unsnarl replay` exits 3 for `DEADLOCK`/`INVERSION`, 1 for `RISK`/`INCOMPLETE` and 0 for `OK`, so a recorded run can gate CI.

## What `verify` compares

For each record: verdict, waiting count, deadlocked count, and the multiset of findings by `(kind, severity, chain, dur_ms, waiter prio, root prio)`. The human-readable `detail` text is not compared.
