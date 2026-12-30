#!/usr/bin/env python3
"""Draw lab steps as a timeline image for humans: colored bands over representative test series.

Input: the KQL 11 series TSV and `lab-steps.py --json` output for the same series. Output: an SVG
(always) and a PNG (when a converter is available). Small multiples, one row per representative
test, sharing the time axis:
  - the issue's lane as a solid line, normalized to the test's level before the first drawn step
    (so different scales share one axis); sibling lanes (e.g. r2r, interpreter) as faint lines,
    each normalized to its own level: by default the 3 closest to the issue lane (fewest differing
    arch/OS/config tokens), or --siblings REGEX;
  - smaller steps of a drawn test outside the colored bands (below lab-steps.py's thresholds, a second move
    after a one-build level, or in groups not drawn) as a ▼ with their size;
  - lab outages (no issue-lane build for > 24 h) as gray bands; every line breaks at its lane's gaps. Without --from,
    a long outage that ends before the first drawn step is cropped from the axis (a note says so)
  - a drawn lane that starts or stops inside the axis (new queue, retired lane) is marked in the lane key and notes
    instead of ramping across them;
  - every step group as a colored vertical band spanning its bracket (last-good .. first-bad build),
    labeled with a letter and --label text (PRs, confidence) or its commit range;
  - the issue's baseline and compare commits as dashed lines; steps after the compare commit
    are labeled "after compare" and drawn with a dashed outline;
  - with --probe NAME=SPEC (repeatable) and --probe-series (KQL 13 rows): each lab probe in a slot right of
    the series (probe builds carry their base commit's time, so they can't go on the time axis), one marker
    per probe (first = control, second = variant; 4 shapes x hollow/filled, so 8 probes before one repeats), colored
    by lane, with a dashed guide at each lane's
    level before the probed step (--probe-step); --probe-helix NAME=FILE (lab-helix-jobs.py --json) explains
    missing values (grey marker: failed or unfinished partition); --recovery adds a panel of
    (variant - control) / (pre - post) per test and lane (workload values with --bdn / --bdn-probe);
  - a legend table: letter, label, a harness-change note when lab-steps.py flagged one (perf repo or TFM
    change inside the bracket), builds, commit range, number of tests, and for wasm lanes the cross-queue
    check (both queues / Viper only / Wombat only / twin has no data; see lab-steps.py).

Usage:
  lab-steps.py series.tsv --issue issues.json --json > steps.json
  lab-steps-plot.py series.tsv steps.json --out steps-83135 \\
      [--label "4=D: dotnet/runtime#137575, #137144 (high)" ...] [--steps 3,4,5,6] [--tests RX1 RX2 ...]
      [--steps E@20261117.9 --label "E@20261117.9: #137473"]   # steps by their after build: ids shift with the series
      [--per-step 2] [--from 2026-11-10] [--to 2026-11-25] [--no-siblings | --siblings REGEX] [--png ...]

Representative tests default to the 1-2 filed tests with the largest move on the issue's lane in each
drawn step group (--per-step), deduplicated; --tests picks them explicitly, in order: an exact test name, a
regex, or a plain substring when the regex finds nothing (pasted names with <>() work; --tests-literal forces
substrings). A value that matches nothing exits with near-miss suggestions.
--steps picks groups by id, build, BUILD->BUILD bracket or LETTER@BUILD (default: groups where at least min(3, 5% of the filed tests) move by a quarter or
more of their filed change on the issue's lane, pre-baseline steps that make up most of filed changes, and
harness changes; if none qualify, every group a filed test moves in after the baseline).

Rendering choice: the skill scripts are stdlib-only Python 3.7+ (Windows/macOS/Linux, no pip installs
in CI), so this writes SVG directly. GitHub renders SVG attachments, so the SVG alone can be posted.
For a PNG it converts the SVG with the first available of: cairosvg (Python module), rsvg-convert,
headless Chrome/Edge/Chromium, macOS qlmanage. With none of them, open the SVG in a browser and save
or screenshot it. The image has its own light background so it reads the same in GitHub light and
dark themes.

Posting (nothing is uploaded by this script): drag the PNG or SVG into the GitHub comment box, or
`gh issue comment N --repo dotnet/perf-autofiling-issues --body-file comment.md --attach steps.png`
(needs push access to the repo; gh rewrites the local image path in the Markdown to the uploaded URL).
The script prints a ready-to-paste Markdown snippet that references the local file.
Python 3.7+, stdlib only.
"""
import argparse
import collections
import datetime
import difflib
import importlib.util
import json
import math
import os
import re
import shutil
import statistics as st
import subprocess
import sys
import tempfile
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))

# Okabe-Ito colorblind-safe palette (bands), dark text on a light card
PALETTE = ["#E69F00", "#56B4E9", "#009E73", "#F0E442", "#0072B2", "#D55E00", "#CC79A7", "#999999"]
SIBLING_COLORS = ["#7f7f7f", "#b07aa1", "#9c755f", "#76b7b2"]
INK, MUTED, GRID, BG = "#1f2328", "#59636e", "#d8dee4", "#ffffff"
W, LEFT, RIGHT, ROW_H, ROW_GAP = 1200, 70, 30, 120, 26
LABEL_ROW = 15  # height of one row of staggered labels above the plot


def stagger(items, char_w=7.0, gap=8):
    """items: [(x, text, anchor)] -> [(x, text, anchor, row)] so labels in one row don't overlap."""
    rows_end = []
    out = []
    for x, text, anchor in sorted(items, key=lambda i: i[0]):
        w = len(text) * char_w
        left = x - w / 2 if anchor == "middle" else x
        row = next((r for r, end in enumerate(rows_end) if left > end + gap), len(rows_end))
        if row == len(rows_end):
            rows_end.append(0)
        rows_end[row] = left + w
        out.append((x, text, anchor, row))
    return out


def parse_ts(s):
    """BuildTimeStamp, or a date / date+time prefix from the command line (2026-11-10, 2026-11-10T06)."""
    s = s.strip().replace(" ", "T")
    for fmt, n in (("%Y-%m-%dT%H:%M:%S", 19), ("%Y-%m-%dT%H:%M", 16), ("%Y-%m-%dT%H", 13), ("%Y-%m-%d", 10)):
        if len(s) >= n:
            try:
                return datetime.datetime.strptime(s[:n], fmt)
            except ValueError:
                continue
    raise ValueError("not a date/time: {!r} (use YYYY-MM-DD or YYYY-MM-DDTHH:MM)".format(s))


_LAB_STEPS = []


