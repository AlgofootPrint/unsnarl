#!/usr/bin/env python3
"""Unsnarl host tool - independent re-implementation and viewer.

Commands
  analyse FILE.snap [-r ranks] [-l ms]   analyse recorded snapshots (NDJSON out)
  verify  LOG.ndjson                      recompute every verdict the QNX target
                                          emitted and diff it against the target's
  report  LOG.ndjson -o report.html       self-contained HTML evidence report
  live    [--port 8765] [--replay LOG]      live dashboard fed by `unsnarl watch -j` on stdin
                                          (or a recorded log, paced; its source label is kept)
  stats   LOG.ndjson                      measured results: lead time, capture cost, verdict counts
  selftest --bin build/host/unsnarl       C analyser vs this implementation on every fixture

This file deliberately shares no code with src/analyse.c. It is a second,
independent implementation of the model in docs/ANALYSIS.md, so a verdict
produced on the target can be checked by someone who does not trust the target.
Standard library only.
"""
import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WAITING = {"SEND", "REPLY", "MUTEX", "JOIN"}
SYNC = {"CONDVAR", "SEM"}            # waits with no single owner: timed, never in the graph
CHF_FIXED_PRIORITY = 0x0001          # _NTO_CHF_FIXED_PRIORITY: receivers do not inherit
PROCNTO_PID = 1                      # the kernel + process manager
CHF_UNBLOCK = 0x0002                 # _NTO_CHF_UNBLOCK: server is built to hold requests
STATES = ["UNKNOWN", "RUNNING", "READY", "RECEIVE", "SEND", "REPLY", "MUTEX", "JOIN",
          "CONDVAR", "SEM", "NANOSLEEP", "SIGWAIT", "INTR", "STOPPED", "OTHER"]
MAX_CHAIN = 16


# ----------------------------------------------------------------- parsing
_num = re.compile(r"\s*([+-]?)(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)")


def c_strtol(s, default=0):
    """strtol(s, NULL, 0) semantics, so the host reads fixtures exactly like the C tool."""
    if s is None:
        return default
    m = _num.match(s)
    if not m:
        return 0
    sign, body = m.groups()
    v = int(body, 16) if body[:2].lower() == "0x" else int(body, 8) if body.startswith("0") and len(body) > 1 else int(body)
    return -v if sign == "-" else v


