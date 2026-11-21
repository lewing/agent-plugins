#!/usr/bin/env python3
"""Parse dotnet/perf-autofiling-issues issues into structured JSON.

Reads the issue body AND every comment (the autofiler appends more
regressions as comments), and extracts:
  - the <!-- DATA: {...} --> block (RunType, Configs, RegressionDate)
  - Run Information (baseline/compare SHAs, queue) per section
  - every benchmark row (name, counter, baseline, test, ratio; times normalised to ns)
  - the KQL behind the "ADX - Test Multi Config Graph" link (gzip+base64)

It also derives the **lane** (arch, OS family, the exact RunConfigurations set, and a profile:
coreclr / coreclr-wasm / mono-wasm / mono) and a ready-to-paste KQL filter for it (`lane.kql`),
which the templates in references/kql-templates.md use as <LANE FILTER>.

It also summarises the *shape* of the regression: median absolute delta and
median ratio per baseline-size band. A delta that is roughly constant across
bands (ratio shrinking as benchmarks get bigger) points at a per-invocation
constant (harness/overhead/call cost), not a proportional slowdown.

Usage:
  perf-issue-parse.py 82841                     # fetch with gh, print JSON
  perf-issue-parse.py 82840 82841 --summary     # human-readable summary
  perf-issue-parse.py --file issue.json         # from: gh issue view N --json number,title,url,body,comments
  perf-issue-parse.py 82841 --adx               # include decoded KQL for every benchmark
  perf-issue-parse.py 78368 --lane-kql          # just the KQL lane filter
"""
import argparse
import base64
import gzip
import html
import json
import re
import statistics
import subprocess
import sys
import urllib.parse

REPO = "dotnet/perf-autofiling-issues"
UNIT_NS = {"ns": 1.0, "μs": 1e3, "us": 1e3, "ms": 1e6, "s": 1e9, "sec": 1e9, "secs": 1e9}
SIZE_BANDS = [(0, 2), (2, 5), (5, 10), (10, 20), (20, 50), (50, 100), (100, 300),
              (300, 1000), (1000, 10000), (10000, 100000), (100000, float("inf"))]

DATA_RE = re.compile(r"<!--\s*DATA:\s*(\{.*?\})\s*-->", re.S)
RUNINFO_RE = re.compile(r"^(Architecture|OS|Queue|Baseline|Compare|Configs)\s*\|\s*(.+?)\s*$", re.M)
SHA_RE = re.compile(r"\b([0-9a-f]{40})\b")
SECTION_RE = re.compile(r"^### (Regressions|Improvements) in (.+?)\s*$", re.M)
# Two row formats: newer HTML anchors ("<a href=URL>Full.Name — Counter</a>") and older
# markdown links ("[Method - Counter](<URL>)", full name only in the URL).
ROW_RE = re.compile(
    r'^\|<ul><li>(?:<a href="(?P<url>[^"]+)">(?P<name>.+?) — (?P<counter>[^<]+)</a>'
    r'|\[(?P<short>.+?) - (?P<counter2>[^\]]+)\]\(<(?P<url2>[^>]+)>\))(?P<rest>.*)$', re.M)
URL_NAME_RE = re.compile(r"/([^/]+?)\.html(?:\?|$)")
ADX_RE = re.compile(r"\[ADX[^\]]*\]\(<?https://dataexplorer\.azure\.com/[^>)]*?query=([A-Za-z0-9%+/=_-]+)")
VALUE_RE = re.compile(r"^\s*([\d.,]+)\s*(\S+)\s*$")


OS_FAMILY = {"macos": "mac", "osx": "mac", "mac": "mac"}


def lane_of(data):
    """Lane from the DATA block: what the lab ran, and a KQL filter selecting exactly those runs.

    The issue's Queue ('ViperWindows') and Os ('Windows1022631') don't equal RunQueue/OsName, so match
    BuildArchitecture + the OsName family + the exact RunConfigurations bag (same key count, values
    compared case-insensitively: the bag says 'Tiered', the issue 'tiered'). The exact key count matters:
    an ExperimentName (e.g. runtimeasync) or R2RType lane shares the queue and arch with plain tiered.
    """
    rt = (data or {}).get("RunType") or {}
    configs = {}
    for c in rt.get("Configs") or []:
        k, _, v = c.partition(":")
        configs[k.strip()] = v.strip()
    arch = rt.get("Arch")
    m = re.match(r"[A-Za-z]+", rt.get("Os") or "")
    osfam = OS_FAMILY.get(m.group(0).lower(), m.group(0).lower()) if m else None
    cm = configs.get("CompilationMode", "").lower()
    runtime = configs.get("RuntimeType", "").lower()
    if cm == "wasm":
        profile = "coreclr-wasm" if runtime == "coreclr" else "mono-wasm"
    elif rt.get("Mono") or runtime == "mono":
        profile = "mono"
    elif rt.get("Wasm"):
        profile = "mono-wasm"
    else:
        profile = "coreclr"
    where = []
    if arch:
        where.append(f"BuildArchitecture =~ '{arch}'")
    if osfam:
        where.append(f"OsName startswith '{osfam}'")
    kql = "| where " + " and ".join(where) + "\n" if where else ""
    if configs:
        conds = [f"array_length(bag_keys(RunConfigurations)) == {len(configs)}"]
        conds += [f"tolower(tostring(RunConfigurations['{k}'])) == '{v.lower()}'" for k, v in configs.items()]
        kql += "| where " + "\n    and ".join(conds)
    return {"profile": profile, "arch": arch, "os_family": osfam, "os": rt.get("Os"),
            "queue_label": rt.get("Queue"), "configs": configs, "kql": kql.rstrip()}


