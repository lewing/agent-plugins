#!/usr/bin/env python3
"""Wasm step counts split by execution mode: which tests really run interpreted on the per-assembly r2r lane?

On the wasm `r2r` (per-assembly) lane many benchmarks run mixed-mode: interpreted code calling R2R methods, at
about interpreter speed (IterateFor<Int32>.List: 30 us on r2r, 0.27 us composite, 31 us interpreter). A change to
interp<->R2R transitions (InvokeManagedMethod, call thunks, calli cookies) then moves those tests on r2r only. Counting
regressions/improvements per lane doesn't show it (other tests dilute it); splitting the tests by how they run does.

Each test is placed on the log scale between its composite time (precompiled) and interpreter time, using the
before-step medians: p = (log r2r - log composite) / (log interp - log composite).
  precompiled          p < 0.25   r2r runs about as fast as composite
  mixed                0.25-0.75
  mostly interpreted   p >= 0.75  r2r runs about as slow as the interpreter
  undetermined         composite and interpreter within --min-gap (default 2x): the test doesn't tell the modes apart
Then each (class, lane) gets regression/improvement counts at the step: non-overlapping before/after ranges, a
median change of more than --min-pct and more than --min-ns.

#83390 (20261127.10 -> 20261128.1): mostly-interpreted tests went 46 up / 4 down on r2r, vs 15/14 on the interpreter
and 35/32 on composite, so the r2r regressions were transition costs, not codegen (#83228 had the same shape).

Input: KQL template 14 (per-lane before/after stats for 2-3 lab builds per side), as TSV:
  kusto-query.py -f k14.kql --format tsv --max-rows 100000 > perlane.tsv
  mode-split.py perlane.tsv [--issue issues.json] [--namespaces 10] [--json]

A lane that stops running inside the window (the Viper interpreter lane was paused between 20261214.3 and
20261221.1) keeps
its before medians for the classification (KQL 14 keeps before-only rows) and gets no counts; the output names it.
--lane-ref LANE=TSV supplies before medians from another window when the lane has none in this one.

Build-pair sanity check (--pairs, KQL template 15): each lane's suite-wide geomean change between consecutive lab
builds of the window. A lane-wide shift that reverses a few builds later (#83701: the interpreter lane went x1.17 at
20261208.2->.4 and x0.86 back at .5->20261209.1, on every test) is an excursion of the lab, not the step; if KQL 14's
before/after builds include it, that lane's column counts the excursion. Give --before/--after (KQL 14's build lists)
to have the affected lanes named, then rerun KQL 14 without those builds.
  mode-split.py perlane.tsv --pairs pairs.tsv --before 20261208.1,20261208.2 --after 20261208.4,20261208.5,20261209.1
Same mechanism as an earlier excursion? (--compare EARLIER.tsv [--ceiling REVERT.tsv], each a KQL 14 output for
that pair of builds.) Per lane: the correlation of per-test log ratios (after/before) between this step and the
earlier one, and the median of (this step / earlier) per test. --ceiling is the earlier excursion's own revert pair
(its ratios inverted): how well a known-identical move correlates with itself, i.e. the noise ceiling. A correlation
near the ceiling, with a median ratio of ratios near 1.0, means the two moves share a per-test signature, so a cause
only one of them had (a V8 bump present only now) can't be the whole story (#83858: 0.64 vs a 0.65 ceiling; ratio of
ratios 1.002, p10-p90 0.945-1.065; a control pair 0.01).
Python 3.7+, stdlib only.
"""
import argparse
import collections
import csv
import json
import math
import statistics
import sys

CLASSES = ["precompiled", "mixed", "mostly interpreted", "undetermined"]
NUM = ("BLo", "BHi", "BMed", "ALo", "AHi", "AMed")


def num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def load(path):
    """{test: {lane: {BLo, BHi, BMed[, ALo, AHi, AMed]}}}. A row without after values (a lane that stopped running
    inside the window) keeps its before medians for classification; rows without usable before values are dropped."""
    out = collections.defaultdict(dict)
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            v = {k: num(r.get(k)) for k in NUM}
            if None in (v["BLo"], v["BHi"], v["BMed"]):
                continue
            if None in (v["ALo"], v["AHi"], v["AMed"]):
                v = {k: v[k] for k in ("BLo", "BHi", "BMed")}
            out[r["TestName"]][r["Lane"]] = v
    return out


