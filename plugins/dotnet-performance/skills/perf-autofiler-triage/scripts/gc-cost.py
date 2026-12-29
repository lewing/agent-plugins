#!/usr/bin/env python3
"""Per-GC cost at a lab step: does a test's change scale with how often it triggers a gen0 GC?

BDN's MemoryDiagnoser records Gen0 collections per 1000 operations next to the duration (Kusto `Measurements`,
`TestCounterName == 'Gen0'`). If the GC itself, or what it walks (R2R images, GC info, stack-walk lookups), gets
more expensive per collection, each test slows by (GCs per op) x (extra cost per GC): flat for tests that never
collect, growing ~10x per band of GC rate, while the GC counts stay the same. An allocation-path change instead
scales with bytes allocated (KQL 12), and a GC-policy change shows up as changed GC counts.

Per lane it bands the tests by before-step Gen0 per 1000 ops (none / <1 / 1-10 / 10-100 / >=100) and reports the
median change in ns per op, the median duration ratio, the median Gen0 ratio (after/before; ~1.000 means the GC
counts didn't change), and the implied cost per gen0 GC: the median over tests with >= --min-gc Gen0/1000 ops of
delta_ns / (Gen0 / 1000).

#83946 (20261208.2 -> .4): composite +2 / +21 / +273 / +2,778 ns across the GC bands (about +7 us per gen0 GC),
per-assembly r2r about -4 us per GC, interpreter unchanged, Gen0 counts identical: a per-GC cost change from an
R2R image/GC-info/stack-walk change (dotnet/runtime#136259), lane-specific by image shape.

Input: KQL template 16 as TSV (Lane, TestName, D, DA, G0, G0A [, Al]):
  kusto-query.py -f k16.kql --format tsv --max-rows 100000 > gc.tsv
  gc-cost.py gc.tsv [--lanes r2r_composite,r2r,interp] [--min-gc 10] [--json]
Python 3.7+, stdlib only.
"""
import argparse
import collections
import csv
import json
import math
import statistics as st
import sys

BANDS = ["none", "<1", "1-10", "10-100", ">=100"]


def num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def band(g0):
    if g0 is None:
        return None
    if g0 <= 0:
        return "none"
    return "<1" if g0 < 1 else "1-10" if g0 < 10 else "10-100" if g0 < 100 else ">=100"


def load(path):
    """{lane: [{test, d, da, g0, g0a}]}; rows without both durations or the before Gen0 are dropped."""
    out = collections.defaultdict(list)
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            d, da, g0, g0a = (num(r.get(k)) for k in ("D", "DA", "G0", "G0A"))
            if d is None or da is None or d <= 0 or da <= 0 or g0 is None or g0 < 0:
                continue
            out[r["Lane"]].append({"test": r["TestName"], "d": d, "da": da, "g0": g0, "g0a": g0a})
    return out


def lane_report(rows, min_gc=10.0):
    bands = {}
    for b in BANDS:
        rs = [r for r in rows if band(r["g0"]) == b]
        if not rs:
            continue
        gr = [r["g0a"] / r["g0"] for r in rs if r["g0"] > 0 and r["g0a"] is not None]
        bands[b] = {"n": len(rs),
                    "median_delta_ns": st.median(r["da"] - r["d"] for r in rs),
                    "median_ratio": st.median(r["da"] / r["d"] for r in rs),
                    "median_gen0_ratio": st.median(gr) if gr else None}
    per_gc = [(r["da"] - r["d"]) / (r["g0"] / 1000.0) for r in rows if r["g0"] >= min_gc]
    gr = [r["g0a"] / r["g0"] for r in rows if r["g0"] > 0 and r["g0a"] is not None]
    return {"tests": len(rows), "bands": bands,
            "cost_per_gc_ns": st.median(per_gc) if per_gc else None, "cost_tests": len(per_gc),
            "gen0_ratio": st.median(gr) if gr else None,
            "gen0_changed_share": (sum(1 for x in gr if abs(x - 1) > 0.10) / len(gr)) if gr else None}


