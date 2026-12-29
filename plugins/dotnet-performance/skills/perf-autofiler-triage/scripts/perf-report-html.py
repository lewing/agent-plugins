#!/usr/bin/env python3
"""One self-contained HTML report (plus a Markdown fallback) of a perf-lab investigation, for a pull request's
Artifacts tab, an issue artifact (embedded_html), or a local file to open in a browser.

The HTML is a single file with inline CSS, SVG and JS only: no external scripts, styles, fonts, images or requests.
It reads with JavaScript off (every table is rendered in the HTML); JS only adds sorting and filtering. Light and dark
color schemes both read. Contents:
  - the summary/verdict (--summary FILE.md, a short Markdown text);
  - the lab-steps-plot timeline (--figure FILE.svg, repeatable: e.g. the plain timeline and a --probe/--recovery run),
    or, with --series and no --figure, a timeline drawn here by running lab-steps-plot.py;
  - the step table: lab builds and commits, tests and lanes moved, warnings, harness changes, suspects, and the
    attribution/confidence you give with --step-note SEL=TEXT (SEL as in lab-steps-plot: id, after build, LO->HI);
  - a sortable, filterable per-test table: test, lane, step, before -> after, change, BDN class and workload change
    (--bdn [LANE=]FILE, bdn-overhead-check.py --json or --tsv), the filed test's verdict and bucket;
  - optional panels: mode-split.py --json (--mode-split) and gc-cost.py --json (--gc-cost);
  - a provenance footer: the issue and its ranges, lab builds and commits, perf-repo hashes and queues (from
    --series), KQL template ids (--kql), extra --provenance KEY=VALUE, the tool revision and the input files
    (file names and hashes, never local paths).

The Markdown fallback (OUT.md, plus OUT-figN.png next to it) has the same content with PNG figures and the per-test
table cut to the --md-rows largest moves. Use it for a comment, a generic issue artifact, or `gh pr-artifact publish
--body-file OUT.md --attach OUT-fig1.png`.

Usage:
  perf-report-html.py steps.json --out report/83858 --figure steps-83858.svg --bdn interp=bdn.json \\
      --summary verdict.md --step-note "20261213.2=layout state __stack_pointer 3277104 (medium-high)" \\
      --series series.tsv --kql 11 --kql 14 --kql 15 [--mode-split ms.json] [--gc-cost gc.json]
  perf-report-html.py steps.json --out report/x --series series.tsv --plot-arg=--steps --plot-arg=E@20261117.9
Then publish-artifact.py (this skill) checks and publishes it; nothing is published from here.
Python 3.7+, stdlib only.
"""
import argparse
import csv
import datetime
import hashlib
import html
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "1"


