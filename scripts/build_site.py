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
    ("flash.live", "Microsecond cycle · live kernel trace", "The flash scenario traced live: one-second tracelogger windows streamed to the host and judged as they arrived."),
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
            sj = os.path.join(src, run + ".sites.json")
            if os.path.exists(sj):
                shutil.copy(sj, os.path.join(out, run + ".sites.json"))


def summarise(recs):
    counts, first, kinds = {}, {}, {}
    t0 = 0 if recs[0].get("source") == "trace" else recs[0]["ts_ns"]   # trace times count from the trace start
    for r in recs:
        if "_bad" in r:
            continue
        v = r["report"]["verdict"]
        counts[v] = counts.get(v, 0) + 1
        for k in {f["kind"] for f in r["report"]["findings"]}:
            kinds[k] = kinds.get(k, 0) + 1
        for f in r["report"]["findings"]:
            first.setdefault(f["kind"], (r["ts_ns"] - t0) / 1e9)
    worst = min(counts, key=ORDER.index)
    caps = sorted(r.get("capture_us", 0) for r in recs if "_bad" not in r)
    threads = sorted(len(r["threads"]) for r in recs if "_bad" not in r)
    return {"counts": counts, "first": first, "kinds": kinds, "n": sum(counts.values()), "worst": worst, "cap_med": caps[len(caps) // 2],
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
            sj = os.path.join(SITE, "data", arch, run + ".sites.json")
            sites = json.load(open(sj, encoding="utf-8")) if os.path.exists(sj) else None
            payload = U.build_payload(recs, "%s · %s" % (title, tname), every, "%s · %s" % (tname, tdesc.split(",")[0]), sites)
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


def proof_line(total_v, total_n, nruns):
    return ('<p class="proofline"><b>%s of %s</b> recorded snapshots re-checked identically by a second, independent '
            'implementation, across <b>%d runs</b> on x86_64 and Arm. <a href="check.html">Check it yourself</a></p>'
            % (format(total_v, ","), format(total_n, ","), nruns))


def tile_text(arch, run, s):
    f, k, n = s["first"], s["kinds"], s["n"]
    if run in ("deadlock", "mixed") and "DEADLOCK" in f and "LATENT_CYCLE" in f:
        lead = "Among %d threads: w" % s["threads"] if run == "mixed" else "W"
        return "%sarned at %.1f&nbsp;s, locked up at %.1f&nbsp;s." % (lead, f["LATENT_CYCLE"], f["DEADLOCK"])
    if run == "inversion" and "NO_INHERIT" in k:
        return "Missing priority inheritance flagged in %s of %s snapshots." % (format(k["NO_INHERIT"], ","), format(n, ","))
    if run == "flash.live" and "LATENT_CYCLE" in f:
        return "Found %.2f&nbsp;s into a live trace, while it was still running." % f["LATENT_CYCLE"]
    if run == "flash.trace" and "LATENT_CYCLE" in f:
        return "Found %.2f&nbsp;s into a 5&nbsp;s kernel trace. Sampling saw nothing." % f["LATENT_CYCLE"]
    if run == "lostreply" and "LOST_REPLY" in f:
        return "Flagged at %.1f&nbsp;s, once the reply was 2&nbsp;s overdue." % f["LOST_REPLY"]
    if run == "mutex" and "DEADLOCK" in f:
        return "Locked from the first snapshot; both owners named."
    if run == "latent.trace" and "LATENT_CYCLE" in f:
        return "Loop found %.2f&nbsp;s into the kernel trace." % f["LATENT_CYCLE"]
    if "LATENT_CYCLE" in f and "DEADLOCK" not in f:
        return "Loop seen at %.1f&nbsp;s. Nothing locked up, so it is a warning." % f["LATENT_CYCLE"]
    c = s["counts"]
    if c.get("INCOMPLETE") and len(c) <= 2 and c.get("OK", 0) + c["INCOMPLETE"] == n:
        return ("Clean, except %d snapshots where a lock owner could not be read. Those are marked incomplete, not OK."
                % c["INCOMPLETE"])
    if c.get("OK") == n:
        return "Clean in all %s snapshots%s." % (format(n, ","), ": the loop was never seen" if run == "flash.sampled" else "")
    return "%s snapshots." % format(n, ",")


PLAIN = {  # run -> (plain title, technical name)
    "deadlock": ("Two programs waiting on each other", "Send-cycle deadlock"),
    "latent": ("A loop that has not frozen yet", "Latent send cycle"),
    "inversion": ("Urgent work stuck behind slow work", "Priority inversion"),
    "inherit": ("The same load, handled correctly", "Priority inheritance, for contrast"),
    "lostreply": ("A server that never answers", "Lost reply"),
    "mutex": ("Two threads taking locks in opposite order", "Mutex lock-order deadlock"),
    "healthy": ("Everything working as it should", "Healthy pipeline"),
    "system": ("A whole QNX system, nothing planted", "Whole system, unscoped"),
    "mixed": ("The deadlock, hidden in a whole system", "Deadlock among system threads"),
    "flash.sampled": ("A microsecond loop, checked every 20 ms", "Sampled"),
    "flash.trace": ("The same loop, read from the kernel trace", "Kernel trace"),
    "flash.live": ("The same loop, traced live", "Live kernel trace"),
    "latent.trace": ("The ordinary loop, read from the kernel trace", "Kernel trace"),
}
GROUPS = [("Problems Unsnarl catches", "Each lab scenario plants one kind of bug on purpose.", ["deadlock", "latent", "inversion", "lostreply", "mutex"]),
          ("Real systems", "Every process on the target, not just the lab.", ["system", "mixed"]),
          ("Healthy, for contrast", "Runs that should come back clean, and do.", ["healthy", "inherit"]),
          ("Kernel trace", "The same scenario watched by sampling and by the kernel trace.", ["flash.sampled", "flash.trace", "flash.live", "latent.trace"])]
TILES = [("x86_64", "deadlock"), ("x86_64", "inversion"), ("x86_64", "flash.trace"),
         ("x86_64", "lostreply"), ("x86_64", "mixed"), ("aarch64le", "deadlock")]
DEMOS = [("x86_64/deadlock.html", "Deadlock", "Send-cycle deadlock · x86_64"),
         ("x86_64/inversion.html", "Inversion", "Priority inversion · x86_64"),
         ("x86_64/flash.trace.html", "Kernel trace", "Microsecond cycle, from the kernel trace · x86_64"),
         ("x86_64/lostreply.html", "Lost reply", "Lost reply · x86_64")]
REPLAY_ICON = ('<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8a5 5 0 1 0 1.6-3.7M3 2.5v3h3" fill="none" '
               'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>')


def vbar(s):
    return "".join('<i class="%s" style="flex:%d"></i>' % (TONE[v], s["counts"][v]) for v in ORDER if v in s["counts"])


def verdict_word(run, s):
    return "Latent cycle" if run.endswith((".trace", ".live")) and "LATENT_CYCLE" in s["first"] else WORD[s["worst"]]


def live_frame(demos, pins=False, label="Recording to show", tall=False):
    """A real run page, embedded and playing back. demos: [(src, tab name, caption)]."""
    tabs = ""
    if len(demos) > 1:
        tabs = '<div class="ftabs" role="tablist" aria-label="%s">%s</div>' % (label, "".join(
            '<button type="button" role="tab" aria-selected="%s" data-src="%s" data-cap="%s">%s</button>' % (
                "true" if i == 0 else "false", src, html.escape(cap), name) for i, (src, name, cap) in enumerate(demos)))
    pin = "".join('<span class="pin" data-pin="%d" aria-hidden="true">%d</span>' % (i, i) for i in (1, 2, 3)) if pins else ""
    return ('<div class="frame%s"%s><div class="fbar">%s<span class="fcap">%s</span>'
            '<a class="fopen" href="%s">Open</a><button type="button" class="replay">%sReplay</button></div>'
            '<div class="vp"><iframe src="%s?embed&amp;play" data-src="%s" title="Live Unsnarl dashboard: %s" loading="lazy"></iframe>%s</div></div>'
            % (" tall" if tall else "", " data-pins" if pins else "", tabs, html.escape(demos[0][2]), demos[0][0], REPLAY_ICON,
               demos[0][0], demos[0][0], html.escape(demos[0][2]), pin))


FRAME_JS = r"""<script>
document.querySelectorAll(".frame").forEach(fw => {
  const vp = fw.querySelector(".vp"), fr = vp.querySelector("iframe"), cap = fw.querySelector(".fcap"),
        open = fw.querySelector(".fopen"), tabs = [...fw.querySelectorAll(".ftabs [role=tab]")], hasPins = fw.hasAttribute("data-pins");
  let src = fr.dataset.src;
  const width = () => vp.clientWidth < 700 ? vp.clientWidth : 1440;   /* narrow frames get the dashboard's own phone layout */
  function fit(){
    const W = width(), k = vp.clientWidth / W;
    fr.style.width = W + "px"; fr.style.transform = "scale(" + k + ")"; fr.style.height = (vp.clientHeight / k) + "px";
    pins();
  }
  function pins(){
    if(!hasPins) return;
    const k = vp.clientWidth / width();
    let d; try { d = fr.contentDocument; } catch(e){ return; }
    if(!d) return;
    [["#vword", 1], [".timeline", 2], [".graph-col", 3]].forEach(([sel, n]) => {
      const el = d.querySelector(sel), p = fw.querySelector('[data-pin="' + n + '"]');
      if(!el){ p.hidden = true; return; }
      const sy = fr.contentWindow.scrollY, r = el.getBoundingClientRect(), y = (r.top + sy) * k + 6;
      p.style.left = Math.max(4, (r.left) * k - 30) + "px"; p.style.top = y + "px";
      p.hidden = y > vp.clientHeight - 20;
    });
  }
  function load(s){ src = s; fr.src = s + "?embed&play"; if(open) open.href = s; }
  /* pins are placed once per load or resize, at fixed spots; scrolling inside the dashboard hides them */
  fr.addEventListener("load", () => { fit(); setTimeout(pins, 300);
    try { fr.contentWindow.addEventListener("scroll", () => fw.classList.toggle("scrolled", fr.contentWindow.scrollY > 8)); } catch(e){} });
  addEventListener("resize", fit);
  fw.querySelector(".replay").onclick = () => load(src);
  tabs.forEach((t, i) => {
    t.onclick = () => { tabs.forEach(x => { x.setAttribute("aria-selected", x === t); x.tabIndex = x === t ? 0 : -1; }); cap.textContent = t.dataset.cap; load(t.dataset.src); };
    t.onkeydown = e => { const j = e.key === "ArrowRight" ? (i+1) % tabs.length : e.key === "ArrowLeft" ? (i-1+tabs.length) % tabs.length : -1;
      if(j >= 0){ e.preventDefault(); tabs[j].focus(); tabs[j].click(); } };
    if(i) t.tabIndex = -1;
  });
  fit();
});
document.querySelectorAll(".copy").forEach(b => b.onclick = async () => {
  try { await navigator.clipboard.writeText(b.dataset.copy); b.textContent = "Copied"; } catch(e) { b.textContent = "Select and copy"; }
  setTimeout(() => b.textContent = "Copy", 1600);
});
</script>"""


def page_head(h1, lede, buttons=""):
    return '<section class="demo-h"><div><h1>%s</h1><p class="lede">%s</p></div>%s</section>' % (
        h1, lede, '<div class="btns">%s</div>' % buttons if buttons else "")


def overview_html(cells, proof):
    tiles = []
    for arch, run in TILES:
        s = cells.get((arch, run))
        if not s:
            continue
        head = PLAIN[run][0] if arch == "x86_64" else "The same deadlock, on Arm"
        tiles.append('<a class="tile" href="%s/%s.html"><span class="v %s"><i></i>%s</span><b>%s</b><p>%s</p>'
                     '<span class="tbar" aria-hidden="true">%s</span></a>' % (
                         arch, run, "warn" if run.endswith((".trace", ".live")) else TONE[s["worst"]], verdict_word(run, s), head,
                         tile_text(arch, run, s), vbar(s)))
    return page_head("See every wait on your QNX system.",
                     "Unsnarl shows which programs are waiting for which, and points at deadlocks, priority inversions and lost replies. "
                     "The dashboard below is a real recording from a QNX&nbsp;8.0 target, playing back.",
                     '<a class="btn p" href="x86_64/deadlock.html">Open full screen</a><a class="btn s" href="runs.html">All runs</a>') + \
        live_frame(DEMOS, pins=True) + """
<ol class="notes"><li><b><span>1</span>The verdict</b><p>One word for the whole system. Green is fine, amber is a warning, red means some threads can never run again.</p></li>
<li><b><span>2</span>The timeline</b><p>One bar per snapshot. Watch it go from green to amber to red, then drag across it to go back in time.</p></li>
<li><b><span>3</span>The graph and findings</b><p>Boxes are programs, arrows are waits. A red loop is a deadlock; the list beside it says the same thing in words.</p></li></ol>
<section class="block"><h2>Try another recording</h2><p class="sub">Each one is a real run. Pick a problem and watch Unsnarl find it.</p>
<div class="tiles">%s</div></section>
%s""" % ("".join(tiles), proof) + FRAME_JS


def trace_body(t, cells):
    if not t:
        return page_head("Kernel trace mode", "No kernel trace evidence in this build.")
    smp, trc = cells[("x86_64", "flash.sampled")], cells[("x86_64", "flash.trace")]
    return page_head("Catch the loops that are too fast to see.",
                     "Checking every thread 50 times a second misses a wait that lasts a few millionths of a second. "
                     "QNX can record every single wait in its kernel trace. Unsnarl reads that trace, so even the fastest loop has nowhere to hide.",
                     '<a class="btn p" href="x86_64/flash.trace.html">Open the trace run</a><a class="btn s" href="runs.html#trace">All trace runs</a>') + """
<p class="sub">Both recordings below watched the <b>same run</b> at the same time. Each plays back from the start.</p>
<div class="pair">
<div><div class="ph"><span class="v ok"><i></i>Checking every 20&nbsp;ms</span><b>All clear, %s times out of %s</b><p>Not one snapshot caught the loop.</p></div>%s</div>
<div><div class="ph"><span class="v warn"><i></i>Reading the kernel trace</span><b>Loop found at %.2f&nbsp;s</b><p>Logger and planner each waited on the other.</p></div>%s</div>
</div>
<section class="block"><h2>Why checking every 20&nbsp;ms missed it</h2>
<p class="sub">Every wait in the loop lasted microseconds. To see the loop, a check has to land inside a wait on <b>both</b> highlighted lines. The last column is how many of those waits a 20&nbsp;ms check would be expected to catch in five seconds.</p>
<div class="tbl"><table class="edges"><thead><tr><th>Who waits on whom</th><th class="r">Waits in 5&nbsp;s</th><th class="r">How long each lasted</th><th class="r">Expected catches</th></tr></thead><tbody>%s</tbody></table></div></section>
<section class="block"><h2>How it works</h2>
<ol class="flow">
<li><b>Record</b><span>On the QNX target, <code>tracelogger</code> records every kernel event for five seconds.</span></li>
<li><b>Decode</b><span>On your computer, QNX&rsquo;s <code>traceprinter</code> turns the recording into text.</span></li>
<li><b>Rebuild</b><span>Unsnarl replays every send and reply, and writes a snapshot each time a wait starts or ends.</span></li>
<li><b>Judge twice</b><span>Two separate programs, one in C and one in Python, judge every snapshot. They must agree.</span></li>
</ol>
<div class="cmd"><code>python3 host/unsnarl.py trace flash.kev -p knot- -i 20</code><button type="button" class="copy" data-copy="python3 host/unsnarl.py trace flash.kev -p knot- -i 20">Copy</button></div>
<p class="note"><b>What the trace cannot tell you:</b> it has no thread priorities and no lock owners. So the trace judges message passing only, and priority inversions and lock deadlocks stay with the 20&nbsp;ms checks.</p></section>
<section class="block"><h2>Watch it live</h2>
<p class="sub">The trace does not have to be read afterwards. The target records one-second pieces back to back and streams each one to your computer as soon as it closes, so the dashboard runs about a second behind the system.</p>
<div class="cmd"><code>%s</code><button type="button" class="copy" data-copy="%s">Copy</button></div>
<p class="note"><b>Small gaps:</b> QNX&rsquo;s trace file can only be read once it is complete, and restarting the recorder takes time. On the test target about 92&nbsp;percent of the time was traced, with gaps of 70 to 220&nbsp;ms between pieces. Unsnarl reports every gap, and it forgets the thread states across a gap rather than guess them.</p>
%s</section>""" % (
        format(smp["counts"].get("OK", 0), ","), format(smp["n"], ","),
        live_frame([("x86_64/flash.sampled.html", "", "Sampled every 20 ms · 1,000 snapshots")]),
        t["t_cyc"] if t["t_cyc"] is not None else -1,
        live_frame([("x86_64/flash.trace.html", "", "Kernel trace · C and Python agree %d/%d" % (trc["verified"], trc["total"]))]),
        t["rows"], LIVE_CMD, html.escape(LIVE_CMD, quote=True),
        live_frame([("x86_64/flash.live.html", "", "Live kernel trace · %s snapshots, judged as they arrived" % format(cells[("x86_64", "flash.live")]["n"], ","))])
        if ("x86_64", "flash.live") in cells else "") + FRAME_JS


LIVE_CMD = ("ssh root@TARGET sh /tmp/unsnarl/trace-live.sh 1 | python3 host/unsnarl.py tracelive -p knot- "
            "| python3 host/unsnarl.py live")


def use_body():
    def cmd(c):
        return '<div class="cmd"><code>%s</code><button type="button" class="copy" data-copy="%s">Copy</button></div>' % (
            html.escape(c), html.escape(c, quote=True))
    return page_head("Use it on your own QNX system.",
                     "Everything on this site came from these commands. You need the QNX SDP&nbsp;8.0 on your computer "
                     "and root on a QNX&nbsp;8.0 target, real or virtual. Replace TARGET with its address.") + """
<ol class="checks">
<li><span class="n">1</span><div><h2>Build and copy</h2><p>Builds the analyser for the target and copies it, the failure lab and the scripts to <code>/tmp/unsnarl</code>. For Arm, add <code>ARCH=aarch64le</code>.</p>%s</div></li>
<li><span class="n">2</span><div><h2>Look once</h2><p>On the target, as root. Prints every thread that is waiting, who it waits for, and the verdict.</p>%s</div></li>
<li><span class="n">3</span><div><h2>Watch live</h2><p>The target checks every 100&nbsp;ms and streams to your computer. Open <code>http://127.0.0.1:8765</code> for the dashboard on this site, live. A copy is kept in <code>run.ndjson</code>. Leave out <code>-p</code> to watch every process.</p>%s</div></li>
<li><span class="n">4</span><div><h2>Find the line of code</h2><p>Each blocked thread&rsquo;s return address is recorded. With the program&rsquo;s debug build, this turns it into a function and a line, and the report shows them.</p>%s
<pre class="out">  knot-logger    +0x3850  server() knotlab.c:161  &lt;-  call() knotlab.c:134
  knot-planner   +0x3711  server() knotlab.c:158  &lt;-  call() knotlab.c:134</pre></div></li>
<li><span class="n">5</span><div><h2>Fail a test run</h2><p>Exit code 0 when clean, 1 when a warning or worse appeared, 2 when the record does not check out. <code>--stop</code> ends a live run at the first failure; <code>--junit</code> writes a report CI tools read.</p>%s
<pre class="out">  FAIL  DEADLOCK        critical first at 7.64 s (snapshot 383): 3 threads wait on each other in a cycle; none can ever run
                                 knot-logger/t1 -&gt; knot-logger/t2 -&gt; knot-planner/t1
result: FAIL (fail on warning and above)</pre></div></li>
<li><span class="n">6</span><div><h2>Catch the fast loops</h2><p>Needs the instrumented kernel, which the quick-start image uses. See <a href="trace.html">Kernel trace</a>.</p>%s</div></li>
</ol>
<section class="block"><h2>Your own programs</h2>
<ul class="limits"><li><b>Ranks.</b> Write one line per program, <code>name rank</code>, with servers above their clients. Pass it with <code>-r</code> and Unsnarl warns about any send that goes the wrong way, before it deadlocks.</li>
<li><b>Debug builds.</b> Line numbers need the program built with <code>-g</code>. The copy on the target can be stripped; point <code>sites</code> at the unstripped one.</li>
<li><b>Root.</b> Reading other programs&rsquo; threads needs root, like <code>pidin</code>.</li></ul></section>""" % (
        cmd("source ~/qnx800/qnxsdp-env.sh && make qnx && make deploy TARGET=root@TARGET"),
        cmd("ssh root@TARGET /tmp/unsnarl/unsnarl snap"),
        cmd("ssh root@TARGET /tmp/unsnarl/unsnarl watch -j -i 100 -p knot- -r /tmp/unsnarl/ranks.conf | tee run.ndjson | python3 host/unsnarl.py live"),
        cmd("python3 host/unsnarl.py sites run.ndjson --bin build/qnx-x86_64 -o run.sites.json && python3 host/unsnarl.py report run.ndjson --sites run.sites.json -o run.html"),
        cmd("ssh root@TARGET /tmp/unsnarl/unsnarl watch -j -i 20 -p knot- -n 1500 | python3 host/unsnarl.py check - --stop --junit unsnarl.xml"),
        cmd(LIVE_CMD)) + FRAME_JS


def runs_body(cells, proof):
    out = [page_head("Every recording, in one place.",
                     ("%d real runs on QNX&nbsp;8.0," % len(cells)) + " on an Intel (x86_64) target and an Arm (aarch64le) target. "
                     "Pick one to replay it snapshot by snapshot.")]
    for gname, gdesc, runs in GROUPS:
        cards = []
        for run in runs:
            if not any((a, run) in cells for a, _, _, _ in TARGETS):
                continue
            plain, tech = PLAIN[run]
            rows = []
            for a, _, _, _ in TARGETS:
                s = cells.get((a, run))
                if not s:
                    rows.append('<li class="na"><span class="arch">%s</span><span>Not recorded on this target</span></li>' % a)
                    continue
                tone = "warn" if run.endswith((".trace", ".live")) else TONE[s["worst"]]
                rows.append('<li><a href="%s/%s.html"><span class="arch">%s</span><span class="v %s"><i></i>%s</span>'
                            '<span class="tbar" aria-hidden="true">%s</span><span class="go">Replay &rarr;</span></a>'
                            '<p>%s</p></li>' % (a, run, a, tone, verdict_word(run, s), vbar(s), tile_text(a, run, s)))
            cards.append('<article class="rc"><b>%s</b><span class="tech">%s</span><ul>%s</ul></article>' % (plain, tech, "".join(rows)))
        gid = "trace" if gname == "Kernel trace" else gname.split()[0].lower()
        out.append('<section class="block" id="%s"><h2>%s</h2><p class="sub">%s</p><div class="rcs">%s</div></section>'
                   % (gid, gname, gdesc, "".join(cards)))
    out.append(proof)
    return "\n".join(out)


def check_body(total_v, total_n, nruns):
    def cmd(c):
        return '<div class="cmd"><code>%s</code><button type="button" class="copy" data-copy="%s">Copy</button></div>' % (
            html.escape(c), html.escape(c, quote=True))
    return page_head("Don&rsquo;t take our word for it. Check it.",
                     "Every page on this site is made from recorded data that ships with the project. "
                     "Two separate programs judged every snapshot and had to agree. These commands let you redo that on your own computer, no QNX target needed.") + """
<ol class="checks">
<li><span class="n">1</span><div><h2>Re-check one recording</h2><p>The Python program re-judges every snapshot from the raw thread data and compares its answer with what the QNX target said.</p>%s
<pre class="out">unsnarl verify: 1000 records (source: procfs)
  recomputed on host and identical to target: 1000/1000
  verdicts: DEADLOCK=616, OK=31, RISK=353</pre></div></li>
<li><span class="n">2</span><div><h2>Re-check every page on this site</h2><p>Same check, for all %d recordings: %s snapshots in total.</p>%s</div></li>
<li><span class="n">3</span><div><h2>Run the test suite</h2><p>18 hand-made test cases, the kernel trace test, and four tamper drills: a forged verdict, a deleted finding, an edited thread table and a cut-off record. Every one must be caught.</p>%s
<pre class="out">18/18 fixtures pass
trace mode (tests/fixtures/trace-mini.txt): C==Py yes, latent cycle yes, wait timing yes  PASS
tamper drill                 caught
  verdict forged to OK       yes
  one finding deleted        yes
  thread table edited        yes
  record truncated           yes</pre></div></li>
</ol>
<section class="block"><h2>What this does not prove</h2>
<ul class="limits"><li><b>Virtual targets.</b> Both QNX targets are virtual machines, and the Arm one is emulated, not a physical board.</li>
<li><b>Short waits.</b> Checking every 20&nbsp;ms can miss waits shorter than that. The <a href="trace.html">kernel trace</a> closes that gap for message passing.</li>
<li><b>Root access.</b> Reading other programs&rsquo; thread state needs root on the target.</li></ul></section>""" % (
        cmd("python3 host/unsnarl.py verify docs/site/data/x86_64/deadlock.ndjson.gz"),
        nruns, format(total_n, ","),
        cmd('for f in docs/site/data/*/*.ndjson.gz; do python3 host/unsnarl.py verify "$f"; done'),
        cmd("make test")) + FRAME_JS


TABS = [("index.html", "Overview"), ("trace.html", "Kernel trace"), ("runs.html", "Runs"), ("use.html", "Use it"), ("check.html", "How to check")]


def site_nav(current, prefix=""):
    return "".join('<a href="%s%s"%s>%s</a>' % (prefix, f, ' aria-current="page"' if f == current else "", n) for f, n in TABS)


def shell(fname, title, body):
    mark = open(os.path.join(ROOT, "host", "assets", "mark.svg"), encoding="utf-8").read()
    return PAGE.replace("{{TITLE}}", title).replace("{{MARK}}", mark).replace("{{NAV}}", site_nav(fname)) \
        .replace("{{BODY}}", body)


def write_pages(cells, total_v, total_n):
    t = trace_html(cells)
    rows = []
    for run, title, desc in RUNS:
        if not any((a, run) in cells for a, _, _, _ in TARGETS):
            continue
        tds = "".join(cell_html(a, run, cells.get((a, run))) for a, _, _, _ in TARGETS)
        rows.append('<tr><th scope="row"><b>%s</b><span>%s</span></th>%s</tr>' % (title, html.escape(desc), tds))
    heads = "".join('<th scope="col"><b>%s</b><span>%s</span></th>' % (n, html.escape(d)) for _, n, d, _ in TARGETS)
    proof = ('<p class="proof"><span class="okt"><b>%s</b> of <b>%s</b> snapshots re-derived identically</span>'
             '<span><b>%d</b> recorded runs</span><span>x86_64 and aarch64le</span></p>'
             % (format(total_v, ","), format(total_n, ","), len(cells)))
    start = "".join('<li><a href="%s/%s.html"><b>%s</b><span>%s</span></a></li>' % (a, r, n, d) for a, r, n, d in [
        ("x86_64", "deadlock", "Send-cycle deadlock", "Warned as a latent cycle 7 seconds before it locked up."),
        ("x86_64", "inversion", "Priority inversion", "A fixed-priority channel denies the client inheritance."),
        ("x86_64", "mixed", "Deadlock among system threads", "The same deadlock, found among every process on the target."),
        ("aarch64le", "deadlock", "The same deadlock on Arm", "Recorded on an emulated aarch64le QNX 8.0 target.")])
    pages = {
        "index.html": ("Unsnarl for QNX 8.0", overview_html(cells, proof_line(total_v, total_n, len(cells)))),
        "trace.html": ("Kernel trace · Unsnarl", trace_body(t, cells)),
        "runs.html": ("Runs · Unsnarl", runs_body(cells, proof_line(total_v, total_n, len(cells)))),
        "use.html": ("Use it · Unsnarl", use_body()),
        "check.html": ("How to check · Unsnarl", check_body(total_v, total_n, len(cells))),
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
header{background:var(--surface);border-bottom:1px solid var(--rule);position:sticky;top:0;z-index:20}
header .wrap{display:flex;align-items:center;gap:12px;height:56px}
.brand{display:flex;align-items:center;gap:10px;font:600 17px/1 var(--sans);letter-spacing:-.01em;text-decoration:none;color:var(--ink)}
.brand svg{width:36px;height:18px;color:var(--accent)}.brand small{font:400 13px/1 var(--sans);color:var(--ink-3)}
header nav{margin-left:auto;display:flex;gap:4px}
header nav a{font:500 14px/1 var(--sans);color:var(--ink-2);text-decoration:none;padding:9px 12px;border-radius:8px;transition:background-color 150ms var(--ease)}
@media (hover:hover){header nav a:hover{background:var(--sunk);color:var(--ink)}}
header nav a[aria-current=page]{color:var(--ink);box-shadow:inset 0 -2px 0 var(--accent);border-radius:0;background:none}
header nav{align-self:stretch;align-items:stretch}header nav a{display:flex;align-items:center}
.page-h{padding:56px 0 28px}.page-h .lede{margin-bottom:0}.page-h .proof{margin-top:24px}
.block{margin:0 0 56px}.block .sub{color:var(--ink-2);margin:0 0 4px}.block .vs{margin-top:20px}
.start{list-style:none;margin:20px 0 0;padding:0;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.start a{display:flex;flex-direction:column;gap:4px;padding:18px 20px;background:var(--surface);border:1px solid var(--rule);border-radius:10px;text-decoration:none;color:var(--ink);transition:border-color 150ms var(--ease)}
@media (hover:hover){.start a:hover{border-color:var(--ink-3)}}
.start b{font:600 16px/1.3 var(--sans)}.start span{font-size:14px;color:var(--ink-2)}
.more{margin:16px 0 0;font-weight:500}
.steps{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px;margin:0 0 72px}
.steps>div{background:var(--surface);border:1px solid var(--rule);border-radius:12px;padding:24px}
.steps h2{font:600 16px/1.3 var(--sans);margin:0 0 8px}.steps p{margin:0;color:var(--ink-2);font-size:15px;text-wrap:pretty}
.flow{list-style:none;counter-reset:f;margin:20px 0 0;padding:0;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
.flow li{counter-increment:f;background:var(--surface);border:1px solid var(--rule);border-radius:10px;padding:18px 20px;display:flex;flex-direction:column;gap:6px}
.flow b{font:600 15px/1.3 var(--sans)}.flow b::before{content:counter(f) ". ";color:var(--ink-3);font-weight:500}
.flow span{font-size:14px;color:var(--ink-2)}
.note{color:var(--ink-2);font-size:15px;max-width:60ch;text-wrap:pretty;margin:16px 0 0}
pre{margin:14px 0 0;padding:12px 14px;background:var(--sunk);border-radius:8px;overflow-x:auto}pre code{background:none;padding:0}
.hero{padding:72px 0 40px}
h1{font:600 clamp(32px,4.4vw,48px)/1.1 var(--sans);letter-spacing:-.025em;margin:0 0 16px;max-width:22ch;text-wrap:balance}
.lede{max-width:62ch;color:var(--ink-2);font-size:18px;margin:0;text-wrap:pretty}
.proof{display:flex;flex-wrap:wrap;gap:8px 28px;margin:28px 0 0;padding:16px 0 0;border-top:1px solid var(--rule);font-size:15px;color:var(--ink-2)}
.proof b{font-weight:600;font-variant-numeric:tabular-nums;color:var(--ink)}
.proof .okt b{color:var(--ok)}
h2{font:600 clamp(24px,2.6vw,30px)/1.2 var(--sans);letter-spacing:-.02em;margin:0 0 12px;text-wrap:balance}
section{scroll-margin-top:72px}
.trace{background:var(--surface);border:1px solid var(--rule);border-radius:12px;padding:32px 40px;margin:0 0 72px}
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
table.runs td.na{color:var(--ink-3);font-size:14px;padding:18px 20px}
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
.demo-h{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:24px;align-items:end;padding:48px 0 28px}
.demo-h h1{margin:0 0 12px}.demo-h .lede{margin:0}
.btns{display:flex;gap:10px}
.btn{display:inline-flex;align-items:center;height:44px;padding:0 18px;border-radius:8px;font:600 15px var(--sans);text-decoration:none;white-space:nowrap;transition:background-color 150ms var(--ease),border-color 150ms var(--ease)}
.btn.p{background:var(--ink);color:#fff}.btn.s{color:var(--ink);border:1px solid var(--rule-2);background:var(--surface)}
@media (hover:hover){.btn.p:hover{background:#26324A}.btn.s:hover{border-color:var(--ink-3)}}
.frame{background:var(--surface);border:1px solid var(--rule);border-radius:14px;box-shadow:0 1px 2px rgba(14,21,36,.06),0 24px 48px -28px rgba(14,21,36,.28);overflow:hidden}
.fbar{display:flex;align-items:center;gap:12px;padding:8px 10px 8px 8px;border-bottom:1px solid var(--rule)}
.ftabs{display:flex;gap:2px}
.ftabs [role=tab]{appearance:none;border:0;background:none;font:500 14px var(--sans);color:var(--ink-3);padding:8px 12px;border-radius:7px;cursor:pointer;transition:background-color 150ms var(--ease),color 150ms var(--ease)}
@media (hover:hover){.ftabs [role=tab]:hover{background:var(--sunk);color:var(--ink)}}
.ftabs [role=tab][aria-selected=true]{background:var(--sunk);color:var(--ink)}
.fcap{margin-left:auto;font:400 13px var(--sans);color:var(--ink-3);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.replay{display:inline-flex;align-items:center;gap:6px;height:32px;padding:0 12px;border:1px solid var(--rule-2);border-radius:7px;background:var(--surface);font:500 13px var(--sans);color:var(--ink);cursor:pointer}
.replay svg{width:14px;height:14px}
@media (hover:hover){.replay:hover{border-color:var(--ink-3)}}
.vp{position:relative;isolation:isolate;height:640px;overflow:hidden;background:var(--bg)}
.vp iframe{position:absolute;top:0;left:0;width:1440px;border:0;transform-origin:0 0}
.frame.scrolled .pin{opacity:0}
.pin{position:absolute;z-index:2;display:grid;place-items:center;width:24px;height:24px;border-radius:50%;background:var(--accent);color:#fff;font:600 12.5px var(--sans);box-shadow:0 0 0 3px #fff;pointer-events:none;transition:opacity 150ms var(--ease)}
.notes{list-style:none;margin:0;padding:24px 0 8px;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:28px}
.notes b{display:flex;gap:10px;align-items:center;font:600 16px var(--sans);margin-bottom:4px}
.notes b span{display:inline-grid;place-items:center;width:24px;height:24px;border-radius:50%;background:var(--accent);color:#fff;font-size:12.5px;flex:none}
.notes p{margin:0 0 0 34px;color:var(--ink-2);font-size:15px;text-wrap:pretty}
.block{margin-top:56px}
.tiles{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;margin-top:20px}
.tile{display:flex;flex-direction:column;gap:6px;background:var(--surface);border:1px solid var(--rule);border-radius:12px;padding:18px 20px 16px;text-decoration:none;color:var(--ink);transition:border-color 150ms var(--ease)}
@media (hover:hover){.tile:hover{border-color:var(--ink-3)}}
.tile .v{display:flex;align-items:center;gap:8px;font:600 13.5px var(--sans)}.tile .v i{width:8px;height:8px;border-radius:50%;background:currentColor}
.tile b{font:600 17px/1.3 var(--sans)}.tile p{margin:0;color:var(--ink-2);font-size:14.5px;flex:1}
.tbar{display:flex;gap:1px;height:4px;margin-top:8px;border-radius:2px;overflow:hidden}.tbar i.crit{background:var(--crit)}.tbar i.warn{background:#E9B663}.tbar i.ok{background:#BFE3D3}
.proofline{margin:48px 0 0;padding:20px 0 0;border-top:1px solid var(--rule);color:var(--ink-2);font-size:15px}.proofline b{color:var(--ink);font-weight:600}
@media (max-width:900px){.demo-h{grid-template-columns:minmax(0,1fr)}.notes,.tiles{grid-template-columns:minmax(0,1fr)}.vp{height:440px}.fcap{display:none}}
@media (max-width:560px){.vp{height:560px}.pin{display:none}.notes p{margin-left:0}.ftabs{overflow-x:auto}.ftabs [role=tab]{padding:8px 10px;white-space:nowrap}}
.fopen{font:500 13px var(--sans);color:var(--ink-2);text-decoration:none;padding:0 8px}
@media (hover:hover){.fopen:hover{color:var(--ink);text-decoration:underline}}
.fbar .fcap:first-child{margin-left:6px;margin-right:auto}
.frame .fcap{margin-left:auto}
.block>.sub{max-width:62ch;text-wrap:pretty}
.pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px;margin-top:16px}
.pair .ph{margin:0 0 12px}.pair .ph b{display:block;font:600 22px/1.25 var(--sans);letter-spacing:-.01em;margin:6px 0 2px}.pair .ph p{margin:0;color:var(--ink-2);font-size:15px}
.pair .vp{height:620px}
.v{display:inline-flex;align-items:center;gap:8px;font:600 13.5px var(--sans)}.v i{width:8px;height:8px;border-radius:50%;background:currentColor}
.v.ok{color:var(--ok)}.v.warn{color:var(--warn)}.v.crit{color:var(--crit)}
.cmd{display:flex;align-items:center;gap:12px;margin:14px 0 0;padding:10px 10px 10px 16px;background:#0E1524;border-radius:10px;max-width:860px}
.cmd code{flex:1;min-width:0;background:none;color:#E7ECF3;font-size:14px;overflow-x:auto;white-space:nowrap;padding:0}
.copy{flex:none;height:30px;padding:0 12px;border:1px solid #3A465C;border-radius:6px;background:none;color:#E7ECF3;font:500 13px var(--sans);cursor:pointer}
@media (hover:hover){.copy:hover{background:#26324A}}
.out{margin:10px 0 0;padding:12px 16px;background:var(--surface);border:1px solid var(--rule);border-radius:10px;font:400 13px/1.6 var(--mono);color:var(--ink-2);overflow-x:auto;max-width:860px}
.checks{list-style:none;margin:16px 0 0;padding:0;display:flex;flex-direction:column;gap:20px}
.checks>li{display:flex;gap:18px;background:var(--surface);border:1px solid var(--rule);border-radius:12px;padding:24px}
.checks .n{flex:none;display:grid;place-items:center;width:30px;height:30px;border-radius:50%;background:var(--accent);color:#fff;font:600 14px var(--sans)}
.checks>li>div{min-width:0;flex:1}.checks h2{font:600 19px/1.3 var(--sans);margin:2px 0 6px}.checks p{margin:0;color:var(--ink-2);max-width:60ch;text-wrap:pretty}
.limits{margin:12px 0 0;padding:0 0 0 20px;color:var(--ink-2);max-width:60ch}.limits li{padding:4px 0}.limits b{color:var(--ink)}
.rcs{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-top:20px}
.rc{background:var(--surface);border:1px solid var(--rule);border-radius:12px;padding:20px 20px 8px}
.rc>b{display:block;font:600 18px/1.3 var(--sans)}.rc .tech{display:block;font-size:13.5px;color:var(--ink-3);margin:2px 0 12px}
.rc ul{list-style:none;margin:0;padding:0}.rc li{border-top:1px solid var(--rule);padding:12px 0}
.rc li a{display:grid;grid-template-columns:84px auto minmax(40px,1fr) auto;align-items:center;gap:12px;text-decoration:none;color:var(--ink)}
.rc li a .tbar{margin:0}
.rc .arch{font:500 13px var(--mono);color:var(--ink-3)}.rc .go{font:500 13.5px var(--sans);color:var(--accent)}
@media (hover:hover){.rc li a:hover .go{text-decoration:underline}}
.rc li p{margin:6px 0 0 96px;font-size:14px;color:var(--ink-2)}
.rc li.na{display:flex;gap:12px;color:var(--ink-3);font-size:14px}.rc li.na .arch{width:84px}
@media (max-width:900px){.pair,.rcs{grid-template-columns:minmax(0,1fr)}.pair .vp{height:560px}}
@media (max-width:560px){.rc li a{grid-template-columns:auto 1fr auto}.rc li a .tbar{display:none}.rc li p{margin-left:0}.checks>li{padding:18px;gap:12px}}
@media (max-width:1000px){.flow{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:860px){.flow{grid-template-columns:minmax(0,1fr)}.start,.steps{grid-template-columns:minmax(0,1fr)}.notes{grid-template-columns:minmax(0,1fr);gap:24px}.vs{grid-template-columns:minmax(0,1fr)}.trace{padding:24px 20px}}
@media (max-width:760px){.wrap{padding:0 16px}.hero{padding:44px 0 28px}header nav a{padding:8px}
table.runs,table.runs tbody,table.runs tr,table.runs th,table.runs td{display:block;width:auto}
table.runs thead{display:none}table.runs tbody th{width:auto}.brand small{display:none}header nav a{white-space:nowrap}header nav{overflow-x:auto;scrollbar-width:none}table.runs tbody tr{border-top:1px solid var(--rule-2)}table.runs tbody tr:first-child{border-top:0}
table.runs tbody th{border-top:0;padding-bottom:6px}table.runs td{border-left:0}
table.runs td::before{display:block;padding:12px 20px 0;font:500 13px var(--sans);color:var(--ink-3)}
table.runs td:nth-of-type(1)::before{content:"x86_64"}table.runs td:nth-of-type(2)::before{content:"aarch64le"}}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style></head><body>
<header><div class="wrap"><a class="brand" href="index.html">{{MARK}}<span>unsnarl</span><small>for QNX 8.0</small></a>
<nav aria-label="Site">{{NAV}}</nav></div></header>
<main class="wrap">
{{BODY}}
</main>
<footer><div class="wrap">Unsnarl · MIT licence · generated from target evidence by <code>scripts/build_site.py</code></div></footer>
</body></html>
"""

if __name__ == "__main__":
    main()