def load_ref(spec, data):
    """--lane-ref LANE=TSV: before medians for a lane missing from KQL 14 (e.g. from an earlier window), as TestName
    plus BMed (or the first numeric column). Fills only tests that lack that lane."""
    lane, eq, path = spec.partition("=")
    if not eq:
        sys.exit("--lane-ref wants LANE=TSV, got " + spec)
    n = 0
    with open(path, encoding="utf-8", newline="") as f:
        rd = csv.DictReader(f, delimiter="\t")
        col = "BMed" if "BMed" in rd.fieldnames else next((c for c in rd.fieldnames if c != "TestName"), None)
        for r in rd:
            v = num(r.get(col))
            if v and r.get("TestName") and lane not in data[r["TestName"]]:
                data[r["TestName"]][lane] = {"BLo": v, "BHi": v, "BMed": v}
                n += 1
    return n


def has_after(v):
    return "AMed" in v


def move(v, min_pct, min_ns):
    """'reg' / 'imp' / 'flat' for one lane's before/after stats."""
    ratio = v["AMed"] / v["BMed"]
    delta = v["AMed"] - v["BMed"]
    if v["ALo"] > v["BHi"] and ratio > 1 + min_pct and delta > min_ns:
        return "reg"
    if v["AHi"] < v["BLo"] and ratio < 1 - min_pct and delta < -min_ns:
        return "imp"
    return "flat"


def mode(lanes, target, comp, interp, min_gap):
    if not all(k in lanes for k in (target, comp, interp)):
        return None
    lc, li, lt = (math.log(lanes[k]["BMed"]) for k in (comp, interp, target))
    if li - lc < math.log(min_gap):
        return "undetermined"
    p = (lt - lc) / (li - lc)
    return "precompiled" if p < 0.25 else ("mixed" if p < 0.75 else "mostly interpreted")


def split(data, lanes, target, comp, interp, min_gap=2.0, min_pct=0.05, min_ns=1.0):
    """{(class, lane): Counter(n, reg, imp, logsum)}, {test: class}."""
    agg = collections.defaultdict(collections.Counter)
    classes = {}
    for t, x in data.items():
        c = mode(x, target, comp, interp, min_gap)
        if c is None:
            continue
        classes[t] = c
        for ln in lanes:
            if ln in x and has_after(x[ln]):
                k = agg[(c, ln)]
                k["n"] += 1
                k[move(x[ln], min_pct, min_ns)] += 1
                k["logsum"] += math.log(x[ln]["AMed"] / x[ln]["BMed"])
    return agg, classes


def verdict(agg, target, others):
    """A one-line reading when the target lane's mostly-interpreted tests are skewed and the other lanes aren't."""
    def skew(c):
        return c["reg"] >= 10 and c["reg"] >= 3 * max(1, c["imp"])

    def iskew(c):
        return c["imp"] >= 10 and c["imp"] >= 3 * max(1, c["reg"])
    mi = agg.get(("mostly interpreted", target))
    if not mi:
        return None
    pre = agg.get(("precompiled", target), collections.Counter())
    rest = ", ".join("{} {}/{}".format(o, agg[("mostly interpreted", o)]["reg"], agg[("mostly interpreted", o)]["imp"])
                     for o in others if ("mostly interpreted", o) in agg)
    calm = all(not skew(agg[("mostly interpreted", o)]) and not iskew(agg[("mostly interpreted", o)])
               for o in others if ("mostly interpreted", o) in agg)
    for f, word in ((skew, "regressions"), (iskew, "improvements")):
        if f(mi) and calm and not f(pre):
            return ("{} {} concentrate in mostly-interpreted tests: {}/{} up/down, vs {}; precompiled {}/{}. Suspect "
                    "interp<->R2R transition costs in the runtime (InvokeManagedMethod, call thunks): diff the lab's "
                    "dotnet.native.wasm (wasm profile, r2r-only signature)."
                    .format(target, word, mi["reg"], mi["imp"], rest, pre["reg"], pre["imp"]))
    return "no execution-mode skew on {}: mostly interpreted {}/{} up/down, vs {}".format(
        target, mi["reg"], mi["imp"], rest)


