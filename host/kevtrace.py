"""Unsnarl trace mode: rebuild exact thread tables from a QNX kernel trace.

Sampling sees a thread only if it is still blocked when a snapshot is taken,
so waits shorter than the interval are invisible. The instrumented kernel
(procnto-smp-instr) logs every state change instead. This module reads a
`traceprinter` dump of a `tracelogger` capture and replays it:

  THREAD :TH<STATE> pid tid            -> that thread's state
  COMM   :SND_MESSAGE rcvid pid:<srv>  -> the server the sender is now blocked on
  PROCESS:PROCCREATE_NAME / PROCTHREAD_NAME -> names

It writes one snapshot (the same text format the sampler records) at every
instant a send or reply wait starts or ends, so the C analyser and the Python
analyser judge the trace independently and must agree, exactly as they do for
sampled captures.

What the kernel trace does not carry, and trace mode therefore does not judge:
thread priorities (no INVERSION / NO_INHERIT; the sampler covers those) and
mutex owners (mutex waits are recorded as OTHER, not as MUTEX).
"""
import os
import re
import shutil
import subprocess

STATE = {
    "THSEND": "SEND", "THREPLY": "REPLY", "THRECEIVE": "RECEIVE", "THREADY": "READY",
    "THRUNNING": "RUNNING", "THCONDVAR": "CONDVAR", "THSEM": "SEM", "THNANOSLEEP": "NANOSLEEP",
    "THINTR": "INTR", "THSIGWAITINFO": "SIGWAIT", "THSIGSUSPEND": "SIGWAIT", "THSTOPPED": "STOPPED",
    # no owner in the trace: kept out of the wait-for graph rather than guessed
    "THMUTEX": "OTHER", "THMUON_MUTEX": "OTHER", "THJOIN": "OTHER", "THWAITCTX": "OTHER",
    "THNET_SEND": "OTHER", "THNET_REPLY": "OTHER", "THSEND_NOTIFY": "OTHER", "THWAITTHREAD": "OTHER",
    "THWAITPAGE": "OTHER", "THSTACK": "OTHER",
}
GONE = {"THDEAD", "THDESTROY"}
EV = re.compile(r"^t:0x([0-9a-fA-F]+) CPU:(\d+) (\w+)\s*:(\S+)\s*(.*)$")
KV = re.compile(r"(\w+):(\S+)")


def to_text(path):
    """Accept a .kev (decoded with the SDP's traceprinter) or a traceprinter dump."""
    if not path.endswith(".kev"):
        return open(path, encoding="utf-8", errors="replace")
    tp = shutil.which("traceprinter")
    if not tp:
        raise SystemExit("trace: %s is a raw .kev; source the QNX SDP env (traceprinter) or pass its text dump" % path)
    out = subprocess.run([tp, "-f", path], capture_output=True, text=True, errors="replace").stdout
    return out.splitlines(True)


def parse(lines):
    """-> (cycles_per_sec, events sorted by time, names {pid: name}, thread names)."""
    cps, events, names, cont = None, [], {}, None
    seq = 0
    for raw in lines:
        line = raw.rstrip("\n")
        if "TRACE_CYCLES_PER_SEC::" in line:
            cps = int(line.split("::")[1])
            continue
        m = EV.match(line)
        if m:
            t, cpu, cls, ev, rest = int(m.group(1), 16), int(m.group(2)), m.group(3), m.group(4), m.group(5)
            cont = None
            if cls == "PROCESS" and ev in ("PROCCREATE_NAME", "PROCTHREAD_NAME"):
                cont = {"ev": ev}
                continue
            events.append((t, seq, cpu, cls, ev.split("/")[0], dict(KV.findall(rest))))
            seq += 1
            continue
        if cont is not None:
            s = line.strip()
            if ":" in s:
                k, v = s.split(":", 1)
                cont[k] = v
                if k == "name" and cont["ev"] == "PROCCREATE_NAME" and "pid" in cont:
                    names[int(cont["pid"])] = os.path.basename(v.strip())
                elif k == "name" and "pid" in cont and int(cont["pid"]) not in names and cont["pid"] == "1":
                    names[1] = "procnto-smp-instr"
    if not cps:
        raise SystemExit("trace: no TRACE_CYCLES_PER_SEC in header; is this traceprinter output?")
    events.sort(key=lambda e: (e[0], e[1]))
    return cps, events, names


