#!/usr/bin/env python3
"""Static layout of wasm modules, one row per module: initial __stack_pointer, data segments, globals, table, memory.

For the "did the runtime's static layout shift?" question (wasm profile, data-segment hypothesis): a native change
that resizes dotnet.native.wasm's data moves every static after it and can move the initial __stack_pointer, and
with it the alignment of every shadow-stack frame. Compare that across many lab builds without building anything:

  lab-payload.py b1=20261123.2 b2=20261123.6 b3=20261128.4 --include 'native/dotnet\\.native\\.wasm$' --out sp/
  wasm-layout.py sp/*                 # a payload dir finds native/dotnet.native.wasm in it; files work too
  wasm-layout.py sp/* --segments      # every data segment's offset and size
  wasm-layout.py sp/* --json

(lab-payload still streams each build's whole artifact once, but keeps only the 4.5 MB runtime.)

Correlate the layout with a lane's level across the same builds (directories named by lab build, as lab-payload
names them), from a KQL 11 series TSV:
  wasm-layout.py sp/* --correlate series.tsv --lane interp [--slow-pct 5]
Each build's level is the geomean over the lane's tests of value / the test's median over these builds; a build is
slow when its level is more than --slow-pct above the median level. It then reports, for the exact initial
__stack_pointer and for its residue mod 16 and mod 64, which values hold the slow builds, and says when one value
holds every slow build and no normal one (#83858: SP 3277104 in all 6 slow interpreter builds and in none of 12 normal
ones, while mod 64 was 48 for slow and normal builds alike). --lane is interp, r2r or r2r_composite (by R2RType), or
a regex on the Lane column.

__stack_pointer is the module's first defined mutable i32 global, which is where emscripten puts it (named in the
name section when there is one). Its value is the top of the stack region (the stack grows down), so its residue
mod 16/64 is the alignment every frame starts from. Python 3.7+, stdlib only.
"""
import argparse
import collections
import csv
import glob
import json
import math
import os
import re
import statistics
import sys

I32 = 0x7F


def uleb(buf, i):
    out, shift = 0, 0
    while True:
        b = buf[i]
        i += 1
        out |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return out, i


def sleb(buf, i):
    out, shift = 0, 0
    while True:
        b = buf[i]
        i += 1
        out |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            if b & 0x40:
                out -= 1 << shift
            return out, i


def limits(buf, k):
    flag = buf[k]
    lo, k = uleb(buf, k + 1)
    hi = None
    if flag & 1:
        hi, k = uleb(buf, k)
    return (lo, hi), k


def const_expr(buf, k):
    """(value or None, end) of an init expression; only i32.const / i64.const / global.get are evaluated."""
    op = buf[k]
    val = None
    if op in (0x41, 0x42):  # i32.const / i64.const
        val, k = sleb(buf, k + 1)
    elif op == 0x23:  # global.get
        g, k = uleb(buf, k + 1)
        val = ("global", g)
    else:
        k += 1
    while buf[k] != 0x0B:  # skip to `end` (extended const expressions)
        k += 1
    return val, k + 1


