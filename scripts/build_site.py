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


WORD = {"DEADLOCK": "Deadlock", "INVERSION": "Inversion", "RISK": "At risk", "INCOMPLETE": "Incomplete", "OK": "OK"}
KIND = {"DEADLOCK": "deadlock", "INVERSION": "inversion", "NO_INHERIT": "no inheritance", "LATENT_CYCLE": "latent cycle",
        "LOST_REPLY": "lost reply", "OWNER_UNKNOWN": "owner unknown"}


def cell_html(arch, run, s):
    if not s:
        return '<td class="na">Not run on this target</td>'
    bars = "".join('<i class="%s" style="flex:%d" title="%s: %d snapshots"></i>' % (TONE[v], s["counts"][v], WORD[v], s["counts"][v])
                   for v in ORDER if v in s["counts"])
    keys = [k for k in KIND if k in s["first"]]
    first = "; ".join("%s at %.1f&nbsp;s" % (KIND[k].capitalize() if i == 0 else KIND[k], s["first"][k])
                      for i, k in enumerate(keys[:2])) or "No findings"
    ok = s["verified"] == s["total"]
    return ('<td><a class="run" href="%s/%s.html"><span class="v %s">%s</span>'
            '<span class="bar" aria-hidden="true">%s</span><span class="first">%s</span>'
            '<span class="meta"><span class="num">%d</span> threads · capture <span class="num">%.1f</span>&nbsp;ms · '
            '<span class="%s"><span class="num">%s/%s</span> re-verified</span></span></a></td>'
            % (arch, run, TONE[s["worst"]], WORD[s["worst"]], bars, first, s["threads"], s["cap_med"] / 1000,
               "okt" if ok else "critt", format(s["verified"], ","), format(s["total"], ",")))


def trace_html(cells):
    """The sampler-versus-kernel-trace comparison, from the flash evidence."""
    ej = os.path.join(SITE, "data", "x86_64", "flash.edges.json")
    smp, trc = cells.get(("x86_64", "flash.sampled")), cells.get(("x86_64", "flash.trace"))
    if not (os.path.exists(ej) and smp and trc):
        return ""
    e = json.load(open(ej, encoding="utf-8"))
    cyc = {("knot-logger", "knot-planner"), ("knot-planner", "knot-logger")}
    rows = "".join('<tr%s><td>%s &rarr; %s%s</td><td class="r num">%d</td><td class="r num">%d&ndash;%d&nbsp;&micro;s</td>'
                   '<td class="r num">%.2f</td></tr>' % (
        ' class="cyc"' if (r["from"], r["to"]) in cyc else "",
        html.escape(r["from"][5:]), html.escape(r["to"][5:]),
        ' <span class="tagc">in the cycle</span>' if (r["from"], r["to"]) in cyc else "",
        r["waits"], r["min_us"], r["max_us"], r["expected_sampled"])
        for r in e["edges"] if r["from"].startswith("knot-") and r["to"].startswith("knot-"))
    t_cyc = trc["first"].get("LATENT_CYCLE")
    n_ok = smp["counts"].get("OK", 0)
    return """<section class="trace" id="trace">
<h2>A send cycle that sampling cannot see</h2>
<p class="lede">In the <code>flash</code> scenario no server does any work, so every wait lasts microseconds. The send cycle is there all the same: the logger calls the planner while the planner calls the logger. Both methods below watched the same run.</p>
<div class="vs">
<a class="vcard" href="x86_64/flash.sampled.html"><span class="how">Sampling every 20&nbsp;ms</span><b class="okt">OK</b>
<span class="said">All <span class="num">%s</span> snapshots. The cycle is never seen.</span><span class="go">Replay the sampled run &rarr;</span></a>
<a class="vcard hit" href="x86_64/flash.trace.html"><span class="how">Kernel trace, 5&nbsp;s</span><b class="warnt">Latent cycle</b>
<span class="said">Found <span class="num">%.2f</span>&nbsp;s into the trace. C and Python agree on <span class="num">%d/%d</span> snapshots.</span><span class="go">Replay the trace &rarr;</span></a>
</div>
<p class="why">The trace comes from QNX&rsquo;s instrumented kernel (<code>tracelogger</code>), which records every thread state change. It also says why sampling missed it: each wait in the cycle was caught by a 20&nbsp;ms sampler with odds well under one.</p>
<div class="tbl"><table class="edges"><thead><tr><th>Send edge</th><th class="r">Waits in 5&nbsp;s</th><th class="r">Duration</th><th class="r">Expected catches at 20&nbsp;ms</th></tr></thead><tbody>%s</tbody></table></div>
</section>""" % (format(n_ok, ","), t_cyc if t_cyc is not None else -1, trc["verified"], trc["total"], rows)