def _lab_steps():
    if not _LAB_STEPS:
        spec = importlib.util.spec_from_file_location("lab_steps", os.path.join(HERE, "lab-steps.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _LAB_STEPS.append(mod)
    return _LAB_STEPS[0]


def extra_steps(pts, groups, x0, x1, window=4, min_pct=3.0, transients=()):
    """Steps of one series (issue lane) outside the drawn bands, including smaller ones below lab-steps.py's
    noise threshold and the second move after a one-build level (transients: (ts, next_ts, pct) from lab-steps
    JSON): [(t_prev, t_next, pct)]. #82963: Span<Byte>.Clear(33) -22% at .5 -> .6 wasn't visible."""
    ls = _lab_steps()
    vals = [v for _, v in pts]
    found = {i: (a, b) for i, a, b in ls.soft_steps(vals, window, min_pct)}
    found.update({i: (a, b) for i, a, b in ls.find_steps(vals, window, min_pct)})
    bands = [(parse_ts(g["lo"]["ts"]), parse_ts(g["hi"]["ts"])) for g in groups]
    out = []
    for i, (a, b) in sorted(found.items()):
        tp, tn = pts[i - 1][0], pts[i][0]
        if tn < x0 or tp > x1 or any(lo <= tp and tn <= hi for lo, hi in bands):
            continue
        out.append((tp, tn, (b / a - 1) * 100))
    for ts, nts, pct in transients:
        tp, tn = parse_ts(ts), parse_ts(nts)
        if x0 <= tn and tp <= x1 and not any(lo <= tp and tn <= hi for lo, hi in bands) \
                and not any(abs((tp - p).total_seconds()) < 1 for p, _, _ in out):
            out.append((tp, tn, pct))
    return sorted(out)


def load_series(path):
    """{(lane, test): [(datetime, v)]}, with the same lane names (queue split, bad values dropped) as lab-steps.py."""
    return {k: [(parse_ts(p["ts"]), p["v"]) for p in pts] for k, pts in _lab_steps().load(path).items()}


def lane_short(lanes):
    toks = {ln: ln.replace(",", " ").split() for ln in lanes}
    common = set.intersection(*(set(t) for t in toks.values())) if toks else set()
    keys = {ln: {x.split("=", 1)[0] for x in t if "=" in x} for ln, t in toks.items()}
    any_keys = set().union(*keys.values()) if keys else set()
    out = {}
    for ln, t in toks.items():
        rest = [x.split("=", 1)[-1] for x in t if x not in common]  # arch, OS, then config values
        # the wasm interpreter lane has no R2RType: name it, or it reads as just its OS once other queues exist
        if not rest or (not any("=" in x for x in t if x not in common) and any_keys - keys[ln]):
            rest.append("interp/base")
        out[ln] = " ".join(rest)
    return out


def queue_note(g, shorts):
    """Legend text for lab-steps.py's cross-queue check: 'queues: r2r both · r2r_composite Viper only (8/9 flat)'."""
    parts = []
    for x in g.get("cross_queue") or []:
        name = shorts.get(x["lane"]) or x.get("lane_label") or x["lane"]
        known = x.get("moves", 0) + x.get("flat", 0)
        if x["class"] == "both queues":
            parts.append("{} both queues ({}/{} on {})".format(name, x["moves"], known, x.get("twin_queue")))
        elif x["class"] == "this queue only":
            parts.append("{} {} only ({}/{} flat on {}){}".format(name, x["queue"], x["flat"], known,
                                                                 x.get("twin_queue"), ", weak" if x.get("weak") else ""))
        else:
            parts.append("{}: {} twin has no data".format(name, x.get("twin_queue") or "other-queue"))
    return ("queues: " + "; ".join(parts)) if parts else ""


def lane_gaps(series, min_hours=24.0):
    """{lane: (threshold, [(t0, t1)])}: stretches with no build of the lane, over all its tests. The threshold is
    max(min_hours, 4x the lane's median build interval); a series line is broken there."""
    stamps = {}
    for (ln, _), pts in series.items():
        stamps.setdefault(ln, set()).update(t for t, _ in pts)
    out = {}
    for ln, ts in stamps.items():
        ts = sorted(ts)
        d = [(b - a).total_seconds() / 3600.0 for a, b in zip(ts, ts[1:])]
        th = max(min_hours, 4 * st.median(d)) if d else min_hours
        out[ln] = (th, [(a, b) for a, b, h in zip(ts, ts[1:], d) if h > th])
    return out


def crop_outage(x0, x1, first_lo, gaps, min_days=1.0):
    """(x0, gap) for the default x axis: when a long outage (at least min_days, and a quarter of the axis) ends before
    the first drawn step, start the axis just before its end, so the step isn't squeezed against the edge by days of
    "no builds" (#83701: an 8-day outage between the issue baseline and the step). gap is the cropped (a, b) or None."""
    span = (x1 - x0).total_seconds()
    long_enough = [(a, b) for a, b in gaps
                   if x0 < b <= first_lo and (b - max(a, x0)).total_seconds() >= max(min_days * 86400, 0.25 * span)]
    if not long_enough:
        return x0, None
    a, b = max(long_enough, key=lambda g: g[1])
    pad = min(24 * 3600, max(2 * 3600, 0.08 * (x1 - b).total_seconds()))  # a sliver of the gray band stays
    return max(x0, b - datetime.timedelta(seconds=pad)), (a, b)


def lane_lifecycle(series, lanes, gaps, x0, x1):
    """{lane: (starts, stops)} for lanes whose builds begin or end inside the axis while the other drawn lanes run
    (a new queue or lane starting, a lane retired: #83957's Viper interpreter lane, paused between 20261214.3 and
    20261221.1). A start or stop counts when it is more than the lane's gap threshold away from the other lanes' first/last build."""
    span = {}
    for (ln, _), pts in series.items():
        if ln in lanes and pts:
            a, b = min(t for t, _ in pts), max(t for t, _ in pts)
            lo, hi = span.get(ln, (a, b))
            span[ln] = (min(lo, a), max(hi, b))
    out = {}
    for ln in lanes:
        if ln not in span:
            continue
        others = [span[o] for o in lanes if o != ln and o in span]
        if not others:
            continue
        th = datetime.timedelta(hours=gaps.get(ln, (24.0, []))[0])
        first, last = span[ln]
        starts = first if first > x0 and first - min(o[0] for o in others) > th else None
        stops = last if last < x1 and max(o[1] for o in others) - last > th else None
        if starts or stops:
            out[ln] = (starts, stops)
    return out


def lifecycle_text(starts, stops):
    return " ".join(x for x in ("from " + starts.strftime("%b %d") if starts else "",
                                "until " + stops.strftime("%b %d") if stops else "") if x)


def split_at_gaps(norm, th_hours):
    """Split [(t, v)] into runs with no gap longer than th_hours (a line across an outage looks like a ramp)."""
    runs, cur = [], []
    for t, v in norm:
        if cur and (t - cur[-1][0]).total_seconds() / 3600.0 > th_hours:
            runs.append(cur)
            cur = []
        cur.append((t, v))
    if cur:
        runs.append(cur)
    return runs


def wrap(text, width):
    """Greedy word wrap for SVG text lines (SVG has no automatic wrapping)."""
    lines, cur = [], ""
    for word in text.split(" "):
        if cur and len(cur) + 1 + len(word) > width:
            lines.append(cur)
            cur = word
        else:
            cur = (cur + " " + word) if cur else word
    if cur:
        lines.append(cur)
    return lines or [""]


def short_test(name, n=70):
    s = re.sub(r"^System\.(Collections\.|Buffers\.Tests\.|Tests\.|Linq\.Tests\.)?", "", name)
    return s if len(s) <= n else s[:n - 1] + "…"


BRACKET_SPLIT = re.compile(r"\s*(?:->|→|\.\.)\s*")


def resolve_group(spec, groups, what="--steps"):
    """(group, letter or None) for a step selector. Group ids shift whenever the series changes (#83138: step E was
    group 9 with 39 tests, 7 with 61), so a step can also be named by its lab builds:
      9                          the lab-steps.py group id
      20261117.9                 a build names the step whose AFTER (first changed) build it is: the group whose
                                 bracket ends there (PREV->20261117.9), else a member's own bracket ending there.
                                 Only when no step ends there does a step that STARTS there (its last-good build)
                                 match. More than one candidate at the same level is an error that lists them
      20261117.4->20261117.9     the group with that bracket ('..' works too); also a member's own bracket
      E@20261117.9               the same, and use letter E for it
    Build selectors print the bracket they resolved to on stderr."""
    raw = spec.strip()
    letter = None
    if "@" in raw:
        letter, raw = (x.strip() for x in raw.split("@", 1))
        if not (0 < len(letter) <= 3) or " " in letter:
            sys.exit("{} {!r}: the letter before '@' must be 1-3 characters".format(what, spec))

    def brackets(gs):
        return ", ".join("{} ({}->{})".format(g["id"], g["lo"]["build"], g["hi"]["build"]) for g in gs)
    if raw.isdigit():
        hit = [g for g in groups if g["id"] == int(raw)]
    else:
        parts = BRACKET_SPLIT.split(raw)
        if len(parts) == 2:
            a, b = parts
            hit = [g for g in groups if g["lo"]["build"] == a and g["hi"]["build"] == b] or \
                  [g for g in groups if any(m["prev_build"] == a and m["next_build"] == b for m in g["members"])]
        else:
            hit = [g for g in groups if g["hi"]["build"] == raw] or \
                  [g for g in groups if any(m["next_build"] == raw for m in g["members"])] or \
                  [g for g in groups if g["lo"]["build"] == raw] or \
                  [g for g in groups if any(m["prev_build"] == raw for m in g["members"])]
    if len(hit) != 1:
        sys.exit("{} {!r}: {} step{} ({})".format(what, spec, "no" if not hit else "ambiguous:", "" if hit else "s",
                                                 ("candidates: " if hit else "steps: ") + brackets(hit or groups)))
    if not raw.isdigit():
        sys.stderr.write("{} {}: step {} ({} -> {})\n".format(what, spec, hit[0]["id"], hit[0]["lo"]["build"],
                                                              hit[0]["hi"]["build"]))
    return hit[0], letter


def parse_label(o):
    """(selector, text) from --label: 'SEL=LETTER: text', 'SEL=text' or 'LETTER@BUILD: text'."""
    sel, eq, text = o.partition("=")
    if eq and ":" not in sel:
        return sel.strip(), text
    head, colon, rest = o.partition(":")
    if "@" in head:
        letter, _, build = head.partition("@")
        return build.strip(), letter.strip() + ":" + rest
    sys.exit('--label {!r}: expected "ID=LETTER: text", "BUILD=text" or "LETTER@BUILD: text"'.format(o))


def letters(groups, overrides, step_letters=None):
    """Group id -> (letter, label). Default letters A, B, ... in time order; step_letters {id: letter} from
    --steps E@BUILD; overrides are --label values (any step selector, see resolve_group)."""
    out = {}
    order = sorted(groups, key=lambda g: g["lo"]["ts"])
    for n, g in enumerate(order):
        out[g["id"]] = (chr(ord("A") + n) if n < 26 else str(g["id"]), None)
    fixed = set()
    for gid, letter in (step_letters or {}).items():
        if gid in out:
            out[gid] = (letter, None)
            fixed.add(gid)
    for o in overrides or []:
        sel, text = parse_label(o)
        g, _ = resolve_group(sel, groups, "--label")
        gid = g["id"]
        letter, colon, rest = text.partition(":")
        letter = letter.strip()
        if colon and 0 < len(letter) <= 3 and " " not in letter:
            out[gid] = (letter, rest.strip())
            fixed.add(gid)
        else:
            # no short letter before ':' (e.g. "after compare: ..."): keep the default letter, all of it is the label
            out[gid] = (out[gid][0], text.strip())
    # re-letter the other steps around the letters given explicitly, so two steps never share a letter
    taken = {out[g][0] for g in fixed}
    free = (chr(ord("A") + n) for n in range(26))
    for g in order:
        if g["id"] in fixed:
            continue
        letter = out[g["id"]][0]
        if letter in taken:
            letter = next(x for x in free if x not in taken)
        taken.add(letter)
        out[g["id"]] = (letter, out[g["id"]][1])
    return out


def pick_siblings(lanes, issue_lane, pattern=None, limit=3):
    """Sibling lanes to draw faintly: --siblings REGEX, or the `limit` closest to the issue lane (fewest differing
    arch/OS/config tokens; same arch breaks ties). Every native tiered lane is a sibling of every other, and ten
    faint lines hide each other."""
    others = [ln for ln in lanes if ln != issue_lane]
    if pattern is not None:
        rx = re.compile(pattern, re.I)
        return [ln for ln in others if rx.search(ln)]
    mine = set(issue_lane.replace(",", " ").split())
    arch = issue_lane.split(" ", 1)[0]
    others.sort(key=lambda ln: (len(mine ^ set(ln.replace(",", " ").split())), ln.split(" ", 1)[0] != arch, ln))
    return others[:limit]


def match_tests(spec, names, literal=False):
    """Test names for one --tests/--recovery-tests value: the exact name, else a regex search, else (or with
    literal=True) a plain substring. Benchmark names are full of regex syntax ("Contains_True(Count: 4)" as a
    regex means "Contains_TrueCount: 4"; "Int32[]" doesn't compile), so a pasted name still finds its test."""
    if spec in names:
        return [spec]
    if not literal:
        try:
            rx = re.compile(spec)
        except re.error:
            rx = None
        hit = [t for t in names if rx.search(t)] if rx else []
        if hit:
            return hit
    hit = [t for t in names if spec in t]
    return hit or [t for t in names if spec.lower() in t.lower()]


def near_misses(spec, names, n=5):
    """Suggestions for a value that matched nothing: close names, else names sharing its longest word."""
    close = difflib.get_close_matches(spec, names, n=n, cutoff=0.6)
    if close:
        return close
    words = sorted(re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", spec), key=len, reverse=True)
    for w in words:
        hit = [t for t in names if w in t]
        if hit:
            return difflib.get_close_matches(spec, hit, n=n, cutoff=0) or hit[:n]
    return []


def no_match(opt, spec, names):
    tips = near_misses(spec, names)
    sys.exit("{} {!r} matched nothing ({} tests in the series){}".format(
        opt, spec, len(names), "; did you mean:\n  " + "\n  ".join(tips) if tips else ""))


def pick_tests(groups, issue_lane, per_step, explicit, series, literal=False):
    if explicit:
        names = sorted({t for _, t in series})
        out = []
        for spec in explicit:
            hit = [t for t in match_tests(spec, names, literal) if t not in out]
            if not hit:
                no_match("--tests", spec, names)
            out.append(hit[0])
        return out
    out = []
    for g in groups:
        mem = [m for m in g["members"] if m["lane"] == issue_lane and m.get("share_of_filed") is not None]
        mem = mem or [m for m in g["members"] if m["lane"] == issue_lane]
        for m in sorted(mem, key=lambda m: -abs(m["pct"]))[:per_step]:
            if m["test"] not in out:
                out.append(m["test"])
    return out


def baseline_level(pts, before):
    pre = [v for t, v in pts if t < before][-6:]
    return st.median(pre) if pre else (pts[0][1] if pts else None)


class Svg:
    def __init__(self, w, h):
        self.w, self.h, self.parts = w, h, []

    def add(self, s):
        self.parts.append(s)

    def text(self, x, y, s, size=12, color=INK, anchor="start", weight="normal", italic=False, halo=False):
        extra = (' font-style="italic"' if italic else "") + (
            ' stroke="{}" stroke-width="3" stroke-linejoin="round" paint-order="stroke"'.format(BG) if halo else "")
        self.add('<text x="{:.1f}" y="{:.1f}" font-size="{}" fill="{}" text-anchor="{}" font-weight="{}"{}>{}</text>'
                 .format(x, y, size, color, anchor, weight, extra, escape(s)))

    def render(self):
        return ('<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
                'font-family="-apple-system, Segoe UI, Helvetica, Arial, sans-serif">\n'
                '<rect width="{w}" height="{h}" rx="8" fill="{bg}" stroke="{grid}"/>\n'.format(
                    w=self.w, h=self.h, bg=BG, grid=GRID) + "\n".join(self.parts) + "\n</svg>\n")


# --- probe overlay -----------------------------------------------------------------------------------------
PROBE_SHAPES = ["circle", "diamond", "square", "triangle"]  # fill alternates, and flips on the second cycle


def probe_style(k):
    """Shape and fill of probe k: 8 distinct markers (4 shapes x hollow/filled) before any repeat."""
    shape = PROBE_SHAPES[k % len(PROBE_SHAPES)]
    filled = (k % 2 == 1) != ((k // len(PROBE_SHAPES)) % 2 == 1)
    return shape, filled


PROBE_GLYPHS = {("circle", False): "○", ("circle", True): "●", ("diamond", False): "◇", ("diamond", True): "◆",
                ("square", False): "□", ("square", True): "■", ("triangle", False): "△", ("triangle", True): "▲"}
SLOT_PER_PROBE = 46


def parse_probes(specs):
    """['control=lewing/viper-ctl-83138', ...] -> [(name, spec)]; spec is a branch prefix or a BuildName."""
    out = []
    for x in specs or []:
        name, eq, spec = x.partition("=")
        if not eq or not name.strip() or not spec.strip():
            sys.exit("--probe {!r}: expected NAME=BRANCH_PREFIX or NAME=BUILDNAME".format(x))
        out.append((name.strip(), spec.strip()))
    return out


def load_probe_rows(path):
    """KQL 13 output (KQL 11 columns plus Branch) -> list of row dicts with float V."""
    import csv
    rows = []
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            try:
                v = float(r["V"])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(v) and v > 0:
                r["V"] = v
                rows.append(r)
    return rows


def probe_matches(row, spec):
    br = (row.get("Branch") or "").replace("refs/heads/", "", 1)
    return row.get("BuildName") == spec or br.startswith(spec.replace("refs/heads/", "", 1))


def probe_values(rows, probes):
    """{(probe, lane, test): value} (mean over the probe's builds) and {(probe, lane, test): Part}."""
    acc, parts = {}, {}
    for name, spec in probes:
        for r in rows:
            if probe_matches(r, spec):
                acc.setdefault((name, r["Lane"], r["TestName"]), []).append(r["V"])
                if r.get("Part"):
                    parts[(name, r["Lane"], r["TestName"])] = r["Part"]
    return {k: sum(v) / len(v) for k, v in acc.items()}, parts


def step_levels(pts, g, window=4):
    """(pre, post) of a series around a step group: medians of up to W builds at/before lo and at/after hi."""
    lo, hi = parse_ts(g["lo"]["ts"]), parse_ts(g["hi"]["ts"])
    pre = [v for t, v in pts if t <= lo][-window:]
    post = [v for t, v in pts if t >= hi][:window]
    return (st.median(pre) if pre else None), (st.median(post) if post else None)


def helix_lane(series_lane):
    """'x64 ubuntu CompilationMode=wasm,R2RType=r2r,...' -> 'r2r linux x64' (lab-helix-jobs.py's lane_of form)."""
    toks = series_lane.lower().replace(",", " ").split()
    arch, osw = (toks + ["", ""])[:2]
    os_word = {"ubuntu": "linux", "azurelinux": "linux", "mac": "osx", "windows": "windows"}.get(osw, osw)
    cfg = " ".join(toks[2:])
    if "r2rtype=r2r_composite" in cfg:
        lane = "r2r_composite"
    elif "r2rtype=r2r_interpreter" in cfg:
        lane = "r2r_interpreter"
    elif "r2rtype=r2r" in cfg:
        lane = "r2r"
    elif "compilationmode=wasm" in cfg:
        lane = "interp" if "runtimetype=coreclr" in cfg else "mono"
    elif "experimentname=runtimeasync" in cfg:
        lane = "coreclr-runtimeasync"
    else:
        lane = "coreclr"
    return " ".join([lane, os_word, arch])


def missing_reason(helix, lane, part):
    """Why a probe has no value: the Helix state of its partition, from lab-helix-jobs.py --json."""
    if not part:
        return "no data"
    pname = part.rsplit(".", 1)[-1]
    if not helix:
        return "no data: {}".format(pname)
    job = next((j for j in helix.get("jobs", []) if j.get("lane") == helix_lane(lane)), None)
    if not job:
        return "no data: {} (no Helix job for {})".format(pname, helix_lane(lane))
    wi = next((w for w in job.get("workitems") or [] if (w.get("name") or "").endswith("." + pname)
               or w.get("name") == part), None)
    if not wi:
        return "no data: {} (not in the Helix job)".format(pname)
    if wi.get("state") != "Finished":
        return "no data: {} still {}".format(pname, (wi.get("state") or "?").lower())
    if wi.get("exit_code") not in (0, None):
        return "no data: {} failed (exit {}), infra/run failure".format(pname, wi["exit_code"])
    return "no data: {} finished but the test has no result".format(pname)


def probe_marker(svg, x, y, k, color, missing=False, r=5.0):
    shape, filled = probe_style(k)
    col = "#8c959f" if missing else color
    fill = (col if filled else BG) if not missing else BG
    style = 'fill="{}" stroke="{}" stroke-width="1.6"'.format(fill, col)
    if missing:
        style += ' stroke-dasharray="2,1.5"'
    if shape == "circle":
        svg.add('<circle cx="{:.1f}" cy="{:.1f}" r="{:.1f}" {}/>'.format(x, y, r, style))
    elif shape == "diamond":
        svg.add('<path d="M{:.1f},{:.1f} l{r},{r} l-{r},{r} l-{r},-{r} z" {}/>'.format(x, y - r, style, r=r))
    elif shape == "square":
        svg.add('<rect x="{:.1f}" y="{:.1f}" width="{:.1f}" height="{:.1f}" {}/>'.format(x - r, y - r, 2 * r, 2 * r, style))
    else:
        svg.add('<path d="M{:.1f},{:.1f} l{r},{d:.1f} h-{w} z" {}/>'.format(x, y - r, style, r=r, d=1.8 * r, w=2 * r))
    if missing:
        svg.add('<line x1="{:.1f}" y1="{:.1f}" x2="{:.1f}" y2="{:.1f}" stroke="{}" stroke-width="1.2"/>'.format(
            x - r, y + r, x + r, y - r, col))


def probe_step(groups, data, issue_lane, want=None):
    """The step the probes test: --probe-step ID, else the drawn group with the most filed issue-lane movers."""
    if want is not None:
        return resolve_group(str(want), groups, "--probe-step")[0]
    filed = set((data.get("filed_tests") or {}).keys())
    return max(groups, key=lambda g: sum(1 for m in g["members"] if m["lane"] == issue_lane
                                         and (not filed or m["test"] in filed)))


def resolve_lane_key(key, lanes, issue_lane):
    """A --bdn/--bdn-probe lane key ('r2r', 'r2r_composite', 'coreclr', or a substring of the lane) -> lane."""
    if key is None:
        return issue_lane
    hits = [ln for ln in lanes if helix_lane(ln).split()[0] == key] or [ln for ln in lanes if key.lower() in ln.lower()]
    if len(hits) != 1:
        sys.exit("lane {!r}: {} (lanes: {})".format(key, "ambiguous" if hits else "no match",
                                                    "; ".join(helix_lane(ln) for ln in lanes)))
    return hits[0]


def recovery_rows(tests, lanes, series, g, pv, probes, bdn=None, bdn_probe=None, min_move=0.05):
    """[(test, {lane: share})]: share = (variant - control) / (pre - post), 1.0 = the variant undoes the whole
    step. bdn/bdn_probe: {lane: bdn-overhead-check.py --tsv rows} for the lab pair and for the probe pair (the probe
    pair oriented --before variant --after control); a lane with both uses workload values. Lanes whose own move
    at the step is under min_move (5%) are left out."""
    ctl, var = probes[0][0], probes[1][0]
    out = []
    for t in tests:
        shares = {}
        for ln in lanes:
            b = ((bdn or {}).get(ln) or {}).get(t)
            bp = ((bdn_probe or {}).get(ln) or {}).get(t)
            if b and bp:
                try:
                    lab_d = float(b["workload_after"]) - float(b["workload_before"])
                    pr_d = float(bp["workload_after"]) - float(bp["workload_before"])
                except (KeyError, TypeError, ValueError):
                    lab_d = 0
                if lab_d:
                    shares[ln] = (pr_d / lab_d, "workload")
                    continue
            pre, post = step_levels(series.get((ln, t)) or [], g)
            c, v = pv.get((ctl, ln, t)), pv.get((var, ln, t))
            # only where this lane's step is material: a share of a ~0 move is noise (16.7, -9.6 on flat lanes)
            if None not in (pre, post, c, v) and abs(math.log(post / pre)) >= math.log(1 + min_move):
                shares[ln] = ((v - c) / (pre - post), "lab")
        if shares:
            out.append((t, shares))
    return out


def build_svg(series, data, opts):
    groups_all = data["groups"]
    issue_lane = data.get("issue_lane")
    lanes = sorted({ln for ln, _ in series})
    if issue_lane not in lanes:
        issue_lane = lanes[0]
    t_from = parse_ts(opts.frm) if opts.frm else None
    t_to = parse_ts(opts.to) if opts.to else None
    step_letters = {}
    if opts.steps:
        groups = []
        for x in opts.steps.split(","):
            g, letter = resolve_group(x, groups_all, "--steps")
            if g not in groups:
                groups.append(g)
            if letter:
                step_letters[g["id"]] = letter
    else:
        filed = set((data.get("filed_tests") or {}).keys())
        base_ts = data.get("baseline_ts")

        n_min = min(3, max(1, int(round(0.05 * len(filed)))))
        pre_count = collections.Counter(x["step"] for r in (data.get("filed_tests") or {}).values()
                                        for x in (r.get("filed_check") or {}).get("pre_baseline_steps") or [])
        pre_ids = {gid for gid, n in pre_count.items() if n >= n_min}

        def relevant(g, material):
            # a filed test moving on the issue lane inside the issue window (or later: after compare), or a
            # pre-baseline step that makes up most of a filed change ('BEFORE baseline'). With `material`, only
            # moves that carry at least a quarter of a filed change: an issue with dozens of tests otherwise
            # draws every small later step one of them took.
            if g["id"] in pre_ids or any(h.get("strong") for h in g.get("harness") or []):
                return True
            if material:
                return sum(1 for m in g["members"] if m["test"] in filed and m["lane"] == issue_lane
                           and (m.get("share_of_filed") or 0) >= 0.25) >= n_min
            return any(m["test"] in filed and m["lane"] == issue_lane and
                       (m.get("share_of_filed") is not None or g.get("after_compare") or
                        (base_ts and g["hi"]["ts"] > base_ts)) for m in g["members"])

        def pick(material):
            return [g for g in groups_all
                    if (not filed or relevant(g, material))
                    and (not t_from or parse_ts(g["hi"]["ts"]) >= t_from) and (not t_to or parse_ts(g["lo"]["ts"]) <= t_to)]
        groups = pick(True) or pick(False)
    if not groups:
        sys.exit("no step groups to draw (check --steps / --from / --to)")
    names = letters(groups, opts.label, step_letters)  # A, B, ... over the drawn steps, in time order
    tests = pick_tests(groups, issue_lane, opts.per_step, opts.tests, series, getattr(opts, "tests_literal", False))
    cap = opts.max_rows
    if opts.tests and len(tests) > cap:
        sys.stderr.write("drawing all {} --tests rows (more than --max-rows {})\n".format(len(tests), cap))
        cap = len(tests)
    tests = tests[:cap]
    if not tests:
        sys.exit("no representative tests found on the issue lane")
    lo = min(parse_ts(g["lo"]["ts"]) for g in groups)
    hi = max(parse_ts(g["hi"]["ts"]) for g in groups)
    span = max((hi - lo).total_seconds(), 86400)
    x0 = t_from or lo - datetime.timedelta(seconds=span * 0.35 + 86400)
    x1 = t_to or hi + datetime.timedelta(seconds=span * 0.25 + 86400)
    for key in ("baseline_ts", "compare_ts"):
        if data.get(key) and not opts.frm and not opts.to:
            t = parse_ts(data[key])
            x0 = min(x0, t - datetime.timedelta(hours=12))
            x1 = max(x1, t + datetime.timedelta(hours=12))
    gaps = lane_gaps(series)
    cropped = None
    if not opts.frm:
        x0, cropped = crop_outage(x0, x1, lo, gaps.get(issue_lane, (0, []))[1])
    else:
        _, big = crop_outage(x0, x1, lo, gaps.get(issue_lane, (0, []))[1])
        if big:
            sys.stderr.write("note: a {:.0f}-day outage ({} to {}) takes over a quarter of the axis before the first "
                             "step; without --from the axis starts just before its end\n".format(
                                 (big[1] - big[0]).total_seconds() / 86400, big[0].strftime("%Y-%m-%d"),
                                 big[1].strftime("%Y-%m-%d")))
    probes = getattr(opts, "probes", None) or []
    pv, pparts = getattr(opts, "probe_vals", None) or ({}, {})
    slot_w = (40 + SLOT_PER_PROBE * len(probes)) if probes else 0
    PR = W - RIGHT - slot_w  # right edge of the time axis; the probe slot sits between PR and W - RIGHT
    plot_w = PR - LEFT

    def X(t):
        return LEFT + plot_w * (t - x0).total_seconds() / (x1 - x0).total_seconds()

    color = {g["id"]: PALETTE[n % len(PALETTE)] for n, g in enumerate(sorted(groups, key=lambda g: g["lo"]["ts"]))}
    tops = []
    for g in groups:
        a, b = X(parse_ts(g["lo"]["ts"])), X(parse_ts(g["hi"]["ts"]))
        tops.append(((a + b) / 2, names[g["id"]][0] + ("*" if g.get("after_compare") else ""), "middle"))
    for key, lab in (("baseline_ts", "issue baseline"), ("compare_ts", "issue compare")):
        if data.get(key):
            x = X(parse_ts(data[key]))
            if LEFT <= x <= PR:
                tops.append((x + 3, lab, "start"))
    placed = stagger(tops)
    n_label_rows = 1 + max((p[3] for p in placed), default=0)
    shorts = lane_short(lanes)
    sib = [] if opts.no_siblings else pick_siblings(lanes, issue_lane, opts.siblings)
    dropped = len(lanes) - 1 - len(sib)
    if dropped and not opts.no_siblings and opts.siblings is None:
        sys.stderr.write("drawing {} of {} sibling lanes (closest to the issue lane first); --siblings REGEX picks others\n".format(
            len(sib), len(lanes) - 1))
    life = lane_lifecycle(series, [issue_lane] + sib, gaps, x0, x1)
    keytext = {ln: shorts[ln] + (" ({})".format(lifecycle_text(*life[ln])) if ln in life else "")
               for ln in [issue_lane] + sib}
    # lane key, wrapped onto more rows when it doesn't fit
    key, lx, ky = [], LEFT, 66
    for ln in [issue_lane] + sib:
        wdt = 40 + 7 * len(keytext[ln])
        if lx > LEFT and lx + wdt > W - RIGHT:
            lx, ky = LEFT, ky + 16
        key.append((ln, lx, ky))
        lx += wdt
    TOP = 78 + (ky - 66) + n_label_rows * LABEL_ROW
    main_gaps = [(a, b) for a, b in gaps.get(issue_lane, (0, []))[1] if b > x0 and a < x1]
    # legend lines, wrapped to the card width (long labels used to run off the right edge)
    chars = int((W - RIGHT - LEFT - 44) / 6.1)
    legend = []
    for g in sorted(groups, key=lambda g: g["lo"]["ts"]):
        letter, label = names[g["id"]]
        n_tests = len({m["test"] for m in g["members"]})
        lanes_moved = sorted({shorts[m["lane"]] for m in g["members"]
                              if m["lane"] in shorts and not m.get("different_move")})
        other = {m["lane"] for m in g["members"] if m.get("different_move")} - {
            m["lane"] for m in g["members"] if not m.get("different_move")}
        hs = g.get("harness") or []
        strong = [h for h in hs if h.get("strong")]
        note = ""
        if strong:
            note = "HARNESS CHANGE: " + ", ".join("{} {} → {}".format(h["field"], h["from"], h["to"]) for h in strong) + \
                " (not a runtime commit) · "
        elif any(h.get("tests_consistent") for h in hs):
            note = "harness also changed: " + ", ".join("{} {} → {}".format(h["field"], h["from"], h["to"])
                                                         for h in hs if h.get("tests_consistent")) + \
                " (confounder) · "
        line = "{}{}builds {} → {} · commits {}..{} · {} test(s) on {}{}".format(
            (label + " · ") if label else "", note, g["lo"]["build"], g["hi"]["build"], g["lo"]["commit"],
            g["hi"]["commit"], n_tests, ", ".join(lanes_moved),
            " (+{} lane{} with a different move)".format(len(other), "s" if len(other) > 1 else "") if other else "")
        q = queue_note(g, shorts)
        if q:
            line += " · " + q
        legend.append((g, letter, wrap(line, chars)))
    notes = []
    if any(g.get("after_compare") for g in groups):
        notes += wrap("* after the issue's compare commit: a later step the autofiler grouped into this issue "
                      "(dashed band outline)", chars + 4)
    if cropped:
        notes += wrap("The axis starts {}: the {:.0f}-day {} outage before the first step ({} to {}) is cropped, with "
                      "anything left of it (--from to show it).".format(
                          x0.strftime("%b %d %H:%M"), (cropped[1] - cropped[0]).total_seconds() / 86400,
                          shorts[issue_lane], cropped[0].strftime("%b %d"), cropped[1].strftime("%b %d")), chars + 4)
    for ln, (starts, stops) in sorted(life.items(), key=lambda kv: kv[0] != issue_lane):
        what = []
        if starts:
            what.append("starts {} (a new lane or queue: no level before it)".format(starts.strftime("%b %d %H:%M")))
        if stops:
            what.append("stops after {} (no builds since: its line ends there, not a return to baseline)".format(
                stops.strftime("%b %d %H:%M")))
        notes += wrap("Lane {} {}.".format(shorts[ln], " and ".join(what)), chars + 4)
    if main_gaps:
        notes += wrap("Gray: no {} build for longer than {:.0f} h (lab outage); lines break there instead of "
                      "ramping across it.".format(shorts[issue_lane], gaps[issue_lane][0]), chars + 4)
    trans = {}
    for g in groups_all:
        for m in g["members"]:
            tr = m.get("transient")
            if tr and m["lane"] == issue_lane and tr.get("ts"):
                trans.setdefault(m["test"], []).append((tr["ts"], tr["next_ts"], tr["pct"]))
    extras = {t: extra_steps(series.get((issue_lane, t)) or [], groups, x0, x1, transients=trans.get(t, ()))
              for t in tests}
    if any(extras.values()):
        notes += wrap("▼ smaller steps of that test outside the colored bands (below lab-steps.py's thresholds, "
                      "or in steps not drawn), with their size.", chars + 4)
    pg = probe_step(groups, data, issue_lane, getattr(opts, "probe_step", None)) if probes else None
    drawn_lanes = [issue_lane] + sib
    missing = {}  # reason -> [(probe, lane short, test)]
    if probes:
        notes += wrap("Probes (right slot, same scale as the row): " + ", ".join(
            "{} {}".format(PROBE_GLYPHS[probe_style(k)], n)
            for k, (n, _) in enumerate(probes)) + "; colored by lane. Dashed: each lane's level before step {} "
            "(the probed step); a variant on that line undoes the step. Probe builds carry their base commit's "
            "time, so they're drawn here, not on the time axis.".format(names[pg["id"]][0]), chars + 4)
        helix = getattr(opts, "probe_helix", None) or {}
        for t in tests:
            for ln in drawn_lanes:
                if not series.get((ln, t)):
                    continue
                for name, _ in probes:
                    if (name, ln, t) in pv:
                        continue
                    part = next((pparts[(o, ln, t)] for o, _ in probes if (o, ln, t) in pparts), None)
                    if part is None:  # the main series' partition for this test nearest the probed step
                        near = (getattr(opts, "parts", {}) or {}).get((ln, t)) or []
                        hi_t = parse_ts(pg["hi"]["ts"])
                        part = min(near, key=lambda tp: abs((tp[0] - hi_t).total_seconds()))[1] if near else None
                    missing.setdefault(missing_reason(helix.get(name), ln, part), []).append((name, shorts[ln], t))
        for reason, who in sorted(missing.items()):
            sample = ", ".join(sorted({"{} {}".format(p, l) for p, l, _ in who}))
            notes += wrap("✕ grey: {} ({}; {} test(s)): missing, not 'no change'.".format(reason, sample, len(who)),
                          chars + 4)
    rec = []
    if probes and getattr(opts, "recovery", False):
        if len(probes) < 2:
            sys.exit("--recovery needs two --probe entries: the control first, then the variant")
        all_lanes = sorted({ln for ln, _ in series})
        bdn = {resolve_lane_key(k, all_lanes, issue_lane): v for k, v in (getattr(opts, "bdn", None) or {}).items()}
        bdn_probe = {resolve_lane_key(k, all_lanes, issue_lane): v
                     for k, v in (getattr(opts, "bdn_probe", None) or {}).items()}
        rec_lanes = list(drawn_lanes)
        sources = [("", list((data.get("filed_tests") or {}).keys()) or tests, issue_lane)]
        for tag, names_, ln in getattr(opts, "recovery_extra", None) or []:
            if ln and ln not in rec_lanes:
                rec_lanes.append(ln)  # the extra issue's own lane, even if not drawn above
            sources.append((tag, names_, ln or issue_lane))
        seen = set()
        for tag, names_, own in sources:
            rows = [r for r in recovery_rows([t for t in names_ if (tag, t) not in seen], rec_lanes, series, pg, pv,
                                             probes, bdn, bdn_probe)]
            rows.sort(key=lambda r: r[1].get(own, r[1][next(iter(r[1]))])[0])
            for t, sh in rows:
                seen.add((tag, t))
                rec.append((tag, t, sh))
        rec_colors = {}
        for ln in rec_lanes:
            if ln == issue_lane:
                rec_colors[ln] = INK
            elif ln in sib:
                rec_colors[ln] = SIBLING_COLORS[sib.index(ln) % len(SIBLING_COLORS)]
            else:
                rec_colors[ln] = PALETTE[(len(rec_colors) + 4) % len(PALETTE)]
    REC_ROW = 15
    rec_h = (92 + REC_ROW * len(rec)) if rec else 0
    legend_rows = sum(len(x[2]) for x in legend) + len(notes)
    H = TOP + len(tests) * (ROW_H + ROW_GAP) + rec_h + 46 + 16 * legend_rows + 4 * len(legend) + 18
    svg = Svg(W, H)
    issue = data.get("issue") or {}
    title = "Lab steps" + (" for dotnet/perf-autofiling-issues#{}".format(issue["number"]) if issue.get("number") else "")
    svg.text(LEFT, 28, title, 18, weight="bold")
    sub = "Normalized time per op (1.0 = level before the first step drawn). Solid: {} lane".format(shorts[issue_lane])
    if sib:
        sub += "; faint: {} sibling lane{}, each normalized to its own level".format(len(sib), "s" if len(sib) > 1 else "")
    svg.text(LEFT, 50, sub + ". Lower is faster.", 12, MUTED)
    for ln, lx, ky in key:
        c = INK if ln == issue_lane else SIBLING_COLORS[sib.index(ln) % len(SIBLING_COLORS)]
        svg.add('<line x1="{}" y1="{}" x2="{}" y2="{}" stroke="{}" stroke-width="{}" stroke-opacity="{}"/>'.format(
            lx, ky, lx + 18, ky, c, 2 if ln == issue_lane else 1.4, 1 if ln == issue_lane else 0.7))
        svg.text(lx + 23, ky + 4, keytext[ln], 11, MUTED)

    plot_top, plot_bot = TOP, TOP + len(tests) * (ROW_H + ROW_GAP) - ROW_GAP
    # outages on the issue lane (behind everything)
    for a, b in main_gaps:
        xa, xb = max(X(a), LEFT), min(X(b), PR)
        svg.add('<rect x="{:.1f}" y="{}" width="{:.1f}" height="{}" fill="{}" fill-opacity="0.55"/>'.format(
            xa, plot_top, xb - xa, plot_bot - plot_top, GRID))
        if xb - xa > 50:
            svg.text((xa + xb) / 2, plot_bot - 4, "no builds", 10, MUTED, "middle", italic=True)
    # bands; labels above the plot, staggered so they don't collide
    for g in groups:
        a, b = X(parse_ts(g["lo"]["ts"])), X(parse_ts(g["hi"]["ts"]))
        if b - a < 4:
            a, b = (a + b) / 2 - 2, (a + b) / 2 + 2
        after = bool(g.get("after_compare"))
        svg.add('<rect x="{:.1f}" y="{}" width="{:.1f}" height="{}" fill="{}" fill-opacity="0.28" stroke="{}" '
                'stroke-opacity="0.9"{}/>'.format(a, plot_top - 6, b - a, plot_bot - plot_top + 6, color[g["id"]],
                                                    color[g["id"]], ' stroke-dasharray="4,3"' if after else ""))
    for x, text, anchor, row in placed:
        y = plot_top - 10 - row * LABEL_ROW
        bold = not text.startswith("issue ")
        svg.text(x, y, text, 12 if bold else 11, INK if bold else MUTED, anchor, "bold" if bold else "normal", halo=True)
    # baseline / compare lines
    for key in ("baseline_ts", "compare_ts"):
        if data.get(key):
            x = X(parse_ts(data[key]))
            if LEFT <= x <= PR:
                svg.add('<line x1="{x:.1f}" y1="{t}" x2="{x:.1f}" y2="{b}" stroke="{c}" stroke-width="1.5" '
                        'stroke-dasharray="6,4"/>'.format(x=x, t=plot_top - 6, b=plot_bot, c=INK))
    # x axis: day gridlines and labels (behind the series)
    day = datetime.datetime(x0.year, x0.month, x0.day) + datetime.timedelta(days=1)
    step_days = max(1, int(math.ceil((x1 - x0).days / 14.0)))
    while day < x1:
        x = X(day)
        svg.add('<line x1="{x:.1f}" y1="{t}" x2="{x:.1f}" y2="{b}" stroke="{c}" stroke-width="0.6"/>'.format(
            x=x, t=plot_top, b=plot_bot, c=GRID))
        svg.text(x, plot_bot + 16, day.strftime("%b %d"), 10, MUTED, "middle")
        day += datetime.timedelta(days=step_days)
    if probes:
        sx0 = PR + 14
        svg.text((sx0 + W - RIGHT) / 2, plot_top - 10, "probes (step {})".format(names[pg["id"]][0]), 11, INK,
                 "middle", "bold", halo=True)
        for k, (name, _) in enumerate(probes):
            svg.text(sx0 + 24 + SLOT_PER_PROBE * k, plot_bot + 16, name[:9], 10, MUTED, "middle")
    # rows
    for r, test in enumerate(tests):
        top = TOP + r * (ROW_H + ROW_GAP)
        bot = top + ROW_H
        drawn = []
        for ln in [issue_lane] + sib:
            pts = series.get((ln, test))
            if not pts:
                continue
            base = baseline_level(pts, lo)
            norm = [(t, v / base) for t, v in pts if x0 <= t <= x1]
            if norm:
                drawn.append((ln, norm))
        if not drawn:
            continue
        vals = [v for ln, norm in drawn for _, v in norm if ln == issue_lane] or [v for _, n in drawn for _, v in n]
        allv = [v for _, n in drawn for _, v in n]
        bases = {ln: baseline_level(series[(ln, test)], lo) for ln, _ in drawn}
        pnorm = {(name, ln): pv[(name, ln, test)] / bases[ln] for name, _ in probes for ln in bases
                 if (name, ln, test) in pv}
        allv += list(pnorm.values())
        ylo = min(min(vals), 1.0)
        yhi = max(max(vals), 1.0)
        ylo, yhi = min(ylo, min(allv)), max(yhi, max(allv))
        ylo, yhi = max(ylo, 0.0), min(yhi, 3.0)
        pad = (yhi - ylo) * 0.1 or 0.05
        ylo, yhi = ylo - pad, yhi + pad

        def Y(v):
            v = min(max(v, ylo), yhi)
            return bot - ROW_H * (v - ylo) / (yhi - ylo)

        svg.add('<rect x="{}" y="{}" width="{}" height="{}" fill="none" stroke="{}"/>'.format(LEFT, top, plot_w, ROW_H, GRID))
        for tick in nice_ticks(ylo, yhi):
            y = Y(tick)
            svg.add('<line x1="{}" y1="{:.1f}" x2="{}" y2="{:.1f}" stroke="{}" stroke-width="{}"/>'.format(
                LEFT, y, PR, y, GRID if abs(tick - 1) > 1e-9 else MUTED, 1 if abs(tick - 1) > 1e-9 else 1.2))
            svg.text(LEFT - 6, y + 4, "{:.2f}".format(tick).rstrip("0").rstrip("."), 10, MUTED, "end")
        for ln, norm in drawn:
            main = ln == issue_lane
            c = INK if main else SIBLING_COLORS[sib.index(ln) % len(SIBLING_COLORS)]
            for run in split_at_gaps(norm, gaps.get(ln, (24.0, []))[0]):
                pts_s = " ".join("{:.1f},{:.1f}".format(X(t), Y(v)) for t, v in run)
                svg.add('<polyline points="{}" fill="none" stroke="{}" stroke-width="{}" stroke-opacity="{}"/>'.format(
                    pts_s, c, 1.8 if main else 1.1, 1 if main else 0.55))
            if main:
                for t, v in norm:
                    svg.add('<circle cx="{:.1f}" cy="{:.1f}" r="1.8" fill="{}"/>'.format(X(t), Y(v), INK))
        if probes:
            sx0 = PR + 14
            svg.add('<rect x="{}" y="{}" width="{}" height="{}" fill="none" stroke="{}"/>'.format(
                sx0, top, W - RIGHT - sx0, ROW_H, GRID))
            ga = X(parse_ts(pg["lo"]["ts"]))
            for ln, _ in drawn:
                c = INK if ln == issue_lane else SIBLING_COLORS[sib.index(ln) % len(SIBLING_COLORS)]
                pre, _post = step_levels(series[(ln, test)], pg)
                if pre:
                    yy = Y(pre / bases[ln])
                    svg.add('<line x1="{:.1f}" y1="{:.1f}" x2="{:.1f}" y2="{:.1f}" stroke="{}" stroke-width="1" '
                            'stroke-dasharray="5,3" stroke-opacity="{}"/>'.format(ga, yy, W - RIGHT, yy, c,
                                                                              0.9 if ln == issue_lane else 0.5))
            for k, (name, _) in enumerate(probes):
                px = sx0 + 24 + SLOT_PER_PROBE * k
                for li, (ln, _) in enumerate(drawn):
                    c = INK if ln == issue_lane else SIBLING_COLORS[sib.index(ln) % len(SIBLING_COLORS)]
                    off = (li - (len(drawn) - 1) / 2.0) * 8
                    if (name, ln) in pnorm:
                        probe_marker(svg, px + off, Y(pnorm[(name, ln)]), k, c)
                    else:
                        probe_marker(svg, px + off, bot - 8, k, c, missing=True)
        # smaller (or undrawn) steps of this test on the issue lane: a tick and its size at the top of the row
        for tp, tn, pct in extras.get(test, []):
            xm = (X(tp) + X(tn)) / 2
            svg.add('<path d="M{:.1f},{:.1f} l-4,-7 h8 z" fill="{}"/>'.format(xm, top + 9, MUTED))
            svg.text(xm, top + 30, "{:+.0f}%".format(pct), 10, MUTED, "middle", halo=True)
        moved = [(g, m) for g in groups for m in g["members"] if m["test"] == test and m["lane"] == issue_lane]
        tag = ", ".join("{} {:+.0f}%".format(names[g["id"]][0], m["pct"]) for g, m in moved)
        svg.text(LEFT + 6, top + 15, short_test(test, 95), 12, INK, weight="bold", halo=True)
        if tag:
            svg.text(PR - 6, top + 15, tag, 12, INK, "end", halo=True)
    if rec:
        rt = plot_bot + 44
        ax0, ax1 = LEFT + 430, W - RIGHT - 10
        lo_s, hi_s = -0.5, 1.5

        def SX(v):
            return ax0 + (ax1 - ax0) * (min(max(v, lo_s), hi_s) - lo_s) / (hi_s - lo_s)
        wl = sorted(shorts.get(ln, helix_lane(ln)) for ln in bdn if ln in bdn_probe)
        svg.text(LEFT, rt - 6, "Recovery of step {}: ({} − {}) / (pre − post); 1.0 = {} undoes the whole step{}".format(
            names[pg["id"]][0], probes[1][0], probes[0][0], probes[1][0],
            " (BDN workload: {})".format(", ".join(wl)) if wl else ""), 12, INK, weight="bold")
        kx = ax0
        for ln in rec_lanes:  # lane key for the panel
            label = shorts.get(ln) or helix_lane(ln)
            svg.add('<circle cx="{:.1f}" cy="{}" r="4" fill="{}"/>'.format(kx, rt + 2, rec_colors[ln]))
            svg.text(kx + 7, rt + 6, label, 10, MUTED)
            kx += 22 + 6 * len(label)
        rt += 12  # lane key line
        y_end = rt + 14 + REC_ROW * len(rec)
        for v in (-0.5, 0, 0.5, 1.0, 1.5):
            svg.add('<line x1="{:.1f}" y1="{}" x2="{:.1f}" y2="{}" stroke="{}" stroke-width="{}"{}/>'.format(
                SX(v), rt + 4, SX(v), y_end, MUTED if v == 1.0 else GRID, 1.2 if v == 1.0 else 0.6,
                ' stroke-dasharray="5,3"' if v == 1.0 else ""))
            svg.text(SX(v), y_end + 12, "{:g}".format(v), 10, MUTED, "middle")
        for n, (tag, t, shares) in enumerate(rec):
            yy = rt + 14 + REC_ROW * n
            svg.text(LEFT, yy + 4, ("[{}] ".format(tag) if tag else "") + short_test(t, 68 - (len(tag) + 3 if tag else 0)),
                     10, INK)
            for ln, (v, kind) in shares.items():
                c = rec_colors.get(ln, MUTED)
                svg.add('<circle cx="{:.1f}" cy="{}" r="{}" fill="{}" fill-opacity="{}"/>'.format(
                    SX(v), yy, 4 if ln == issue_lane else 3, c, 1 if ln == issue_lane else 0.7))
                if v < lo_s or v > hi_s:
                    svg.text(SX(v) + (6 if v > hi_s else -6), yy + 3, "{:.1f}".format(v), 9, MUTED,
                             "start" if v > hi_s else "end")
        plot_bot_legend = y_end + 10
    else:
        plot_bot_legend = plot_bot
    # legend table
    y = plot_bot_legend + 44
    svg.text(LEFT, y - 6, "Steps (band = last good .. first changed lab build)", 12, INK, weight="bold")
    for g, letter, lines in legend:
        y += 20
        svg.add('<rect x="{}" y="{}" width="14" height="14" fill="{}" fill-opacity="0.6" stroke="{}"/>'.format(
            LEFT, y - 11, color[g["id"]], color[g["id"]]))
        svg.text(LEFT + 22, y, letter + ("*" if g.get("after_compare") else ""), 11, INK, weight="bold")
        for n, line in enumerate(lines):
            if n:
                y += 16
            svg.text(LEFT + 44, y, line, 11, INK)
    for n, line in enumerate(notes):
        y += 20 if n == 0 else 16
        svg.text(LEFT + 22, y, line, 11, MUTED, italic=True)
    return svg.render(), W, H, tests, groups, names


def nice_ticks(lo, hi):
    rng = hi - lo
    raw = rng / 4
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 0.1
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    t = math.ceil(lo / step) * step
    out = []
    while t <= hi + 1e-12:
        out.append(round(t, 6))
        t += step
    if lo <= 1 <= hi and all(abs(x - 1) > step / 3 for x in out):
        out.append(1.0)
    return sorted(out)


# --- PNG conversion -----------------------------------------------------------------------------
def browsers():
    names = ["google-chrome", "chromium", "chromium-browser", "chrome", "msedge", "microsoft-edge"]
    found = [shutil.which(n) for n in names]
    mac = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
           "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
           "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    pf = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    win = [os.path.join(p, sub) for p in pf if p for sub in
           ("Google\\Chrome\\Application\\chrome.exe", "Microsoft\\Edge\\Application\\msedge.exe")]
    return [p for p in found + mac + win if p and os.path.isfile(p)]


def to_png(svg_path, png_path, w, h, how="auto"):
    """Convert with the first available converter; returns the converter name or None."""
    tries = []
    if how in ("auto", "cairosvg"):
        tries.append("cairosvg")
    if how in ("auto", "rsvg-convert") and shutil.which("rsvg-convert"):
        tries.append("rsvg-convert")
    if how in ("auto", "chrome"):
        tries += ["chrome:" + b for b in browsers()]
    if how in ("auto", "qlmanage") and sys.platform == "darwin" and shutil.which("qlmanage"):
        tries.append("qlmanage")
    for t in tries:
        try:
            if t == "cairosvg":
                import cairosvg  # noqa: F401  (optional)
                cairosvg.svg2png(url=svg_path, write_to=png_path, output_width=w * 2, output_height=h * 2)
            elif t == "rsvg-convert":
                subprocess.run(["rsvg-convert", "-z", "2", "-o", png_path, svg_path], check=True, capture_output=True)
            elif t.startswith("chrome:"):
                with tempfile.TemporaryDirectory() as prof:
                    subprocess.run([t[7:], "--headless=new", "--disable-gpu", "--hide-scrollbars",
                                    "--user-data-dir=" + prof, "--force-device-scale-factor=2",
                                    "--default-background-color=00000000",
                                    "--window-size={},{}".format(w, h), "--screenshot=" + os.path.abspath(png_path),
                                    "file://" + os.path.abspath(svg_path).replace("\\", "/")],
                                   check=True, capture_output=True, timeout=120)
            elif t == "qlmanage":
                with tempfile.TemporaryDirectory() as d:
                    subprocess.run(["qlmanage", "-t", "-s", str(w * 2), "-o", d, svg_path], check=True, capture_output=True)
                    shutil.move(os.path.join(d, os.path.basename(svg_path) + ".png"), png_path)
            if os.path.isfile(png_path) and os.path.getsize(png_path) > 0:
                return t.split(":")[0]
        except Exception:  # noqa: BLE001 (try the next converter)
            continue
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tsv", help="KQL 11 series (the same file lab-steps.py read)")
    ap.add_argument("steps_json", help="lab-steps.py --json output")
    ap.add_argument("--out", required=True, help="output path without extension (writes .svg, .png, .md)")
    ap.add_argument("--label", action="append",
                    help='step label, repeatable: "SEL=LETTER: text" (LETTER = 1-3 chars, no spaces, e.g. "7=D: #137575 '
                         '(high)"), "SEL=text" (keeps the automatic letter) or "LETTER@BUILD: text". SEL is a step id, '
                         'a build or a BUILD->BUILD bracket')
    ap.add_argument("--steps", help="comma-separated steps to draw: ids, builds, BUILD->BUILD brackets or LETTER@BUILD "
                    "(ids shift when the series changes; builds don't)")
    ap.add_argument("--tests", action="append", nargs="+", metavar="NAME_OR_REGEX",
                    help="representative tests, in order: --tests X1 X2 or --tests X1 --tests X2. Each is an exact test "
                         "name, a regex, or (when the regex matches nothing or doesn't compile) a plain substring, so "
                         "names with <>()[] can be pasted as they are")
    ap.add_argument("--tests-literal", action="store_true",
                    help="treat --tests/--recovery-tests values as plain substrings, never as regexes")
    ap.add_argument("--per-step", type=int, default=2, help="representative tests per step (default 2)")
    ap.add_argument("--max-rows", type=int, default=8)
    ap.add_argument("--from", dest="frm", help="start of the x axis: YYYY-MM-DD or YYYY-MM-DDTHH:MM")
    ap.add_argument("--to", help="end of the x axis: YYYY-MM-DD or YYYY-MM-DDTHH:MM")
    ap.add_argument("--no-siblings", action="store_true", help="don't draw sibling lanes")
    ap.add_argument("--siblings", metavar="REGEX",
                    help="sibling lanes to draw (regex on the lane label; default: up to 3, same arch first)")
    ap.add_argument("--png", default="auto", choices=["auto", "none", "cairosvg", "rsvg-convert", "chrome", "qlmanage"])
    ap.add_argument("--probe", action="append", metavar="NAME=BRANCH_PREFIX_OR_BUILDNAME",
                    help="a lab probe to draw in the probe slot (repeatable; first = control, second = variant)")
    ap.add_argument("--probe-series", metavar="TSV", help="probe rows (KQL 13: KQL 11 columns plus Branch)")
    ap.add_argument("--probe-step", help="the step the probes test: id, build, BUILD->BUILD or LETTER@BUILD "
                    "(default: the one with most filed movers)")
    ap.add_argument("--probe-helix", action="append", metavar="NAME=FILE",
                    help="lab-helix-jobs.py --json for that probe's build: explains missing partitions")
    ap.add_argument("--recovery", action="store_true", help="add a recovery panel: (variant - control) / (pre - post)")
    ap.add_argument("--recovery-tests", action="append", nargs="+", metavar="NAME_OR_REGEX",
                    help="more recovery rows: tests matching these names/regexes, matched like --tests (any lane)")
    ap.add_argument("--recovery-issue", action="append", metavar="JSON",
                    help="more recovery rows: a perf-issue-parse.py JSON (e.g. a trade-off sibling), tagged #N, with "
                         "its own lane added")
    ap.add_argument("--bdn", action="append", metavar="[LANE=]TSV",
                    help="bdn-overhead-check.py --tsv for the lab step, per lane (r2r=..., r2r_composite=...; "
                         "no LANE = the issue lane): recovery on workload values")
    ap.add_argument("--bdn-probe", action="append", metavar="[LANE=]TSV",
                    help="the same for the probe pair (--before variant --after control), per lane")
    a = ap.parse_args()
    a.tests = [rx for group in (a.tests or []) for rx in group]
    for v in (a.frm, a.to):
        if v:
            try:
                parse_ts(v)
            except ValueError as e:
                ap.error(str(e))
    series = load_series(a.tsv)
    with open(a.steps_json, encoding="utf-8") as f:
        data = json.load(f)
    a.probes = parse_probes(a.probe)
    if a.probes:
        if not a.probe_series:
            ap.error("--probe needs --probe-series (KQL 13 output)")
        rows = load_probe_rows(a.probe_series)
        a.probe_vals = probe_values(rows, a.probes)
        for name, spec in a.probes:
            if not any(k[0] == name for k in a.probe_vals[0]):
                sys.stderr.write("--probe {}={}: no rows match in {}\n".format(name, spec, a.probe_series))
        a.parts = {}
        for k, pts in _lab_steps().load(a.tsv).items():
            a.parts[k] = [(parse_ts(p["ts"]), p["part"]) for p in pts if p.get("part")]
        specs, a.probe_helix = a.probe_helix or [], {}
        for x in specs:
            name, eq, path = x.partition("=")
            if not eq:
                ap.error("--probe-helix {!r}: expected NAME=FILE".format(x))
            with open(path, encoding="utf-8") as f:
                a.probe_helix[name] = json.load(f)
    else:
        a.probe_helix = {}
    def lane_files(specs, flag):
        out = {}
        for x in specs or []:
            key, eq, path = x.partition("=")
            if eq and key and not os.path.exists(x) and "/" not in key and "\\" not in key:
                out[key] = _lab_steps().load_bdn(path)
            else:
                out[None] = _lab_steps().load_bdn(x)
        return out
    a.bdn = lane_files(a.bdn, "--bdn")
    a.bdn_probe = lane_files(a.bdn_probe, "--bdn-probe")
    a.recovery_extra = []
    lanes_all = sorted({ln for ln, _ in series})
    for path in a.recovery_issue or []:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        for i in (d if isinstance(d, list) else [d]):
            ln = (i.get("lane") or {})
            own = _lab_steps().issue_lane(lanes_all, ln.get("configs"), ln.get("arch"), ln.get("os_family"))
            a.recovery_extra.append(("#{}".format(i.get("number")), [b["name"] for b in i.get("benchmarks", [])], own))
    specs = [x for xs in (a.recovery_tests or []) for x in xs]
    if specs:
        names_all = sorted({t for _, t in series})
        extra = []
        for spec in specs:
            hit = match_tests(spec, names_all, a.tests_literal)
            if not hit:
                no_match("--recovery-tests", spec, names_all)
            extra += [t for t in hit if t not in extra]
        a.recovery_extra.append(("+", extra, None))
    svg, w, h, tests, groups, names = build_svg(series, data, a)
    out = os.path.abspath(a.out)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out + ".svg", "w", encoding="utf-8") as f:
        f.write(svg)
    print("wrote " + out + ".svg ({} rows, {} steps)".format(len(tests), len(groups)), file=sys.stderr)
    image = out + ".svg"
    if a.png != "none":
        how = to_png(out + ".svg", out + ".png", w, h, a.png)
        if how:
            image = out + ".png"
            print("wrote {}.png (via {})".format(out, how), file=sys.stderr)
        else:
            print("no SVG->PNG converter found (cairosvg, rsvg-convert, Chrome/Edge, qlmanage); post the SVG, "
                  "or open it in a browser and save a screenshot", file=sys.stderr)
    issue = (data.get("issue") or {}).get("number")
    md = ("![Lab steps{}]({})\n\n*Bands: lab-build brackets of each step (last good .. first changed build); "
          "lines: time per op normalized to the level before the first step; solid = the issue's lane.*\n").format(
              " for #{}".format(issue) if issue else "", os.path.basename(image))
    with open(out + ".md", "w", encoding="utf-8") as f:
        f.write(md)
    sys.stdout.write(md)
    sys.stdout.write("\n<!-- To post: drag {img} into the comment box, or (needs push access; uploads the image):\n"
                     "     gh issue comment {n} --repo dotnet/perf-autofiling-issues --body-file {md} --attach {img}\n"
                     "     Run gh from {d} so the relative image path in the Markdown resolves. -->\n".format(
                         img=os.path.basename(image), n=issue or "N", md=os.path.basename(out + ".md"),
                         d=os.path.dirname(out)))
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