def _kv(line):
    out = {}
    for tok in line.split()[1:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            out.setdefault(k, v)
    return out


def read_snapshots(path):
    snaps, cur = [], None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.lstrip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("@snap"):
                kv = _kv(line)
                cur = {"ts_ns": c_strtol(kv.get("ts_ms"), 0) * 1000000, "source": kv.get("source", "fixture"),
                       "capture_us": c_strtol(kv.get("capture_us"), 0), "threads": [], "channels": []}
                if "ts_ns" in kv:
                    cur["ts_ns"] = int(re.match(r"\d*", kv["ts_ns"]).group() or 0)
                snaps.append(cur)
                continue
            if cur is not None and len(line) > 1 and line[0] == "T" and line[1].isspace():
                kv = _kv(line)
                prio = c_strtol(kv.get("prio"), 0) & 0xFF
                st = kv.get("state")
                cur["threads"].append({
                    "pid": c_strtol(kv.get("pid")), "tid": c_strtol(kv.get("tid")),
                    "name": kv.get("name", "?")[:47], "prio": prio,
                    "rprio": (c_strtol(kv.get("rprio")) & 0xFF) if "rprio" in kv else prio,
                    "state": st if st in STATES else "UNKNOWN",
                    "on_pid": c_strtol(kv.get("on_pid")), "on_tid": c_strtol(kv.get("on_tid")),
                    "on_chid": c_strtol(kv.get("on_chid"))})
                site = c_strtol(kv.get("site"), 0) & 0xFFFFFFFF
                if site:
                    cur["threads"][-1]["site"] = site
            elif cur is not None and len(line) > 1 and line[0] == "C" and line[1].isspace():
                kv = _kv(line)
                cur["channels"].append({"pid": c_strtol(kv.get("pid")), "chid": c_strtol(kv.get("chid")),
                                        "flags": c_strtol(kv.get("flags")) & 0xFFFFFFFF})
    return snaps


def read_ranks(path):
    ranks = {}
    if not path:
        return ranks
    with open(path) as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2 and not parts[0].startswith("#"):
                try:
                    ranks.setdefault(parts[0][:47], int(parts[1]))
                except ValueError:
                    pass
    return ranks


# ----------------------------------------------------------------- analysis
class History:
    def __init__(self, long_block_ms=2000, ranks=None, sync_block_ms=0):
        self.long_block_ns = long_block_ms * 1000000
        self.sync_block_ns = max(0, sync_block_ms) * 1000000
        self.ranks = dict(ranks or {})
        self.pedges = []          # dicts in first-seen order
        self.blk = {}             # (pid,tid) -> (state,on_pid,on_tid,since)
        self.hz = []              # no-inheritance hazards, first-seen order

    def update(self, snap):
        th = snap["threads"]
        for t in th:
            if t["state"] not in ("SEND", "REPLY") or t["on_pid"] == t["pid"]:
                continue
            if t["pid"] == PROCNTO_PID:      # procnto's sends to servers are QNX's design
                continue
            e = next((e for e in self.pedges if e["from"] == t["pid"] and e["to"] == t["on_pid"]), None)
            if e is None:
                to_name = next((x["name"] for x in th if x["pid"] == t["on_pid"]), "pid-%d" % t["on_pid"])
                e = {"from": t["pid"], "to": t["on_pid"], "from_name": t["name"], "to_name": to_name,
                     "seen": 0, "first_ns": snap["ts_ns"], "last_ns": 0}
                self.pedges.append(e)
            e["last_ns"] = snap["ts_ns"]
            e["seen"] += 1
        chans = snap.get("channels", [])
        for t in th:
            if t["state"] not in ("SEND", "REPLY") or t["on_pid"] == t["pid"]:
                continue
            c = next((c for c in chans if c["pid"] == t["on_pid"] and c["chid"] == t["on_chid"]), None)
            if c is None or not (c["flags"] & CHF_FIXED_PRIORITY):
                continue
            srv = [x for x in th if x["pid"] == t["on_pid"]]
            if not srv:
                continue
            srv_prio = max(x["rprio"] for x in srv)
            if t["prio"] <= srv_prio:
                continue
            z = next((z for z in self.hz if z["srv_pid"] == t["on_pid"] and z["chid"] == t["on_chid"]), None)
            if z is None:
                if len(self.hz) >= 256:
                    continue
                z = {"srv_pid": t["on_pid"], "chid": t["on_chid"], "srv_prio": srv_prio, "srv_name": srv[0]["name"],
                     "cli_prio": -1, "cli_pid": 0, "cli_name": ""}
                self.hz.append(z)
            if t["prio"] > z["cli_prio"]:
                z.update(cli_prio=t["prio"], cli_pid=t["pid"], cli_name=t["name"])
        nb = {}
        for t in th:
            if t["state"] not in WAITING and t["state"] not in SYNC:
                continue
            key = (t["pid"], t["tid"])
            sig = (t["state"], t["on_pid"], t["on_tid"])
            old = self.blk.get(key)
            since = old[3] if old and old[:3] == sig else snap["ts_ns"]
            nb.setdefault(key, sig + (since,))
        self.blk = nb


def _targets(th):
    tg = []
    for t in th:
        if t["state"] in ("SEND", "REPLY"):
            tg.append([j for j, x in enumerate(th) if x["pid"] == t["on_pid"]])
        elif t["state"] in ("MUTEX", "JOIN") and t["on_tid"] > 0:
            j = next((j for j, x in enumerate(th) if x["pid"] == t["on_pid"] and x["tid"] == t["on_tid"]), None)
            tg.append([j] if j is not None else [])
        else:
            tg.append([])
    return tg


def _sccs(nodes, succ):
    """Kosaraju: returns list of components (each a list of nodes)."""
    order, seen = [], set()
    for n in nodes:
        if n in seen:
            continue
        stack = [(n, iter(succ(n)))]
        seen.add(n)
        while stack:
            v, it = stack[-1]
            for w in it:
                if w not in seen:
                    seen.add(w)
                    stack.append((w, iter(succ(w))))
                    break
            else:
                stack.pop()
                order.append(v)
    pred = {n: [] for n in nodes}
    for n in nodes:
        for w in succ(n):
            pred[w].append(n)
    comps, assigned = [], set()
    for n in reversed(order):
        if n in assigned:
            continue
        comp, todo = [], [n]
        assigned.add(n)
        while todo:
            v = todo.pop()
            comp.append(v)
            for w in pred[v]:
                if w not in assigned:
                    assigned.add(w)
                    todo.append(w)
        comps.append(comp)
    return comps


def _blame(th, tg, w):
    prev, seen, q = {w: None}, {w}, deque([w])
    root = idle = None
    while q:
        v = q.popleft()
        if v != w and th[v]["state"] not in WAITING:
            if th[v]["state"] != "RECEIVE":
                root = v
                break
            if idle is None:
                idle = v
            continue
        for x in tg[v]:
            if x not in seen:
                seen.add(x)
                prev[x] = v
                q.append(x)
    if root is None:
        root = idle
    if root is None:
        return []
    path, v = [], root
    while v is not None and len(path) < 64:
        path.append(v)
        v = prev[v]
    return list(reversed(path))[:MAX_CHAIN]


def analyse(snap, hist):
    hist.update(snap)
    th = snap["threads"]
    tg = _targets(th)
    n = len(th)
    findings = []

    def add(kind, sev, chain, dur_ms=0, wprio=0, rootprio=0, detail=""):
        findings.append({"kind": kind, "sev": sev, "chain": [list(c) for c in chain[:MAX_CHAIN]],
                         "dur_ms": dur_ms, "wprio": wprio, "rootprio": rootprio, "detail": detail})

    waiting = [t["state"] in WAITING for t in th]
    D = {i for i in range(n) if waiting[i] and tg[i]}
    changed = True
    while changed:
        changed = False
        for i in sorted(D):
            if any(x not in D for x in tg[i]):
                D.discard(i)
                changed = True

    in_cycle = set()
    if D:
        for comp in _sccs(sorted(D), lambda v: [x for x in tg[v] if x in D]):
            self_loop = any(v in tg[v] for v in comp)
            if len(comp) >= 2 or self_loop:
                in_cycle.update(comp)
                chain = sorted((th[v]["pid"], th[v]["tid"]) for v in comp)
                add("DEADLOCK", 3, chain, detail="%d threads wait on each other in a cycle; none can ever run" % len(comp))
        for i in range(n):
            if i in D and i not in in_cycle:
                add("STUCK_BEHIND", 3, [(th[i]["pid"], th[i]["tid"])], detail="%s blocked on a deadlocked set" % th[i]["name"])

    blame = {}
    for i, t in enumerate(th):
        if not waiting[i] or i in D:
            continue
        if t["state"] == "MUTEX" and t["on_tid"] <= 0:
            add("OWNER_UNKNOWN", 1, [(t["pid"], t["tid"])], detail="%s waits on a mutex whose owner could not be read" % t["name"])
            continue
        path = _blame(th, tg, i)
        blame[i] = path
        if len(path) >= 2:
            r = th[path[-1]]
            served = any(x["pid"] == r["pid"] and x["state"] in ("READY", "RUNNING") and x["prio"] >= t["prio"] for x in th)
            if r["prio"] > 0 and not served and r["prio"] < t["prio"] and r["state"] in ("READY", "RUNNING"):
                add("INVERSION", 3, [(th[v]["pid"], th[v]["tid"]) for v in path], wprio=t["prio"], rootprio=r["prio"],
                    detail="%s (prio %d) waits on %s running at prio %d: priority was not inherited" % (t["name"], t["prio"], r["name"], r["prio"]))
        b = hist.blk.get((t["pid"], t["tid"]))
        dur = snap["ts_ns"] - b[3] if b else 0
        cf = None
        if t["state"] == "REPLY":
            cf = next((c["flags"] for c in snap.get("channels", []) if c["pid"] == t["on_pid"] and c["chid"] == t["on_chid"]), None)
        held_by_design = cf is not None and bool(cf & CHF_UNBLOCK)
        if hist.long_block_ns and dur >= hist.long_block_ns and not held_by_design:
            lost = False
            if t["state"] == "REPLY":
                srv = [x for x in th if x["pid"] == t["on_pid"]]
                lost = bool(srv) and all(x["state"] == "RECEIVE" for x in srv)
            chain = [(t["pid"], t["tid"])]
            if t["on_pid"]:
                chain.append((t["on_pid"], t["on_tid"] if t["state"] in ("MUTEX", "JOIN") else 0))
            add("LOST_REPLY" if lost else "LONG_BLOCK", 2, chain, dur_ms=dur // 1000000,
                detail=("%s REPLY-blocked %d ms on pid %d whose threads are all back in RECEIVE: reply never sent"
                        % (t["name"], dur // 1000000, t["on_pid"])) if lost else
                       "%s %s-blocked for %d ms" % (t["name"], t["state"], dur // 1000000))

    if hist.sync_block_ns:
        for t in th:
            if t["state"] not in SYNC:
                continue
            b = hist.blk.get((t["pid"], t["tid"]))
            dur = snap["ts_ns"] - b[3] if b else 0
            if dur >= hist.sync_block_ns:
                add("LONG_BLOCK", 2, [(t["pid"], t["tid"])], dur_ms=dur // 1000000,
                    detail="%s %s-blocked for %d ms (no single owner to blame)" % (t["name"], t["state"], dur // 1000000))

    pids = []
    for e in hist.pedges:
        for p in (e["from"], e["to"]):
            if p not in pids:
                pids.append(p)
    succ = {p: [e["to"] for e in hist.pedges if e["from"] == p] for p in pids}

    def pname(pid):
        for e in hist.pedges:
            if e["from"] == pid:
                return e["from_name"]
            if e["to"] == pid:
                return e["to_name"]
        return "?"

    for comp in _sccs(pids, lambda p: succ[p]):
        if len(comp) < 2:
            continue
        comp = sorted(comp)[:MAX_CHAIN]
        add("LATENT_CYCLE", 2, [(p, 0) for p in comp],
            detail="send cycle observed: %s (violates the send hierarchy)" % " <-> ".join(pname(p) for p in comp))
    for e in hist.pedges:
        rf, rt = hist.ranks.get(e["from_name"]), hist.ranks.get(e["to_name"])
        if rf is None or rt is None or rt > rf:
            continue
        add("RANK_VIOLATION", 2, [(e["from"], 0), (e["to"], 0)],
            detail="%s (rank %d) sends to %s (rank %d): sends must go up" % (e["from_name"], rf, e["to_name"], rt))

    for z in hist.hz:
        add("NO_INHERIT", 2, [(z["cli_pid"], 0), (z["srv_pid"], 0)], wprio=z["cli_prio"], rootprio=z["srv_prio"],
            detail="%s (prio %d) calls %s on a fixed-priority channel: no inheritance, served at prio %d"
                   % (z["cli_name"][:32], z["cli_prio"], z["srv_name"][:32], z["srv_prio"]))

    kinds = {f["kind"] for f in findings}
    verdict = ("DEADLOCK" if "DEADLOCK" in kinds else "INVERSION" if "INVERSION" in kinds else
               "RISK" if kinds & {"LOST_REPLY", "LATENT_CYCLE", "RANK_VIOLATION", "LONG_BLOCK", "NO_INHERIT"} else
               "INCOMPLETE" if "OWNER_UNKNOWN" in kinds else "OK")
    report = {"verdict": verdict, "waiting": sum(waiting), "deadlocked": len(D), "findings": findings,
              "send_edges": [dict(e) for e in hist.pedges]}
    paths = {"%d/%d" % (th[i]["pid"], th[i]["tid"]): [[th[v]["pid"], th[v]["tid"]] for v in p]
             for i, p in blame.items()}
    return report, paths


def canon(report):
    """What must match between the target and the host: everything but prose."""
    fs = sorted((f["kind"], f["sev"], tuple(map(tuple, f["chain"])), f["dur_ms"], f["wprio"], f["rootprio"])
                for f in report["findings"])
    return (report["verdict"], report["waiting"], report["deadlocked"], tuple(fs))


# ----------------------------------------------------------------- commands
def cmd_analyse(a):
    hist = History(a.l, read_ranks(a.r), a.c)
    for s in read_snapshots(a.file):
        rep, _ = analyse(s, hist)
        print(json.dumps({"v": 1, "tool": "unsnarl-host", "ts_ns": s["ts_ns"], "source": s["source"],
                          "capture_us": s["capture_us"], "threads": s["threads"], "channels": s["channels"], "report": rep,
                          "config": {"long_block_ms": a.l, "sync_block_ms": a.c, "ranks": hist.ranks}}))


def load_ndjson(path_or_lines):
    if isinstance(path_or_lines, str):
        opener = gzip.open if path_or_lines.endswith(".gz") else open
        lines = opener(path_or_lines, "rt", encoding="utf-8")
    else:
        lines = path_or_lines
    out = []
    for i, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError as e:
            out.append({"_bad": "line %d: %s" % (i, e)})
    return out


def verify_records(recs):
    """Re-derive each record's report from its raw thread table; return per-record results."""
    hist, results = None, []
    for i, r in enumerate(recs):
        if "_bad" in r:
            results.append({"i": i, "ok": False, "why": "unparseable record (" + r["_bad"] + ")"})
            continue
        cfg = r.get("config", {})
        if hist is None:
            hist = History(cfg.get("long_block_ms", 2000), cfg.get("ranks", {}), cfg.get("sync_block_ms", 0))
        mine, _ = analyse({"ts_ns": r["ts_ns"], "threads": r["threads"], "channels": r.get("channels", [])}, hist)
        theirs = r.get("report", {})
        try:
            ok = canon(mine) == canon(theirs)
        except (KeyError, TypeError):
            ok = False
        results.append({"i": i, "ok": ok, "target": theirs.get("verdict"), "host": mine["verdict"],
                        "why": "" if ok else "host recomputation differs from target report"})
    return results


def cmd_verify(a):
    recs = load_ndjson(a.log)
    res = verify_records(recs)
    bad = [r for r in res if not r["ok"]]
    srcs = sorted({r.get("source", "?") for r in recs if "_bad" not in r})
    print("unsnarl verify: %d records (source: %s)" % (len(res), ", ".join(srcs) or "-"))
    print("  recomputed on host and identical to target: %d/%d" % (len(res) - len(bad), len(res)))
    for r in bad[:20]:
        print("  MISMATCH record %d: target=%s host=%s %s" % (r["i"], r.get("target"), r.get("host"), r["why"]))
    verdicts = {}
    for r in res:
        if r.get("host"):
            verdicts[r["host"]] = verdicts.get(r["host"], 0) + 1
    print("  verdicts: " + ", ".join("%s=%d" % kv for kv in sorted(verdicts.items())))
    return 0 if not bad and res else 1


def _viewer_html():
    with open(os.path.join(HERE, "viewer.html"), encoding="utf-8") as f:
        return f.read()


def _asset(name):
    with open(os.path.join(HERE, "assets", name), encoding="utf-8") as f:
        return f.read()


def build_payload(recs, label, every=1, target=None, sites=None):
    """Every record is re-verified; with every=N only every Nth frame is embedded
    (plus each frame whose verdict changes and the last one), to keep pages small."""
    res = verify_records(recs)
    hist = None
    frames, prev = [], None
    good = [(i, r, v) for i, (r, v) in enumerate(zip(recs, res)) if "_bad" not in r]
    for k, (i, r, v) in enumerate(good):
        if hist is None:
            cfg = r.get("config", {})
            hist = History(cfg.get("long_block_ms", 2000), cfg.get("ranks", {}), cfg.get("sync_block_ms", 0))
        _, paths = analyse({"ts_ns": r["ts_ns"], "threads": r["threads"], "channels": r.get("channels", [])}, hist)
        verdict = r["report"]["verdict"]
        keep = every <= 1 or k % every == 0 or verdict != prev or k == len(good) - 1
        prev = verdict
        if keep:
            threads = r["threads"]
            if sites:   # resolved call sites (see `sites`): shown next to each blocked thread
                threads = [dict(t, at=sites[t["name"]][str(t["site"])]) if t.get("site") and str(t["site"]) in sites.get(t["name"], {})
                           else t for t in threads]
            frames.append({"n": i + 1, "ts_ns": r["ts_ns"], "source": r.get("source"), "capture_us": r.get("capture_us", 0),
                           "threads": threads, "report": r["report"], "paths": paths, "verified": v["ok"],
                           "ranks": r.get("config", {}).get("ranks", {})})
    return {"label": label, "target": target, "frames": frames, "verified": sum(1 for v in res if v["ok"]),
            "total": len(res), "generated": time.strftime("%Y-%m-%d %H:%M:%S")}


def render(payload, live=False):
    html = _viewer_html()
    data = json.dumps(payload).replace("</", "<\\/")
    html = html.replace("/*__DATA__*/null", data).replace("/*__LIVE__*/false", "true" if live else "false")
    html = html.replace("<!--__MARK__-->", _asset("mark.svg"))
    return html


def cmd_report(a):
    recs = load_ndjson(a.log)
    sites = json.load(open(a.sites, encoding="utf-8")) if a.sites else None
    payload = build_payload(recs, a.label or os.path.basename(a.log), a.every, a.target, sites)
    with open(a.o, "w", encoding="utf-8", newline="\n") as f:
        f.write(render(payload))
    print("wrote %s (%d frames, %d/%d independently re-verified)" % (a.o, len(payload["frames"]), payload["verified"], payload["total"]))
    return 0


def cmd_live(a):
    recs = deque(maxlen=600)
    lock = threading.Lock()

    def feed():
        if not a.replay:
            yield from sys.stdin
            return
        last = None
        for line in open(a.replay, encoding="utf-8"):
            try:
                ts = json.loads(line)["ts_ns"]
            except (ValueError, KeyError):
                continue
            if last is not None:
                time.sleep(min(max((ts - last) / 1e9, 0), 2.0) / a.speed)
            last = ts
            yield line

    def pump():
        for line in feed():
            line = line.strip()
            if line.startswith("{"):
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                with lock:
                    recs.append(rec)

    threading.Thread(target=pump, daemon=True).start()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, ctype, body):
            b = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if self.path.startswith("/state.json"):
                with lock:
                    snap = list(recs)
                self._send(200, "application/json", json.dumps(build_payload(snap, "live")))
            elif self.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", render({"label": "live", "frames": [], "verified": 0, "total": 0}, live=True))
            else:
                self._send(404, "text/plain", "not found")

    srv = ThreadingHTTPServer((a.host, a.port), H)
    print("unsnarl live: http://%s:%d  (reading `unsnarl watch -j` NDJSON from stdin)" % (a.host, a.port), file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def _pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))] if xs else None


def cmd_stats(a):
    """Measured results from a recorded log, with denominators."""
    recs = [r for r in load_ndjson(a.log) if "_bad" not in r]
    if not recs:
        print("no records")
        return 1
    t0 = recs[0]["ts_ns"]
    first = {}
    for r in recs:
        for f in r["report"]["findings"]:
            first.setdefault(f["kind"], (r["ts_ns"] - t0) / 1e9)
    verdicts = {}
    for r in recs:
        verdicts[r["report"]["verdict"]] = verdicts.get(r["report"]["verdict"], 0) + 1
    cap = [r.get("capture_us", 0) for r in recs if r.get("capture_us")]
    nth = [len(r["threads"]) for r in recs]
    span = (recs[-1]["ts_ns"] - t0) / 1e9
    res = verify_records(recs)
    print("log            %s" % a.log)
    print("source         %s" % ", ".join(sorted({r.get("source", "?") for r in recs})))
    print("snapshots      %d over %.1f s" % (len(recs), span))
    print("re-verified    %d/%d frames identical on host" % (sum(r["ok"] for r in res), len(res)))
    print("verdicts       " + ", ".join("%s %d" % kv for kv in sorted(verdicts.items())))
    print("threads/snap   min %d  median %d  max %d" % (min(nth), _pct(nth, .5), max(nth)))
    if cap:
        print("capture cost   median %d us  p95 %d us  max %d us  (n=%d, missing %d)" % (
            _pct(cap, .5), _pct(cap, .95), max(cap), len(cap), len(recs) - len(cap)))
    else:
        print("capture cost   not recorded (fixture or host replay: no target timing)")
    for k in sorted(first, key=first.get):
        print("first %-14s t = %.2f s" % (k, first[k]))
    if "LATENT_CYCLE" in first and "DEADLOCK" in first:
        lead = first["DEADLOCK"] - first["LATENT_CYCLE"]
        print("warning lead   %.2f s between the first latent-cycle warning and the deadlock" % lead)
    elif "DEADLOCK" in first:
        print("warning lead   none: deadlock appeared without a prior latent-cycle warning")
    return 0


def cmd_selftest(a):
    fx = os.path.join(ROOT, "tests", "fixtures")
    expected = json.load(open(os.path.join(ROOT, "tests", "expected.json")))
    ranks = os.path.join(ROOT, "lab", "ranks.conf")
    rows, fails = [], 0
    for name in sorted(expected):
        path = os.path.join(fx, name + ".snap")
        exp = expected[name]
        sync_ms = int(exp.get("sync_block_ms", 0))
        args = [a.bin, "replay", path, "-r", ranks] + (["-c", str(sync_ms)] if sync_ms else [])
        p = subprocess.run(args, capture_output=True, text=True)
        c_recs = load_ndjson(p.stdout.splitlines())
        hist = History(2000, read_ranks(ranks), sync_ms)
        py = [analyse(s, hist)[0] for s in read_snapshots(path)]
        same = len(c_recs) == len(py) and all(canon(c["report"]) == canon(h) for c, h in zip(c_recs, py))
        reverify = all(r["ok"] for r in verify_records(c_recs)) and bool(c_recs)
        final = c_recs[-1]["report"] if c_recs else {"verdict": "NONE", "findings": []}
        kinds = sorted({f["kind"] for f in final["findings"]})
        ok_verdict = final["verdict"] == exp["verdict"]
        ok_kinds = all(k in kinds for k in exp.get("must", [])) and not any(k in kinds for k in exp.get("must_not", []))
        ok_exit = p.returncode == exp.get("exit", p.returncode)
        ok = same and reverify and ok_verdict and ok_kinds and ok_exit
        fails += not ok
        rows.append((name, final["verdict"], exp["verdict"], "yes" if same else "NO", "yes" if reverify else "NO",
                     p.returncode, ",".join(kinds) or "-", "PASS" if ok else "FAIL"))
    w = [max(len(str(r[i])) for r in rows + [("fixture", "C verdict", "expected", "C==Py", "verify", "exit", "findings", "result")]) for i in range(8)]
    hdr = ("fixture", "C verdict", "expected", "C==Py", "verify", "exit", "findings", "result")
    print("  ".join(str(h).ljust(w[i]) for i, h in enumerate(hdr)))
    for r in rows:
        print("  ".join(str(x).ljust(w[i]) for i, x in enumerate(r)))
    print("\n%d/%d fixtures pass" % (len(rows) - fails, len(rows)))

    # Tamper drills: a forged or edited target report must be rejected by verify.
    p = subprocess.run([a.bin, "replay", os.path.join(fx, "deadlock.snap"), "-r", ranks], capture_output=True, text=True)
    good = load_ndjson(p.stdout.splitlines())
    drills = []
    forged = json.loads(json.dumps(good)); forged[-1]["report"]["verdict"] = "OK"; forged[-1]["report"]["findings"] = []
    drills.append(("verdict forged to OK", forged))
    hidden = json.loads(json.dumps(good)); hidden[-1]["report"]["findings"] = [f for f in hidden[-1]["report"]["findings"] if f["kind"] != "STUCK_BEHIND"]
    drills.append(("one finding deleted", hidden))
    edited = json.loads(json.dumps(good)); edited[-1]["threads"][1]["state"] = "RECEIVE"
    drills.append(("thread table edited", edited))
    truncated = [{"_bad": "line 1: truncated"}] + good[1:]
    drills.append(("record truncated", truncated))
    # Trace mode: a hand-written kernel trace (events out of order across CPUs) with a
    # 12 us send cycle; both analysers must agree on the rebuilt snapshots and find it.
    import kevtrace
    tdir = os.path.join(ROOT, "build")
    os.makedirs(tdir, exist_ok=True)
    tsnap = os.path.join(tdir, "trace-mini.snap")
    frames, waits, tnames, tend = kevtrace.replay(open(os.path.join(fx, "trace-mini.txt"), encoding="utf-8"), "knot-")
    kevtrace.write_snap(frames, tsnap, "trace-mini")
    rows = {(r["from"], r["to"]): r for r in kevtrace.wait_table(waits, tnames, 20, "knot-", tend)}
    p = subprocess.run([a.bin, "replay", tsnap, "-r", ranks], capture_output=True, text=True)
    c_recs = load_ndjson(p.stdout.splitlines())
    hist = History(2000, read_ranks(ranks))
    py = [analyse(s, hist)[0] for s in read_snapshots(tsnap)]
    t_same = bool(c_recs) and len(c_recs) == len(py) and all(canon(c["report"]) == canon(h) for c, h in zip(c_recs, py))
    t_cycle = bool(c_recs) and any(f["kind"] == "LATENT_CYCLE" for f in c_recs[-1]["report"]["findings"])
    lp, pl = rows.get(("knot-logger", "knot-planner")), rows.get(("knot-planner", "knot-logger"))
    t_times = bool(lp and pl) and lp["max_us"] == 12 and pl["max_us"] == 9
    t_ok = t_same and t_cycle and t_times
    fails += not t_ok
    print("\ntrace mode (tests/fixtures/trace-mini.txt): C==Py %s, latent cycle %s, wait timing %s  %s"
          % ("yes" if t_same else "NO", "yes" if t_cycle else "NO", "yes" if t_times else "NO", "PASS" if t_ok else "FAIL"))

    print("\ntamper drill                 caught")
    for label, recs in drills:
        caught = not all(r["ok"] for r in verify_records(recs))
        fails += not caught
        print("  %-26s %s" % (label, "yes" if caught else "NO  <-- verify accepted tampered evidence"))

    # Gate: `check` must pass a clean run, fail a broken one, and refuse forged evidence.
    import io, contextlib
    def gate(recs, *extra):
        path = os.path.join(tdir, "gate.ndjson")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            for r in recs:
                fh.write(json.dumps(r) + "\n")
        with contextlib.redirect_stdout(io.StringIO()):
            return main(["check", path] + list(extra))
    def replayed(name):
        p = subprocess.run([a.bin, "replay", os.path.join(fx, name + ".snap"), "-r", ranks], capture_output=True, text=True)
        return load_ndjson(p.stdout.splitlines())
    gates = [("healthy run passes", gate(replayed("healthy")), 0),
             ("deadlock run fails", gate(good), 1),
             ("latent cycle passes at --fail-on critical", gate(replayed("latent"), "--fail-on", "critical"), 0),
             ("forged evidence refused", gate(forged), 2)]
    print("\ncheck (CI gate)                              exit")
    for label, got, want in gates:
        fails += got != want
        print("  %-42s %d %s" % (label, got, "PASS" if got == want else "FAIL (expected %d)" % want))
    return 1 if fails else 0


SEV_NAME = {3: "critical", 2: "warning", 1: "info"}


def _iter_records(src):
    """Records from a file (.ndjson / .ndjson.gz) or '-' for stdin, one at a time, so a
    live `unsnarl watch -j` stream can be checked while it runs."""
    if src == "-":
        lines = sys.stdin
    else:
        lines = (gzip.open if src.endswith(".gz") else open)(src, "rt", encoding="utf-8")
    for i, line in enumerate(lines, 1):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError as e:
            yield {"_bad": "line %d: %s" % (i, e)}


def cmd_check(a):
    """Pass/fail gate for a test run: exit 0 clean, 1 a finding at or above --fail-on, 2 bad evidence."""
    floor = {"critical": 3, "warning": 2, "info": 1}[a.fail_on]
    ignore = {k.strip().upper() for k in (a.ignore or "").split(",") if k.strip()}
    hist, n, verified, bad, t0, first = None, 0, 0, [], None, {}
    for r in _iter_records(a.log):
        n += 1
        if "_bad" in r:
            bad.append("record %d unparseable (%s)" % (n, r["_bad"]))
            continue
        cfg = r.get("config", {})
        if hist is None:
            hist = History(cfg.get("long_block_ms", 2000), cfg.get("ranks", {}), cfg.get("sync_block_ms", 0))
            t0 = 0 if r.get("source") == "trace" else r["ts_ns"]
        mine, _ = analyse({"ts_ns": r["ts_ns"], "threads": r["threads"], "channels": r.get("channels", [])}, hist)
        try:
            same = canon(mine) == canon(r.get("report", {}))
        except (KeyError, TypeError):
            same = False
        if not same:
            bad.append("record %d: host recomputation differs from target report" % n)
            continue
        verified += 1
        names = {(t["pid"], t["tid"]): t["name"] for t in r["threads"]}
        for f in mine["findings"]:
            if f["sev"] >= floor and f["kind"] not in ignore and f["kind"] not in first:
                who = " -> ".join("%s/t%d" % (names.get((p_, t_), "pid %d" % p_), t_) if t_ else names.get((p_, 0), next(
                    (v for (pp, _), v in names.items() if pp == p_), "pid %d" % p_)) for p_, t_ in f.get("chain", []))
                first[f["kind"]] = {"sev": f["sev"], "t": (r["ts_ns"] - t0) / 1e9, "n": n, "detail": f["detail"], "who": who}
                if a.stop:
                    break
        if a.stop and first:
            break
    src = "stdin" if a.log == "-" else os.path.basename(a.log)
    print("unsnarl check: %s, %d snapshots, %d/%d re-verified on the host" % (src, n, verified, n))
    for k, f in sorted(first.items(), key=lambda kv: (-kv[1]["sev"], kv[1]["t"])):
        print("  FAIL  %-15s %-8s first at %.2f s (snapshot %d): %s" % (k, SEV_NAME[f["sev"]], f["t"], f["n"], f["detail"]))
        if f["who"]:
            print("        %-15s %-8s %s" % ("", "", f["who"]))
    for b in bad[:10]:
        print("  BAD   " + b)
    code = 2 if bad or not n else (1 if first else 0)
    print("result: %s (fail on %s and above%s)" % (["PASS", "FAIL", "EVIDENCE DID NOT VERIFY"][code], a.fail_on,
          ", ignoring " + ",".join(sorted(ignore)) if ignore else ""))
    if a.junit:
        from xml.sax.saxutils import quoteattr, escape
        cases = ['<testcase classname="unsnarl" name="evidence re-verifies">%s</testcase>' % (
            '<failure message=%s/>' % quoteattr("; ".join(bad[:5]) or "no records") if code == 2 else "")]
        for k, f in sorted(first.items()):
            cases.append('<testcase classname="unsnarl" name=%s><failure message=%s>%s</failure></testcase>' % (
                quoteattr(k), quoteattr("%s at %.2f s: %s" % (k, f["t"], f["detail"])), escape(f["who"])))
        if not first:
            cases.append('<testcase classname="unsnarl" name="no findings at or above %s"/>' % a.fail_on)
        with open(a.junit, "w", encoding="utf-8", newline="\n") as fh:
            fh.write('<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name="unsnarl" tests="%d" failures="%d">%s</testsuite>\n'
                     % (len(cases), len(first) + (code == 2), "".join(cases)))
    return code


def resolve_sites(recs, bins, addr2line="addr2line"):
    """{process name: {offset: [[func, "file:line"], ...]}} for every call site in the records.
    `bins` maps a process name to its unstripped binary (or is a directory holding them).
    Frames run outermost first, so the first entry is the caller that matters."""
    want = {}
    for r in recs:
        for t in r.get("threads", []) if "_bad" not in r else []:
            if t.get("site"):
                want.setdefault(t["name"], set()).add(t["site"])
    out = {}
    for name, offs in sorted(want.items()):
        exe = os.path.join(bins, name) if os.path.isdir(bins) else bins
        if not os.path.exists(exe):
            continue
        offs = sorted(offs)
        # a return address points after the call: look up the byte before it
        # -a prints each address before its group of (function, file:line) pairs; -i adds inlined frames
        p_ = subprocess.run([addr2line, "-a", "-f", "-i", "-e", exe] + ["%#x" % (o - 1) for o in offs],
                            capture_output=True, text=True)
        cur, groups = None, {}
        it = iter(p_.stdout.splitlines())
        for line in it:
            if line.startswith("0x"):
                cur = int(line, 16) + 1
                groups[cur] = []
            elif cur is not None:
                loc = next(it, "??:0")
                loc = loc.split(" (discriminator")[0]
                groups[cur].append([line, os.path.basename(loc.split(":")[0]) + ":" + loc.rsplit(":", 1)[-1]])
        out[name] = {str(o): list(reversed(g)) for o, g in groups.items() if g and g[0][0] != "??"}
    return out


def cmd_sites(a):
    recs = load_ndjson(a.log)
    out = resolve_sites(recs, a.bin, a.addr2line)
    with open(a.o, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, indent=1, sort_keys=True)
    n = sum(len(v) for v in out.values())
    print("wrote %s: %d call sites in %d programs" % (a.o, n, len(out)))
    for name, m in out.items():
        for off, frames in sorted(m.items(), key=lambda kv: int(kv[0])):
            print("  %-14s +%#06x  %s" % (name, int(off), "  <-  ".join("%s() %s" % (f, l) for f, l in frames)))
    return 0


def cmd_tracelive(a):
    """Rebuild snapshots from a stream of kernel-trace windows (scripts/trace-live.sh) and
    hand them to the C analyser as they arrive; its NDJSON goes to stdout for `live` or `check -`."""
    import kevtrace
    import tempfile
    tp = shutil.which("traceprinter")
    if not tp:
        print("tracelive: traceprinter not found; source the QNX SDP environment first", file=sys.stderr)
        return 2
    if not os.path.exists(a.bin):
        print("tracelive: analyser %s not found; run `make host`" % a.bin, file=sys.stderr)
        return 2
    args = [a.bin, "replay", "-", "-l", str(a.l)] + (["-r", a.r] if a.r else [])
    an = subprocess.Popen(args, stdin=subprocess.PIPE, text=True)
    rb, src, prev_end, covered, n = kevtrace.Rebuilder(a.p), sys.stdin.buffer, None, 0.0, 0
    first_t = None
    tmp = tempfile.mkdtemp(prefix="unsnarl-tl-")
    try:
        while True:
            head = src.readline()
            if not head:
                break
            parts = head.split()
            if len(parts) != 3 or parts[0] != b"UNSNARL-KEV":
                print("tracelive: unexpected input %r; is this trace-live.sh output?" % head[:40], file=sys.stderr)
                return 2
            data = src.read(int(parts[2]))
            path = os.path.join(tmp, "w.kev")
            with open(path, "wb") as fh:
                fh.write(data)
            text = subprocess.run([tp, "-f", path], capture_output=True, text=True, errors="replace").stdout
            cps, events, names = kevtrace.parse(text.splitlines(True))
            if not events:
                continue
            gap = ""
            if prev_end is not None:
                rb.gap()
                gap = ", %d ms untraced before it" % round((events[0][0] - prev_end) * 1000 / cps)
            first_t = events[0][0] if first_t is None else first_t
            prev_end = events[-1][0]
            covered += (events[-1][0] - events[0][0]) / cps
            frames = rb.feed(cps, events, names)
            for ts, rows in frames:
                an.stdin.write("@snap ts_ns=%d source=trace capture_us=0\n" % ts)
                for r in rows:
                    an.stdin.write("T pid={pid} tid={tid} name={name} prio={prio} rprio={rprio} state={state} "
                                   "on_pid={on_pid} on_tid={on_tid} on_chid={on_chid}\n".format(**r))
            an.stdin.flush()
            n += 1
            span = (prev_end - first_t) / cps
            print("tracelive: window %d, %.2f s, %d events -> %d snapshots%s; traced %.1f%% of %.1f s so far"
                  % (n, (events[-1][0] - events[0][0]) / cps, len(events), len(frames), gap,
                     100 * covered / span if span else 100, span), file=sys.stderr, flush=True)
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        try:
            an.stdin.close()                     # the analyser emits the last snapshot at end of input
        except (BrokenPipeError, OSError, ValueError):
            pass
        an.wait()
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


def cmd_trace(a):
    """Rebuild exact snapshots from a QNX kernel trace and show what sampling misses."""
    import kevtrace
    frames, waits, names, end_ns = kevtrace.replay(kevtrace.to_text(a.file), a.p)
    out = a.o or (os.path.splitext(a.file)[0] + ".snap")
    kevtrace.write_snap(frames, out, os.path.basename(a.file))
    rows = kevtrace.wait_table(waits, names, a.i, a.p, end_ns)
    hist = History(a.l, read_ranks(a.r))
    first, kinds = {}, {}
    for ts, threads in frames:
        rep, _ = analyse({"ts_ns": ts, "threads": threads}, hist)
        for f in rep["findings"]:
            first.setdefault(f["kind"], (ts, f["detail"]))
        kinds[rep["verdict"]] = kinds.get(rep["verdict"], 0) + 1
    print("trace %s: %.3f s, %d send/reply waits -> %d snapshots in %s" % (a.file, end_ns / 1e9, len(waits), len(frames), out))
    print("\nsend/reply waits by edge (a %d ms sampler catches a wait of length d with probability d/%d ms)" % (a.i, a.i))
    print("  %-16s %-16s %6s %9s %9s %9s %9s %9s" % ("client", "server", "waits", "min us", "median us", "max us", "< interval", "sampled~"))
    for r in rows[: a.top]:
        print("  %-16s %-16s %6d %9d %9d %9d %9d %9.2f" % (r["from"][:16], r["to"][:16], r["waits"], r["min_us"],
              r["median_us"], r["max_us"], r["shorter_than_interval"], r["expected_sampled"]))
    print("\nverdicts over the trace:", ", ".join("%s=%d" % kv for kv in sorted(kinds.items())))
    for k, (ts, d) in sorted(first.items(), key=lambda x: x[1][0]):
        print("  first %-14s t = %9.6f s  %s" % (k, ts / 1e9, d))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({"file": os.path.basename(a.file), "duration_ns": end_ns, "interval_ms": a.i, "edges": rows,
                       "first": {k: {"t_ns": v[0], "detail": v[1]} for k, v in first.items()}}, f, indent=1)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="unsnarl.py", description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("analyse"); p.add_argument("file"); p.add_argument("-r"); p.add_argument("-l", type=int, default=2000)
    p.add_argument("-c", type=int, default=0, help="also report CONDVAR/SEM waits longer than this many ms (default off)")
    p = sp.add_parser("verify"); p.add_argument("log")
    p = sp.add_parser("report"); p.add_argument("log"); p.add_argument("-o", default="unsnarl-report.html"); p.add_argument("--label")
    p.add_argument("--every", type=int, default=1, help="embed every Nth frame (all frames are still verified)")
    p.add_argument("--target", help="target description shown in the header, e.g. 'QNX 8.0 aarch64le'")
    p.add_argument("--sites", help="call sites resolved by `sites`, shown next to each blocked thread")
    p = sp.add_parser("live"); p.add_argument("--port", type=int, default=8765); p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--replay", help="feed a recorded NDJSON file at its original pace instead of stdin")
    p.add_argument("--speed", type=float, default=1.0)
    p = sp.add_parser("trace", help="rebuild exact snapshots from a QNX kernel trace (.kev or traceprinter text)")
    p.add_argument("file"); p.add_argument("-p", help="only processes whose name starts with this")
    p.add_argument("-o", help="output .snap (default: next to the input)"); p.add_argument("-r")
    p.add_argument("-l", type=int, default=2000); p.add_argument("-i", type=int, default=20, help="sampling interval to compare with, ms")
    p.add_argument("--top", type=int, default=12); p.add_argument("--json", help="write the edge table as JSON")
    p = sp.add_parser("check", help="pass/fail gate for a test run: exit 0 clean, 1 findings, 2 bad evidence")
    p.add_argument("log", help="recorded NDJSON(.gz), or - to read a live `unsnarl watch -j` stream from stdin")
    p.add_argument("--fail-on", choices=["critical", "warning", "info"], default="warning")
    p.add_argument("--ignore", help="comma-separated finding kinds to accept, e.g. LONG_BLOCK")
    p.add_argument("--stop", action="store_true", help="exit at the first failing finding (for live streams)")
    p.add_argument("--junit", help="also write a JUnit XML report for CI")
    p = sp.add_parser("sites", help="resolve recorded call sites to source lines with addr2line")
    p.add_argument("log"); p.add_argument("--bin", required=True, help="unstripped binary, or a directory of them named like the processes")
    p.add_argument("-o", required=True, help="output JSON, e.g. evidence/deadlock.sites.json")
    p.add_argument("--addr2line", default=os.environ.get("ADDR2LINE", "addr2line"))
    p = sp.add_parser("tracelive", help="live trace mode: read scripts/trace-live.sh windows from stdin, write NDJSON")
    p.add_argument("-p", help="only processes whose name starts with this"); p.add_argument("-r", help="ranks file")
    p.add_argument("-l", type=int, default=2000)
    p.add_argument("--bin", default=os.path.join(ROOT, "build", "host", "unsnarl"), help="host build of the C analyser")
    p = sp.add_parser("stats"); p.add_argument("log")
    p = sp.add_parser("selftest"); p.add_argument("--bin", default=os.path.join(ROOT, "build", "host", "unsnarl"))
    a = ap.parse_args(argv)
    return {"analyse": cmd_analyse, "verify": cmd_verify, "report": cmd_report, "live": cmd_live, "stats": cmd_stats, "selftest": cmd_selftest, "trace": cmd_trace, "check": cmd_check, "sites": cmd_sites, "tracelive": cmd_tracelive}[a.cmd](a) or 0


if __name__ == "__main__":
    sys.exit(main())