def index_html(cells, total_v, total_n):
    rows = []
    for run, title, desc in RUNS:
        if not any((a, run) in cells for a, _, _, _ in TARGETS):
            continue
        tds = "".join(cell_html(a, run, cells.get((a, run))) for a, _, _, _ in TARGETS)
        rows.append('<tr><th scope="row"><b>%s</b><span>%s</span></th>%s</tr>' % (title, html.escape(desc), tds))
    heads = "".join('<th scope="col"><b>%s</b><span>%s</span></th>' % (t, html.escape(d)) for _, t, d, _ in TARGETS)
    mark = open(os.path.join(ROOT, "host", "assets", "mark.svg"), encoding="utf-8").read()
    return PAGE.replace("{{ROWS}}", "\n".join(rows)).replace("{{HEADS}}", heads) \
        .replace("{{TOTAL_V}}", format(total_v, ",")).replace("{{TOTAL_N}}", format(total_n, ",")).replace("{{RUNS}}", str(len(cells))).replace("{{MARK}}", mark)


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Unsnarl for QNX 8.0 · recorded runs</title>
<link rel="icon" href="mark.svg">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{--bg:#F5F6F8;--surface:#fff;--sunk:#EEF0F3;--ink:#0E1524;--ink-2:#3B4658;--ink-3:#5E6979;--rule:#E1E4E9;--rule-2:#CDD2DA;
--accent:#0070A8;--accent-bg:#E8F2F8;--crit:#C21F33;--warn:#965800;--warn-bg:#FBF1E1;--ok:#08734F;
--sans:"IBM Plex Sans","Segoe UI",system-ui,sans-serif;--mono:"IBM Plex Mono",ui-monospace,Consolas,monospace;--ease:cubic-bezier(.2,0,0,1)}
*{box-sizing:border-box}html{color-scheme:light}
html,body{margin:0;background:var(--bg);color:var(--ink);font:400 16px/1.55 var(--sans);-webkit-font-smoothing:antialiased}
::selection{background:var(--accent-bg)}
a{color:var(--accent);text-underline-offset:3px}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:4px}
.wrap{max-width:1120px;margin:0 auto;padding:0 32px}
.num{font-variant-numeric:tabular-nums}
header{background:var(--surface);border-bottom:1px solid var(--rule);position:sticky;top:0;z-index:2}
header .wrap{display:flex;align-items:center;gap:12px;height:56px}
.brand{display:flex;align-items:center;gap:10px;font:600 17px/1 var(--sans);letter-spacing:-.01em;text-decoration:none;color:var(--ink)}
.brand svg{width:36px;height:18px;color:var(--accent)}.brand small{font:400 13px/1 var(--sans);color:var(--ink-3)}
header nav{margin-left:auto;display:flex;gap:4px}
header nav a{font:500 14px/1 var(--sans);color:var(--ink-2);text-decoration:none;padding:9px 12px;border-radius:8px;transition:background-color 150ms var(--ease)}
@media (hover:hover){header nav a:hover{background:var(--sunk);color:var(--ink)}}
.hero{padding:72px 0 40px}
h1{font:600 clamp(32px,4.4vw,48px)/1.1 var(--sans);letter-spacing:-.025em;margin:0 0 16px;max-width:22ch;text-wrap:balance}
.lede{max-width:62ch;color:var(--ink-2);font-size:18px;margin:0;text-wrap:pretty}
.proof{display:flex;flex-wrap:wrap;gap:8px 28px;margin:28px 0 0;padding:16px 0 0;border-top:1px solid var(--rule);font-size:15px;color:var(--ink-2)}
.proof b{font-weight:600;font-variant-numeric:tabular-nums;color:var(--ink)}
.proof .okt b{color:var(--ok)}
h2{font:600 clamp(24px,2.6vw,30px)/1.2 var(--sans);letter-spacing:-.02em;margin:0 0 12px;text-wrap:balance}
section{scroll-margin-top:72px}
.trace{background:var(--surface);border:1px solid var(--rule);border-radius:12px;padding:36px 40px 32px;margin:8px 0 64px}
.trace .lede{font-size:16px}
.vs{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin:28px 0 24px}
.vcard{display:flex;flex-direction:column;gap:4px;border:1px solid var(--rule-2);border-radius:10px;padding:20px 22px;text-decoration:none;color:var(--ink);transition:border-color 150ms var(--ease)}
.vcard.hit{border-color:#E4BF84;background:var(--warn-bg)}
@media (hover:hover){.vcard:hover{border-color:var(--ink-3)}.vcard.hit:hover{border-color:var(--warn)}}
.vcard .how{font:500 14px/1.3 var(--sans);color:var(--ink-3)}
.vcard b{font:600 32px/1.15 var(--sans);letter-spacing:-.02em;margin:2px 0 4px}
.vcard .said{font-size:15px;color:var(--ink-2)}
.vcard .go{margin-top:12px;font:500 14px var(--sans);color:var(--accent)}
.okt{color:var(--ok)}.warnt{color:var(--warn)}.critt{color:var(--crit)}
.why{max-width:70ch;color:var(--ink-2);font-size:15px;margin:0 0 8px}
.tbl{overflow-x:auto}
table.edges{width:100%;border-collapse:collapse;font-size:14px;margin:4px 0 0}
table.edges th{font:500 13px/1.3 var(--sans);color:var(--ink-3);text-align:left;padding:10px 16px 10px 0;border-bottom:1px solid var(--rule-2);white-space:nowrap}
table.edges td{font:400 14px/1.4 var(--mono);padding:10px 16px 10px 0;border-bottom:1px solid var(--rule);white-space:nowrap;color:var(--ink-2)}
table.edges .r{text-align:right}
table.edges tr.cyc td{color:var(--ink);font-weight:500}
.tagc{font:500 12px/1 var(--sans);color:var(--warn);background:var(--warn-bg);padding:3px 7px;border-radius:5px;margin-left:8px;vertical-align:1px}
.runs-h p{color:var(--ink-2);max-width:62ch;margin:0 0 20px}
table.runs{width:100%;border-collapse:collapse;margin:0 0 64px;background:var(--surface);border:1px solid var(--rule);border-radius:12px;overflow:hidden}
table.runs thead th{text-align:left;font-weight:400;padding:16px 20px;vertical-align:bottom;border-bottom:1px solid var(--rule-2);background:var(--surface)}
table.runs th b{display:block;font:600 15px/1.3 var(--sans)}table.runs th span{display:block;font:400 13px/1.45 var(--sans);color:var(--ink-3);margin-top:2px}
table.runs tbody th{width:30%;padding:18px 20px;text-align:left;vertical-align:top;border-top:1px solid var(--rule)}
table.runs tbody th b{font-size:15px}
table.runs td{border-top:1px solid var(--rule);border-left:1px solid var(--rule);padding:0;vertical-align:top;width:35%}
td.na{color:var(--ink-3);font-size:14px;padding:18px 20px}
a.run{display:flex;flex-direction:column;gap:8px;padding:18px 20px;text-decoration:none;color:var(--ink);height:100%;transition:background-color 150ms var(--ease)}
@media (hover:hover){a.run:hover{background:#F7F9FB}}
a.run:focus-visible{outline-offset:-2px;border-radius:0}
.v{font:600 16px/1.2 var(--sans)}.v.crit{color:var(--crit)}.v.warn{color:var(--warn)}.v.ok{color:var(--ok)}
.bar{display:flex;gap:2px;height:6px}.bar i{border-radius:2px;min-width:3px}
.bar i.crit{background:var(--crit)}.bar i.warn{background:#E9B663}.bar i.ok{background:#BFE3D3}
.first{font-size:14px;color:var(--ink-2)}
.meta{font-size:13px;color:var(--ink-3)}
.notes{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:32px;margin:0 0 72px;padding-top:28px;border-top:1px solid var(--rule)}
.notes h3{font:600 15px/1.3 var(--sans);margin:0 0 6px}
.notes p{margin:0;font-size:15px;color:var(--ink-2);text-wrap:pretty}
code{font:400 .875em var(--mono);background:var(--sunk);padding:1px 5px;border-radius:4px;color:var(--ink)}
footer{border-top:1px solid var(--rule);padding:24px 0 48px;color:var(--ink-3);font-size:13px}
@media (max-width:860px){.notes{grid-template-columns:minmax(0,1fr);gap:24px}.vs{grid-template-columns:minmax(0,1fr)}.trace{padding:24px 20px}}
@media (max-width:760px){.wrap{padding:0 16px}.hero{padding:44px 0 28px}header nav a{padding:8px}
table.runs,table.runs tbody,table.runs tr,table.runs th,table.runs td{display:block;width:auto}
table.runs thead{display:none}table.runs tbody th{width:auto}.brand small{display:none}header nav a{white-space:nowrap}table.runs tbody tr{border-top:1px solid var(--rule-2)}table.runs tbody tr:first-child{border-top:0}
table.runs tbody th{border-top:0;padding-bottom:6px}table.runs td{border-left:0}
table.runs td::before{display:block;padding:12px 20px 0;font:500 13px var(--sans);color:var(--ink-3)}
table.runs td:nth-of-type(1)::before{content:"x86_64"}table.runs td:nth-of-type(2)::before{content:"aarch64le"}}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style></head><body>
<header><div class="wrap"><a class="brand" href="#">{{MARK}}<span>unsnarl</span><small>for QNX 8.0</small></a>
<nav aria-label="Sections"><a href="#trace">Kernel trace</a><a href="#runs">Runs</a><a href="#how">Check it</a></nav></div></header>
<main class="wrap">
<section class="hero">
<h1>Find the IPC deadlock before it ships.</h1>
<p class="lede">Unsnarl reads every thread&rsquo;s blocking state on a QNX 8.0 target, builds the wait-for graph and names deadlocks, priority inversions and lost replies. Every run on this page was recorded on a real QNX target and re-checked by a second implementation on the host.</p>
<p class="proof"><span class="okt"><b>{{TOTAL_V}}</b> of <b>{{TOTAL_N}}</b> snapshots re-derived identically</span><span><b>{{RUNS}}</b> recorded runs</span><span>x86_64 and aarch64le</span></p>
</section>
{{TRACE}}
<section id="runs"><div class="runs-h"><h2>Every recorded run</h2><p>Choose a run to replay it. The graph, findings and timeline are the recorded snapshots, not a mock-up.</p></div>
<div class="tbl"><table class="runs"><thead><tr><th scope="col"><b>Scenario</b><span>What the lab or the system was doing</span></th>{{HEADS}}</tr></thead><tbody>
{{ROWS}}
</tbody></table></div></section>
<section id="how" class="notes">
<div><h3>Check it yourself</h3><p>Each page is rendered from <code>docs/site/data/&lt;arch&gt;/&lt;run&gt;.ndjson.gz</code>. Run <code>python3 host/unsnarl.py verify</code> on any of them to recompute every verdict.</p></div>
<div><h3>What a page shows</h3><p>Every snapshot was verified. Long runs embed every Nth snapshot plus each change of verdict, to keep pages light.</p></div>
<div><h3>Limits</h3><p>Both targets are virtual machines; the Arm one is emulated, not a physical board. Sampling misses waits shorter than its interval; the kernel trace covers message passing but carries no priorities or mutex owners.</p></div>
</section></main>
<footer><div class="wrap">Unsnarl · MIT licence · generated from target evidence by <code>scripts/build_site.py</code></div></footer>
</body></html>
"""

if __name__ == "__main__":
    main()