def layout(path):
    with open(path, "rb") as f:
        buf = f.read()
    if buf[:4] != b"\0asm":
        raise ValueError(path + ": not a wasm module")
    out = {"file": path, "size": len(buf), "imported_globals": 0, "globals": [], "tables": [], "memory": None,
           "segments": [], "global_names": {}}
    i = 8
    while i < len(buf):
        sid = buf[i]
        size, j = uleb(buf, i + 1)
        body, k = buf[j:j + size], 0
        if sid == 2:  # imports
            n, k = uleb(body, 0)
            for _ in range(n):
                for _ in range(2):
                    ln, k = uleb(body, k)
                    k += ln
                kind = body[k]
                k += 1
                if kind == 0:
                    _, k = uleb(body, k)
                elif kind == 1:
                    lim, k = limits(body, k + 1)
                    out["tables"].append({"imported": True, "min": lim[0], "max": lim[1]})
                elif kind == 2:
                    lim, k = limits(body, k)
                    out["memory"] = {"imported": True, "min_pages": lim[0], "max_pages": lim[1]}
                elif kind == 3:
                    k += 2
                    out["imported_globals"] += 1
                elif kind == 4:
                    _, k = uleb(body, k + 1)
        elif sid == 4:  # tables
            n, k = uleb(body, 0)
            for _ in range(n):
                lim, k = limits(body, k + 1)
                out["tables"].append({"imported": False, "min": lim[0], "max": lim[1]})
        elif sid == 5:  # memory
            n, k = uleb(body, 0)
            if n:
                lim, k = limits(body, k)
                out["memory"] = {"imported": False, "min_pages": lim[0], "max_pages": lim[1]}
        elif sid == 6:  # globals
            n, k = uleb(body, 0)
            for _ in range(n):
                vt, mut = body[k], body[k + 1]
                val, k = const_expr(body, k + 2)
                out["globals"].append({"type": vt, "mutable": bool(mut), "init": val})
        elif sid == 11:  # data
            n, k = uleb(body, 0)
            for _ in range(n):
                flag, k = uleb(body, k)
                off = None
                if flag == 2:
                    _, k = uleb(body, k)
                if flag in (0, 2):
                    off, k = const_expr(body, k)
                ln, k = uleb(body, k)
                out["segments"].append({"offset": off if isinstance(off, int) else None,
                                        "passive": flag == 1, "size": ln})
                k += ln
        elif sid == 0:
            nl, k = uleb(body, 0)
            if body[k:k + nl] == b"name":
                k += nl
                while k < len(body):
                    sub = body[k]
                    ssize, k = uleb(body, k + 1)
                    end = k + ssize
                    if sub == 7:  # global names
                        cnt, p = uleb(body, k)
                        for _ in range(cnt):
                            idx, p = uleb(body, p)
                            ln, p = uleb(body, p)
                            out["global_names"][idx] = body[p:p + ln].decode("utf-8", "replace")
                            p += ln
                    k = end
        i = j + size
    return summarize(out)


def summarize(m):
    base = m["imported_globals"]
    cands = [(base + idx, g) for idx, g in enumerate(m["globals"])
             if g["mutable"] and g["type"] == I32 and isinstance(g["init"], int)]
    named = [(gi, g) for gi, g in cands if m["global_names"].get(gi) == "__stack_pointer"]
    pick = (named or cands or [None])[0]
    sp = {"index": pick[0], "value": pick[1]["init"], "named": bool(named)} if pick else None
    act = [s for s in m["segments"] if s["offset"] is not None]
    data_end = max((s["offset"] + s["size"] for s in act), default=None)
    table = m["tables"][0] if m["tables"] else None
    return {
        "file": m["file"], "size": m["size"],
        "stack_pointer": sp["value"] if sp else None,
        "sp_mod16": sp["value"] % 16 if sp else None, "sp_mod64": sp["value"] % 64 if sp else None,
        "sp_global": sp["index"] if sp else None, "sp_named": sp["named"] if sp else False,
        "globals": base + len(m["globals"]), "imported_globals": base,
        "segments": len(m["segments"]), "data_bytes": sum(s["size"] for s in m["segments"]),
        "data_start": min((s["offset"] for s in act), default=None), "data_end": data_end,
        "table_min": table["min"] if table else None, "table_max": table["max"] if table else None,
        "memory_pages": (m["memory"] or {}).get("min_pages"),
        "segment_list": m["segments"],
    }


def resolve(arg):
    """A wasm file, or a (payload) directory holding one dotnet.native.wasm (else one *.wasm) somewhere below."""
    if os.path.isdir(arg):
        hits = sorted(glob.glob(os.path.join(arg, "**", "dotnet.native.wasm"), recursive=True))
        hits = hits or sorted(glob.glob(os.path.join(arg, "**", "*.wasm"), recursive=True))
        if len(hits) != 1:
            raise ValueError("{}: {} candidate modules; pass the file".format(arg, len(hits) or "no"))
        return hits[0]
    return arg


