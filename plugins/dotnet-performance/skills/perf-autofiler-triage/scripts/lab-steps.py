#!/usr/bin/env python3
"""Find the lab steps in several tests' histories and group them into attributable steps.

An autofiled issue's tests don't necessarily share one step. The autofiler can file tests that moved
at different builds (even days after the issue's compare commit) under one range. This finds each
test's steps independently, on every lane in the input, then groups the steps whose build brackets
overlap. Each group gets the narrowest lab-build commit range, the tests and lanes that moved,
whether the new level holds, and which earlier step it reverses (mirror test).

Input: KQL 11 output (references/kql-templates.md), a TSV with columns
  Lane, TestName, BuildTimeStamp, BuildName, Commit, V  [, Part, PerfRepo]
where Lane is the canonical lane label KQL 11 builds (arch os key=value,...).

Usage:
  lab-steps.py series.tsv [--issue issues.json] [--window 4] [--min-pct 7] [--repo RUNTIME --profile P] [--json]
  lab-steps.py series.tsv --table r2r_composite --from 2026-11-13 --to 2026-11-18   # test x build table

--issue (perf-issue-parse.py JSON) marks the filed tests and flags steps outside the issue's range
(after its compare commit, or before its baseline). --repo runs commit-range-suspects.py on each
step's commit range and lists the top suspects (profile/arch from --issue, or --profile).

Step detection: at each build i, compare the median of the W builds before with the median of the W
builds from i on. It's a step when they differ by more than --min-pct and the two windows don't
overlap (every value on one side is above every value on the other). Nearby candidates are thinned
to the strongest within W builds. A test missing from some builds (partial lab runs: a partition
missing) gets a wider bracket than its neighbours; grouping intersects the brackets, so the group's
range is the narrowest one all members agree on, and members whose own bracket is wider are marked.
With --issue, the issue lane's steps set each group's range; a sibling lane narrows it only when it
shows the same move (same tests, same direction, within 2x, for at least half the issue lane's movers).

Lab outages (no build of a lane for > 24 h) are listed for the issue lane, --outages prints a
builds-per-day map of every lane, and a group whose bracket spans > 24 h (or > 50 commits with --repo)
gets a warning: the range can't be narrowed past the outage's ends without an A/B, bisect or probe.
A KQL 11 'Queue' column splits lanes that share arch/OS/config across queues.

Cross-queue check (wasm lanes): CoreCLR wasm runs on two lab queues (Viper: Ubuntu, AMD Zen 4; Wombat:
AzureLinux, Intel hybrid P/E cores) with the same RunConfigurations. For each wasm lane that steps in a group, the
twin lane (same arch and config, other OS/queue) is read across that lane's own bracket (median of up to --window
builds on each side): 'both queues' when at least half of the moving tests with twin data move the same way by at
least half as much, '<queue> only' when they don't (weak with fewer than 3 such tests), 'twin has no data' when the
twin has under 2 builds on a side (it didn't run yet, an outage) or isn't in the input. A one-queue step for the same builds points at a layout or
microarchitecture effect (#84319: glibc's copy path on Viper's Zen 4); a code change usually moves both queues. A
layout effect can still be a fixable bug (#83858: one store that crossed a 4 KB page at a single stack-pointer offset).

Harness changes: when the perf-repo commit (PerfRepo) or the TFM in the work item (Part) changes inside a
group's bracket and the moving tests move on most of the lanes that changed, each at its own first build on
the new harness, the group is flagged '!! HARNESS CHANGE' (the runtime range isn't the cause and isn't
narrowed with siblings). --perf-repo PATH|gh lists the dotnet/performance commits.

Filed values (with --issue): each filed test's baseline/compare value is compared with the lab level at the
issue's commits; the filed change is split into pre-baseline / in-range / after-compare parts, and a test
whose filed change is mostly before the baseline is 'BEFORE baseline'. --bdn / --bdn-probe join
bdn-overhead-check.py --tsv output (class, workload change, probe recovery share).

Single outliers: a strong step on a stable series tolerates one odd build (an outlier beyond both levels, or a
pre-step spike), and its boundary is placed by a majority vote over the surrounding builds.
Python 3.7+, stdlib only.
"""
import argparse
import collections
import csv
import datetime
import json
import math
import os
import re
import shutil
import statistics as st
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def load(path):
    """{(lane, test): [point...]} sorted by time; point = dict(ts, build, commit, v, part, perf)."""
    series = collections.defaultdict(list)
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    queues = collections.defaultdict(set)
    for r in rows:
        if r.get("Queue"):
            queues[r["Lane"]].add(r["Queue"])
    for r in rows:
        try:
            v = float(r["V"])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(v) or v <= 0:  # Kusto emits NaN for failed runs (e.g. interpreter lane rows)
            continue
        lane = r["Lane"]
        if len(queues.get(lane, ())) > 1:  # two queues share arch/OS/config: keep them apart
            lane += ",queue=" + r["Queue"].lower()
        series[(lane, r["TestName"])].append({
            "ts": r["BuildTimeStamp"], "build": r["BuildName"], "commit": r["Commit"], "v": v,
            "part": r.get("Part", ""), "perf": r.get("PerfRepo", ""), "queue": r.get("Queue", "")})
    for pts in series.values():
        pts.sort(key=lambda p: p["ts"])
    return dict(series)


def lane_labels(lanes):
    """Short label per lane: the arch/OS/config tokens that differ between the lanes in the input."""
    toks = {ln: ln.replace(",", " ").split() for ln in lanes}
    common = set.intersection(*(set(t) for t in toks.values())) if toks else set()
    out = {}
    for ln, t in toks.items():
        rest = [x for x in t if x not in common]  # lane order: arch, OS, then config
        out[ln] = " ".join(rest) if rest else "base"
    return out


def noise(vals):
    """Robust build-to-build noise of a series: 1.4826 x median |log(v[i]/v[i-1])|."""
    d = [abs(math.log(vals[i] / vals[i - 1])) for i in range(1, len(vals))]
    return 1.4826 * st.median(d) if d else 0.0


def find_steps(vals, window=4, min_pct=3.0, k_noise=4.0):
    """Steps as (i, before_median, after_median) with the step between builds i-1 and i.

    Accept: the medians of the W builds before and from i differ by more than
    max(min_pct, k_noise x the series' noise), and the two windows don't overlap. Rank by the difference of
    the window *means*: at a boundary off by one build, one window holds a value from the other level, which
    moves its mean but not its median, so the mean picks the exact build. Then keep the strongest per W builds.
    """
    th = max(math.log(1 + min_pct / 100.0), k_noise * noise(vals))
    sw = cv_switches(vals)[1]
    stable = sw <= 6 and sw <= 0.1 * len(vals)  # not a bimodal/lottery series
    cand = []
    for i in range(window, len(vals) - window + 1):
        before, after = vals[i - window:i], vals[i:i + window]
        a, b = st.median(before), st.median(after)
        lr = math.log(b / a)
        if abs(lr) > th and separated(before, after, lr, stable, abs(lr) > 2 * th):
            cand.append((abs(math.log(st.mean(after) / st.mean(before))), i, a, b))
    keep = []
    for c in sorted(cand, reverse=True):
        if all(abs(c[1] - k[1]) >= window for k in keep):
            keep.append(c)
    out = []
    for _, i, a, b in keep:
        # only strong steps: a step near the threshold has no well-defined level to vote on
        j = refine_boundary(vals, i, a, b, window) if abs(math.log(b / a)) > 2 * th else i
        if j != i and window <= j <= len(vals) - window:
            a2, b2 = st.median(vals[j - window:j]), st.median(vals[j:j + window])
            lr2 = math.log(b2 / a2)
            # the step is already accepted; the refined boundary may keep its one outlier even on a short series
            if abs(lr2) > th and lr2 * math.log(b / a) > 0 and separated(
                    vals[j - window:j], vals[j:j + window], lr2, True, abs(lr2) > 2 * th):
                i, a, b = j, a2, b2
        out.append((i, a, b))
    return sorted(set(out))


def separated(before, after, lr, stable=False, strong=True):
    """The two windows don't overlap, tolerating ONE odd build in total when dropping it separates the rest
    and it is either
      - an outlier beyond both levels (more than a full step |b-a| past them): #83089 SOR on Mac, 635 -> 334 -> 635 ms
        right after the step, which strict separation pushed one build late; or
      - a one-build spike in the pre-step window at least two builds before the boundary: #83089 NDhrystone on Mac, one build at the new level four builds before the step.
    Either way the step must be strong (over 2x the detection threshold) and the series stable (at most 6 level
    switches, and at most one per 10 builds). Looser rules (one crossing value per
    window, any crossing value, half a step beyond the levels) let bimodal and noisy native series through and
    doubled the step count on #83086's lanes."""
    down = lr < 0
    if (max(after) < min(before)) if down else (min(after) > max(before)):
        return True
    if not (strong and stable):
        return False
    a, b = st.median(before), st.median(after)
    d = abs(b - a)
    lo, hi = min(a, b) - d, max(a, b) + d
    w = list(before) + list(after)
    n = len(before)
    for k, v in enumerate(w):
        rest_b = [x for j, x in enumerate(before) if j != k]
        rest_a = [x for j, x in enumerate(after) if j + n != k]
        if not ((max(rest_a) < min(rest_b)) if down else (min(rest_a) > max(rest_b))):
            continue
        if v < lo or v > hi:
            return True
        if k <= n - 2:  # the post-step level only tolerates an outlier beyond both levels
            return True
    return False