def _plot_mod():
    spec = importlib.util.spec_from_file_location("lab_steps_plot", os.path.join(HERE, "lab-steps-plot.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def esc(x):
    return html.escape("" if x is None else str(x), quote=True)


def fnum(v, digits=4):
    if v is None:
        return ""
    if isinstance(v, int) and not isinstance(v, bool):
        return "{:,d}".format(v)
    try:
        v = float(v)
    except (TypeError, ValueError):
        return str(v)
    if v.is_integer() and abs(v) < 1e6:
        return "{:,d}".format(int(v))
    a = abs(v)
    if a >= 1e6:
        return "{:.4g}".format(v)
    if a >= 100:
        return "{:,.1f}".format(v)
    return "{:.{}g}".format(v, digits)


def pct(v):
    return "" if v is None else "{:+.1f}%".format(v)


def tool_revision():
    git = shutil.which("git")
    if git:
        p = subprocess.run([git, "-C", HERE, "rev-parse", "--short", "HEAD"], capture_output=True, encoding="utf-8",
                           errors="replace")
        if p.returncode == 0 and p.stdout.strip():
            dirty = subprocess.run([git, "-C", HERE, "status", "--porcelain", "--", "."], capture_output=True,
                                   encoding="utf-8", errors="replace").stdout.strip()
            return "copilot-skills@" + p.stdout.strip() + ("+local changes" if dirty else "")
    return "installed skill (no git checkout)"


def file_id(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return "{} (sha256 {})".format(os.path.basename(path), h.hexdigest()[:12])


# --- minimal Markdown -> HTML for the summary (headings, lists, paragraphs, code, bold, links) ---------------------

def md_inline(t):
    t = esc(t)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<![\w*])\*([^*\s][^*]*)\*(?![\w*])", r"<em>\1</em>", t)

    def link(m):
        url = html.unescape(m.group(2))
        if not re.match(r"https?://", url):
            return m.group(1)
        return '<a href="{}">{}</a>'.format(esc(url), m.group(1))
    return re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, t)


def md_to_html(text):
    out, para, lists, code = [], [], [], None

    def flush():
        if para:
            out.append("<p>" + md_inline(" ".join(para)) + "</p>")
            para.clear()
    for line in text.splitlines():
        if code is not None:
            if line.startswith("```"):
                out.append("<pre><code>" + esc("\n".join(code)) + "</code></pre>")
                code = None
            else:
                code.append(line)
            continue
        if line.startswith("```"):
            flush()
            code = []
            continue
        m = re.match(r"^(\s*)[-*] (.*)", line)
        if m:
            flush()
            depth = len(m.group(1)) // 2
            while len(lists) > depth + 1:
                out.append("</ul>")
                lists.pop()
            if len(lists) < depth + 1:
                out.append("<ul>")
                lists.append(depth)
            out.append("<li>" + md_inline(m.group(2)) + "</li>")
            continue
        while lists:
            out.append("</ul>")
            lists.pop()
        h = re.match(r"^(#{1,4}) (.*)", line)
        if h:
            flush()
            n = min(6, len(h.group(1)) + 1)
            out.append("<h{0}>{1}</h{0}>".format(n, md_inline(h.group(2))))
        elif not line.strip():
            flush()
        elif not line.startswith(">"):
            para.append(line.strip())
        else:
            para.append(line.lstrip("> ").strip())
    flush()
    while lists:
        out.append("</ul>")
        lists.pop()
    if code is not None:
        out.append("<pre><code>" + esc("\n".join(code)) + "</code></pre>")
    return "\n".join(out)


# --- inputs -------------------------------------------------------------------------------------------------------

def load_bdn(path):
    """{benchmark: row} from bdn-overhead-check.py --json or --tsv."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        rows = json.loads(text)["rows"]
    except (ValueError, KeyError, TypeError):
        rows = list(csv.DictReader(text.splitlines(), delimiter="\t"))
    out = {}
    for r in rows:
        if r.get("name"):
            for k in ("workload_pct", "workload_before", "workload_after", "overhead_before", "overhead_after"):
                if isinstance(r.get(k), str):
                    try:
                        r[k] = float(r[k])
                    except ValueError:
                        r[k] = None
            out[r["name"]] = r
    return out


def series_provenance(path):
    """Builds, commits, perf-repo hashes and queues per lane from a KQL 11 series TSV."""
    lanes = {}
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            ln = lanes.setdefault(r.get("Lane", "?"), {"builds": set(), "perf": set(), "queues": set(), "ts": []})
            if r.get("BuildName"):
                ln["builds"].add(r["BuildName"])
            if r.get("PerfRepo"):
                ln["perf"].add(r["PerfRepo"])
            if r.get("Queue"):
                ln["queues"].add(r["Queue"])
            if r.get("BuildTimeStamp"):
                ln["ts"].append(r["BuildTimeStamp"])
    return lanes


def natural(s):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s or "")]


# --- report model -------------------------------------------------------------------------------------------------

def build_model(steps, args, plot):
    groups = steps.get("groups") or []
    issue_lane = steps.get("issue_lane")
    lanes = sorted({m["lane"] for g in groups for m in g["members"]} | ({issue_lane} if issue_lane else set()))
    shorts = plot.lane_short(lanes) if lanes else {}
    filed = steps.get("filed_tests") or {}
    notes = {}
    for spec in args.step_note or []:
        sel, eq, text = spec.partition("=")
        if not eq:
            sys.exit("--step-note wants SEL=TEXT, got " + spec)
        g, _ = plot.resolve_group(sel.strip(), groups, "--step-note")
        notes[g["id"]] = text.strip()
    bdn = {}
    for spec in args.bdn or []:
        key, eq, path = spec.partition("=")
        if not eq:
            key, path = None, spec
        lane = plot.resolve_lane_key(key, lanes, issue_lane) if lanes else issue_lane
        bdn[lane] = load_bdn(path)

    step_rows = []
    for g in sorted(groups, key=lambda g: g["lo"].get("ts") or ""):
        mem = g["members"]
        lanes_moved = sorted({shorts.get(m["lane"], m["lane"]) for m in mem if not m.get("different_move")})
        pcts = sorted(m["pct"] for m in mem if m.get("pct") is not None)
        sp = g.get("suspects") or {}
        top = ["{}{} {}".format(c["sha"], " #{}".format(c["pr"]) if c.get("pr") else "", c.get("subject", "")[:70])
               for c in (sp.get("top") or [])[:5]]
        step_rows.append({
            "id": g["id"], "lo": g["lo"]["build"], "hi": g["hi"]["build"],
            "commits": "{}..{}".format(g["lo"].get("commit", "?"), g["hi"].get("commit", "?")),
            "tests": len({m["test"] for m in mem}),
            "filed": len({m["test"] for m in mem if m["test"] in filed}),
            "lanes": ", ".join(lanes_moved),
            "median_pct": pcts[len(pcts) // 2] if pcts else None,
            "after_compare": bool(g.get("after_compare")),
            "warnings": list(g.get("warnings") or []),
            "harness": ["{} {} -> {}{}".format(h["field"], h["from"], h["to"], " (strong)" if h.get("strong") else "")
                        for h in g.get("harness") or []],
            "suspects": top, "suspect_count": sp.get("commit_count"),
            "note": notes.get(g["id"], ""),
        })

    want = set(filed) if filed and not args.all_tests else None
    test_rows, seen = [], set()
    for g in groups:
        for m in g["members"]:
            if want is not None and m["test"] not in want:
                continue
            fr = filed.get(m["test"]) or {}
            fc = fr.get("filed_check") or {}
            b = (bdn.get(m["lane"]) or {}).get(m["test"]) or {}
            test_rows.append({
                "test": m["test"], "lane": shorts.get(m["lane"], m["lane"]), "issue_lane": m["lane"] == issue_lane,
                "step": g["id"], "builds": "{}->{}".format(m.get("prev_build", g["lo"]["build"]),
                                                          m.get("next_build", g["hi"]["build"])),
                "before": m.get("before"), "after": m.get("after"), "pct": m.get("pct"),
                "share": m.get("share_of_filed"),
                "bdn_class": b.get("class", ""), "workload_pct": b.get("workload_pct"),
                "verdict": fr.get("verdict", "" if want is None else "-"),
                "bucket": fc.get("flag") or fr.get("verdict", ""),
            })
            seen.add(m["test"])
    for t, fr in sorted(filed.items()):
        if t not in seen:
            b = (bdn.get(issue_lane) or {}).get(t) or {}
            test_rows.append({"test": t, "lane": shorts.get(issue_lane, issue_lane or ""), "issue_lane": True,
                              "step": None, "builds": "", "before": None, "after": None, "pct": None, "share": None,
                              "bdn_class": b.get("class", ""), "workload_pct": b.get("workload_pct"),
                              "verdict": fr.get("verdict", ""),
                              "bucket": (fr.get("filed_check") or {}).get("flag") or fr.get("verdict", "")})
    test_rows.sort(key=lambda r: (not r["issue_lane"], -(abs(r["pct"]) if r["pct"] is not None else -1), r["test"]))

    counts = {}
    for r in test_rows:
        if r["issue_lane"]:
            counts.setdefault("verdict", {}).setdefault(r["verdict"] or "-", set()).add(r["test"])
            if r["bdn_class"]:
                counts.setdefault("bdn", {}).setdefault(r["bdn_class"], set()).add(r["test"])
    counts = {k: {c: len(v) for c, v in sorted(d.items(), key=lambda kv: -len(kv[1]))} for k, d in counts.items()}

    prov = []
    iss = steps.get("issue") or {}
    if iss.get("number"):
        prov.append(("Issue", "dotnet/perf-autofiling-issues#{}".format(iss["number"])))
    for r in iss.get("ranges") or []:
        prov.append(("Filed range", "{}..{}".format(str(r.get("baseline", ""))[:10], str(r.get("compare", ""))[:10])))
    if issue_lane:
        prov.append(("Issue lane", issue_lane))
    if steps.get("baseline_ts") or steps.get("compare_ts"):
        prov.append(("Baseline / compare commit time", "{} / {}".format(steps.get("baseline_ts", "?"),
                                                                          steps.get("compare_ts", "?"))))
    for g in step_rows:
        prov.append(("Step {}".format(g["id"]), "lab builds {} -> {}, commits {}".format(g["lo"], g["hi"], g["commits"])))
    outs = (steps.get("outages") or {}).get(issue_lane) or []
    for o in outs:
        prov.append(("Outage", "{} -> {} ({:.0f} h, {}..{})".format(o.get("from_build"), o.get("to_build"),
                                                                    o.get("hours", 0), o.get("from_commit"),
                                                                    o.get("to_commit"))))
    if args.series:
        sp = series_provenance(args.series)
        shorts = plot.lane_short(sorted(set(lanes) | set(sp)))
        for ln, d in sorted(sp.items()):
            bs = sorted(d["builds"], key=natural)
            prov.append(("Series " + shorts.get(ln, ln), "{} builds {} .. {}; perf repo {}; queue {}".format(
                len(bs), bs[0] if bs else "?", bs[-1] if bs else "?", ", ".join(sorted(d["perf"])) or "?",
                ", ".join(sorted(d["queues"])) or "?")))
    if args.kql:
        prov.append(("KQL templates", ", ".join("KQL {}".format(k) for k in args.kql)
                     + " (perf-autofiler-triage references/kql-templates.md)"))
    for kv in args.provenance or []:
        k, _, v = kv.partition("=")
        prov.append((k.strip(), v.strip()))
    inputs = [args.steps] + [p.partition("=")[2] or p for p in (args.bdn or [])] + \
        [p for p in (args.series, args.mode_split, args.gc_cost, args.summary) if p]
    prov.append(("Inputs", "; ".join(file_id(p) for p in inputs if p and os.path.isfile(p))))
    prov.append(("Generated", "{} UTC by perf-report-html.py v{} ({}), Python {}".format(
        datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M"), VERSION, tool_revision(), platform.python_version())))
    return {"steps": step_rows, "tests": test_rows, "counts": counts, "provenance": prov, "issue_lane": issue_lane,
            "lanes": sorted({r["lane"] for r in test_rows}), "filed": len(filed)}


# --- figures ------------------------------------------------------------------------------------------------------

def clean_svg(text):
    """Inline-safe SVG: no XML prolog/doctype, no scripts or external references."""
    text = re.sub(r"<\?xml[^>]*\?>|<!DOCTYPE[^>]*>", "", text).strip()
    if re.search(r"<script|xlink:href\s*=\s*\"(?!#)|\shref\s*=\s*\"(?!#)", text, re.I):
        sys.exit("figure SVG has scripts or external references; regenerate it with lab-steps-plot.py")
    return re.sub(r"<svg\b", '<svg role="img" style="max-width:100%;height:auto"', text, count=1)


def draw_figure(args, out_prefix):
    """Run lab-steps-plot.py for a default timeline; returns (svg, png or None)."""
    stem = out_prefix + "-timeline"
    cmd = [sys.executable, os.path.join(HERE, "lab-steps-plot.py"), args.series, args.steps, "--out", stem,
           "--png", "auto"] + (args.plot_arg or [])
    p = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        sys.exit("lab-steps-plot.py failed:\n" + p.stderr[-2000:])
    return stem + ".svg", (stem + ".png" if os.path.isfile(stem + ".png") else None)


# --- HTML ---------------------------------------------------------------------------------------------------------

CSS = """
:root{color-scheme:light dark;--bg:#ffffff;--fg:#1f2328;--muted:#59636e;--line:#d1d9e0;--head:#f6f8fa;--card:#ffffff;
--up:#cf222e;--down:#1a7f37;--warn:#9a6700;--chip:#eff2f5;--link:#0969da}
@media (prefers-color-scheme: dark){:root{--bg:#0d1117;--fg:#e6edf3;--muted:#9198a1;--line:#3d444d;--head:#151b23;
--card:#ffffff;--up:#ff7b72;--down:#56d364;--warn:#d29922;--chip:#262c36;--link:#4493f8}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.5 -apple-system,"Segoe UI",Helvetica,Arial,sans-serif}main{max-width:1280px;margin:0 auto;padding:24px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:18px;margin:28px 0 8px;padding-bottom:4px;border-bottom:1px solid var(--line)}
h3{font-size:15px;margin:16px 0 6px}a{color:var(--link)}code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
pre{background:var(--head);padding:8px;border-radius:6px;overflow:auto}.muted{color:var(--muted)}
.figure{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px;margin:8px 0;overflow:auto}
table{border-collapse:collapse;width:100%;font-size:12.5px}th,td{border-bottom:1px solid var(--line);padding:4px 6px;
text-align:left;vertical-align:top}th{background:var(--head);position:sticky;top:0;cursor:pointer;white-space:nowrap}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.up{color:var(--up)}.down{color:var(--down)}
.warn{color:var(--warn)}.chip{display:inline-block;background:var(--chip);border-radius:10px;padding:0 8px;margin:2px 4px 2px 0}
.scroll{max-height:640px;overflow:auto;border:1px solid var(--line);border-radius:6px}
.controls{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}.controls input,.controls select{font:inherit;color:var(--fg);
background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:3px 6px}.test{word-break:break-all}
dl{display:grid;grid-template-columns:fit-content(320px) 1fr;gap:2px 12px;font-size:12.5px}dt{color:var(--muted)}dd{margin:0}
"""

JS = """
(function(){
function num(v){var x=parseFloat(v);return isNaN(x)?null:x;}
document.querySelectorAll('table.sortable').forEach(function(t){
  t.querySelectorAll('th').forEach(function(th,i){th.title='Sort';th.addEventListener('click',function(){
    var tb=t.tBodies[0],rows=Array.prototype.slice.call(tb.rows),asc=th.dataset.dir!=='asc';
    t.querySelectorAll('th').forEach(function(h){delete h.dataset.dir;});th.dataset.dir=asc?'asc':'desc';
    rows.sort(function(a,b){var x=a.cells[i].dataset.v||a.cells[i].textContent,y=b.cells[i].dataset.v||b.cells[i].textContent;
      var nx=num(x),ny=num(y);var c=(nx!==null&&ny!==null)?nx-ny:x.localeCompare(y,undefined,{numeric:true});return asc?c:-c;});
    rows.forEach(function(r){tb.appendChild(r);});});});});
var f=document.getElementById('flt'),lane=document.getElementById('lane'),ver=document.getElementById('verdict'),
  cls=document.getElementById('cls'),cnt=document.getElementById('shown'),t=document.getElementById('tests');
function apply(){if(!t)return;var q=(f.value||'').toLowerCase(),n=0;
  Array.prototype.forEach.call(t.tBodies[0].rows,function(r){var ok=(!q||r.dataset.test.indexOf(q)>=0)&&
    (!lane.value||r.dataset.lane===lane.value)&&(!ver.value||r.dataset.verdict===ver.value)&&(!cls.value||r.dataset.cls===cls.value);
    r.style.display=ok?'':'none';if(ok)n++;});cnt.textContent=n;}
[f,lane,ver,cls].forEach(function(e){if(e)e.addEventListener('input',apply);});
})();
"""


def cls_for(v):
    if v is None:
        return ""
    return "up" if v > 0 else "down" if v < 0 else ""


def render_html(model, title, summary_html, figures, panels):
    h = ['<!doctype html><html lang="en"><head><meta charset="utf-8">',
         '<meta name="viewport" content="width=device-width, initial-scale=1">',
         "<title>{}</title><style>{}</style></head><body><main>".format(esc(title), CSS),
         "<h1>{}</h1>".format(esc(title)),
         '<p class="muted">Regression up (red) means slower; time per operation. Generated from lab data; see '
         'Provenance at the end.</p>']
    if summary_html:
        h.append("<h2>Summary</h2>" + summary_html)
    for cap, svg in figures:
        h.append("<h2>{}</h2><div class=\"figure\">{}</div>".format(esc(cap), svg))
    # steps
    h.append("<h2>Steps</h2>")
    h.append('<div class="scroll"><table class="sortable"><thead><tr><th>Step</th><th>Lab builds</th><th>Commits</th>'
             "<th>Tests (filed)</th><th>Median</th><th>Lanes moved</th><th>Attribution / confidence</th>"
             "<th>Suspects</th><th>Warnings / harness</th></tr></thead><tbody>")
    for s in model["steps"]:
        warn = s["warnings"] + s["harness"]
        h.append("<tr><td data-v=\"{0}\">{0}{1}</td><td>{2} &rarr; {3}</td><td><code>{4}</code></td>"
                 "<td class=\"num\" data-v=\"{5}\">{5} ({6})</td><td class=\"num {7}\" data-v=\"{8}\">{9}</td>"
                 "<td>{10}</td><td>{11}</td><td>{12}</td><td class=\"warn\">{13}</td></tr>".format(
                     s["id"], " *" if s["after_compare"] else "", esc(s["lo"]), esc(s["hi"]), esc(s["commits"]),
                     s["tests"], s["filed"], cls_for(s["median_pct"]),
                     "" if s["median_pct"] is None else s["median_pct"], pct(s["median_pct"]), esc(s["lanes"]),
                     md_inline(s["note"]) if s["note"] else '<span class="muted">-</span>',
                     "<br>".join(esc(x) for x in s["suspects"]) + (
                         ' <span class="muted">({} commits)</span>'.format(s["suspect_count"])
                         if s["suspect_count"] else ""),
                     "<br>".join(esc(x) for x in warn)))
    h.append("</tbody></table></div>")
    if any(s["after_compare"] for s in model["steps"]):
        h.append('<p class="muted">* after the issue\'s compare commit.</p>')
    # tests
    rows = model["tests"]
    h.append("<h2>Tests</h2>")
    for key, label in (("verdict", "Filed-test verdicts (issue lane)"), ("bdn", "BDN classes (issue lane)")):
        if model["counts"].get(key):
            h.append("<p><strong>{}:</strong> {}</p>".format(label, " ".join(
                '<span class="chip">{} {}</span>'.format(esc(k), v) for k, v in model["counts"][key].items())))
    verdicts = sorted({r["verdict"] for r in rows if r["verdict"]})
    classes = sorted({r["bdn_class"] for r in rows if r["bdn_class"]})

    def opts(vals):
        return '<option value="">all</option>' + "".join('<option>{}</option>'.format(esc(v)) for v in vals)
    h.append('<div class="controls"><input id="flt" type="search" placeholder="filter tests" size="40">'
             '<label>lane <select id="lane">{}</select></label><label>verdict <select id="verdict">{}</select></label>'
             '<label>BDN class <select id="cls">{}</select></label><span class="muted"><span id="shown">{}</span> of {} '
             'rows</span></div>'.format(opts(model["lanes"]), opts(verdicts), opts(classes), len(rows), len(rows)))
    h.append('<div class="scroll"><table class="sortable" id="tests"><thead><tr><th>Test</th><th>Lane</th><th>Step</th>'
             "<th>Builds</th><th>Before</th><th>After</th><th>Change</th><th>Share of filed</th><th>BDN class</th>"
             "<th>Workload</th><th>Verdict</th><th>Bucket</th></tr></thead><tbody>")
    for r in rows:
        h.append('<tr data-test="{}" data-lane="{}" data-verdict="{}" data-cls="{}"><td class="test">{}</td><td>{}</td>'
                 '<td class="num">{}</td><td>{}</td><td class="num" data-v="{}">{}</td><td class="num" data-v="{}">{}</td>'
                 '<td class="num {}" data-v="{}">{}</td><td class="num" data-v="{}">{}</td><td>{}</td>'
                 '<td class="num {}" data-v="{}">{}</td><td>{}</td><td>{}</td></tr>'.format(
                     esc(r["test"].lower()), esc(r["lane"]), esc(r["verdict"]), esc(r["bdn_class"]), esc(r["test"]),
                     esc(r["lane"]), "" if r["step"] is None else r["step"], esc(r["builds"]),
                     "" if r["before"] is None else r["before"], fnum(r["before"]),
                     "" if r["after"] is None else r["after"], fnum(r["after"]),
                     cls_for(r["pct"]), "" if r["pct"] is None else r["pct"], pct(r["pct"]),
                     "" if r["share"] is None else r["share"], "" if r["share"] is None else "{:.0%}".format(r["share"]),
                     esc(r["bdn_class"]), cls_for(r["workload_pct"]),
                     "" if r["workload_pct"] is None else r["workload_pct"], pct(r["workload_pct"]),
                     esc(r["verdict"]), esc(r["bucket"])))
    h.append("</tbody></table></div>")
    for title_, body in panels:
        h.append("<h2>{}</h2>{}".format(esc(title_), body))
    h.append("<h2>Provenance</h2><dl>")
    for k, v in model["provenance"]:
        h.append("<dt>{}</dt><dd>{}</dd>".format(esc(k), esc(v)))
    h.append("</dl></main><script>{}</script></body></html>".format(JS))
    return "\n".join(h)


def table_html(cols, rows):
    isnum = [bool(rows) and all(isinstance(r[i], (int, float)) and not isinstance(r[i], bool)
                                for r in rows if r[i] is not None) for i in range(len(cols))]
    out = ['<div class="scroll"><table class="sortable"><thead><tr>' + "".join(
        '<th{}>{}</th>'.format(' class="num"' if isnum[i] else "", esc(c)) for i, c in enumerate(cols)) +
        "</tr></thead><tbody>"]
    for r in rows:
        out.append("<tr>" + "".join('<td class="num" data-v="{0}">{1}</td>'.format(esc(v), esc(fnum(v)))
                                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                                    else "<td>{}</td>".format(esc(v)) for v in r) + "</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def md_table(cols, rows):
    def cell(v):
        s = fnum(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else ("" if v is None else str(v))
        return s.replace("|", "&#124;").replace("\n", " ")
    return "\n".join(["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)] +
                     ["| " + " | ".join(cell(v) for v in r) + " |" for r in rows])


def panels_from(args):
    """[(title, html, md)] for mode-split and gc-cost JSON."""
    out = []
    if args.mode_split:
        with open(args.mode_split, encoding="utf-8") as f:
            d = json.load(f)
        cols = ["class", "lane", "n", "reg", "imp", "geomean"]
        rows = [[r.get(c) for c in cols] for r in d.get("rows", [])]
        extra = "<p>{}</p>".format(esc(d.get("verdict", ""))) if d.get("verdict") else ""
        for e in d.get("excursions") or []:
            extra += "<p class=\"warn\">excursion: {} x{} at {}{}</p>".format(
                esc(e.get("lane")), esc(e.get("shift")), esc(e.get("pair")),
                ", reverted at " + esc(e["reverts_at"]) if e.get("reverts_at") else ", persists")
        out.append(("Execution-mode split (mode-split.py)", table_html(cols, rows) + extra,
                    md_table(cols, rows) + ("\n\n" + d["verdict"] if d.get("verdict") else "")))
    if args.gc_cost:
        with open(args.gc_cost, encoding="utf-8") as f:
            d = json.load(f)
        cols = ["lane", "Gen0/1k ops", "n", "median Δns", "ratio", "Gen0 after/before"]
        rows = []
        for ln, rep in (d.get("lanes") or {}).items():
            for b, x in rep.get("bands", {}).items():
                rows.append([ln, b, x["n"], x["median_delta_ns"], x["median_ratio"], x.get("median_gen0_ratio")])
        v = "".join("<p>{}</p>".format(esc(x)) for x in d.get("verdicts") or [])
        out.append(("Per-GC cost (gc-cost.py)", table_html(cols, rows) + v,
                    md_table(cols, rows) + "\n\n" + "\n".join("- " + x for x in d.get("verdicts") or [])))
    return out


def render_md(model, title, summary_md, pngs, panels, max_rows):
    out = ["# " + title, ""]
    if summary_md:
        out += [summary_md.strip(), ""]
    for cap, png in pngs:
        out += ["![{}]({})".format(cap, png), ""]
    out += ["## Steps", ""]
    out.append(md_table(["Step", "Lab builds", "Commits", "Tests (filed)", "Median", "Lanes moved",
                         "Attribution / confidence", "Warnings / harness"],
                        [["{}{}".format(s["id"], " *" if s["after_compare"] else ""),
                          "{} → {}".format(s["lo"], s["hi"]), "`{}`".format(s["commits"]),
                          "{} ({})".format(s["tests"], s["filed"]), pct(s["median_pct"]), s["lanes"],
                          s["note"] or "-", "; ".join(s["warnings"] + s["harness"])[:300]]
                         for s in model["steps"]]))
    out += ["", "## Tests", ""]
    for key, label in (("verdict", "Filed-test verdicts (issue lane)"), ("bdn", "BDN classes (issue lane)")):
        if model["counts"].get(key):
            out.append("**{}:** {}".format(label, ", ".join("{} {}".format(k, v)
                                                            for k, v in model["counts"][key].items())))
    rows = model["tests"][:max_rows]
    out += ["", "<details><summary>{} of {} rows (largest moves on the issue lane first; the HTML report has all)"
                "</summary>".format(len(rows), len(model["tests"])), ""]
    out.append(md_table(["Test", "Lane", "Step", "Before", "After", "Change", "BDN class", "Workload", "Verdict"],
                        [[r["test"], r["lane"], r["step"], r["before"], r["after"], pct(r["pct"]), r["bdn_class"],
                          pct(r["workload_pct"]), r["verdict"]] for r in rows]))
    out += ["", "</details>", ""]
    for t, _, md in panels:
        out += ["## " + t, "", md, ""]
    out += ["## Provenance", ""] + ["- **{}:** {}".format(k, v) for k, v in model["provenance"]]
    return "\n".join(out) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("steps", help="lab-steps.py --json output")
    ap.add_argument("--out", required=True, help="output prefix: writes OUT.html, OUT.md and OUT-figN.png")
    ap.add_argument("--title", help="report title (default from the issue number)")
    ap.add_argument("--summary", help="Markdown file with the summary/verdict (short)")
    ap.add_argument("--figure", action="append", metavar="[CAPTION=]FILE.svg",
                    help="lab-steps-plot SVG to embed (repeatable); a .png next to it is used in the Markdown")
    ap.add_argument("--series", help="KQL 11 series TSV: provenance, and the default figure when no --figure")
    ap.add_argument("--plot-arg", action="append", help="extra lab-steps-plot.py argument for the default figure "
                                                        "(repeatable; use --plot-arg=--steps)")
    ap.add_argument("--bdn", action="append", metavar="[LANE=]FILE", help="bdn-overhead-check.py --json or --tsv")
    ap.add_argument("--step-note", action="append", metavar="SEL=TEXT",
                    help="attribution and confidence for a step (SEL: id, after build, LO->HI)")
    ap.add_argument("--mode-split", help="mode-split.py --json output")
    ap.add_argument("--gc-cost", help="gc-cost.py --json output")
    ap.add_argument("--kql", action="append", help="KQL template id used (repeatable)")
    ap.add_argument("--provenance", action="append", metavar="KEY=VALUE", help="extra provenance line")
    ap.add_argument("--all-tests", action="store_true", help="list every step member, not only the filed tests")
    ap.add_argument("--md-rows", type=int, default=60, help="per-test rows in the Markdown fallback (default 60)")
    a = ap.parse_args(argv)
    with open(a.steps, encoding="utf-8") as f:
        steps = json.load(f)
    plot = _plot_mod()
    out = os.path.abspath(a.out)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    model = build_model(steps, a, plot)
    num = (steps.get("issue") or {}).get("number")
    title = a.title or ("Perf lab analysis: dotnet/perf-autofiling-issues#{}".format(num) if num
                        else "Perf lab analysis")
    figs = []
    for spec in a.figure or []:
        cap, eq, path = spec.partition("=")
        if not eq:
            cap, path = "Lab steps" if not figs else "Figure {}".format(len(figs) + 1), spec
        figs.append((cap, path))
    if not figs and a.series:
        svg, _ = draw_figure(a, out)
        figs.append(("Lab steps", svg))
    figures, pngs = [], []
    for i, (cap, path) in enumerate(figs, 1):
        with open(path, encoding="utf-8") as f:
            figures.append((cap, clean_svg(f.read())))
        png = os.path.splitext(path)[0] + ".png"
        if os.path.isfile(png):
            dest = "{}-fig{}.png".format(out, i)
            if os.path.abspath(png) != dest:
                shutil.copyfile(png, dest)
            pngs.append((cap, os.path.basename(dest)))
    summary_md = None
    if a.summary:
        with open(a.summary, encoding="utf-8") as f:
            summary_md = f.read()
    panels = panels_from(a)
    page = render_html(model, title, md_to_html(summary_md) if summary_md else "", figures,
                       [(t, h) for t, h, _ in panels])
    with open(out + ".html", "w", encoding="utf-8", newline="\n") as f:
        f.write(page)
    with open(out + ".md", "w", encoding="utf-8", newline="\n") as f:
        f.write(render_md(model, title, summary_md, pngs, panels, a.md_rows))
    print("wrote {}.html ({:.0f} KB, {} steps, {} test rows) and {}.md{}".format(
        out, len(page.encode("utf-8")) / 1024, len(model["steps"]), len(model["tests"]), out,
        " + " + ", ".join(p for _, p in pngs) if pngs else ""), file=sys.stderr)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