def fetch_issue(number):
    out = subprocess.run(
        ["gh", "issue", "view", str(number), "-R", REPO, "--json", "number,title,url,body,comments"],
        check=True, capture_output=True, encoding="utf-8", errors="replace").stdout
    return json.loads(out)


def to_ns(cell):
    m = VALUE_RE.match(cell)
    if not m or m.group(2) not in UNIT_NS:
        return None
    return float(m.group(1).replace(",", "")) * UNIT_NS[m.group(2)]


def decode_adx(fragment):
    q = urllib.parse.unquote(fragment)
    raw = gzip.decompress(base64.b64decode(q + "=" * (-len(q) % 4)))
    for enc in ("utf-8", "utf-16-le"):
        try:
            return raw.decode(enc).replace("\r\n", "\n")
        except UnicodeDecodeError:
            continue
    return None


def parse_run_info(text):
    info = {}
    for key, val in RUNINFO_RE.findall(text):
        if key in ("Baseline", "Compare"):
            m = SHA_RE.search(val)
            info[key.lower()] = m.group(1) if m else val
        elif key == "Configs":
            info["configs"] = [c.strip() for c in val.split(",")]
        else:
            info[key.lower()] = val
    return info


def parse_rows(text, run, source, want_adx):
    rows = []
    sections = [(m.start(), m.group(1), m.group(2)) for m in SECTION_RE.finditer(text)]
    for m in ROW_RE.finditer(text):
        owner = None
        for sec in sections:
            if sec[0] < m.start():
                owner = sec
        rest = m.group("rest")
        cells = [c.strip() for c in rest.split("</ul>", 1)[-1].split("|")]
        cells = [c for c in cells if c]
        base_ns = to_ns(cells[0]) if len(cells) > 0 else None
        test_ns = to_ns(cells[1]) if len(cells) > 1 else None
        ratio = None
        if len(cells) > 2:
            try:
                ratio = float(cells[2])
            except ValueError:
                pass
        url = m.group("url") or m.group("url2")
        name = m.group("name")
        if not name:
            u = URL_NAME_RE.search(url)
            name = urllib.parse.unquote(u.group(1)) if u else m.group("short")
        row = {
            "name": html.unescape(name).strip(),
            "class": html.unescape(owner[2]) if owner else None,
            "kind": "improvement" if owner and owner[1] == "Improvements" else "regression",
            "counter": (m.group("counter") or m.group("counter2")).strip(),
            "baseline_ns": base_ns,
            "test_ns": test_ns,
            "ratio": ratio,
            "delta_ns": round(test_ns - base_ns, 6) if base_ns is not None and test_ns is not None else None,
            "history_url": url,
            "baseline": run.get("baseline"),
            "compare": run.get("compare"),
            "source": source,
        }
        adx = ADX_RE.search(rest)
        if want_adx and adx:
            try:
                row["adx_kql"] = decode_adx(adx.group(1))
            except Exception as e:  # noqa: BLE001 - keep parsing other rows
                row["adx_error"] = str(e)
        rows.append(row)
    return rows


def parse_issue(issue, want_adx=False):
    docs = [("body", issue.get("body") or "")]
    for i, c in enumerate(issue.get("comments") or []):
        docs.append((f"comment[{i}]", c.get("body") or ""))
    data, runs, rows, first_adx = None, [], [], None
    for source, text in docs:
        if data is None:
            m = DATA_RE.search(text)
            if m:
                try:
                    data = json.loads(m.group(1))
                except json.JSONDecodeError:
                    data = {"raw": m.group(1)}
        if "### Run Information" not in text:
            continue
        run = parse_run_info(text)
        run["source"] = source
        runs.append(run)
        rows.extend(parse_rows(text, run, source, want_adx))
        if first_adx is None:
            a = ADX_RE.search(text)
            if a:
                try:
                    first_adx = decode_adx(a.group(1))
                except Exception:  # noqa: BLE001
                    pass
    ranges = sorted({(r.get("baseline"), r.get("compare")) for r in runs}, key=str)
    return {
        "number": issue.get("number"),
        "title": issue.get("title"),
        "url": issue.get("url"),
        "data": data,
        "regression_date": (data or {}).get("RegressionDate"),
        "configs": ((data or {}).get("RunType") or {}).get("Configs"),
        "lane": lane_of(data),
        "queue": runs[0].get("queue") if runs else None,
        "ranges": [{"baseline": b, "compare": c} for b, c in ranges],
        "benchmark_count": len(rows),
        "shape": shape(rows),
        "example_adx_kql": first_adx,
        "benchmarks": rows,
    }


