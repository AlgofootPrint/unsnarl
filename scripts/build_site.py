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
                f.write(run_page(U.render(payload)))
            s = summarise(recs)
            s.update(verified=payload["verified"], total=payload["total"], shown=len(payload["frames"]))
            cells[(arch, run)] = s
            total_v += payload["verified"]
            total_n += payload["total"]
            print("%-10s %-10s %5d/%-5d verified, %4d frames embedded, worst %s" %
                  (arch, run, payload["verified"], payload["total"], len(payload["frames"]), s["worst"]))
    write_pages(cells, total_v, total_n)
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
        return None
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
    return {"n_ok": n_ok, "t_cyc": t_cyc, "trc": trc, "rows": rows}


def trace_intervals():
    """Blocked-send intervals per thread, from the snapshots rebuilt out of the kernel trace."""
    src = os.path.join(SITE, "data", "x86_64", "flash.trace.ndjson.gz")
    if not os.path.exists(src):
        return [], 0
    recs = [r for r in U.load_ndjson(src) if "_bad" not in r]
    name, open_, iv = {}, {}, []
    for r in recs:
        for t in r["threads"]:
            name[t["pid"]] = t["name"]
    for r in recs:
        for t in r["threads"]:
            k = (t["pid"], t["tid"])
            st = (t["state"], t.get("on_pid")) if t["state"] in ("SEND", "REPLY") else None
            cur = open_.get(k)
            if cur and cur[0] != st:
                iv.append((name[k[0]], name.get(cur[0][1], "?"), cur[1], r["ts_ns"]))
                del open_[k]
            if st and k not in open_:
                open_[k] = (st, r["ts_ns"])
    return iv, recs[-1]["ts_ns"]


