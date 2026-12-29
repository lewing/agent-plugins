#!/usr/bin/env python3
"""Split each benchmark's reported change into its BDN overhead part and its workload part.

BenchmarkDotNet reports Result = Workload - Overhead (per operation). The overhead loop calls an
empty [NoInlining] method. If a JIT/R2R/engine change makes that call cheaper, every reported
result goes up even though no benchmark got slower. A single lab step can mix that artifact with
real regressions, so this script decomposes every benchmark, before -> after:

  Δresult = Δworkload - Δoverhead
            ^^^^^^^^^   ^^^^^^^^^
            real change  harness artifact (a cheaper overhead loop shows up as +)

and classifies it:

  workload-regression   the benchmark's own loop got slower; the overhead shift doesn't explain it
  both                  a workload regression AND a material overhead shift
  workload-improvement  the benchmark's own loop got faster
  overhead-only         only the overhead moved (enough to matter for this benchmark's result)
  unchanged             neither moved materially

"Material" is decided on the workload change itself, never relative to the overhead change: the
workload median moved by more than --pct % of its before value, by more than --min-ns, and by more
than --noise-k robust standard deviations (1.4826 x MAD) of the noisier side's Actual iterations.
(A workload *drop* about the size of the overhead drop is what you'd expect when the same call got
cheaper; it is still reported, as an improvement.) The overhead shift is material when
|Δoverhead| > --pct % of the before result and > --min-ns.

Runs: each --before/--after occurrence is one lab run (its dirs/files are merged, e.g. one per
partition). With one run per side, the noise check uses within-run iteration spread (1.4826 x MAD),
which misses run-to-run lab noise; the script says so and the list is unconfirmed. With 2-3 runs per
side, a workload change must also be non-overlapping across runs (min of after > max of before),
the same rule as KQL template 9. A benchmark is kept if it appears in at least 2 runs per side, so
a partial build doesn't drop it.

Usage:
  bdn-overhead-check.py --before RUN [RUN ...] --after RUN [RUN ...]
                        [--filter REGEX] [--names FILE]
                        [--class workload-regression,both] [--top N] [--json | --tsv]

Each RUN is one lab run (one build's Helix job): `--before b1 b2 b3` and `--before b1 --before b2 --before b3` are
both three runs. A run spread over several directories is DIR1+DIR2 (or their common parent). The output's
"runs:" line says how many runs each side got.
Directories are searched recursively for *-report-full.json (one per Helix partition, or a parent
of all of them). --names restricts to benchmarks listed in a file: one full name per line, or the
JSON output of perf-issue-parse.py (its "benchmarks[].name"): every filed benchmark, regressions and improvements;
--kind regression|improvement keeps one kind. A --names file that selects nothing exits with an error.
"""
import argparse
import glob
import json
import os
import re
import statistics
import sys

CLASSES = ["workload-regression", "both", "workload-improvement", "overhead-only", "unchanged"]


def load(paths, flt):
    out = {}
    files = []
    for p in paths:
        if os.path.isdir(p):
            files += glob.glob(os.path.join(p, "**", "*-report-full.json"), recursive=True)
        else:
            files.append(p)
    for f in sorted(files):
        with open(f, encoding="utf-8") as fh:
            d = json.load(fh)
        for b in d.get("Benchmarks", []):
            name = b.get("FullName") or f"{b.get('Type')}.{b.get('Method')}"
            if flt and not re.search(flt, name):
                continue
            ms = b.get("Measurements") or []

            def per_op(mode, stage):
                return [m["Nanoseconds"] / m["Operations"] for m in ms
                        if m.get("IterationMode") == mode and m.get("IterationStage") == stage and m.get("Operations")]

            ov, wl, rs = per_op("Overhead", "Actual"), per_op("Workload", "Actual"), per_op("Workload", "Result")
            if not wl:
                continue
            o = statistics.median(ov) if ov else 0.0
            w = statistics.median(wl)
            r = statistics.median(rs) if rs else w - o
            out[name] = {"overhead": o, "workload": w, "result": r, "n_overhead": len(ov),
                         "workload_mad": statistics.median(abs(x - w) for x in wl),
                         "n_workload": len(wl), "evaluate_overhead": "EvaluateOverhead=False" not in (b.get("DisplayInfo") or ""),
                         "file": os.path.basename(f)}
    return out