def shape(rows):
    regs = [r for r in rows if r["kind"] == "regression" and r["delta_ns"] is not None and r["baseline_ns"]]
    bands = []
    for lo, hi in SIZE_BANDS:
        sel = [r for r in regs if lo <= r["baseline_ns"] < hi]
        if not sel:
            continue
        ratios = [r["ratio"] for r in sel if r["ratio"]]
        bands.append({
            "band_ns": f"{lo:g}-{hi:g}" if hi != float("inf") else f">={lo:g}",
            "n": len(sel),
            "median_delta_ns": round(statistics.median(r["delta_ns"] for r in sel), 3),
            "median_ratio": round(statistics.median(ratios), 3) if ratios else None,
        })
    tiers = {"gt10x": 0, "1.5-10x": 0, "1.1-1.5x": 0, "lt1.1x": 0}
    for r in regs:
        x = r["ratio"] or 0
        tiers["gt10x" if x > 10 else "1.5-10x" if x >= 1.5 else "1.1-1.5x" if x >= 1.1 else "lt1.1x"] += 1
    ns = {}
    for r in regs:
        cls = r["class"] or r["name"]
        top = ".".join(cls.split(".")[:-1]) or cls
        ns[top] = ns.get(top, 0) + 1
    return {
        "regressions": len(regs),
        "improvements": sum(1 for r in rows if r["kind"] == "improvement"),
        "tiers": tiers,
        "by_size_band": bands,
        "top_namespaces": sorted(ns.items(), key=lambda kv: -kv[1])[:10],
    }


def print_summary(p, out):
    w = out.write
    w(f"#{p['number']}: {p['title']}\n")
    w(f"  configs: {', '.join(p['configs'] or [])}   queue: {p['queue']}   RegressionDate: {p['regression_date']}\n")
    ln = p["lane"]
    w(f"  lane: profile {ln['profile']}, {ln['arch']} {ln['os_family']}  (KQL filter: --lane-kql)\n")
    for r in p["ranges"]:
        w(f"  range: {(r['baseline'] or '?')[:10]}..{(r['compare'] or '?')[:10]}\n")
    s = p["shape"]
    w(f"  benchmarks: {p['benchmark_count']} (regressions {s['regressions']}, improvements {s['improvements']})\n")
    w(f"  tiers: {s['tiers']}\n")
    w(f"  {'baseline band (ns)':>20} {'n':>5} {'median Δ ns':>12} {'median ratio':>13}\n")
    for b in s["by_size_band"]:
        mr = b["median_ratio"] if b["median_ratio"] is not None else "-"
        w(f"  {b['band_ns']:>20} {b['n']:>5} {b['median_delta_ns']:>12} {mr:>13}\n")
    w("  top namespaces: " + ", ".join(f"{k} ({v})" for k, v in s["top_namespaces"]) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("numbers", nargs="*", help="issue numbers in dotnet/perf-autofiling-issues")
    ap.add_argument("--file", action="append", default=[], help="gh issue view --json output (repeatable)")
    ap.add_argument("--adx", action="store_true", help="decode the ADX KQL for every benchmark")
    ap.add_argument("--summary", action="store_true", help="print a human-readable summary instead of JSON")
    ap.add_argument("--lane-kql", action="store_true", help="print only the KQL lane filter (<LANE FILTER>)")
    a = ap.parse_args()
    if not a.numbers and not a.file:
        ap.error("give issue numbers or --file")
    issues = [fetch_issue(n) for n in a.numbers]
    for f in a.file:
        with open(f, encoding="utf-8") as fh:
            issues.append(json.load(fh))
    parsed = [parse_issue(i, a.adx) for i in issues]
    if a.lane_kql:
        lanes = {p["lane"]["kql"] for p in parsed}
        if len(lanes) > 1:
            print("// WARNING: these issues are on different lanes; one filter per issue follows", file=sys.stderr)
        print("\n\n".join(sorted(lanes)))
    elif a.summary:
        for p in parsed:
            print_summary(p, sys.stdout)
    else:
        json.dump(parsed if len(parsed) > 1 else parsed[0], sys.stdout, indent=1, ensure_ascii=False)
        sys.stdout.write("\n")


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