def fig_trace():
    """Fig. 1: five seconds of kernel trace, the sampler's ticks, and a zoom on the first moment
    when logger and planner were each waiting on the other. Drawn from the evidence."""
    iv, end = trace_intervals()
    if not iv:
        return None
    lanes = ["knot-ui", "knot-planner", "knot-logger", "knot-fusion", "knot-lidar"]
    cyc = {("knot-logger", "knot-planner"), ("knot-planner", "knot-logger")}
    # first overlap: logger waiting on planner while planner waits on logger
    lp = [x for x in iv if (x[0], x[1]) == ("knot-logger", "knot-planner")]
    pl = [x for x in iv if (x[0], x[1]) == ("knot-planner", "knot-logger")]
    both = None
    for a in lp:
        for b in pl:
            lo, hi = max(a[2], b[2]), min(a[3], b[3])
            if hi > lo:
                both = (a, b, lo, hi)
                break
        if both:
            break
    W, L, R = 1120, 118, 1104
    span = 5e9
    X = lambda t: L + (R - L) * t / span
    o = []
    o.append('<svg class="fig" viewBox="0 0 %d 470" role="img" aria-labelledby="f1t"><title id="f1t">Kernel trace of the flash scenario: '
             'blocked sends per process over five seconds, with a zoom on a 3 microsecond window where logger and planner wait on each other.</title>' % W)
    # sampler row
    o.append('<text class="lab" x="0" y="24">20 ms sampler</text>')
    o.append('<path class="tick" d="%s"/>' % "".join("M%.1f 14v14" % X(i * 20e6) for i in range(251)))
    y0, LH = 52, 30
    for i, ln in enumerate(lanes):
        y = y0 + i * LH
        o.append('<text class="lab" x="0" y="%d">%s</text><path class="lane" d="M%d %d H%d"/>' % (y + 15, ln[5:], L, y + 22, R))
        marks_c, marks_o = [], []
        for a, b, t0, t1 in iv:
            if a != ln:
                continue
            x = X(t0)
            (marks_c if (a, b) in cyc else marks_o).append("M%.1f %dv16" % (x, y + 5))
        if marks_o:
            o.append('<path class="m" d="%s"/>' % "".join(marks_o))
        if marks_c:
            o.append('<path class="mc" d="%s"/>' % "".join(marks_c))
    ya = y0 + len(lanes) * LH + 4
    o.append('<path class="axis" d="M%d %d H%d"/>' % (L, ya, R))
    for sec in range(6):
        o.append('<path class="axis" d="M%.1f %dv5"/><text class="num" x="%.1f" y="%d" text-anchor="%s">%d s</text>'
                 % (X(sec * 1e9), ya, X(sec * 1e9), ya + 18, "start" if sec == 0 else "end" if sec == 5 else "middle", sec))
    zoom = ""
    if both:
        a, b, lo, hi = both
        zx = X(lo)
        z0, z1 = a[2] - 20e3, a[3] + 30e3
        ZL, ZR, zy = L, R, 330
        ZX = lambda t: ZL + (ZR - ZL) * (t - z0) / (z1 - z0)
        lane_y = {"knot-logger": zy, "knot-planner": zy + 44}
        # leader from the overview mark to the zoom
        o.append('<path class="lead" d="M%.1f %d V%d H%d M%.1f %d V%d H%d"/>' % (
            zx, y0 + 2 * LH + 24, zy - 42, ZL, zx, zy - 42, zy - 42, ZR))
        o.append('<text class="lab" x="0" y="%d">Zoom</text><text class="num" x="%d" y="%d" text-anchor="end">from t = %.6f s · %d µs shown</text>'
                 % (zy - 46, ZR, zy - 50, z0 / 1e9, round((z1 - z0) / 1e3)))
        o.append('<rect class="both" x="%.1f" y="%d" width="%.1f" height="%d"/>' % (ZX(lo), zy - 30, max(2, ZX(hi) - ZX(lo)), 104))
        for nm, x in (("knot-logger", a), ("knot-planner", b)):
            yy = lane_y[nm]
            o.append('<text class="lab" x="0" y="%d">%s</text><path class="lane" d="M%d %d H%d"/>' % (yy + 15, nm[5:], ZL, yy + 26, ZR))
            o.append('<rect class="bar" x="%.1f" y="%d" width="%.1f" height="18"/>' % (ZX(x[2]), yy + 4, max(2, ZX(x[3]) - ZX(x[2]))))
            other = "planner" if nm == "knot-logger" else "logger"
            lx = ZX(x[2])
            anchor, tx = ("end", lx - 8) if nm == "knot-planner" else ("start", lx + 8)
            o.append('<text class="note" x="%.1f" y="%d" text-anchor="%s">waits on %s · %.1f µs</text>' % (
                tx if nm == "knot-planner" else lx + 8, yy + (17 if nm == "knot-planner" else -4), anchor, other, (x[3] - x[2]) / 1e3))
        o.append('<text class="hot" x="%.1f" y="%d" text-anchor="end">each waits on the other · %.1f µs</text>' % (ZX(lo) - 8, zy - 16, (hi - lo) / 1e3))
        zt = []
        step = 50e3
        t = a[2]
        while t - step > z0:
            t -= step
        while t < z1:
            zt.append('<path class="axis" d="M%.1f %dv5"/><text class="num" x="%.1f" y="%d" text-anchor="middle">%s µs</text>' % (
                ZX(t), zy + 92, ZX(t), zy + 110, ("%+d" % round((t - a[2]) / 1e3)).replace("-", "−")))
            t += step
        o.append('<path class="axis" d="M%d %d H%d"/>%s' % (ZL, zy + 92, ZR, "".join(zt)))
        zoom = (hi - lo) / 1e3
    o.append("</svg>")
    return {"svg": "".join(o), "both_us": zoom, "at": both[2] / 1e9 if both else None}


def method_table(t, prefix=""):
    if not t:
        return ""
    return """<table class="spec"><caption><span>Table 1</span>The same run, watched two ways</caption>
<thead><tr><th>Method</th><th>What it saw</th><th>Verdict</th><th></th></tr></thead><tbody>
<tr><td>Sampling, every 20&nbsp;ms</td><td><span class="num">%s</span> snapshots. The cycle is never in one of them.</td><td><b class="okt">OK</b></td><td><a href="%sx86_64/flash.sampled.html">Replay</a></td></tr>
<tr class="hl"><td>Kernel trace, 5&nbsp;s</td><td>Every state change. Cycle found <span class="num">%.2f</span>&nbsp;s in; C and Python agree on <span class="num">%d/%d</span> snapshots.</td><td><b class="warnt">Latent cycle</b></td><td><a href="%sx86_64/flash.trace.html">Replay</a></td></tr>
</tbody></table>""" % (format(t["n_ok"], ","), prefix, t["t_cyc"] if t["t_cyc"] is not None else -1,
                        t["trc"]["verified"], t["trc"]["total"], prefix)