def load_pairs(path, min_share=0.25):
    """{lane: [(from, to, geomean, n)]} in build order, one pair per step of the window: KQL 15 also emits pairs that
    skip a build (tests missing from it), which are dropped (fewer than min_share of the lane's largest N)."""
    rows = collections.defaultdict(list)
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            try:
                frm, _, to = r["Pair"].partition("->")
                rows[r["Lane"]].append((r.get("At", ""), frm, to, float(r["GeoMean"]), int(float(r["N"]))))
            except (KeyError, ValueError):
                continue
    out = {}
    for lane, rs in rows.items():
        top = max(x[4] for x in rs)
        best = {}
        for at, frm, to, g, n in rs:
            if n >= min_share * top and (to not in best or n > best[to][4]):
                best[to] = (at, frm, to, g, n)
        out[lane] = [x[1:] for x in sorted(best.values())]
    return out


def excursions(pairs, min_shift=0.05, window=4):
    """Lane-wide shifts of at least min_shift (suite geomean) and whether they reverse within `window` pairs:
    [{lane, at, to, shift, reverts_at, builds}] where builds are the lab builds inside a reverted excursion."""
    out = []
    lim = math.log(1 + min_shift)
    for lane, ps in pairs.items():
        i = 0
        while i < len(ps):
            frm, to, g, _ = ps[i]
            if abs(math.log(g)) < lim:
                i += 1
                continue
            cum, back = math.log(g), None
            for j in range(i + 1, min(len(ps), i + 1 + window)):
                cum += math.log(ps[j][2])
                if abs(cum) < abs(math.log(g)) / 3:
                    back = j
                    break
            e = {"lane": lane, "pair": "{}->{}".format(frm, to), "shift": round(g, 4), "reverts_at": None, "builds": []}
            if back is not None:
                e["reverts_at"] = "{}->{}".format(ps[back][0], ps[back][1])
                e["builds"] = [p[1] for p in ps[i:back]]
                i = back + 1
            else:
                i += 1
            out.append(e)
    return out


def excursion_lines(exc, before, after):
    lines = []
    for e in exc:
        if e["reverts_at"]:
            hit = [b for b in e["builds"] if b in before or b in after]
            lines.append("  {}: lane-wide x{} at {}, reverted at {} (excursion builds {}){}".format(
                e["lane"], e["shift"], e["pair"], e["reverts_at"], ", ".join(e["builds"]),
                "; KQL 14 uses {}: this lane's counts measure the excursion, rerun without them".format(
                    ", ".join(hit)) if hit else "" if before or after else
                "; if KQL 14's before/after include these builds, this lane's counts measure the excursion"))
        else:
            lines.append("  {}: lane-wide x{} at {}, persists through the window (a suite-wide step on this lane)"
                         .format(e["lane"], e["shift"], e["pair"]))
    return lines


def log_ratios(data, lane):
    return {t: math.log(x[lane]["AMed"] / x[lane]["BMed"]) for t, x in data.items() if lane in x and has_after(x[lane])}


def pearson(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    return sxy / math.sqrt(sxx * syy) if sxx > 0 and syy > 0 else None


def quantile(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, max(0, int(round(q * (len(xs) - 1)))))]


def compare_steps(now, earlier, lanes, ceiling=None):
    """Per lane {n, r, ratio_median, p10, p90, ceiling} for this step's per-test log ratios against an earlier pair's."""
    out = {}
    for ln in lanes:
        a, b = log_ratios(now, ln), log_ratios(earlier, ln)
        common = sorted(set(a) & set(b))
        if len(common) < 3:
            continue
        rr = [math.exp(a[t] - b[t]) for t in common]
        row = {"n": len(common), "r": pearson([a[t] for t in common], [b[t] for t in common]),
               "ratio_median": statistics.median(rr), "p10": quantile(rr, 0.1), "p90": quantile(rr, 0.9),
               "ceiling": None}
        if ceiling is not None:
            c = log_ratios(ceiling, ln)
            cc = sorted(set(b) & set(c))
            row["ceiling"] = pearson([b[t] for t in cc], [-c[t] for t in cc])
        out[ln] = row
    return out