class Rebuilder:
    """The trace state machine: feed it time-ordered events, get thread tables back.

    One instance can be fed several trace windows in a row (live mode). Between
    windows, call gap(): thread states are forgotten, because a wait that started
    or ended in the gap was not seen, and a stale state could invent a cycle.
    Process names and the time origin carry over."""

    def __init__(self, prefix=None):
        self.prefix, self.names, self.t0, self.cps = prefix, {}, None, None
        self.waits = []
        self.end_ns = 0
        self.gap()

    def gap(self):
        self.th = {}            # (pid, tid) -> [state, on_pid]
        self.last_snd = {}      # cpu -> server pid of the most recent SND_MESSAGE on that CPU
        for key, (st, srv, s0) in getattr(self, "open_wait", {}).items():
            self.waits.append((key[0], key[1], srv, st, s0, None))
        self.open_wait = {}     # (pid, tid) -> (state, server, start_ns)

    def keep(self, pid):
        return self.prefix is None or self.names.get(pid, "").startswith(self.prefix)

    def table(self):
        rows = []
        for (pid, tid), (st, on) in sorted(self.th.items()):
            if not self.keep(pid):
                continue
            nm = self.names.get(pid, "pid-%d" % pid)
            rows.append({"pid": pid, "tid": tid, "name": nm, "prio": 0, "rprio": 0, "state": st,
                         "on_pid": on if st in ("SEND", "REPLY") else 0, "on_tid": 0, "on_chid": 0})
        return rows

    def feed(self, cps, events, names):
        """events: sorted (t, seq, cpu, cls, ev, kv). Returns [(ts_ns, threads)]."""
        self.names.update(names)
        if self.cps is None:
            self.cps = cps
        if self.t0 is None and events:
            self.t0 = events[0][0]
        th, last_snd, open_wait, waits, frames = self.th, self.last_snd, self.open_wait, self.waits, []
        pending_ts = None
        for t, _, cpu, cls, ev, kv in events:
            ts = (t - self.t0) * 1000000000 // self.cps
            if pending_ts is not None and ts != pending_ts:
                frames.append((pending_ts, self.table()))
                pending_ts = None
            if cls == "COMM" and ev == "SND_MESSAGE":
                last_snd[cpu] = int(kv.get("pid", "0"))
                continue
            if cls != "THREAD" or "pid" not in kv or "tid" not in kv:
                continue
            key = (int(kv["pid"]), int(kv["tid"]))
            if ev in GONE:
                st = None
            elif ev in STATE:
                st = STATE[ev]
            elif ev == "THCREATE":
                th.setdefault(key, ["READY", 0])
                continue
            else:
                continue
            before = th.get(key, [None, 0])
            on = last_snd.get(cpu, 0) if st in ("SEND", "REPLY") else 0
            if st in ("SEND", "REPLY") and before[0] in ("SEND", "REPLY"):
                on = before[1] or on          # SEND -> REPLY keeps the same server
            was_wait = before[0] in ("SEND", "REPLY")
            is_wait = st in ("SEND", "REPLY")
            if st is None:
                th.pop(key, None)
            else:
                th[key] = [st, on]
            if was_wait and (not is_wait or before[1] != on):
                s0 = open_wait.pop(key, None)
                if s0:
                    waits.append((key[0], key[1], s0[1], s0[0], s0[2], ts))
            if is_wait and (not was_wait or before[1] != on):
                open_wait[key] = (st, on, ts)
            if (was_wait or is_wait) and self.keep(key[0]):
                pending_ts = ts
        if pending_ts is not None:
            frames.append((pending_ts, self.table()))
        if events:
            self.end_ns = (events[-1][0] - self.t0) * 1000000000 // self.cps
        return frames


def replay(lines, prefix=None):
    """Yield (ts_ns, threads) at every instant a SEND/REPLY wait starts or ends,
    plus the per-wait intervals [(pid, tid, server_pid, state, start_ns, end_ns)]."""
    cps, events, names = parse(lines)
    rb = Rebuilder(prefix)
    frames = rb.feed(cps, events, names)
    rb.gap()                                  # closes the waits still open at the end
    return frames, rb.waits, rb.names, rb.end_ns


def write_snap(frames, path, label):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# unsnarl trace replay: %s\n# rebuilt from a QNX kernel trace (tracelogger); one snapshot per IPC transition\n" % label)
        for ts, rows in frames:
            f.write("@snap ts_ns=%d source=trace capture_us=0\n" % ts)
            for r in rows:
                f.write("T pid={pid} tid={tid} name={name} prio={prio} rprio={rprio} state={state} "
                        "on_pid={on_pid} on_tid={on_tid} on_chid={on_chid}\n".format(**r))


def wait_table(waits, names, interval_ms, prefix=None, end_ns=0):
    """Per send edge: how many waits, how long, and how many a sampler would have missed.
    A wait of length d is caught by a sampler of period P with probability min(1, d/P)."""
    edges = {}
    for pid, tid, srv, st, s, e in waits:
        if prefix and not names.get(pid, "").startswith(prefix):
            continue
        d = (e if e is not None else end_ns) - s
        edges.setdefault((pid, srv), []).append(d)
    p_ns = interval_ms * 1000000
    rows = []
    for (pid, srv), ds in edges.items():
        ds.sort()
        expect_seen = sum(min(1.0, d / p_ns) for d in ds)
        rows.append({"from": names.get(pid, "pid-%d" % pid), "to": names.get(srv, "pid-%d" % srv),
                     "waits": len(ds), "min_us": ds[0] // 1000, "median_us": ds[len(ds) // 2] // 1000,
                     "max_us": ds[-1] // 1000, "shorter_than_interval": sum(1 for d in ds if d < p_ns),
                     "expected_sampled": round(expect_seen, 2)})
    rows.sort(key=lambda r: (-r["waits"], r["from"], r["to"]))
    return rows