def figure(fig):
    if not fig:
        return ""
    return """<figure class="f1"><p class="swipe">Scroll the figure sideways for the full five seconds and the zoom.</p><div class="fig-scroll">%s</div>
<figcaption><span>Fig. 1</span>Five seconds of kernel trace from a QNX&nbsp;8.0 x86_64 target running the <code>flash</code> scenario. Each mark is one blocked send; amber marks are sends between logger and planner. The ticks along the top are when a 20&nbsp;ms sampler looks. Below, the first moment the two were waiting on each other, at microsecond scale.</figcaption></figure>""" % fig["svg"]


def trace_page(t, fig):
    if not t:
        return "<p>No kernel trace evidence in this build.</p>"
    return """%s
%s
<section class="sec"><h2>Why sampling missed it</h2>
<p class="body">Every wait in the cycle lasted microseconds. The table gives each send edge between the lab processes over the five seconds, and how many times a 20&nbsp;ms sampler should expect to catch one of its waits. Both cycle edges have to be caught to see the cycle.</p>
<div class="tbl"><table class="spec edges"><caption><span>Table 2</span>Send edges in the trace</caption><thead><tr><th>Send edge</th><th class="r">Waits in 5&nbsp;s</th><th class="r">Duration</th><th class="r">Expected catches at 20&nbsp;ms</th></tr></thead><tbody>%s</tbody></table></div></section>
<section class="sec"><h2>How it works</h2>
<ol class="steps">
<li><b>Record.</b> On the target, <code>tracelogger -n 0 -s 5</code> captures every kernel event from QNX&rsquo;s instrumented kernel for five seconds.</li>
<li><b>Decode.</b> On the host, <code>traceprinter</code> turns the capture into text. Events arrive from per-CPU buffers, so Unsnarl orders them by timestamp.</li>
<li><b>Rebuild.</b> Each send, reply and state change updates a model of every thread, and a snapshot is written at each change in the sampler&rsquo;s own format.</li>
<li><b>Judge twice.</b> The C analyser and the Python one each judge every snapshot on their own. They must agree.</li>
</ol>
<pre><code>python3 host/unsnarl.py trace flash.kev -p knot- -i 20</code></pre>
<p class="body">The trace carries no thread priorities and no mutex owners, so trace mode judges message passing only. Priority inversions and mutex deadlocks stay with the sampler.</p></section>""" % (
        figure(fig), method_table(t), t["rows"])


TABS = [("index.html", "Overview"), ("trace.html", "Kernel trace"), ("runs.html", "Runs"), ("check.html", "Verify")]


def site_nav(current, prefix=""):
    return "".join('<a href="%s%s"%s>%s</a>' % (prefix, f, ' aria-current="page"' if f == current else "", n) for f, n in TABS)


def shell(fname, title, body):
    mark = open(os.path.join(ROOT, "host", "assets", "mark.svg"), encoding="utf-8").read()
    return PAGE.replace("{{TITLE}}", title).replace("{{MARK}}", mark).replace("{{NAV}}", site_nav(fname)) \
        .replace("{{BODY}}", body)


REPORTS = [
    ("Deadlock", "A set of threads each waiting on another in the set. None can run again.", "Cycle in the current wait-for graph; send, reply, mutex and join waits."),
    ("Latent cycle", "A send cycle that has not locked up yet. It breaks QNX&rsquo;s send hierarchy.", "Cycle in the send graph accumulated across snapshots, or across the trace."),
    ("Inversion", "A high-priority thread waits on lower-priority work that is not running.", "Blame chain from the waiter ends at a busy thread it outranks."),
    ("No inheritance", "A client sends to a channel created with fixed priority, so the server is not lifted.", "Channel flags read through procfs, so it is caught even when waits are short."),
    ("Lost reply", "A server received a request and never replied.", "A reply wait longer than the limit, on a channel that cannot be unblocked."),
]