def refine_boundary(vals, i, a, b, window):
    """Move a step's boundary to the build where the post-step level starts, by a majority check.

    Classify each build in [i-W, i+W) as the before level a, the after level b, or an outlier (further than
    |b-a|/2 outside both levels); pick the boundary j in (i-W, i+W) with the fewest builds on the wrong side,
    keeping i on ties. An outlier right after the step no longer pushes the step one build late, and one right
    before it no longer hides it."""
    lo, hi = max(1, i - window + 1), min(len(vals) - 1, i + window - 1)
    seg = range(max(0, i - window), min(len(vals), i + window))
    d = abs(b - a) / 2.0
    low, high = min(a, b) - d, max(a, b) + d
    cls = {}
    for k in seg:
        v = vals[k]
        cls[k] = None if (v < low or v > high) else ("a" if abs(v - a) <= abs(v - b) else "b")

    def wrong(j):
        return sum(1 for k in seg if cls[k] and cls[k] != ("a" if k < j else "b"))
    best = min(range(lo, hi + 1), key=lambda j: (wrong(j), abs(j - i)))
    # the first post-step build must be at the new level and the last pre-step build at the old one
    if wrong(best) < wrong(i) and cls.get(best) == "b" and cls.get(best - 1, "a") in ("a", None):
        return best
    return i


def soft_steps(vals, window=4, min_pct=3.0):
    """Smaller or noisier steps that find_steps rejects: the medians differ by more than min_pct and at most
    one value of each window lies past the other window's median (one outlier doesn't hide the step)."""
    th = math.log(1 + min_pct / 100.0)
    cand = []
    for i in range(window, len(vals) - window + 1):
        before, after = vals[i - window:i], vals[i:i + window]
        a, b = st.median(before), st.median(after)
        lr = math.log(b / a)
        if abs(lr) <= th:
            continue
        if lr < 0:
            cross = sum(1 for v in before if v < b) + sum(1 for v in after if v > a)
        else:
            cross = sum(1 for v in before if v > b) + sum(1 for v in after if v < a)
        if cross <= 2:
            cand.append((abs(math.log(st.mean(after) / st.mean(before))), i, a, b))
    keep = []
    for c in sorted(cand, reverse=True):
        if all(abs(c[1] - k[1]) >= window for k in keep):
            keep.append(c)
    return sorted(((i, a, b) for _, i, a, b in keep))


def drift(pts, since, window=4, min_pct=3.0):
    """Cumulative change of a series from `since` to its end (median of the first vs last W points), with
    its soft steps. None if the series is too short or the change is below min_pct."""
    seg = [p for p in pts if not since or p["ts"] >= since]
    if len(seg) < 2 * window:
        return None
    vals = [p["v"] for p in seg]
    first, last = vals[:window], vals[-window:]
    a, b = st.median(first), st.median(last)
    lr = math.log(b / a)
    if abs(lr) <= max(math.log(1 + min_pct / 100.0), 2 * noise(vals)):
        return None
    # the end windows must separate (at most one value each past the other's median): comparing two noisy
    # stretches, e.g. before and after a lab outage, otherwise reads as drift
    if lr < 0:
        cross = sum(1 for v in first if v < b) + sum(1 for v in last if v > a)
    else:
        cross = sum(1 for v in first if v > b) + sum(1 for v in last if v < a)
    if cross > 2:
        return None
    allv = [p["v"] for p in pts]  # windows may reach back before `since`
    sub = [{"builds": "{}->{}".format(pts[i - 1]["build"], pts[i]["build"]), "pct": round((bb / aa - 1) * 100, 1),
            "commits": "{}..{}".format(pts[i - 1]["commit"], pts[i]["commit"]),
            "gap_hours": round(hours_between(pts[i - 1]["ts"], pts[i]["ts"]), 1)}
           for i, aa, bb in soft_steps(allv, window, min_pct) if not since or pts[i]["ts"] > since]
    return {"pct": round((b / a - 1) * 100, 1), "from": seg[0]["build"], "to": seg[-1]["build"], "soft_steps": sub}


def cv_switches(vals, jump=0.15):
    cv = st.pstdev(vals) / st.mean(vals) if len(vals) > 1 else 0.0
    sw = sum(1 for i in range(1, len(vals)) if abs(math.log(vals[i] / vals[i - 1])) > math.log(1 + jump))
    return cv, sw


TFM_RE = re.compile(r"\.(net\d+\.\d+)\.", re.I)


def harness_fields(p):
    """What the lab measured with, as far as the series shows it: the dotnet/performance commit (PerfRepo) and the
    benchmark TFM from the work item name (arm64.micro.net12.0.Partition3). Kusto has no SDK or BDN version column;
    a BDN or SDK bump arrives with a perf-repo change."""
    m = TFM_RE.search(p.get("part") or "")
    return {"perf repo": (p.get("perf") or "").strip(), "TFM": m.group(1).lower() if m else ""}


def harness_changes(prev, nxt):
    """[{field, from, to}] for harness fields that differ between the builds bracketing a step."""
    a, b = harness_fields(prev), harness_fields(nxt)
    return [{"field": f, "from": a[f], "to": b[f]} for f in a if a[f] and b[f] and a[f] != b[f]]


def lane_harness(series):
    """{lane: sorted [(ts, harness fields)]} over every test's builds."""
    out = collections.defaultdict(dict)
    for (lane, _), pts in series.items():
        for p in pts:
            out[lane].setdefault(p["ts"], harness_fields(p))
    return {ln: sorted(d.items()) for ln, d in out.items()}


def group_harness(g, series, lh, issue_lane=None, min_share=2.0 / 3):
    """Harness changes that explain a step group: [{field, from, to, lanes_changed, tests, tests_consistent,
    strong}].

    A field counts when it changes inside the issue lane's bracket (or, without an issue lane, inside most
    members' brackets). A test is consistent with the harness change when it moves at this step on at least
    2/3 of the lanes that went through the change and have data for it. #83089: dotnet/performance#5349 moved
    every filed test on 10 of 11 lanes, each at its own first build on the new perf commit (strong). #83086:
    the same outage also changed the perf repo and TFM, but the Mac-only gains moved on 1 lane of 11, so the
    harness doesn't explain them (a confounder for the few cross-platform tests only)."""
    wlo = min(m["prev"]["ts"] for m in g["members"])
    whi = max(m["next"]["ts"] for m in g["members"])
    anchor = [m for m in g["members"] if m["lane"] == issue_lane] or g["members"]
    out = []
    for field in ("perf repo", "TFM"):
        pairs = collections.Counter((h["from"], h["to"]) for m in anchor for h in m.get("harness") or []
                                    if h["field"] == field)
        if not pairs or sum(pairs.values()) < len(anchor) / 2.0:
            continue
        (frm, to), _ = pairs.most_common(1)[0]
        changed = {ln for ln, builds in lh.items()
                   if len({f[field] for ts, f in builds if wlo <= ts <= whi and f[field]}) > 1}
        tests = sorted({m["test"] for m in anchor})
        consistent = 0
        for t in tests:
            have = {ln for ln in changed if (ln, t) in series}
            moved = {m["lane"] for m in g["members"] if m["test"] == t} & have
            if have and len(moved) >= min_share * len(have):
                consistent += 1
        out.append({"field": field, "from": frm, "to": to, "lanes_changed": len(changed), "tests": len(tests),
                    "tests_consistent": consistent,
                    "strong": len(changed) >= 2 and consistent >= 0.8 * len(tests)})
    return out