def label(arg, path):
    return os.path.basename(os.path.normpath(arg)) if os.path.isdir(arg) else path


def fmt_delta(cur, prev):
    if cur is None or prev is None or cur == prev:
        return ""
    return " ({:+d})".format(cur - prev)


def table(rows):
    cols = ["module", "__stack_pointer", "mod16", "mod64", "data_bytes", "data_end", "segs", "globals", "table"]
    lines, prev = [cols], None
    for r in rows:
        p = prev or {}
        lines.append([
            r["label"],
            "{}{}".format(r["stack_pointer"], fmt_delta(r["stack_pointer"], p.get("stack_pointer"))),
            str(r["sp_mod16"]), str(r["sp_mod64"]),
            "{}{}".format(r["data_bytes"], fmt_delta(r["data_bytes"], p.get("data_bytes"))),
            "{}{}".format(r["data_end"], fmt_delta(r["data_end"], p.get("data_end"))),
            str(r["segments"]), str(r["globals"]),
            "{}{}".format(r["table_min"], fmt_delta(r["table_min"], p.get("table_min"))),
        ])
        prev = r
    w = [max(len(x[i]) for x in lines) for i in range(len(cols))]
    return "\n".join("  ".join(c.ljust(w[i]) if i == 0 else c.rjust(w[i]) for i, c in enumerate(x)) for x in lines)


def natural(s):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", s)]


def lane_matches(lane, want):
    low = lane.lower()
    if want in ("interp", "r2r", "r2r_composite"):
        m = re.search(r"r2rtype=([\w-]+)", low)
        return (m is None) if want == "interp" else (m is not None and m.group(1) == want)
    return re.search(want, lane, re.I) is not None