def verdict(lane, rep):
    """'per-GC cost change' when the GC bands move the same way, growing with the GC rate, the no-GC band is flat
    and the GC counts didn't change."""
    b = rep["bands"]
    gc = [b[x]["median_delta_ns"] for x in ("1-10", "10-100", ">=100") if x in b]
    none = b.get("none")
    flat = none is None or abs(none["median_ratio"] - 1) < 0.01
    same_gc = rep["gen0_ratio"] is not None and abs(rep["gen0_ratio"] - 1) < 0.02
    sign = len(gc) >= 2 and (all(x > 0 for x in gc) or all(x < 0 for x in gc))
    grows = sign and all(abs(y) > abs(x) for x, y in zip(gc, gc[1:]))
    cost = rep["cost_per_gc_ns"]
    if grows and flat and same_gc and cost is not None:
        return "{}: per-GC cost change, {:+.1f} us per gen0 GC; GC counts unchanged (median ratio {:.3f}), no-GC " \
               "tests flat. Suspect what each GC walks: R2R image shape, GC info, stack-walk/code lookups.".format(
                   lane, cost / 1000, rep["gen0_ratio"])
    why = []
    if not grows:
        why.append("the change doesn't grow with GC rate")
    if not flat:
        why.append("tests without GCs moved too (median x{:.3f})".format(none["median_ratio"]))
    if not same_gc:
        why.append("GC counts changed (median Gen0 ratio {})".format(
            "?" if rep["gen0_ratio"] is None else "{:.3f}".format(rep["gen0_ratio"])))
    return "{}: no per-GC cost signature ({})".format(lane, "; ".join(why))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tsv", help="KQL template 16 output")
    ap.add_argument("--lanes", help="comma list of Lane values, in display order (default: all in the TSV)")
    ap.add_argument("--min-gc", type=float, default=10.0,
                    help="Gen0 per 1000 ops a test needs to count toward the cost per GC (default 10)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    data = load(a.tsv)
    lanes = [x.strip() for x in a.lanes.split(",")] if a.lanes else sorted(data)
    missing = [ln for ln in lanes if ln not in data]
    if missing:
        sys.exit("no rows for lane(s) {} (lanes in {}: {})".format(", ".join(missing), a.tsv,
                                                                  ", ".join(sorted(data)) or "none"))
    reps = {ln: lane_report(data[ln], a.min_gc) for ln in lanes}
    verdicts = [verdict(ln, reps[ln]) for ln in lanes]
    if a.json:
        json.dump({"lanes": reps, "verdicts": verdicts}, sys.stdout, indent=1)
        sys.stdout.write("\n")
        return 0
    print("{:14} {:7} {:>5} {:>12} {:>8} {:>10}".format("lane", "Gen0/1k", "n", "median Δns", "ratio", "Gen0 a/b"))
    for ln in lanes:
        for b in BANDS:
            x = reps[ln]["bands"].get(b)
            if x:
                print("{:14} {:7} {:5} {:12.2f} {:8.4f} {:>10}".format(
                    ln, b, x["n"], x["median_delta_ns"], x["median_ratio"],
                    "-" if x["median_gen0_ratio"] is None else "{:.3f}".format(x["median_gen0_ratio"])))
        r = reps[ln]
        cost = "n/a" if r["cost_per_gc_ns"] is None else "{:+.2f} us".format(r["cost_per_gc_ns"] / 1000)
        print("{:14} cost per gen0 GC {} (median of {} tests with Gen0 >= {:g}/1k ops); Gen0 changed >10% on {}\n"
              .format(ln, cost, r["cost_tests"], a.min_gc,
                      "-" if r["gen0_changed_share"] is None else "{:.1%} of tests".format(r["gen0_changed_share"])))
    for v in verdicts:
        print(v)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