def load_names(path, kind="all"):
    """Benchmark names from a text list or perf-issue-parse.py JSON; kind = regression, improvement or all (JSON only).
    An empty set is an error: a --names that selects nothing used to end in a misleading "no common benchmarks"."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        d = json.loads(text)
    except json.JSONDecodeError:
        names = {l.strip() for l in text.splitlines() if l.strip()}
        if not names:
            sys.exit("--names {}: no benchmark names in the file".format(path))
        return names
    issues = d if isinstance(d, list) else [d]
    marks = [b for i in issues for b in i.get("benchmarks", [])]
    names = {b["name"] for b in marks if kind == "all" or b.get("kind", "regression") == kind}
    if not names:
        kinds = sorted({b.get("kind", "regression") for b in marks})
        sys.exit("--names {}: no {} benchmarks ({} benchmarks in the file{}); try --kind all".format(
            path, "" if kind == "all" else kind, len(marks), ", kinds: " + ", ".join(kinds) if kinds else ""))
    return names


def combine(runs, name):
    """Combine one benchmark across runs: medians of the per-run medians, plus the per-run workloads."""
    rs = [r[name] for r in runs if name in r]
    med = lambda k: statistics.median(x[k] for x in rs)  # noqa: E731
    return {"overhead": med("overhead"), "workload": med("workload"), "result": med("result"),
            "workload_mad": max(x["workload_mad"] for x in rs), "runs": [x["workload"] for x in rs],
            "file": rs[-1]["file"]}


def classify(b, c, pct, min_ns, noise_k):
    d_ov, d_wl = c["overhead"] - b["overhead"], c["workload"] - b["workload"]
    d_res = c["result"] - b["result"]
    # Decide on the workload change itself, never relative to the overhead change.
    if len(b["runs"]) >= 2 and len(c["runs"]) >= 2:
        # Several runs per side: the per-run workloads must not overlap (run-to-run noise in the lab,
        # e.g. a different machine or a rebuilt composite, is much larger than within-run noise).
        noise_ok = min(c["runs"]) > max(b["runs"]) if d_wl > 0 else max(c["runs"]) < min(b["runs"])
        noise = max(b["runs"]) - min(b["runs"])
    else:
        # One run per side: 1.4826*MAD estimates the per-iteration stdev. This only rules out
        # within-run jitter, so the result is unconfirmed.
        noise = 1.4826 * max(b["workload_mad"], c["workload_mad"])
        noise_ok = abs(d_wl) > noise_k * noise
    wl_material = abs(d_wl) > pct / 100 * b["workload"] and abs(d_wl) > min_ns and noise_ok
    ov_material = abs(d_ov) > max(min_ns, pct / 100 * abs(b["result"]))
    if wl_material and d_wl > 0:
        cls = "both" if ov_material else "workload-regression"
    elif wl_material:
        cls = "workload-improvement"
    elif ov_material:
        cls = "overhead-only"
    else:
        cls = "unchanged"
    return {"class": cls,
            "overhead_before": b["overhead"], "overhead_after": c["overhead"],
            "workload_before": b["workload"], "workload_after": c["workload"],
            "result_before": b["result"], "result_after": c["result"],
            "d_overhead": d_ov, "d_workload": d_wl, "d_result": d_res,
            # parts of Δresult: the harness artifact (-Δoverhead) and the real change (Δworkload)
            "overhead_part": -d_ov, "workload_part": d_wl,
            "workload_pct": 100 * d_wl / b["workload"] if b["workload"] else None,
            "workload_noise": noise,
            "file": c["file"]}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--before", nargs="+", action="append", required=True, metavar="RUN",
                    help="one report dir (or file) per run, 2-3 runs recommended; DIR1+DIR2 is one run in two places")
    ap.add_argument("--after", nargs="+", action="append", required=True, metavar="RUN")
    ap.add_argument("--filter", help="regex on benchmark FullName")
    ap.add_argument("--names", help="only these benchmarks (text list, or perf-issue-parse.py JSON)")
    ap.add_argument("--kind", choices=("all", "regression", "improvement"), default="all",
                    help="with perf-issue-parse.py JSON: which filed benchmarks --names keeps (default all; an "
                         "improvements issue has no regressions)")
    ap.add_argument("--pct", type=float, default=5.0, help="materiality threshold, percent (default 5)")
    ap.add_argument("--min-ns", type=float, default=1.0, help="absolute floor for a workload change, ns/op (default 1, as in KQL 9)")
    ap.add_argument("--noise-k", type=float, default=2.0,
                    help="workload change must exceed this many robust stdevs of the iteration samples (default 2)")
    ap.add_argument("--class", dest="classes", help="comma list of classes to list (default: the regressions, plus the improvements with --names)")
    ap.add_argument("--top", type=int, default=40, help="rows to list per class")
    ap.add_argument("--low-overhead-ns", type=float, default=1.0,
                    help="benchmarks whose before overhead/op is below this don't get the lane-wide overhead shift")
    ap.add_argument("--emit-low-overhead-kql", metavar="FILE",
                    help="write `let low_overhead = dynamic([...]);` for KQL template 9 to exclude")
    out = ap.add_mutually_exclusive_group()
    out.add_argument("--json", action="store_true")
    out.add_argument("--tsv", action="store_true", help="every benchmark, tab-separated")
    a = ap.parse_args()

    before_runs = [load(run.split("+"), a.filter) for group in a.before for run in group]
    after_runs = [load(run.split("+"), a.filter) for group in a.after for run in group]
    multi = len(before_runs) >= 2 and len(after_runs) >= 2
    # a benchmark counts if it is in at least 2 runs per side (1 if only one run was given), so a
    # partial build (missing partition) doesn't silently drop it
    need_b, need_a = min(2, len(before_runs)), min(2, len(after_runs))
    names_b = {k for r in before_runs for k in r if sum(k in x for x in before_runs) >= need_b}
    names_a = {k for r in after_runs for k in r if sum(k in x for x in after_runs) >= need_a}
    before = {k: combine(before_runs, k) for k in names_b}
    after = {k: combine(after_runs, k) for k in names_a}
    wanted = load_names(a.names, a.kind) if a.names else None
    common = sorted(set(before) & set(after))
    missing = sorted(wanted - set(common)) if wanted else []
    if wanted is not None:
        common = [k for k in common if k in wanted]
    if not common:
        sys.exit(f"no common benchmarks (before={len(before)}, after={len(after)}"
                 + (f", wanted={len(wanted)}" if wanted else "") + ")")

    rows = [dict(name=k, **classify(before[k], after[k], a.pct, a.min_ns, a.noise_k)) for k in common]
    counts = {c: sum(1 for r in rows if r["class"] == c) for c in CLASSES}
    med_ov_b = statistics.median(r["overhead_before"] for r in rows)
    med_ov_a = statistics.median(r["overhead_after"] for r in rows)
    reg = [r for r in rows if r["class"] in ("workload-regression", "both")]
    # Benchmarks with OperationsPerInvoke > 1 (StoreBlock, GDV, Span slicing, ...) have ~0 overhead/op, so a
    # lane-wide overhead constant (KQL 9) fakes a -Δoverhead "improvement" for them.
    low_ov = sorted(k for k in before if before[k]["overhead"] < a.low_overhead_ns)
    if a.emit_low_overhead_kql:
        with open(a.emit_low_overhead_kql, "w", encoding="utf-8") as fh:
            fh.write("// benchmarks with BDN overhead/op < %g ns (from bdn-overhead-check.py); exclude them in KQL 9\n"
                     % a.low_overhead_ns)
            fh.write("let low_overhead = dynamic(%s);\n" % json.dumps(low_ov))
    reported_up = [r for r in rows if r["d_result"] > max(a.min_ns, a.pct / 100 * abs(r["result_before"]))]
    artifact_share = (sum(1 for r in reported_up if r["class"] == "overhead-only") / len(reported_up)) if reported_up else 0.0
    summary = {"benchmarks": len(rows), "missing_names": missing,
               "median_overhead_before_ns": med_ov_b, "median_overhead_after_ns": med_ov_a,
               "median_d_overhead_ns": statistics.median(r["d_overhead"] for r in rows),
               "runs_before": len(before_runs), "runs_after": len(after_runs), "confirmed": multi,
               "low_overhead_benchmarks": len(low_ov),
               "counts": counts, "reported_regressions": len(reported_up),
               "reported_regressions_overhead_only": sum(1 for r in reported_up if r["class"] == "overhead-only"),
               "reported_regressions_real": sum(1 for r in reported_up if r["class"] in ("workload-regression", "both")),
               "workload_regressions": [r["name"] for r in sorted(reg, key=lambda r: -(r["workload_pct"] or 0))]}

    if a.json:
        json.dump({"summary": summary, "rows": rows}, sys.stdout, indent=1)
        sys.stdout.write("\n")
        return
    if a.tsv:
        cols = ["name", "class", "overhead_before", "overhead_after", "workload_before", "workload_after",
                "result_before", "result_after", "overhead_part", "workload_part", "workload_pct"]
        print("\t".join(cols))
        for r in rows:
            print("\t".join(r["name"] if k == "name" else r["class"] if k == "class" else
                            "" if r[k] is None else f"{r[k]:.4f}" for k in cols))
        return

    print(f"benchmarks compared: {len(rows)}  (before-only {len(set(before) - set(after))}, "
          f"after-only {len(set(after) - set(before))}"
          + (f", requested but not found {len(missing)}" if wanted else "") + ")")
    print(f"median overhead ns/op: {med_ov_b:.3f} -> {med_ov_a:.3f}  (median Δ {summary['median_d_overhead_ns']:+.3f})")
    print(f"runs: {len(before_runs)} before, {len(after_runs)} after")
    if low_ov and abs(summary["median_d_overhead_ns"]) >= a.min_ns / 2:
        print(f"{len(low_ov)} benchmark(s) report < {a.low_overhead_ns:g} ns overhead/op (OperationsPerInvoke): KQL 9's "
              "lane-wide overhead correction is wrong for them; exclude them (--emit-low-overhead-kql)")
    print("classes: " + ", ".join(f"{c} {counts[c]}" for c in CLASSES))
    if not multi:
        print("NOTE: one run per side. Workload classes only rule out within-run jitter; run-to-run lab noise "
              "(other machine, rebuilt composite) is larger, so this list is unconfirmed. Pass 2-3 runs per side "
              "(--before r1/ r2/ ... --after a1/ a2/ ...) or confirm with KQL 9 before reporting a list.")
    if reported_up:
        print(f"reported regressions (Δresult > {a.pct:g}%): {len(reported_up)}; overhead-only "
              f"{summary['reported_regressions_overhead_only']} ({artifact_share:.0%}), real workload "
              f"{summary['reported_regressions_real']}")
    show = a.classes.split(",") if a.classes else (
        ["workload-improvement"] if a.names and a.kind == "improvement" else
        ["workload-regression", "both"] + (["workload-improvement"] if a.names and a.kind == "all" else []))
    for cls in show:
        sel = sorted((r for r in rows if r["class"] == cls), key=lambda r: -abs(r["workload_pct"] or 0))
        if not sel:
            continue
        print(f"\n== {cls} ({len(sel)})")
        print(f"{'benchmark':70} {'workload b->a (ns)':>26} {'Δwl%':>7} {'Δres':>9} {'= real':>9} {'+ ovh':>7}")
        for r in sel[:a.top]:
            print(f"{r['name'][:70]:70} {r['workload_before']:12.2f}->{r['workload_after']:<12.2f}"
                  f" {r['workload_pct']:+6.1f}% {r['d_result']:+9.2f} {r['workload_part']:+9.2f} {r['overhead_part']:+7.2f}")
        if len(sel) > a.top:
            print(f"... {len(sel) - a.top} more (--top, or --json/--tsv for all)")
    if missing:
        print(f"\nrequested but not in both runs ({len(missing)}): fetch more partitions? e.g. {missing[0]}")


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