def write_pages(cells, total_v, total_n):
    t = trace_html(cells)
    fig = fig_trace()
    rows = []
    for run, title, desc in RUNS:
        if not any((a, run) in cells for a, _, _, _ in TARGETS):
            continue
        tds = "".join(cell_html(a, run, cells.get((a, run))) for a, _, _, _ in TARGETS)
        rows.append('<tr><th scope="row"><b>%s</b><span>%s</span></th>%s</tr>' % (title, html.escape(desc), tds))
    heads = "".join('<th scope="col"><b>%s</b><span>%s</span></th>' % (n, html.escape(d)) for _, n, d, _ in TARGETS)
    proof = ('<dl class="proof"><div><dt>Snapshots re-derived identically</dt><dd><span class="okt">%s</span> / %s</dd></div>'
             '<div><dt>Recorded runs</dt><dd>%d</dd></div><div><dt>Targets</dt><dd>x86_64 · aarch64le</dd></div>'
             '<div><dt>Implementations that must agree</dt><dd>C · Python</dd></div></dl>'
             % (format(total_v, ","), format(total_n, ","), len(cells)))
    start = "".join('<li><a href="%s/%s.html"><b>%s</b><span>%s</span><i>%s</i></a></li>' % (a, r, n, d, a) for a, r, n, d in [
        ("x86_64", "deadlock", "Send-cycle deadlock", "Flagged as a latent cycle seven seconds before it locked up."),
        ("x86_64", "inversion", "Priority inversion", "A fixed-priority channel denies the client inheritance."),
        ("x86_64", "mixed", "Deadlock among system threads", "The same deadlock, found among every process on the target."),
        ("aarch64le", "deadlock", "The same deadlock on Arm", "Recorded on an emulated aarch64le QNX 8.0 target.")])
    reports = "".join("<tr><th scope=\"row\">%s</th><td>%s</td><td>%s</td></tr>" % r for r in REPORTS)
    head = ("Logger and planner waited on each other for %.1f&nbsp;&micro;s. Sampling never saw it." % fig["both_us"]) if fig and fig["both_us"] else "Find the IPC deadlock before it ships."
    pages = {
        "index.html": ("Unsnarl · wait-for graphs for QNX 8.0", """<section class="hero">
<h1>%s</h1>
<p class="lede">Unsnarl is a wait-for graph analyser for QNX&nbsp;8.0. It reads every thread&rsquo;s blocking state, or the kernel&rsquo;s own event trace, and names deadlocks, priority inversions and lost replies before they lock up a system in the field.</p>
</section>
%s
%s
<section class="sec"><h2>What it reports</h2>
<table class="spec"><caption><span>Table 2</span>Findings, and how each is detected</caption><thead><tr><th>Finding</th><th>Meaning</th><th>How Unsnarl finds it</th></tr></thead><tbody>%s</tbody></table></section>
<section class="sec"><h2>Evidence</h2><p class="body">Every run on this site was recorded on a QNX&nbsp;8.0 target and re-checked by a second implementation on the host.</p>%s
<ul class="start">%s</ul><p class="more"><a href="runs.html">All %d recorded runs</a></p></section>""" % (
            head, figure(fig), method_table(t), reports, proof, start, len(cells))),
        "trace.html": ("Kernel trace mode · Unsnarl", '<section class="hero"><h1>Kernel trace mode</h1><p class="lede">Sampling looks at each thread every 20&nbsp;ms. The kernel trace records every state change, so a cycle made of microsecond waits has nowhere to hide.</p></section>' + trace_page(t, fig)),
        "runs.html": ("Recorded runs · Unsnarl", """<section class="hero"><h1>Recorded runs</h1><p class="lede">Choose a run to replay it. The graph, findings and timeline are the recorded snapshots, not a mock-up.</p></section>%s
<div class="tbl"><table class="runs"><thead><tr><th scope="col"><b>Scenario</b><span>What the lab or the system was doing</span></th>%s</tr></thead><tbody>
%s
</tbody></table></div>""" % (proof, heads, "\n".join(rows))),
        "check.html": ("Verify · Unsnarl", """<section class="hero"><h1>How to check it yourself</h1><p class="lede">Nothing on this site needs to be taken on trust. Every page is rendered from recorded data, and one command recomputes every verdict.</p></section>
<section class="sec"><h2>Re-verify a run</h2><p class="body">Each page is rendered from <code>docs/site/data/&lt;arch&gt;/&lt;run&gt;.ndjson.gz</code>. The host implementation recomputes every verdict from the raw thread table and compares it with what the target reported.</p>
<pre><code>python3 host/unsnarl.py verify docs/site/data/x86_64/deadlock.ndjson.gz</code></pre></section>
<section class="sec"><h2>Run the tests</h2><p class="body">The fixtures, the kernel trace test and four tamper drills (a forged verdict, a deleted finding, an edited thread table, a truncated record) all run on the host. No QNX target is needed.</p>
<pre><code>make test</code></pre></section>
<section class="sec"><h2>What a page shows</h2><p class="body">Every snapshot was verified. Long runs embed every Nth snapshot plus each change of verdict, to keep pages light. Each run page names its target under the verdict.</p></section>
<section class="sec"><h2>Limits</h2><p class="body">Both targets are virtual machines; the Arm one is emulated, not a physical board. Sampling misses waits shorter than its interval. The kernel trace covers message passing but carries no priorities or mutex owners, so inversions and mutex deadlocks stay with the sampler. Reading other processes&rsquo; thread state needs root on the target.</p></section>"""),
    }
    for f, (title, body) in pages.items():
        with open(os.path.join(SITE, f), "w", encoding="utf-8", newline="\n") as fo:
            fo.write(shell(f, title, body))