def compare_lines(cmp_):
    lines = []
    for ln, r in cmp_.items():
        if r["r"] is None:
            continue
        ceil = r["ceiling"]
        shared = r["r"] >= 0.3 and (ceil is None or r["r"] >= 0.8 * ceil) and 0.95 <= r["ratio_median"] <= 1.05
        lines.append("  {:14} n={:5} r={:+.2f}{}  this/earlier median {:.3f} (p10-p90 {:.3f}-{:.3f}){}".format(
            ln, r["n"], r["r"], "" if ceil is None else " (ceiling {:+.2f})".format(ceil), r["ratio_median"],
            r["p10"], r["p90"], "  SAME SIGNATURE: a shared mechanism" if shared else ""))
    return lines


def issue_tests(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    names = []
    for i in (d if isinstance(d, list) else [d]):
        names += [b["name"] for b in i.get("benchmarks", [])]
    return names


def namespace(test):
    return ".".join(test.split("(")[0].split(".")[:-2])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tsv", help="KQL template 14 output (Lane, TestName, BLo, BHi, BMed, BN, ALo, AHi, AMed, AN)")
    ap.add_argument("--target", default="r2r", help="the lane to classify (default r2r)")
    ap.add_argument("--composite", default="r2r_composite", help="precompiled reference lane (default r2r_composite)")
    ap.add_argument("--interp", default="interp", help="interpreter lane (default interp)")
    ap.add_argument("--min-gap", type=float, default=2.0, help="interp/composite ratio needed to classify (default 2)")
    ap.add_argument("--min-pct", type=float, default=5.0, help="minimum median change, %% (default 5)")
    ap.add_argument("--min-ns", type=float, default=1.0, help="minimum median change, ns (default 1)")
    ap.add_argument("--issue", help="perf-issue-parse.py JSON: list the filed tests with their class")
    ap.add_argument("--namespaces", type=int, default=0,
                    help="top N namespaces of the target lane's regressions among mostly-interpreted tests")
    ap.add_argument("--pairs", help="KQL template 15 TSV: per-lane geomean between consecutive builds of the window")
    ap.add_argument("--before", default="", help="KQL 14's before builds, comma-separated (with --pairs)")
    ap.add_argument("--after", default="", help="KQL 14's after builds, comma-separated (with --pairs)")
    ap.add_argument("--min-shift", type=float, default=5.0,
                    help="lane-wide geomean shift that counts as an excursion, %% (default 5)")
    ap.add_argument("--lane-ref", action="append", metavar="LANE=TSV",
                    help="before medians for a lane missing from the TSV (TestName + BMed or one numeric column)")
    ap.add_argument("--compare", metavar="KQL14_TSV",
                    help="an earlier step or excursion (KQL 14 for its builds): per-test correlation with this step")
    ap.add_argument("--ceiling", metavar="KQL14_TSV",
                    help="with --compare: the earlier excursion's revert pair, for the noise ceiling")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    data = load(a.tsv)
    for spec in a.lane_ref or []:
        print("--lane-ref {}: before medians for {} tests".format(spec.split("=")[0], load_ref(spec, data)),
              file=sys.stderr)
    lanes = [a.target, a.interp, a.composite]
    seen = {ln for x in data.values() for ln in x}
    absent = [ln for ln in lanes if ln not in seen]
    if absent:
        sys.exit("no rows for lane(s) {} in {} (lanes there: {}). A lane that stopped running before the step still "
                 "needs before medians: rerun KQL 14 keeping before-only rows (`where BN >= 2`), or pass --lane-ref "
                 "LANE=TSV with medians from an earlier window.".format(", ".join(absent), a.tsv,
                                                                        ", ".join(sorted(seen)) or "none"))
    no_after = [ln for ln in lanes if not any(ln in x and has_after(x[ln]) for x in data.values())]
    agg, classes = split(data, lanes, a.target, a.composite, a.interp, a.min_gap, a.min_pct / 100, a.min_ns)
    if not classes:
        sys.exit("no test has all three lanes ({}); check the TSV's Lane values".format(", ".join(lanes)))
    if a.target in no_after:
        sys.exit("{} has no after-step data: nothing to count".format(a.target))
    v = verdict(agg, a.target, [ln for ln in (a.interp, a.composite) if ln not in no_after])
    if no_after:
        v += ("\nNo after-step data for {} (the lane stopped running inside the window): its before medians classify "
              "the tests, but it has no counts.".format(", ".join(no_after)))
    exc, exc_lines = [], []
    if a.pairs:
        before = {x.strip() for x in a.before.split(",") if x.strip()}
        after = {x.strip() for x in a.after.split(",") if x.strip()}
        exc = excursions(load_pairs(a.pairs), a.min_shift / 100)
        exc_lines = excursion_lines(exc, before, after)
        tainted = sorted({e["lane"] for e in exc if e["reverts_at"] and (not (before or after) or
                                                                       set(e["builds"]) & (before | after))})
        if tainted:
            v += "\nCAUTION: lane-wide excursion on {}; its column doesn't measure the step (build-pair check above)." \
                .format(", ".join(tainted))
    cmp_ = compare_steps(data, load(a.compare), lanes, load(a.ceiling) if a.ceiling else None) if a.compare else {}
    if a.json:
        rows = [{"class": c, "lane": ln, "n": k["n"], "reg": k["reg"], "imp": k["imp"],
                 "geomean": round(math.exp(k["logsum"] / k["n"]), 4)}
                for (c, ln), k in sorted(agg.items(), key=lambda kv: (CLASSES.index(kv[0][0]), lanes.index(kv[0][1])))]
        json.dump({"rows": rows, "verdict": v, "excursions": exc, "lanes_without_after": no_after, "compare": cmp_,
                   "classes": classes if a.issue else None},
                  sys.stdout, indent=1)
        sys.stdout.write("\n")
        return 0
    print("{:20} {:14} {:>5} {:>4} {:>4} {:>6} {:>8}".format("class", "lane", "n", "reg", "imp", "net%", "geomean"))
    for c in CLASSES:
        for ln in lanes:
            k = agg.get((c, ln))
            if k:
                print("{:20} {:14} {:5} {:4} {:4} {:6.1f} {:8.4f}".format(
                    c, ln, k["n"], k["reg"], k["imp"], 100 * (k["reg"] - k["imp"]) / k["n"],
                    math.exp(k["logsum"] / k["n"])))
    if a.pairs:
        print("\nbuild-pair check (KQL 15):" + ("" if exc_lines else " no lane-wide shift of {}% or more".format(
            a.min_shift)))
        for ln in exc_lines:
            print(ln)
    if a.compare:
        print("\nper-test correlation with {} (log ratios after/before):".format(a.compare))
        for ln in compare_lines(cmp_) or ["  no lane with 3+ tests in both"]:
            print(ln)
    print("\n" + v)
    if a.namespaces:
        ns = collections.Counter(namespace(t) for t, c in classes.items()
                                 if c == "mostly interpreted" and has_after(data[t][a.target])
                                 and move(data[t][a.target], a.min_pct / 100, a.min_ns) == "reg")
        print("\n{} regressions among mostly-interpreted tests, by namespace:".format(a.target))
        for n, cnt in ns.most_common(a.namespaces):
            print("  {:4}  {}".format(cnt, n))
    if a.issue:
        print("\nfiled tests:")
        for t in issue_tests(a.issue):
            x = data.get(t, {})
            cells = " ".join(("{}={:.4g}({:.2f},{})".format(ln, x[ln]["BMed"], x[ln]["AMed"] / x[ln]["BMed"],
                                                           move(x[ln], a.min_pct / 100, a.min_ns))
                              if has_after(x[ln]) else "{}={:.4g}(before only)".format(ln, x[ln]["BMed"]))
                             for ln in (a.composite, a.target, a.interp) if ln in x)
            print("  {:60} {:18} {}".format(t[:60], classes.get(t, "-"), cells))
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
