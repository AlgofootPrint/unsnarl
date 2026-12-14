#!/usr/bin/env python3
"""Build the static site in docs/site/ from evidence recorded on QNX 8.0 targets.

  python3 scripts/build_site.py [--import-evidence]

--import-evidence copies evidence/*.ndjson (x86_64) and evidence/arm/*.ndjson
(aarch64le) into docs/site/data/<arch>/<run>.ndjson.gz first. The pages are then
rendered from those compressed files, so anyone can re-verify exactly what the
site shows:  python3 host/unsnarl.py verify docs/site/data/aarch64le/deadlock.ndjson.gz
Every number on the index page is computed here from the evidence.
"""
import gzip
import html
import json
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "host"))
import unsnarl as U  # noqa: E402

SITE = os.path.join(ROOT, "docs", "site")
TARGETS = [
    ("x86_64", "QNX 8.0 x86_64", "QEMU/KVM, 8 vCPU, quick-start image", os.path.join(ROOT, "evidence")),
    ("aarch64le", "QNX 8.0 aarch64le", "QEMU virt, 4 emulated Cortex-A57, boot-image run", os.path.join(ROOT, "evidence", "arm")),
]
RUNS = [
    ("deadlock", "Send-cycle deadlock", "Logger rotation calls the planner while the planner waits on the logger."),
    ("latent", "Latent cycle", "The same send cycle exists but has not locked up yet."),
    ("inversion", "Priority inversion", "Prio-40 client, server on a fixed-priority channel, prio-25 CPU hog."),
    ("inherit", "Inheritance (contrast)", "Same load on a default channel: the kernel lifts the server."),
    ("lostreply", "Lost reply", "A server receives a request and never calls MsgReply()."),
    ("mutex", "Mutex lock-order deadlock", "Two threads take two mutexes in opposite order."),
    ("healthy", "Healthy pipeline", "All sends go up the hierarchy."),
    ("system", "Whole system, unscoped", "Every process on the target, no filter, real services only."),
    ("mixed", "Deadlock among system threads", "The deadlock scenario planted among all system processes."),
    ("flash.sampled", "Microsecond cycle · sampled", "The latent cycle with no work anywhere, watched by the 20 ms sampler."),
    ("flash.trace", "Microsecond cycle · kernel trace", "The same run, rebuilt from a 5 s tracelogger capture of every kernel event."),
    ("latent.trace", "Latent cycle · kernel trace", "The ordinary latent scenario through the kernel trace, for comparison."),
]
ORDER = ["DEADLOCK", "INVERSION", "RISK", "INCOMPLETE", "OK"]
TONE = {"DEADLOCK": "crit", "INVERSION": "crit", "RISK": "warn", "INCOMPLETE": "warn", "OK": "ok"}


def import_evidence():
    for arch, _, _, src in TARGETS:
        out = os.path.join(SITE, "data", arch)
        os.makedirs(out, exist_ok=True)
        edges = os.path.join(src, "trace", "flash.edges.json")
        if os.path.exists(edges):
            shutil.copy(edges, os.path.join(out, "flash.edges.json"))
        for run, _, _ in RUNS:
            p = os.path.join(src, run + ".ndjson")
            if not os.path.exists(p):
                p = os.path.join(src, "trace", run + ".ndjson")
            if not os.path.exists(p):
                continue
            with open(p, "rb") as fi, gzip.GzipFile(os.path.join(out, run + ".ndjson.gz"), "wb", mtime=0) as fo:
                shutil.copyfileobj(fi, fo)