def lane_levels(series, want, builds):
    """{build: level}: geomean over the lane's tests of V / the test's median over `builds`."""
    vals = collections.defaultdict(dict)
    lanes = set()
    with open(series, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            if r.get("BuildName") not in builds or not lane_matches(r.get("Lane", ""), want):
                continue
            try:
                v = float(r["V"])
            except (KeyError, TypeError, ValueError):
                continue
            if v > 0 and math.isfinite(v):
                lanes.add(r["Lane"])
                vals[r["TestName"]][r["BuildName"]] = v
    if len(lanes) > 1:
        sys.exit("--lane {!r} matches {} lanes: {}; use a regex that picks one".format(want, len(lanes),
                                                                                       "; ".join(sorted(lanes))))
    logs = collections.defaultdict(list)
    for per in vals.values():
        if len(per) < 3:
            continue
        med = statistics.median(per.values())
        for b, v in per.items():
            logs[b].append(math.log(v / med))
    return {b: math.exp(sum(x) / len(x)) for b, x in logs.items() if x}, (lanes.pop() if lanes else None), len(vals)


def correlate(rows, levels, slow_pct):
    """Per build (level, slow) and, per layout key, {value: [builds]} plus the key values that separate."""
    have = [r for r in rows if r["label"] in levels and r["stack_pointer"] is not None]
    if len(have) < 3:
        sys.exit("--correlate: only {} of the modules' labels are builds in the series; name the module directories "
                 "by lab build (lab-payload.py does)".format(len(have)))
    med = statistics.median(levels[r["label"]] for r in have)
    slow = {r["label"] for r in have if levels[r["label"]] > med * (1 + slow_pct / 100)}
    keys = {"exact": lambda r: r["stack_pointer"], "mod64": lambda r: r["sp_mod64"], "mod16": lambda r: r["sp_mod16"]}
    out = {}
    for name, f in keys.items():
        groups = collections.defaultdict(list)
        for r in have:
            groups[f(r)].append(r["label"])
        sep = [v for v, bs in groups.items() if slow and set(bs) == slow]
        out[name] = {"groups": {str(v): sorted(bs, key=natural) for v, bs in groups.items()},
                     "separates": [str(v) for v in sep]}
    return have, med, slow, out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("modules", nargs="+", help="wasm files or payload directories, in build order")
    ap.add_argument("--segments", action="store_true", help="also list every data segment (offset, size)")
    ap.add_argument("--correlate", metavar="SERIES_TSV", help="KQL 11 series: correlate the layout with a lane's level")
    ap.add_argument("--lane", default="interp", help="with --correlate: interp, r2r, r2r_composite or a Lane regex")
    ap.add_argument("--slow-pct", type=float, default=5.0,
                    help="with --correlate: a build is slow when its level is this %% above the median (default 5)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rows = []
    for arg in a.modules:
        path = resolve(arg)
        r = layout(path)
        r["label"] = label(arg, path)
        rows.append(r)
    if a.correlate:
        levels, lane, n_tests = lane_levels(a.correlate, a.lane, {r["label"] for r in rows})
        if not levels:
            sys.exit("--correlate: no {} rows for these builds in {}".format(a.lane, a.correlate))
        have, med, slow, keys = correlate(rows, levels, a.slow_pct)
        if a.json:
            json.dump({"lane": lane, "tests": n_tests, "median_level": med, "slow": sorted(slow, key=natural),
                       "builds": [{"build": r["label"], "level": levels[r["label"]], "stack_pointer": r["stack_pointer"],
                                   "sp_mod64": r["sp_mod64"]} for r in have], "keys": keys}, sys.stdout, indent=1)
            sys.stdout.write("\n")
            return 0
        print("lane {} ({} tests): level per build = geomean of value / the test's median; slow = more than {:g}% "
              "above the median level".format(lane, n_tests, a.slow_pct))
        print("{:14} {:>8}  {:>15} {:>5} {:>5}".format("build", "level", "__stack_pointer", "mod16", "mod64"))
        for r in sorted(have, key=lambda r: natural(r["label"])):
            lv = levels[r["label"]]
            print("{:14} {:8.4f}  {:>15} {:>5} {:>5}{}".format(r["label"], lv / med, r["stack_pointer"], r["sp_mod16"],
                                                              r["sp_mod64"], "  SLOW" if r["label"] in slow else ""))
        print("\n{} slow of {} builds".format(len(slow), len(have)))
        for name, k in keys.items():
            for v, bs in sorted(k["groups"].items(), key=lambda kv: -sum(b in slow for b in kv[1])):
                ns = sum(b in slow for b in bs)
                if ns:
                    print("  {:5} {:>9}: {}/{} slow builds, {}/{} normal".format(
                        name, v, ns, len(slow), len(bs) - ns, len(have) - len(slow)))
        sep = [(n, v) for n, k in keys.items() for v in k["separates"]]
        if sep:
            print("\nSeparates slow from normal: " + "; ".join("{} = {}".format(n, v) for n, v in sep) +
                  ". A layout correlation, not proof: confirm with a probe that changes only the layout.")
        elif slow:
            print("\nNo single __stack_pointer value (exact, mod 16 or mod 64) holds exactly the slow builds.")
        return 0
    if a.json:
        json.dump(rows, sys.stdout, indent=1)
        sys.stdout.write("\n")
        return 0
    print(table(rows))
    if any(r["stack_pointer"] is None for r in rows):
        print("note: no mutable i32 global with a constant init (not an emscripten module?)", file=sys.stderr)
    elif not all(r["sp_named"] for r in rows):
        print("(__stack_pointer = the first defined mutable i32 global; these modules don't name their globals)")
    if a.segments:
        for r in rows:
            print("\n" + r["label"])
            for n, s in enumerate(r["segment_list"]):
                where = "passive" if s["passive"] else s["offset"]
                print("  seg {:3}  offset {:>10}  size {:>9}".format(n, where, s["size"]))
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