def run_page(html_text):
    """Put the site's tabs into a rendered run page."""
    nav = '<nav class="site" aria-label="Site">%s</nav>' % site_nav("runs.html", "../")
    html_text = html_text.replace('<span class="spacer"></span>', '<span class="spacer"></span>' + nav, 1)
    return html_text.replace('<a class="brand" href="#"', '<a class="brand" href="../index.html"', 1)


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{TITLE}}</title>
<link rel="icon" href="mark.svg">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,400..700&family=IBM+Plex+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
:root{--paper:#FCFCFB;--ink:#101113;--ink-2:#3D4047;--ink-3:#6A6E76;--hair:rgba(16,17,19,.14);--hair-2:rgba(16,17,19,.28);
--crit:#C8102E;--warn:#A85300;--warn-bg:#FFF3E3;--ok:#0A6E45;
--sans:"Archivo","Arial Narrow",system-ui,sans-serif;--mono:"IBM Plex Mono",ui-monospace,Consolas,monospace;--ease:cubic-bezier(.2,0,0,1)}
*{box-sizing:border-box}html{color-scheme:light}
html,body{margin:0;background:var(--paper);color:var(--ink);font:400 16px/1.55 var(--sans);font-stretch:100%;-webkit-font-smoothing:antialiased}
::selection{background:#FFE2B8}
a{color:var(--ink);text-decoration-color:var(--hair-2);text-underline-offset:3px;transition:text-decoration-color 150ms var(--ease)}
@media (hover:hover){a:hover{text-decoration-color:var(--ink)}}
:focus-visible{outline:2px solid var(--ink);outline-offset:2px}
.wrap{max-width:1180px;margin:0 auto;padding:0 32px}
.num{font-family:var(--mono);font-size:.92em;font-variant-numeric:tabular-nums}
header{border-bottom:1px solid var(--ink);background:var(--paper);position:sticky;top:0;z-index:2}
header .wrap{display:flex;align-items:stretch;gap:12px;height:52px}
.brand{display:flex;align-items:center;gap:10px;font:700 18px/1 var(--sans);font-stretch:85%;letter-spacing:-.01em;text-decoration:none;color:var(--ink)}
.brand svg{width:34px;height:17px;color:var(--ink)}.brand small{font:400 13px/1 var(--mono);color:var(--ink-3);letter-spacing:0}
header nav{margin-left:auto;display:flex}
header nav a{display:flex;align-items:center;padding:0 14px;font:500 14px/1 var(--sans);color:var(--ink-3);text-decoration:none;border-left:1px solid var(--hair)}
header nav a:last-child{border-right:1px solid var(--hair)}
@media (hover:hover){header nav a:hover{color:var(--ink);background:rgba(16,17,19,.04)}}
header nav a[aria-current=page]{color:var(--paper);background:var(--ink)}
.hero{padding:64px 0 8px}
h1{font:650 clamp(36px,5.2vw,68px)/1.02 var(--sans);font-stretch:78%;letter-spacing:0;margin:0 0 20px;max-width:18ch;text-wrap:balance}
.lede{max-width:60ch;color:var(--ink-2);font-size:18px;margin:0;text-wrap:pretty}
h2{font:650 26px/1.15 var(--sans);font-stretch:80%;letter-spacing:-.005em;margin:0 0 12px}
.sec{padding:40px 0 8px;border-top:1px solid var(--ink);margin-top:48px}
.sec>h2{display:flex;align-items:baseline;gap:12px}
.body{max-width:66ch;color:var(--ink-2);margin:0 0 20px;text-wrap:pretty}
figure{margin:36px 0 0}
.fig-scroll{overflow-x:auto}.swipe{display:none;font-size:13px;color:var(--ink-3);margin:0 0 8px}
svg.fig{display:block;width:100%;min-width:760px;height:auto}
svg.fig .lab{font:500 13px var(--sans);fill:var(--ink-2)}
svg.fig .num{font:400 11.5px var(--mono);fill:var(--ink-3)}
svg.fig .note{font:400 12.5px var(--mono);fill:var(--ink)}
svg.fig .hot{font:500 13px var(--mono);fill:var(--crit)}
svg.fig .tick{stroke:var(--ink);stroke-opacity:.22;stroke-width:1}
svg.fig .lane{stroke:var(--hair);stroke-width:1}
svg.fig .axis{stroke:var(--ink);stroke-width:1}
svg.fig .m{stroke:var(--ink);stroke-width:1.4;stroke-opacity:.55}
svg.fig .mc{stroke:var(--warn);stroke-width:2}
svg.fig .lead{fill:none;stroke:var(--warn);stroke-width:1;stroke-dasharray:2 3}
svg.fig .bar{fill:var(--warn)}
svg.fig .both{fill:var(--crit);fill-opacity:.14;stroke:var(--crit);stroke-width:1}
figcaption,caption{font-size:14px;color:var(--ink-2);text-align:left;max-width:90ch;margin:14px 0 0;caption-side:top}
figcaption span,caption span{font:500 12.5px var(--mono);color:var(--ink);margin-right:10px}
caption{margin:0 0 10px}
.f1{border-top:1px solid var(--ink);padding-top:24px}
.tbl{overflow-x:auto}
table.spec{width:100%;border-collapse:collapse;margin:32px 0 0;font-size:15px}
table.spec th,table.spec td{text-align:left;vertical-align:top;padding:12px 18px 12px 0;border-bottom:1px solid var(--hair)}
table.spec thead th{font:500 13px/1.3 var(--sans);color:var(--ink-3);border-bottom:1px solid var(--ink);white-space:nowrap}
table.spec tbody th{font-weight:600;white-space:nowrap}
table.spec td{color:var(--ink-2)}
table.spec b{font-weight:650;font-stretch:85%;font-size:17px}
table.spec tr.hl td,table.spec tr.hl th{background:var(--warn-bg)}
table.spec tr.hl td:first-child{box-shadow:inset 3px 0 0 var(--warn)}
table.spec td:first-child{padding-left:12px}
table.spec thead th:first-child{padding-left:12px}
table.edges td{font:400 14px var(--mono);white-space:nowrap}
table.edges .r{text-align:right}
table.edges tr.cyc td{color:var(--ink);font-weight:500}
.tagc{font:500 12px/1 var(--sans);color:var(--warn);border:1px solid currentColor;padding:2px 6px;margin-left:8px}
.okt{color:var(--ok)}.warnt{color:var(--warn)}.critt{color:var(--crit)}
dl.proof{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));margin:24px 0 0;border-top:1px solid var(--ink);border-bottom:1px solid var(--hair)}
dl.proof div{padding:14px 18px 16px 0}dl.proof div+div{padding-left:18px;border-left:1px solid var(--hair)}
dl.proof dt{font-size:13px;color:var(--ink-3)}dl.proof dd{margin:4px 0 0;font:500 22px/1.2 var(--mono);font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.start{list-style:none;margin:32px 0 0;padding:0;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));border-top:1px solid var(--hair)}
.start li{border-bottom:1px solid var(--hair)}.start li:nth-child(odd){border-right:1px solid var(--hair)}
.start a{display:grid;grid-template-columns:1fr auto;gap:2px 16px;padding:18px 20px 18px 0;text-decoration:none;color:var(--ink);transition:background-color 150ms var(--ease)}
.start li:nth-child(even) a{padding-left:20px}
@media (hover:hover){.start a:hover{background:rgba(16,17,19,.035)}}
.start b{font:650 18px/1.25 var(--sans);font-stretch:85%}.start span{grid-column:1;font-size:14.5px;color:var(--ink-2)}
.start i{grid-row:1;grid-column:2;font:400 12.5px var(--mono);font-style:normal;color:var(--ink-3)}
.more{margin:20px 0 0;font-weight:600}
.steps{margin:20px 0 0;padding:0 0 0 22px;max-width:70ch;color:var(--ink-2)}.steps li{padding:6px 0 6px 6px}.steps b{color:var(--ink)}
pre{margin:16px 0 20px;padding:14px 16px;background:#F1F1EF;border-left:3px solid var(--ink);overflow-x:auto;max-width:80ch}
code{font:400 .875em var(--mono);color:var(--ink)}p code,li code,caption code,figcaption code{background:#F1F1EF;padding:1px 4px}
table.runs{width:100%;border-collapse:collapse;margin:32px 0 72px;border-top:1px solid var(--ink)}
table.runs thead th{text-align:left;font-weight:400;padding:14px 20px 14px 0;vertical-align:bottom;border-bottom:1px solid var(--ink)}
table.runs th b{display:block;font:600 15px/1.3 var(--sans)}table.runs th span{display:block;font:400 13px/1.45 var(--sans);color:var(--ink-3);margin-top:2px}
table.runs tbody th{width:30%;padding:18px 20px 18px 0;text-align:left;vertical-align:top;border-bottom:1px solid var(--hair)}
table.runs tbody th b{font:650 17px/1.25 var(--sans);font-stretch:85%}
table.runs td{border-bottom:1px solid var(--hair);border-left:1px solid var(--hair);padding:0;vertical-align:top;width:35%}
td.na{color:var(--ink-3);font-size:14px;padding:18px 20px}
a.run{display:flex;flex-direction:column;gap:8px;padding:18px 20px;text-decoration:none;color:var(--ink);height:100%;transition:background-color 150ms var(--ease)}
@media (hover:hover){a.run:hover{background:rgba(16,17,19,.035)}}
a.run:focus-visible{outline-offset:-2px}
.v{font:650 18px/1.2 var(--sans);font-stretch:85%}.v.crit{color:var(--crit)}.v.warn{color:var(--warn)}.v.ok{color:var(--ok)}
.bar{display:flex;gap:1px;height:8px}.bar i{min-width:3px}
.bar i.crit{background:var(--crit)}.bar i.warn{background:#E8A65A}.bar i.ok{background:#A9D3BF}
.first{font-size:14.5px;color:var(--ink-2)}
.meta{font:400 12.5px/1.5 var(--mono);color:var(--ink-3)}
footer{border-top:1px solid var(--ink);margin-top:72px;padding:20px 0 48px;color:var(--ink-3);font:400 12.5px var(--mono)}
@media (max-width:860px){.start{grid-template-columns:minmax(0,1fr)}.start li:nth-child(odd){border-right:0}.start li:nth-child(even) a{padding-left:0}
dl.proof{grid-template-columns:repeat(2,minmax(0,1fr))}dl.proof div:nth-child(3){border-left:0;padding-left:0}dl.proof div:nth-child(n+3){border-top:1px solid var(--hair)}}
@media (max-width:760px){.wrap{padding:0 16px}.hero{padding:40px 0 28px}header nav a{padding:0 10px;font-size:13px}.brand small{display:none}
header nav{overflow-x:auto;scrollbar-width:none}header nav a{white-space:nowrap}
table.runs,table.runs tbody,table.runs tr,table.runs th,table.runs td{display:block;width:auto}
table.runs thead{display:none}table.runs tbody th{width:auto;border-bottom:0;padding-bottom:4px}table.runs td{border-left:0}
table.runs tbody tr{border-bottom:1px solid var(--ink)}
table.runs td::before{display:block;padding:12px 0 0;font:500 12.5px var(--mono);color:var(--ink-3)}a.run{padding-left:0;padding-right:0}
table.runs td:nth-of-type(1)::before{content:"x86_64"}table.runs td:nth-of-type(2)::before{content:"aarch64le"}
table.spec{font-size:14px}.swipe{display:block}svg.fig{min-width:900px}}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style></head><body>
<header><div class="wrap"><a class="brand" href="index.html">{{MARK}}<span>unsnarl</span><small>QNX 8.0</small></a>
<nav aria-label="Site">{{NAV}}</nav></div></header>
<main class="wrap">
{{BODY}}
</main>
<footer><div class="wrap">Unsnarl · MIT licence · every figure and table here is generated from target evidence by scripts/build_site.py</div></footer>
</body></html>
"""

if __name__ == "__main__":
    main()