def perf_commits(spec, frm, to):
    """dotnet/performance commits frm..to: from a local clone (spec = path) or the GitHub API (spec = 'gh')."""
    if spec == "gh":
        gh = shutil.which("gh")
        if not gh:
            return {"error": "gh not found"}
        p = subprocess.run([gh, "api", "repos/dotnet/performance/compare/{}...{}".format(frm, to), "--jq",
                            '.commits[] | [.sha[0:10], (.commit.message | split("\n")[0])] | @tsv'],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    else:
        p = subprocess.run(["git", "-C", spec, "log", "--format=%h%x09%s", "--abbrev=10", "{}..{}".format(frm, to)],
                           capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        return {"error": (p.stderr or "").strip()[:200]}
    return {"commits": [ln.split("\t", 1) for ln in p.stdout.splitlines() if ln.strip()]}


def all_steps(series, window, min_pct, k_noise=4.0, since=None, until=None):
    lb = lane_builds(series)
    steps = []
    for (lane, test), pts in sorted(series.items()):
        vals = [p["v"] for p in pts]
        cv, sw = cv_switches(vals)
        found = find_steps(vals, window, min_pct, k_noise)
        th = max(math.log(1 + min_pct / 100.0), k_noise * noise(vals))
        for n, (i, a, b) in enumerate(found):
            prev, nxt = pts[i - 1], pts[i]
            if (since and nxt["ts"] < since) or (until and prev["ts"] > until):
                continue
            missing = sum(1 for t, _, _ in lb[lane] if prev["ts"] < t < nxt["ts"])
            nxt_step = found[n + 1][0] if n + 1 < len(found) else len(vals)
            tail = vals[max(i, nxt_step - window):nxt_step]
            later = st.median(vals[-window:])
            # the first build after the step at a level of its own, then a second move (#82963 Span<Byte>.Clear(33):
            # +3.25 ns overhead artifact at .4->.5, then -22% from #137517 at .5->.6)
            transient = None
            rest = vals[i + 1:i + 1 + window]
            if len(rest) >= 2:
                r = st.median(rest)
                lt = math.log(r / vals[i])
                if abs(lt) > th and abs(math.log(r / b)) < abs(lt):
                    transient = {"build": pts[i]["build"], "next_build": pts[i + 1]["build"],
                                 "commits": "{}..{}".format(pts[i]["commit"], pts[i + 1]["commit"]),
                                 "ts": pts[i]["ts"], "next_ts": pts[i + 1]["ts"], "pct": round((r / vals[i] - 1) * 100, 1)}
            steps.append({
                "lane": lane, "test": test, "i": i, "before": a, "after": b, "pct": (b / a - 1) * 100,
                "prev": prev, "next": nxt, "missing_builds": missing, "cv": cv, "switches": sw,
                "holds_until_next": bool(tail) and abs(math.log(st.median(tail) / b)) < abs(math.log(b / a)) / 2,
                "holds_at_end": abs(math.log(later / b)) < abs(math.log(b / a)) / 2,
                "last": pts[-1]["build"],
                "harness": harness_changes(prev, nxt),
                "transient": transient,
            })
    return steps


QUEUE_NAMES = {"ubuntu": "Viper", "azurelinux": "Wombat"}  # wasm lanes' OS -> lab queue, when there's no Queue column


def split_lane(lane):
    """(arch, os, config, queue suffix) of a KQL 11 lane label 'arch os k=v,...[,queue=q]'."""
    arch, osn, rest = (lane.split(" ", 2) + ["", "", ""])[:3]
    m = re.search(r",queue=([^,]+)$", rest)
    return (arch, osn, rest[:m.start()], m.group(1)) if m else (arch, osn, rest, "")


def twin_lane(lane, lanes):
    """The same arch and RunConfigurations on the other lab queue (other OS or queue), for wasm lanes; None if the
    input has none. Mono wasm runs on one queue only, so only CoreCLR (or a lane with a twin present) qualifies."""
    arch, osn, cfg, q = split_lane(lane)
    low = cfg.lower()
    if "compilationmode=wasm" not in low:
        return None
    cands = sorted(x for x in lanes if x != lane and split_lane(x)[0] == arch and split_lane(x)[2] == cfg
                   and split_lane(x)[1:4:2] != (osn, q))
    return cands[0] if cands else None


def wants_twin(lane):
    low = split_lane(lane)[2].lower()
    return "compilationmode=wasm" in low and "runtimetype=coreclr" in low


def queue_name(series, lane):
    """Short queue name of a lane: Viper / Wombat from the RunQueue (Ubuntu.2204.Amd64.Viper.Perf), else from the OS."""
    c = collections.Counter(p.get("queue", "") for (ln, _), pts in series.items() if ln == lane for p in pts)
    q = c.most_common(1)[0][0] if c else ""
    parts = q.split(".")
    if len(parts) >= 2 and parts[-1].lower() == "perf":
        return parts[-2]
    if q:
        return q
    osn = split_lane(lane)[1]
    return QUEUE_NAMES.get(osn, osn)


def cross_queue(g, series, lanes, window=4):
    """Per wasm lane that steps in group g: does its twin on the other queue move across the same builds?"""
    out = []
    by_lane = collections.defaultdict(list)
    for m in g["members"]:
        by_lane[m["lane"]].append(m)
    for lane, ms in sorted(by_lane.items()):
        twin = twin_lane(lane, lanes)
        if twin is None and not wants_twin(lane):
            continue
        tw = {m["test"]: m for m in g["members"] if m["lane"] == twin} if twin else {}
        counts = collections.Counter()
        twin_pcts = []
        for m in ms:
            lm = math.log(m["after"] / m["before"])
            t = tw.get(m["test"])
            if t is not None and same_move(m, t, 3.0):
                verdict, lt = "moves", math.log(t["after"] / t["before"])
            else:
                pts = series.get((twin, m["test"])) or [] if twin else []
                bef = [p["v"] for p in pts if p["ts"] <= m["prev"]["ts"]][-window:]
                aft = [p["v"] for p in pts if p["ts"] >= m["next"]["ts"]][:window]
                if len(bef) < 2 or len(aft) < 2:
                    verdict, lt = "no data", None
                else:
                    lt = math.log(st.median(aft) / st.median(bef))
                    verdict = "moves" if lt * lm > 0 and abs(lt) >= abs(lm) / 2 else "flat"
            counts[verdict] += 1
            if lt is not None:
                twin_pcts.append((math.exp(lt) - 1) * 100)
            m["twin"] = {"lane": twin, "verdict": verdict, "pct": None if lt is None else round((math.exp(lt) - 1) * 100, 2)}
        known = counts["moves"] + counts["flat"]
        if not known:
            cls = "twin has no data"
        elif counts["moves"] >= max(1, (known + 1) // 2):
            cls = "both queues"
        else:
            cls = "this queue only"
        out.append({"lane": lane, "queue": queue_name(series, lane), "twin": twin, "weak": 0 < known < 3,
                    "twin_queue": queue_name(series, twin) if twin else None, "class": cls, "tests": len(ms),
                    "moves": counts["moves"], "flat": counts["flat"], "no_data": counts["no data"],
                    "pct": round(st.median(m["pct"] for m in ms), 2),
                    "twin_pct": round(st.median(twin_pcts), 2) if twin_pcts else None})
    return out


def cross_queue_text(x, label):
    """One line for the report: the classification, then the evidence."""
    other = x["twin_queue"] or next((v for v in QUEUE_NAMES.values() if v != x["queue"]), "the other queue")
    if x["class"] == "twin has no data":
        why = ("no {} twin lane in the input (run KQL 11 without an OS or queue filter)".format(other) if not x["twin"]
               else "no {} builds on both sides of this bracket ({} test(s)): the lane hadn't started, or an outage"
               .format(other, x["no_data"]))
        return "[{}] {}: twin has no data: {}".format(label, x["queue"], why)
    known = x["moves"] + x["flat"]
    ev = "{} moves the same way for {}/{} test(s) with data, median {:+.1f}% vs {:+.1f}% here".format(
        other, x["moves"], known, x["twin_pct"], x["pct"])
    if x["class"] == "both queues":
        return "[{}] both queues: {}".format(label, ev)
    if x.get("weak"):
        return "[{}] {} only: {} (too few tests to read much into)".format(label, x["queue"], ev)
    return ("[{}] {} only: {} -> one-queue step: likely layout or microarchitecture (cf. #84319); "
            "a code change usually moves both queues".format(
        label, x["queue"], ev))


def _cluster(steps):
    """Union steps whose (prev.ts, next.ts] brackets overlap, intersecting the brackets as they join."""
    groups = []
    for s in sorted(steps, key=lambda s: (s["prev"]["ts"], s["next"]["ts"])):
        for g in groups:
            if s["prev"]["ts"] < g["hi"]["ts"] and g["lo"]["ts"] < s["next"]["ts"]:
                g["members"].append(s)
                if s["prev"]["ts"] > g["lo"]["ts"]:
                    g["lo"] = s["prev"]
                if s["next"]["ts"] < g["hi"]["ts"]:
                    g["hi"] = s["next"]
                break
        else:
            groups.append({"lo": s["prev"], "hi": s["next"], "members": [s]})
    return groups


def same_move(a, b, ratio=2.0):
    """b moves the same way as a, by between 1/ratio and ratio times as much (log scale)."""
    la, lb = math.log(a["after"] / a["before"]), math.log(b["after"] / b["before"])
    return la * lb > 0 and 1.0 / ratio <= lb / la <= ratio


def group_steps(steps, main_lane=None):
    """Group steps by overlapping brackets; return groups ordered by time.

    With main_lane, the issue lane's steps form the groups and set their range. A sibling lane's step joins
    the group its bracket overlaps, but narrows the range only when it shows the same move (same direction,
    within 2x of the issue lane's median change): a sibling's unrelated step with denser builds would
    otherwise shrink a 141-commit outage to a misleading 1-hour bracket (#83086). Without main_lane every
    member narrows, as before."""
    if not main_lane:
        groups = _cluster(steps)
    else:
        groups = _cluster([s for s in steps if s["lane"] == main_lane])
        orphans = []
        for s in sorted((s for s in steps if s["lane"] != main_lane), key=lambda s: (s["prev"]["ts"], s["next"]["ts"])):
            g = next((g for g in groups if s["prev"]["ts"] < g["hi"]["ts"] and g["lo"]["ts"] < s["next"]["ts"]), None)
            if g is None:
                orphans.append(s)
                continue
            g["members"].append(s)
        for g in groups:
            mains = {m["test"]: m for m in g["members"] if m["lane"] == main_lane}
            g["main_lo"], g["main_hi"] = g["lo"], g["hi"]
            by_lane = collections.defaultdict(list)
            for m in g["members"]:
                if m["lane"] != main_lane:
                    by_lane[m["lane"]].append(m)
            narrowed = set()
            for ln, ms in sorted(by_lane.items()):
                agree = [m for m in ms if m["test"] in mains and same_move(mains[m["test"]], m)]
                # the lane shows the same move: the same tests move the same way for at least half of the issue
                # lane's movers. One sibling test moving alongside a Mac-only change doesn't qualify.
                lane_agrees = len(agree) >= max(1, (len(mains) + 1) // 2)
                for m in ms:
                    if not (lane_agrees and m in agree):
                        m["different_move"] = True
                if not lane_agrees:
                    continue
                for m in agree:
                    lo = m["prev"] if m["prev"]["ts"] > g["lo"]["ts"] else g["lo"]
                    hi = m["next"] if m["next"]["ts"] < g["hi"]["ts"] else g["hi"]
                    if lo["ts"] < hi["ts"] and (lo is not g["lo"] or hi is not g["hi"]):
                        g["lo"], g["hi"] = lo, hi
                        narrowed.add(ln)
            if narrowed:
                g["narrowed_by"] = sorted(narrowed)
        groups += _cluster(orphans)
    groups.sort(key=lambda g: g["lo"]["ts"])
    for n, g in enumerate(groups):
        g["id"] = n + 1
        for m in g["members"]:
            m["group"] = g["id"]
            m["wider"] = m["prev"]["ts"] < g["lo"]["ts"] or m["next"]["ts"] > g["hi"]["ts"]
    return groups


def mirrors(steps, tol=0.05):
    """(later_step, earlier_step) pairs on one test+lane where the later step returns the test to the level it
    had *before* the earlier step (within tol, log scale), moving the opposite way. Comparing levels, not just
    opposite log changes, keeps a later move to a new low/high from counting as a reversal."""
    by = collections.defaultdict(list)
    for s in steps:
        by[(s["lane"], s["test"])].append(s)
    out = []
    for ss in by.values():
        ss.sort(key=lambda s: s["i"])
        for x in range(len(ss)):
            for y in range(x + 1, len(ss)):
                la = math.log(ss[x]["after"] / ss[x]["before"])
                lb = math.log(ss[y]["after"] / ss[y]["before"])
                back = abs(math.log(ss[y]["after"] / ss[x]["before"]))
                if la * lb < 0 and back < tol and min(abs(la), abs(lb)) > 2 * tol:
                    out.append((ss[y], ss[x]))
    return out


def lane_issue_number(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    return (d[0] if isinstance(d, list) else d).get("number")


def issue_info(path):
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    issues = d if isinstance(d, list) else [d]
    names = {b["name"] for i in issues for b in i.get("benchmarks", [])}
    ranges = [r for i in issues for r in i.get("ranges", [])]
    lane = issues[0].get("lane") or {}
    return names, ranges, lane


def issue_lane(lanes, configs, arch=None, osfam=None):
    """The lane label (KQL 11 form: 'arch os k=v,...') matching the issue's arch, OS family and Configs.

    All native tiered lanes share one config set, so the config alone picks an arbitrary lane (it picked
    'arm64 ubuntu' for a Mac issue). A ',queue=...' token (lanes split by queue) is ignored."""
    want = {"{}={}".format(k, str(v)).lower() for k, v in (configs or {}).items()}
    hits = []
    for ln in sorted(lanes):
        parts = ln.split(" ", 2)
        if len(parts) < 3:
            continue
        if arch and parts[0].lower() != str(arch).lower():
            continue
        if osfam and not (parts[1].lower().startswith(str(osfam).lower()) or str(osfam).lower().startswith(parts[1].lower())):
            continue
        have = {h.lower() for h in parts[2].split(",") if not h.lower().startswith("queue=")}
        if want and have == want:
            hits.append(ln)
    return hits[0] if hits else None


def _parse(ts):
    t = ts[:19].replace(" ", "T").rstrip("Z")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(t, fmt)
        except ValueError:
            pass
    raise ValueError("not a BuildTimeStamp: " + repr(ts))


def hours_between(a, b):
    return (_parse(b) - _parse(a)).total_seconds() / 3600.0


def lane_builds(series):
    """{lane: sorted [(ts, build, commit)]} over every test in the input."""
    out = collections.defaultdict(set)
    for (lane, _), pts in series.items():
        for p in pts:
            out[lane].add((p["ts"], p["build"], p["commit"]))
    return {ln: sorted(b) for ln, b in out.items()}


def outages(series, since=None, min_hours=24.0):
    """{lane: [gap...]}: stretches longer than min_hours with no build of that lane (lab outages, queue
    downtime). A step across a gap can only be bracketed to the gap's ends."""
    out = {}
    lb = lane_builds(series)
    newest = max((b[-1][0] for b in lb.values() if b), default=None)
    for ln, builds in lb.items():
        gaps = []
        for (t0, b0, c0), (t1, b1, c1) in zip(builds, builds[1:]):
            if since and t1 < since:
                continue
            h = hours_between(t0, t1)
            if h > min_hours:
                gaps.append({"from": t0, "to": t1, "hours": round(h, 1), "from_build": b0, "to_build": b1,
                             "from_commit": c0, "to_commit": c1})
        if builds and newest and hours_between(builds[-1][0], newest) > min_hours:
            t0, b0, c0 = builds[-1]
            gaps.append({"from": t0, "to": None, "hours": round(hours_between(t0, newest), 1), "from_build": b0,
                         "to_build": None, "from_commit": c0, "to_commit": None, "ongoing": True})
        out[ln] = gaps
    return out


def builds_per_day(series, since=None):
    """(days, {lane: [count per day]}) for the outage map."""
    lb = lane_builds(series)
    stamps = [t for b in lb.values() for t, _, _ in b if not since or t >= since]
    if not stamps:
        return [], {}
    d0, d1 = _parse(min(stamps)).date(), _parse(max(stamps)).date()
    days = [d0 + datetime.timedelta(days=n) for n in range((d1 - d0).days + 1)]
    out = {}
    for ln, builds in lb.items():
        c = collections.Counter(_parse(t).date() for t, _, _ in builds if not since or t >= since)
        out[ln] = [c.get(d, 0) for d in days]
    return days, out


def outage_map(series, labels, since, out):
    days, counts = builds_per_day(series, since)
    if not days:
        return
    out.write("Builds per day per lane ('.' = none; a run of dots is an outage: steps across it can't be "
              "narrowed past its ends):\n")
    names = {ln: labels.get(ln, ln) for ln in counts}
    wd = max([16] + [len(v) for v in names.values()])
    out.write("  {:<{w}} {}\n".format("", "".join(d.strftime("%d")[0] for d in days), w=wd))
    out.write("  {:<{w}} {}\n".format("{} .. {}".format(days[0].strftime("%b %d"), days[-1].strftime("%b %d")),
                                      "".join(d.strftime("%d")[1] for d in days), w=wd))
    for ln in sorted(counts, key=lambda l: names[l]):
        out.write("  {:<{w}} {}\n".format(names[ln], "".join(
            "." if n == 0 else (str(n) if n < 10 else "+") for n in counts[ln]), w=wd))
    out.write("\n")


def commit_ts(series, sha):
    """BuildTimeStamp of the first build in the input whose commit matches sha (prefix either way)."""
    if not sha:
        return None
    hits = sorted(p["ts"] for pts in series.values() for p in pts
                  if p["commit"] and (sha.startswith(p["commit"]) or p["commit"].startswith(sha[:10])))
    return hits[0] if hits else None


def suspects(repo, lo, hi, profile, arch, top=3):
    cmd = [sys.executable, os.path.join(HERE, "commit-range-suspects.py"), lo, hi, "--repo", repo, "--json",
           "--profile", profile]
    if arch:
        cmd += ["--arch", arch]
    p = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        return {"error": (p.stderr or "").strip()[:200]}
    d = json.loads(p.stdout)
    return {"commit_count": d["commit_count"],
            "top": [{"sha": c["sha"][:11], "pr": c["pr"], "score": c["score"], "subject": c["subject"]}
                    for c in d["commits"][:top]]}


def level_at(pts, ts, window=4, bounds=()):
    """(median level, build) of a series at the last build at or before ts: up to `window` builds ending there,
    not reaching back across a step boundary (bounds: indices where a step's new level starts)."""
    idx = max((k for k, p in enumerate(pts) if p["ts"] <= ts), default=None)
    if idx is None:
        return None, None
    start = max([idx - window + 1, 0] + [b for b in bounds if b <= idx])
    return st.median(p["v"] for p in pts[start:idx + 1]), pts[idx]


def matching_window(pts, value, near_ts, window=4, tol=0.05):
    """The stretch of builds whose rolling median (W builds) is within tol of value, nearest to near_ts:
    {from_build, to_build, from_ts, to_ts} or None."""
    if len(pts) < window:
        return None
    ok = [abs(math.log(st.median(p["v"] for p in pts[k:k + window]) / value)) < math.log(1 + tol)
          for k in range(len(pts) - window + 1)]
    runs, k = [], 0
    while k < len(ok):
        if ok[k]:
            j = k
            while j + 1 < len(ok) and ok[j + 1]:
                j += 1
            # trim the stretch to the builds that match on their own (a window's median reaches past its edge)
            inside = [q for q in range(k, j + window)
                      if abs(math.log(pts[q]["v"] / value)) < math.log(1 + tol)] or [k, j + window - 1]
            runs.append((pts[inside[0]], pts[inside[-1]]))
            k = j + 1
        else:
            k += 1
    if not runs:
        return None

    def dist(r):
        if r[0]["ts"] <= near_ts <= r[1]["ts"]:
            return 0.0
        return min(abs(hours_between(r[0]["ts"], near_ts)), abs(hours_between(r[1]["ts"], near_ts)))
    a, b = min(runs, key=dist)
    return {"from_build": a["build"], "to_build": b["build"], "from_ts": a["ts"], "to_ts": b["ts"]}


def filed_check(pts, filed_b, filed_c, baseline_ts, compare_ts, window=4, tol=0.05, min_pct=3.0):
    """Do the autofiler's filed baseline/compare values match the lab at the baseline/compare commits?

    The filed values are the autofiler's own windows, not necessarily the lab level at those commits (#82963:
    56/63 filed baselines matched the Nov 7-11 level, 57/63 compares the Nov 17-20 level, so each filed delta
    spanned four steps). Splits the filed change (log scale) into pre-baseline (filed baseline -> lab at the
    baseline commit), in range (lab baseline -> lab compare) and post-compare (lab compare -> filed compare)
    parts, and finds the lab stretch each filed value matches."""
    if not pts or not filed_b or not filed_c or not baseline_ts or not compare_ts:
        return None
    vals = [p["v"] for p in pts]
    # a level doesn't reach back across a step or a lab outage (soft steps would make a one-build outlier at
    # the baseline build a level of its own)
    bounds = [i for i, _, _ in find_steps(vals, window, min_pct)]
    bounds += [k for k in range(1, len(pts)) if hours_between(pts[k - 1]["ts"], pts[k]["ts"]) > 24]
    lab_b, bb = level_at(pts, baseline_ts, window, bounds)
    lab_c, cb = level_at(pts, compare_ts, window, bounds)
    if not lab_b or not lab_c:
        return None
    total = math.log(filed_c / filed_b)
    pre, inr, post = math.log(lab_b / filed_b), math.log(lab_c / lab_b), math.log(filed_c / lab_c)
    out = {"filed_baseline": filed_b, "filed_compare": filed_c, "lab_baseline": round(lab_b, 6),
           "lab_compare": round(lab_c, 6), "baseline_build": bb["build"], "compare_build": cb["build"],
           "baseline_ok": abs(pre) < math.log(1 + tol), "compare_ok": abs(post) < math.log(1 + tol),
           "pct": {"filed": round((math.exp(total) - 1) * 100, 1), "pre_baseline": round((math.exp(pre) - 1) * 100, 1),
                   "in_range": round((math.exp(inr) - 1) * 100, 1), "post_compare": round((math.exp(post) - 1) * 100, 1)},
           "baseline_matches": None if abs(pre) < math.log(1 + tol) else matching_window(pts, filed_b, baseline_ts, window, tol),
           "compare_matches": None if abs(post) < math.log(1 + tol) else matching_window(pts, filed_c, compare_ts, window, tol),
           "flag": None}
    # parts within the series' noise don't decide anything (k = 4, as for steps)
    out["significant"] = {"pre_baseline": abs(pre) > max(math.log(1 + min_pct / 100.0), 4 * noise(vals)),
                          "post_compare": abs(post) > max(math.log(1 + min_pct / 100.0), 4 * noise(vals))}
    if abs(total) > math.log(1 + min_pct / 100.0):
        share = {"pre_baseline": pre / total, "in_range": inr / total, "post_compare": post / total}
        out["share"] = {k: round(v, 2) for k, v in share.items()}
        if share["pre_baseline"] > 0.5:
            out["flag"] = "filed delta mostly pre-baseline"
        elif share["post_compare"] > 0.5:
            out["flag"] = "filed delta mostly after compare"
        elif share["in_range"] < 0.5:
            out["flag"] = "filed delta mostly outside the filed range"
    return out


def per_test(groups, filed, main_lane, compare_ts, baseline_ts, present=(), series=None, since=None, window=4,
             min_pct=3.0, filed_values=None, filed_tol=0.05):
    """For each filed test: its steps on the issue's lane inside the issue window (baseline .. today), and a
    verdict: 'in range', 'AFTER compare' (a later step the autofiler grouped in), 'split' (several steps) or
    'no step'."""
    out = {}
    for t in sorted(filed or []):
        mine = [(g, m) for g in groups for m in g["members"]
                if m["test"] == t and m["lane"] == main_lane and (not baseline_ts or m["next"]["ts"] > baseline_ts)]
        steps = [{"step": g["id"], "pct": round(m["pct"], 1), "share": m.get("share_of_filed"),
                  "after_compare": bool(compare_ts and g["lo"]["ts"] >= compare_ts),
                  "harness": harness_note(g.get("harness")),
                  "builds": "{}->{}".format(m["prev"]["build"], m["next"]["build"])} for g, m in mine]
        dr = None
        if not steps and t in present and series is not None:
            dr = drift(series.get((main_lane, t), []), baseline_ts or since, window, min_pct)
        if not steps:
            verdict = ("drift" if dr else "no step") if t in present else "no data"
            if dr:
                # most of the change is one smaller move across a lab outage: that's the step, bracketed by the
                # outage, not a gradual drift
                big = [x for x in dr["soft_steps"] if x.get("gap_hours", 0) > 24 and x["pct"] * dr["pct"] > 0
                       and abs(x["pct"]) >= abs(dr["pct"]) / 2]
                if big:
                    verdict = "outage step"
        elif all(x["after_compare"] for x in steps):
            verdict = "AFTER compare"
        elif len(steps) > 1:
            verdict = "split" + (" (incl. after compare)" if any(x["after_compare"] for x in steps) else "")
        else:
            verdict = "in range"
        fc = None
        if filed_values and t in filed_values and series is not None:
            fc = filed_check(series.get((main_lane, t), []), filed_values[t][0], filed_values[t][1], baseline_ts,
                             compare_ts, window, filed_tol, min_pct)
        if fc and fc["flag"] == "filed delta mostly pre-baseline" and fc["significant"]["pre_baseline"]:
            # the filed change happened before the baseline commit: say so instead of 'in range' or 'drift'; a test
            # that also has a real step in range, in the filed direction, is split
            real_in_range = [x for x in steps if not x["after_compare"] and x["pct"] * fc["pct"]["filed"] > 0]
            verdict = "split (incl. before baseline)" if real_in_range else "BEFORE baseline"
            pre = [{"step": g["id"], "pct": round(m["pct"], 1),
                    "builds": "{}->{}".format(m["prev"]["build"], m["next"]["build"])}
                   for g in groups for m in g["members"]
                   if m["test"] == t and m["lane"] == main_lane and m["next"]["ts"] <= baseline_ts
                   # steps that carry a material part of the filed change, in its direction
                   and math.log(m["after"] / m["before"]) * fc_total(fc) > 0
                   and abs(math.log(m["after"] / m["before"])) >= 0.25 * abs(fc_total(fc))]
            fc["pre_baseline_steps"] = pre
        elif fc and fc["flag"] == "filed delta mostly after compare" and fc["significant"]["post_compare"] \
                and not verdict.startswith("AFTER"):
            verdict = "mostly AFTER compare"
        out[t] = {"verdict": verdict, "steps": steps}
        if dr:
            out[t]["drift"] = dr
        if fc:
            out[t]["filed_check"] = fc
    return out


def fc_total(fc):
    return math.log(fc["filed_compare"] / fc["filed_baseline"])


def filed_summary(per_filed):
    """Issue-level: how many filed values match the lab at the commits, and which stretch the others match."""
    fcs = [r["filed_check"] for r in per_filed.values() if r.get("filed_check")]
    if not fcs:
        return None
    out = {"tests": len(fcs), "baseline_ok": sum(1 for f in fcs if f["baseline_ok"]),
           "compare_ok": sum(1 for f in fcs if f["compare_ok"]), "flags": dict(collections.Counter(
               f["flag"] for f in fcs if f["flag"]))}
    for key in ("baseline_matches", "compare_matches"):
        m = [f[key] for f in fcs if f.get(key)]
        if m:
            start = collections.Counter(x["from_ts"][:10] for x in m).most_common(1)[0]
            end = collections.Counter(x["to_ts"][:10] for x in m).most_common(1)[0]
            out[key] = {"tests": len(m), "from": start[0], "from_n": start[1], "to": end[0], "to_n": end[1]}
    return out


def bracket_warnings(g, main_gaps=(), max_hours=24.0, max_commits=50):
    """Why a group's range can't be read as 'one of these few commits'."""
    w = []
    h = hours_between(g["lo"]["ts"], g["hi"]["ts"])
    if any(x["strong"] for x in g.get("harness") or []):
        return w  # the cause is the harness, not a runtime commit in the range
    if h > max_hours:
        gap = next((x for x in main_gaps if x["to"] and g["lo"]["ts"] <= x["from"] and x["to"] <= g["hi"]["ts"]), None)
        w.append("bracket spans {:.1f} days{}: narrow it with a denser lane showing the same move, KQL 1 on "
                 "partial builds, or a local A/B/bisect before naming a commit".format(
                     h / 24, " (lab outage on the issue lane)" if gap else ""))
    sp = g.get("suspects") or {}
    if sp.get("commit_count", 0) > max_commits:
        w.append("{} commits in range: the suspect ranking is a shortlist, not an attribution".format(sp["commit_count"]))
    return w


def harness_note(hs):
    """'perf repo bbfdcbc9->262db803' for the strong harness changes of a group, or None."""
    return "; ".join("{} {}->{}".format(h["field"], h["from"], h["to"]) for h in hs or [] if h["strong"]) or None


def share_text(share):
    """A step's share of the autofiler's filed change, readable: the share is relative to the filed delta, which
    can be small or of the other sign (an overhead artifact moved the reported value up at the in-range step
    while the filed delta came from other steps: '-228% of filed' was the old output)."""
    if share is None:
        return ""
    if share < 0:
        return "opposite to the filed change"
    if share > 1.5:
        return ">150% of the filed change (other steps offset it)"
    return "{:.0%} of the filed change".format(share)


def load_bdn(path):
    """bdn-overhead-check.py --tsv -> {name: row}."""
    with open(path, encoding="utf-8", newline="") as f:
        return {r["name"]: r for r in csv.DictReader(f, delimiter="\t")}


def annotate_bdn(per_filed, lab, probe):
    """Add the BDN overhead split (class, workload change) and the probe recovery share to each filed test."""
    def f(r, k):
        try:
            return float(r[k])
        except (KeyError, TypeError, ValueError):
            return None
    for t, r in per_filed.items():
        row, pr = lab.get(t), probe.get(t)
        if not row and not pr:
            continue
        b = {}
        if row:
            b["class"] = row.get("class")
            b["workload_pct"] = f(row, "workload_pct")
            wb, wa = f(row, "workload_before"), f(row, "workload_after")
            b["overhead_part"], b["workload_part"] = f(row, "overhead_part"), f(row, "workload_part")
            if pr and wb is not None and wa is not None and wa != wb:
                pb, pa = f(pr, "workload_before"), f(pr, "workload_after")
                if pb is not None and pa is not None:
                    b["probe_recovery"] = round((pa - pb) / (wa - wb), 2)
        elif pr:
            b["probe_class"] = pr.get("class")
        r["bdn"] = b


def bdn_text(b):
    if not b:
        return ""
    parts = []
    if b.get("class"):
        parts.append(b["class"] + (" {:+.0f}% workload".format(b["workload_pct"]) if b.get("workload_pct") is not None else ""))
    # the recovery share is relative to the lab workload change: only meaningful when there is one
    cls = b.get("class") or ""
    if b.get("probe_recovery") is not None and ("workload" in cls or cls == "both"):
        parts.append("probe recovers {:.0%}".format(max(-1.0, min(2.0, b["probe_recovery"]))))
    return " [bdn: " + "; ".join(parts) + "]" if parts else ""


def print_filed_summary(fs, out):
    w = out.write
    w("Filed values vs the lab (issue lane, W-build medians): the filed baseline matches the lab at the baseline "
      "commit for {}/{} tests, the filed compare at the compare commit for {}/{}.\n".format(
          fs["baseline_ok"], fs["tests"], fs["compare_ok"], fs["tests"]))
    for key, what in (("baseline_matches", "baselines"), ("compare_matches", "compares")):
        x = fs.get(key)
        if x:
            w("  {} other filed {} match an earlier/later lab level, most often from {} ({} tests) to {} ({} tests)\n"
              .format(x["tests"], what, x["from"], x["from_n"], x["to"], x["to_n"]))
    if fs.get("flags"):
        w("  " + "; ".join("{}: {}".format(k, n) for k, n in sorted(fs["flags"].items())) + "\n")
        w("  The autofiler's windows aren't the lab level at its commits; a filed delta can include steps "
          "outside its range. Attribute each step separately.\n")
    w("\n")


def fmt_v(v):
    return "{:.4g}".format(v)


def report(groups, labels, filed, compare_ts, baseline_ts, mirror_pairs, out, per_filed=None):
    w = out.write
    if per_filed:
        w("Filed tests -> steps on the issue's lane (verify each one; the autofiler can file later steps "
          "under one compare commit):\n")
        for t, r in per_filed.items():
            desc = "; ".join("step {} {} {:+.1f}%{}{}".format(
                x["step"], x["builds"], x["pct"],
                " ({})".format(share_text(x["share"])) if x["share"] is not None else "",
                " AFTER compare" if x["after_compare"] else "") + (
                " [HARNESS: {}]".format(x["harness"]) if x.get("harness") else "") for x in r["steps"]) or (
                "{:+.1f}% from {} to {}, no single step past the thresholds; smaller steps: {}".format(
                    r["drift"]["pct"], r["drift"]["from"], r["drift"]["to"],
                    ", ".join("{} {:+.1f}% ({}{})".format(
                        x["builds"], x["pct"], x["commits"],
                        ", across a {:.1f}-day outage".format(x["gap_hours"] / 24) if x.get("gap_hours", 0) > 24 else "")
                        for x in r["drift"]["soft_steps"]) or "none (gradual)")
                if r.get("drift") else "-")
            w("  {:<20} {}  {}{}\n".format(r["verdict"], t, desc, bdn_text(r.get("bdn"))))
            fc = r.get("filed_check")
            if fc and (fc["flag"] or not fc["baseline_ok"] or not fc["compare_ok"]):
                w("  {:<20}   filed {:+.0f}% = pre-baseline {:+.0f}% · in range {:+.0f}% · after compare {:+.0f}%{}{}{}\n".format(
                    "", fc["pct"]["filed"], fc["pct"]["pre_baseline"], fc["pct"]["in_range"], fc["pct"]["post_compare"],
                    "; filed baseline matches {}..{}".format(fc["baseline_matches"]["from_build"],
                                                             fc["baseline_matches"]["to_build"])
                    if fc.get("baseline_matches") else "",
                    "; filed compare matches {}..{}".format(fc["compare_matches"]["from_build"],
                                                            fc["compare_matches"]["to_build"])
                    if fc.get("compare_matches") else "",
                    "; pre-baseline steps: " + ", ".join("step {} {} {:+.1f}%".format(x["step"], x["builds"], x["pct"])
                                                         for x in fc["pre_baseline_steps"])
                    if fc.get("pre_baseline_steps") else ""))
        w("\n")
    for g in groups:
        flag = ""
        if compare_ts and g["lo"]["ts"] >= compare_ts:
            flag = "  ** AFTER the issue's compare commit: a later step the autofiler grouped in **"
        elif baseline_ts and g["hi"]["ts"] <= baseline_ts:
            flag = "  (before the issue's baseline)"
        w("## Step {}: {} -> {}  commits {}..{}  ({} -> {}){}\n".format(
            g["id"], g["lo"]["build"], g["hi"]["build"], g["lo"]["commit"], g["hi"]["commit"],
            g["lo"]["ts"][:16], g["hi"]["ts"][:16], flag))
        per_lane = collections.Counter(labels[m["lane"]] for m in g["members"])
        w("   lanes: " + ", ".join("{} {}".format(k, v) for k, v in sorted(per_lane.items())) + "\n")
        for x in g.get("cross_queue") or []:
            w("   queues: " + cross_queue_text(x, labels.get(x["lane"], x["lane"])) + "\n")
        if g.get("narrowed_by"):
            w("   range narrowed from the issue lane's {} -> {} by {} (same move there)\n".format(
                g["main_lo"]["build"], g["main_hi"]["build"], ", ".join(labels[x] for x in g["narrowed_by"])))
        for h in g.get("harness") or []:
            if h["strong"]:
                w("   !! HARNESS CHANGE: {} {} -> {} inside the bracket; {}/{} tests move on most of the {} lanes that "
                  "changed, each at its own first build on the new harness. The runtime commit range above is NOT "
                  "the cause.\n".format(h["field"], h["from"], h["to"], h["tests_consistent"], h["tests"],
                                        h["lanes_changed"]))
            elif h["tests_consistent"]:
                w("   !  harness also changed in this bracket ({} {} -> {}, {} lanes), but only {}/{} tests move on "
                  "most of those lanes: a confounder for those, not the explanation for the rest.\n".format(
                      h["field"], h["from"], h["to"], h["lanes_changed"], h["tests_consistent"], h["tests"]))
            if h["field"] == "perf repo" and h["strong"]:
                w("      dotnet/performance commits: https://github.com/dotnet/performance/compare/{}...{}\n".format(
                    h["from"], h["to"]))
        pc = g.get("perf_commits") or {}
        for c in pc.get("commits", [])[:30]:
            w("        {} {}\n".format(c[0], c[1] if len(c) > 1 else ""))
        if pc.get("error"):
            w("        (--perf-repo: {})\n".format(pc["error"]))
        if g.get("narrowing_skipped"):
            w("   range not narrowed with sibling lanes: {}\n".format(g["narrowing_skipped"]))
        for x in g.get("warnings") or []:
            w("   !! " + x + "\n")
        for m in sorted(g["members"], key=lambda m: (labels[m["lane"]], m["test"])):
            notes = []
            if filed is not None and m["test"] in filed:
                notes.append("filed" + (", " + share_text(m["share_of_filed"])
                                        if m.get("share_of_filed") is not None else ""))
            notes.append("holds" if m["holds_at_end"] else ("holds until next step" if m["holds_until_next"]
                                                              else "doesn't hold"))
            if m["wider"]:
                notes.append("own bracket {}->{}{}".format(
                    m["prev"]["build"], m["next"]["build"],
                    " ({} lane build(s) missing for this test: partial runs)".format(m["missing_builds"])
                    if m["missing_builds"] else ""))
            if m.get("different_move"):
                notes.append("different move: not used to narrow the range")
            if m.get("transient"):
                tr = m["transient"]
                notes.append("one-build level at {}, then {:+.1f}% at {}->{} ({}): a second change or an outlier".format(
                    tr["build"], tr["pct"], tr["build"], tr["next_build"], tr["commits"]))
            notes.append("CV {:.2f}/{} sw".format(m["cv"], m["switches"]))
            w("   - [{}] {}  {} -> {} ({:+.1f}%)  {}\n".format(
                labels[m["lane"]], m["test"], fmt_v(m["before"]), fmt_v(m["after"]), m["pct"], "; ".join(notes)))
        rev = [(a, b) for a, b in mirror_pairs if a["group"] == g["id"]]
        if rev:
            by_g = collections.defaultdict(list)
            for a, b in rev:
                by_g[b["group"]].append("[{}] {}".format(labels[a["lane"]], a["test"]))
            for gid, tests in sorted(by_g.items(), key=lambda kv: (isinstance(kv[0], str), str(kv[0]).zfill(6))):
                w("   mirror: reverses {} for {} test(s): {}\n".format(
                    "step {}".format(gid) if gid != "earlier" else "an earlier step (before --since)",
                    len(tests), ", ".join(tests[:6])))
        if g.get("suspects"):
            sp = g["suspects"]
            if "error" in sp:
                w("   suspects: " + sp["error"] + "\n")
            else:
                w("   {} ({} commits): ".format(
                    "runtime commits in range, unlikely causes given the harness change"
                    if any(x["strong"] for x in g.get("harness") or [])
                    else "suspects", sp["commit_count"]) + "; ".join(
                    "{} {}{} [{}]".format(c["sha"], "#{} ".format(c["pr"]) if c["pr"] else "", c["subject"][:60],
                                          c["score"]) for c in sp["top"]) + "\n")
        w("\n")
    if filed is not None and not per_filed:
        stepped = {m["test"] for g in groups for m in g["members"]}
        quiet = sorted(filed - stepped)
        if quiet:
            w("filed tests with no step found (noise-level change, or the window/threshold is too strict): "
              + ", ".join(quiet) + "\n")
    if per_filed and any(r["verdict"] == "outage step" for r in per_filed.values()):
        w("'outage step': below the step thresholds, but most of the change is one move across a lab outage "
          "(listed); treat it as part of the step group spanning that outage, with its wide bracket.\n")
    if per_filed and any(r["verdict"] in ("BEFORE baseline", "split (incl. before baseline)") for r in per_filed.values()):
        w("'BEFORE baseline': most of the filed change happened before the issue's baseline commit (the autofiler's "
          "baseline window is older than the commit); the listed pre-baseline steps are the cause, not the range. "
          "'split (incl. before baseline)': a real in-range step too, but most of the filed change is earlier.\n")
    if per_filed and any(r["verdict"] == "drift" for r in per_filed.values()):
        w("'drift': moved more than --min-pct overall in the issue window, through steps that each failed the "
          "noise/non-overlap test; check the listed smaller steps against the step groups below.\n")
    if per_filed and any(r["verdict"] == "no step" for r in per_filed.values()):
        w("'no step': the change is within the test's noise at this window/threshold; look with --table.\n")
    if per_filed and any(r["verdict"] == "no data" for r in per_filed.values()):
        w("'no data': the series has no rows for this test on the issue's lane; check the KQL 11 test list.\n")


def table(series, lane_sub, frm, to, out):
    lanes = sorted({ln for ln, _ in series if lane_sub in ln})
    if not lanes:
        sys.exit("no lane matches " + repr(lane_sub))
    for lane in lanes:
        tests = sorted(t for ln, t in series if ln == lane)
        cells, builds = {}, {}
        for t in tests:
            for p in series[(lane, t)]:
                if (not frm or p["ts"] >= frm) and (not to or p["ts"] <= to + "~"):
                    cells[(p["build"], t)] = p["v"]
                    builds[p["build"]] = (p["ts"], p["commit"])
        out.write("lane: {}\n".format(lane))
        for n, t in enumerate(tests):
            out.write("  [{}] {}\n".format(n, t))
        out.write("{:<13}".format("build") + "".join("{:>10}".format("[{}]".format(n)) for n in range(len(tests)))
                  + "  commit\n")
        for b, (ts, c) in sorted(builds.items(), key=lambda kv: kv[1][0]):
            out.write("{:<13}".format(b) + "".join(
                "{:>10}".format(fmt_v(cells[(b, t)]) if (b, t) in cells else "-") for t in tests) + "  " + c + "\n")
        out.write("\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tsv")
    ap.add_argument("--issue", help="perf-issue-parse.py JSON (filed tests, range, lane profile)")
    ap.add_argument("--window", type=int, default=4)
    ap.add_argument("--min-pct", type=float, default=3.0, help="smallest step, %% (default 3)")
    ap.add_argument("--k-noise", type=float, default=4.0, help="step must also exceed K x the series' noise")
    ap.add_argument("--since", help="only steps after this BuildTimeStamp (default with --issue: baseline - 7 days)")
    ap.add_argument("--until", help="only steps before this BuildTimeStamp")
    ap.add_argument("--all-lanes", action="store_true",
                    help="with --issue, also report steps seen only on sibling lanes")
    ap.add_argument("--repo", help="dotnet/runtime clone: rank suspects per step with commit-range-suspects.py")
    ap.add_argument("--profile", help="lane profile for --repo (default: from --issue)")
    ap.add_argument("--arch")
    ap.add_argument("--all-tests", action="store_true", help="with --issue, also report steps of unfiled tests")
    ap.add_argument("--outages", action="store_true", help="print a builds-per-day map of every lane")
    ap.add_argument("--filed-tol", type=float, default=5.0,
                    help="filed value vs lab level: a match within this %% (default 5)")
    ap.add_argument("--bdn", metavar="TSV", help="bdn-overhead-check.py --tsv for the in-range step: per-test class "
                    "(workload/overhead) and workload change")
    ap.add_argument("--bdn-probe", metavar="TSV", help="bdn-overhead-check.py --tsv for a probe pair oriented like "
                    "the lab pair (--before without the suspect, --after with it): share of the lab workload change "
                    "the probe recovers")
    ap.add_argument("--perf-repo", metavar="PATH|gh",
                    help="list the dotnet/performance commits of a harness change: a local clone, or 'gh' (GitHub API)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--table", metavar="LANE_SUBSTRING", help="print a test x build table instead")
    ap.add_argument("--from", dest="frm", help="--table start (BuildTimeStamp prefix, e.g. 2026-11-13)")
    ap.add_argument("--to", help="--table end")
    a = ap.parse_args()

    series = load(a.tsv)
    if not series:
        sys.exit("no rows in " + a.tsv)
    if a.table:
        table(series, a.table, a.frm, a.to, sys.stdout)
        return 0
    filed, ranges, lane = (None, [], {})
    if a.issue:
        filed, ranges, lane = issue_info(a.issue)
        if not a.all_tests:
            series = {k: v for k, v in series.items() if k[1] in filed}
    labels = lane_labels({ln for ln, _ in series})
    compare_ts = baseline_ts = None
    if ranges:
        compare_ts = max(filter(None, (commit_ts(series, r.get("compare")) for r in ranges)), default=None)
        baseline_ts = min(filter(None, (commit_ts(series, r.get("baseline")) for r in ranges)), default=None)
    since = a.since
    if since is None and baseline_ts:
        since = (datetime.datetime.strptime(baseline_ts[:10], "%Y-%m-%d") - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    # mirrors need every step, including ones before the window
    every = all_steps(series, a.window, a.min_pct, a.k_noise)
    pairs_all = mirrors(every)
    steps = [s for s in every if not ((since and s["next"]["ts"] < since) or (a.until and s["prev"]["ts"] > a.until))]
    main_lane = None
    if a.issue:
        main_lane = issue_lane({ln for ln, _ in series}, lane.get("configs"), lane.get("arch"), lane.get("os_family"))
        if not main_lane:
            sys.stderr.write("warning: no lane in the input matches the issue's {} {} {}; per-test verdicts are off. "
                             "Lanes: {}\n".format(lane.get("arch"), lane.get("os_family"), lane.get("configs"),
                                                   "; ".join(sorted({ln for ln, _ in series}))))
    groups = group_steps(steps, main_lane)
    hidden = 0
    if main_lane and not a.all_lanes:
        keep = [g for g in groups if any(m["lane"] == main_lane for m in g["members"])]
        hidden = len(groups) - len(keep)
        groups = keep
        for n, g in enumerate(groups):
            g["id"] = n + 1
            for m in g["members"]:
                m["group"] = g["id"]
    all_ids = {id(m) for g in groups for m in g["members"]}
    early = [s for s in every if id(s) not in all_ids]
    for s in early:
        s.setdefault("group", "earlier")
    pairs = [(x, y) for x, y in pairs_all if id(x) in all_ids]
    filed_change, filed_values = {}, {}
    if filed is not None and a.issue:
        with open(a.issue, encoding="utf-8") as f:
            d = json.load(f)
        for i in (d if isinstance(d, list) else [d]):
            for b in i.get("benchmarks", []):
                if b.get("baseline_ns") and b.get("test_ns"):
                    filed_change[b["name"]] = math.log(b["test_ns"] / b["baseline_ns"])
                    filed_values[b["name"]] = (b["baseline_ns"], b["test_ns"])
    for g in groups:
        for m in g["members"]:
            in_range = baseline_ts is None or m["next"]["ts"] > baseline_ts
            fc = filed_change.get(m["test"]) if m["lane"] == main_lane and in_range else None
            m["share_of_filed"] = (math.log(m["after"] / m["before"]) / fc) if fc else None
    lh = lane_harness(series)
    for g in groups:  # per_test reads the harness flags
        g["harness"] = group_harness(g, series, lh, main_lane)
        if any(h["strong"] for h in g["harness"]) and g.get("narrowed_by"):
            # every lane steps at its own first build on the new harness: a sibling's runtime commit pair says
            # nothing about the cause, so keep the issue lane's own bracket
            g["lo"], g["hi"] = g["main_lo"], g["main_hi"]
            g["narrowing_skipped"] = "harness change (sibling lanes step at their own first build on it)"
            del g["narrowed_by"]
    tests = (per_test(groups, filed, main_lane, compare_ts, baseline_ts, {t for ln, t in series if ln == main_lane},
                      series, since, a.window, a.min_pct, filed_values, a.filed_tol / 100.0)
             if filed is not None and main_lane else None)
    fsum = filed_summary(tests) if tests else None
    if tests and (a.bdn or a.bdn_probe):
        annotate_bdn(tests, load_bdn(a.bdn) if a.bdn else {}, load_bdn(a.bdn_probe) if a.bdn_probe else {})
    if a.repo:
        profile = a.profile or lane.get("profile") or "coreclr"
        for g in groups:
            g["suspects"] = suspects(a.repo, g["lo"]["commit"], g["hi"]["commit"], profile, a.arch or lane.get("arch"))
    all_lanes = {ln for ln, _ in series}
    for g in groups:
        g["cross_queue"] = cross_queue(g, series, all_lanes, a.window)
    gaps = outages(series, since)
    for g in groups:
        g["warnings"] = bracket_warnings(g, gaps.get(main_lane, []) if main_lane else [])
        perf = next((h for h in g["harness"] if h["field"] == "perf repo" and h["strong"]), None)
        if perf and a.perf_repo:
            g["perf_commits"] = perf_commits(a.perf_repo, perf["from"], perf["to"])
    if a.json:
        def slim(s):
            d = {k: v for k, v in s.items() if k not in ("prev", "next")}
            d["prev_build"], d["next_build"] = s["prev"]["build"], s["next"]["build"]
            d["lane_label"] = labels[s["lane"]]
            return d
        json.dump({"compare_ts": compare_ts, "baseline_ts": baseline_ts, "issue_lane": main_lane,
                   "filed_summary": fsum,
                   "outages": {ln: g for ln, g in gaps.items() if g},
                   "issue": {"number": lane_issue_number(a.issue), "ranges": ranges} if a.issue else None,
                   "filed_tests": tests, "groups": [{
            "id": g["id"], "lo": g["lo"], "hi": g["hi"], "after_compare": bool(compare_ts and g["lo"]["ts"] >= compare_ts),
            "suspects": g.get("suspects"), "warnings": g["warnings"], "narrowed_by": g.get("narrowed_by"),
            "harness": g["harness"], "perf_commits": g.get("perf_commits"),
            "cross_queue": [dict(x, lane_label=labels.get(x["lane"], x["lane"]),
                                 twin_label=labels.get(x["twin"]) if x["twin"] else None) for x in g["cross_queue"]],
            "members": [slim(m) for m in g["members"]],
            "mirrors": [{"test": x["test"], "lane": labels[x["lane"]], "reverses_step": y["group"]}
                        for x, y in pairs if x["group"] == g["id"]]} for g in groups]},
            sys.stdout, indent=1)
        sys.stdout.write("\n")
        return 0
    if main_lane:
        sys.stdout.write("issue lane: {} (others shown only where they move at the same step{})\n".format(
            labels[main_lane], "; {} sibling-only step(s) hidden, --all-lanes shows them".format(hidden) if hidden else ""))
    if since:
        sys.stdout.write("steps since {} (--since)\n".format(since))
    sys.stdout.write("\n")
    if a.outages:
        outage_map(series, labels, since, sys.stdout)
    main_gaps = gaps.get(main_lane, []) if main_lane else []
    if main_gaps:
        sys.stdout.write("Lab outages on the issue lane (no build for > 24 h; --outages maps every lane):\n")
        for x in main_gaps:
            if x.get("ongoing"):
                sys.stdout.write("  {} -> end of data  {:.1f} days with no build after {} ({}), while other lanes "
                                 "kept running\n".format(x["from"][:16], x["hours"] / 24, x["from_build"], x["from_commit"]))
                continue
            sys.stdout.write("  {} -> {}  {:.1f} days  builds {} -> {}  commits {}..{}\n".format(
                x["from"][:16], x["to"][:16], x["hours"] / 24, x["from_build"], x["to_build"],
                x["from_commit"], x["to_commit"]))
        sys.stdout.write("\n")
    if fsum:
        print_filed_summary(fsum, sys.stdout)
    report(groups, labels, filed, compare_ts, baseline_ts, pairs, sys.stdout, tests)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