def summarise(recs):
    counts, first = {}, {}
    t0 = 0 if recs[0].get("source") == "trace" else recs[0]["ts_ns"]   # trace times count from the trace start
    for r in recs:
        if "_bad" in r:
            continue
        v = r["report"]["verdict"]
        counts[v] = counts.get(v, 0) + 1
        for f in r["report"]["findings"]:
            first.setdefault(f["kind"], (r["ts_ns"] - t0) / 1e9)
    worst = min(counts, key=ORDER.index)
    caps = sorted(r.get("capture_us", 0) for r in recs if "_bad" not in r)
    threads = sorted(len(r["threads"]) for r in recs if "_bad" not in r)
    return {"counts": counts, "first": first, "worst": worst, "cap_med": caps[len(caps) // 2],
            "threads": threads[len(threads) // 2]}


def main():
    if "--import-evidence" in sys.argv:
        import_evidence()
    cells, total_v, total_n = {}, 0, 0
    for arch, tname, tdesc, _ in TARGETS:
        for run, title, _ in RUNS:
            src = os.path.join(SITE, "data", arch, run + ".ndjson.gz")
            if not os.path.exists(src):
                continue
            recs = U.load_ndjson(src)
            big = run in ("system", "mixed") or max(len(r.get("threads", [])) for r in recs if "_bad" not in r) > 100
            every = max(1, len(recs) // (60 if big else 250))
            payload = U.build_payload(recs, "%s · %s" % (title, tname), every, "%s · %s" % (tname, tdesc.split(",")[0]))
            os.makedirs(os.path.join(SITE, arch), exist_ok=True)
            with open(os.path.join(SITE, arch, run + ".html"), "w", encoding="utf-8", newline="\n") as f:
                f.write(U.render(payload))
            s = summarise(recs)
            s.update(verified=payload["verified"], total=payload["total"], shown=len(payload["frames"]))
            cells[(arch, run)] = s
            total_v += payload["verified"]
            total_n += payload["total"]
            print("%-10s %-10s %5d/%-5d verified, %4d frames embedded, worst %s" %
                  (arch, run, payload["verified"], payload["total"], len(payload["frames"]), s["worst"]))
    with open(os.path.join(SITE, "index.html"), "w", encoding="utf-8", newline="\n") as f:
        f.write(index_html(cells, total_v, total_n).replace("{{TRACE}}", trace_html(cells)))
    shutil.copy(os.path.join(ROOT, "host", "assets", "mark.svg"), os.path.join(SITE, "mark.svg"))
    print("index: %d/%d snapshots verified across %d runs" % (total_v, total_n, len(cells)))


def cell_html(arch, run, s):
    if not s:
        return '<td class="na">not run</td>'
    bars = "".join('<i class="%s" style="flex:%d" title="%s: %d"></i>' % (TONE[v], s["counts"][v], v, s["counts"][v])
                   for v in ORDER if v in s["counts"])
    keys = [k for k in ("DEADLOCK", "INVERSION", "NO_INHERIT", "LATENT_CYCLE", "LOST_REPLY", "OWNER_UNKNOWN")
            if k in s["first"]]
    first = ", ".join("%s at %.1f s" % (k, s["first"][k]) for k in keys[:2]) or "no findings"
    ok = s["verified"] == s["total"]
    return ('<td><a class="run" href="%s/%s.html"><span class="v %s">%s</span>'
            '<span class="bar">%s</span><span class="meta">%s</span>'
            '<span class="meta">%d threads · capture %.1f ms · <b class="%s">%d/%d re-verified</b></span></a></td>'
            % (arch, run, TONE[s["worst"]], s["worst"], bars, html.escape(first), s["threads"], s["cap_med"] / 1000,
               "ok" if ok else "crit", s["verified"], s["total"]))


def trace_html(cells):
    """The sampler-versus-kernel-trace comparison, from the flash evidence."""
    ej = os.path.join(SITE, "data", "x86_64", "flash.edges.json")
    smp, trc = cells.get(("x86_64", "flash.sampled")), cells.get(("x86_64", "flash.trace"))
    if not (os.path.exists(ej) and smp and trc):
        return ""
    e = json.load(open(ej, encoding="utf-8"))
    rows = "".join("<tr><td>%s &rarr; %s</td><td>%d</td><td>%d&ndash;%d &micro;s</td><td>%.2f</td></tr>" % (
        html.escape(r["from"]), html.escape(r["to"]), r["waits"], r["min_us"], r["max_us"], r["expected_sampled"])
        for r in e["edges"] if r["from"].startswith("knot-") and r["to"].startswith("knot-"))
    t_cyc = trc["first"].get("LATENT_CYCLE")
    n_ok = smp["counts"].get("OK", 0)
    return """<section class="trace" id="trace"><div class="eyebrow">Kernel trace mode</div>
<h2>A send cycle that sampling cannot see</h2>
<p class="lede">In <code>flash</code> no server does any work, so every wait lasts microseconds. The send cycle is there all the same: the logger calls the planner while the planner calls the logger. The 20&nbsp;ms sampler took %d snapshots and called every one <b class="ok">OK</b>. A 5&nbsp;s kernel trace from QNX's instrumented kernel (<code>tracelogger</code>) records every state change, and Unsnarl rebuilt %d exact snapshots from it.</p>
<div class="vs"><a class="vcard" href="x86_64/flash.sampled.html"><span class="k">20 ms sampling · %d snapshots</span><b class="ok">OK</b><span>cycle never observed</span></a>
<a class="vcard hit" href="x86_64/flash.trace.html"><span class="k">kernel trace · 5 s</span><b class="warn">LATENT_CYCLE</b><span>found %.2f s into the trace · C and Python agree %d/%d</span></a></div>
<table class="edges"><thead><tr><th>send edge (knot-*)</th><th>waits in 5 s</th><th>duration</th><th>expected catches by a 20 ms sampler</th></tr></thead><tbody>%s</tbody></table>
</section>""" % (n_ok, trc["total"], n_ok, t_cyc if t_cyc is not None else -1, trc["verified"], trc["total"], rows)


def index_html(cells, total_v, total_n):
    rows = []
    for run, title, desc in RUNS:
        if not any((a, run) in cells for a, _, _, _ in TARGETS):
            continue
        tds = "".join(cell_html(a, run, cells.get((a, run))) for a, _, _, _ in TARGETS)
        rows.append('<tr><th scope="row"><b>%s</b><span>%s</span></th>%s</tr>' % (title, html.escape(desc), tds))
    heads = "".join('<th scope="col"><b>%s</b><span>%s</span></th>' % (t, d) for _, t, d, _ in TARGETS)
    return PAGE.replace("{{ROWS}}", "\n".join(rows)).replace("{{HEADS}}", heads) \
        .replace("{{TOTAL}}", "%d/%d" % (total_v, total_n)).replace("{{RUNS}}", str(len(cells)))


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Unsnarl for QNX 8.0 · captured runs</title>
<link rel="icon" href="mark.svg">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;600&family=IBM+Plex+Sans:wght@400;500;600&family=Space+Grotesk:wght@500;700&display=swap" rel="stylesheet">
<style>
:root{--bg:#F6F8FB;--panel:#fff;--ink:#0B1220;--mute:#4A5A72;--line:#DCE3EC;--cyan:#0088CC;--crit:#E0243A;--warn:#B86E00;--ok:#0B9468;
--sans:"IBM Plex Sans",system-ui,sans-serif;--disp:"Space Grotesk",var(--sans);--mono:"IBM Plex Mono",ui-monospace,monospace}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 var(--sans)}
a{color:inherit}.wrap{max-width:1180px;margin:0 auto;padding:0 24px}
header{border-bottom:1px solid var(--line);background:rgba(255,255,255,.85);backdrop-filter:blur(8px);position:sticky;top:0;z-index:2}
header .wrap{display:flex;align-items:center;gap:12px;height:58px}
.brand{display:flex;align-items:center;gap:10px;font:700 18px/1 var(--disp);text-decoration:none}.brand img{width:26px;height:26px}
.brand small{font:500 11px/1 var(--mono);letter-spacing:.14em;text-transform:uppercase;color:var(--cyan)}
header nav{margin-left:auto;display:flex;gap:18px;font:500 13px/1 var(--mono)}header nav a{text-decoration:none;color:var(--mute)}header nav a:hover{color:var(--cyan)}
.hero{padding:56px 0 28px}.eyebrow{font:600 11px/1 var(--mono);letter-spacing:.18em;text-transform:uppercase;color:var(--cyan)}
h1{font:700 clamp(30px,4.4vw,52px)/1.05 var(--disp);letter-spacing:-.02em;margin:14px 0 16px;max-width:900px}
.lede{max-width:760px;color:var(--mute);font-size:17px;margin:0}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin:26px 0 8px}
.fact{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px 18px}
.fact b{display:block;font:700 26px/1.1 var(--disp)}.fact span{font:500 12px/1.4 var(--mono);color:var(--mute)}
table{width:100%;border-collapse:separate;border-spacing:0 10px;margin:18px 0 40px}
thead th{text-align:left;font-weight:500;padding:0 10px 4px;vertical-align:bottom}
th b{display:block;font:700 15px/1.3 var(--disp)}th span{display:block;font:400 12.5px/1.45 var(--sans);color:var(--mute);margin-top:3px}
tbody th{width:26%;background:var(--panel);border:1px solid var(--line);border-right:0;border-radius:12px 0 0 12px;padding:14px 16px;text-align:left;vertical-align:top}
td{background:var(--panel);border:1px solid var(--line);border-left:0;padding:0;vertical-align:top;width:37%}
td:last-child{border-radius:0 12px 12px 0}td.na{color:var(--mute);font:500 13px var(--mono);padding:16px}
a.run{display:flex;flex-direction:column;gap:7px;padding:14px 16px;text-decoration:none;border-left:1px solid var(--line);height:100%;transition:background .15s}
a.run:hover,a.run:focus-visible{background:#EEF6FB;outline:none}
.v{font:700 13px/1 var(--mono);letter-spacing:.08em}.v.crit,b.crit{color:var(--crit)}.v.warn{color:var(--warn)}.v.ok,b.ok{color:var(--ok)}
.bar{display:flex;height:8px;border-radius:4px;overflow:hidden;background:var(--line)}.bar i.crit{background:var(--crit)}.bar i.warn{background:var(--warn)}.bar i.ok{background:var(--ok)}
.meta{font:400 12.5px/1.4 var(--mono);color:var(--mute)}
.trace{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:28px;margin:14px 0 26px}
.trace h2{font:700 clamp(22px,3vw,32px)/1.15 var(--disp);margin:10px 0 12px;letter-spacing:-.01em}
.vs{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;margin:20px 0}
.vcard{display:flex;flex-direction:column;gap:6px;border:1px solid var(--line);border-radius:12px;padding:16px 18px;text-decoration:none;background:var(--bg)}
.vcard:hover{border-color:var(--cyan)}.vcard.hit{border-color:var(--warn);background:#FFF8EC}
.vcard .k{font:600 11px/1 var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--mute)}
.vcard b{font:700 26px/1.1 var(--disp)}.vcard b.warn{color:var(--warn)}.vcard span:last-child{font:400 13px/1.4 var(--mono);color:var(--mute)}
table.edges{border-spacing:0;margin:6px 0 0;font:13px/1.4 var(--mono)}table.edges th{font:600 11px var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--mute);padding:8px 10px;border-bottom:1px solid var(--line);background:none;border-radius:0;width:auto}
table.edges td{padding:8px 10px;border:0;border-bottom:1px solid var(--line);width:auto;background:none}
@media (max-width:760px){.trace{padding:18px}table.edges{display:block;overflow-x:auto}table.edges thead{display:table-header-group}}
.notes{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px;margin-bottom:56px}
.note{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px;font-size:14px;color:var(--mute)}
.note b{color:var(--ink);display:block;font:700 14px/1.3 var(--disp);margin-bottom:6px}
code{font:13px var(--mono);background:#EEF2F7;padding:1px 5px;border-radius:4px}
footer{border-top:1px solid var(--line);padding:22px 0 40px;color:var(--mute);font:12px var(--mono)}
@media (max-width:760px){thead{display:none}tbody tr{display:grid;margin-bottom:12px}tbody th,td{width:auto;border:1px solid var(--line);border-radius:0}
tbody th{border-radius:12px 12px 0 0}td:last-child{border-radius:0 0 12px 12px}td{border-top:0}a.run{border-left:0}
td::before{display:block;padding:10px 16px 0;font:600 11px var(--mono);letter-spacing:.12em;color:var(--cyan)}
td:nth-of-type(1)::before{content:"X86_64"}td:nth-of-type(2)::before{content:"AARCH64LE"}}
</style></head><body>
<header><div class="wrap"><a class="brand" href="#"><img src="mark.svg" alt=""><span>unsnarl</span><small>for QNX</small></a>
<nav><a href="#trace">Trace</a><a href="#runs">Runs</a><a href="#how">How to check</a></nav></div></header>
<main class="wrap">
<section class="hero"><div class="eyebrow">Captured on QNX 8.0 · x86_64 and aarch64le</div>
<h1>Every run below was recorded on a QNX 8.0 target and re-checked on the host.</h1>
<p class="lede">Unsnarl samples every thread's blocking state through procfs, builds the IPC wait-for graph and names deadlocks, priority inversions and lost replies. Pick a run to replay it: the graph, findings and timeline are the real snapshots.</p>
<div class="facts"><div class="fact"><b>{{TOTAL}}</b><span>snapshots re-derived identically by the independent host implementation</span></div>
<div class="fact"><b>{{RUNS}}</b><span>recorded runs across two CPU architectures</span></div>
<div class="fact"><b>2</b><span>implementations (C on the target, Python on the host) that must agree</span></div></div></section>
{{TRACE}}
<section id="runs"><table><thead><tr><th></th>{{HEADS}}</tr></thead><tbody>
{{ROWS}}
</tbody></table></section>
<section id="how" class="notes">
<div class="note"><b>Check it yourself</b>The pages are rendered from <code>docs/site/data/&lt;arch&gt;/&lt;run&gt;.ndjson.gz</code>. Run <code>python3 host/unsnarl.py verify</code> on any of them to recompute every verdict.</div>
<div class="note"><b>What a page shows</b>Every snapshot was verified; long runs embed every Nth snapshot plus each verdict change, to keep pages light. The header names the target.</div>
<div class="note"><b>Limits</b>Both targets are virtual machines; the Arm one is emulated, not a physical board. Sampling can miss waits shorter than the interval, which is why <code>NO_INHERIT</code> reads channel flags instead.</div>
</section></main>
<footer><div class="wrap">unsnarl · MIT · generated from target evidence by scripts/build_site.py</div></footer>
</body></html>
"""

if __name__ == "__main__":
    main()
