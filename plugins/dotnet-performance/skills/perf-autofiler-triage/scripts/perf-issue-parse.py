#!/usr/bin/env python3
"""Parse dotnet/perf-autofiling-issues issues into structured JSON.

Reads the issue body AND every comment (the autofiler appends more
regressions as comments), and extracts:
  - the <!-- DATA: {...} --> block (RunType, Configs, RegressionDate)
  - Run Information (baseline/compare SHAs, queue) per section
  - every benchmark row (name, counter, baseline, test, ratio; timings in ns, sizes in bytes)
  - the KQL behind the "ADX - Test Multi Config Graph" link (gzip+base64)

It also derives the **lane** (build repo and branch, arch, OS family, the exact RunConfigurations set, and a profile:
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
import datetime
import gzip
import html
import json
import re
import statistics
import subprocess
import sys
import urllib.parse

REPO = "dotnet/perf-autofiling-issues"
BUILD_REPOS = {"dotnetruntime": "dotnet/runtime", "dotnetsdk": "dotnet/sdk"}
UNIT_NS = {"ns": 1.0, "μs": 1e3, "us": 1e3, "ms": 1e6, "s": 1e9, "sec": 1e9, "secs": 1e9}
# The autofiler labels binary byte sizes KB/MB/etc. These are rounded display values, not raw lab samples.
UNIT_BYTES = {"B": 1, "byte": 1, "bytes": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}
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


# Issue DATA-block Os (letters before the version) -> (family, the OsName prefix the lab stores). Audited against
# the lab (Nov 2026): 'Ubuntu2204' -> 'ubuntu 22.04', 'Windows1022631' -> 'Windows 10.0.22631' (arm64:
# 'Windows 10.0.22621'), 'AzureLinux3' -> 'azurelinux 3.0', 'MacOSX1021'/'MacOSX13' -> 'Mac OS X 10.21'.
# The family is the lowercased first OsName word, which is what KQL 11's Lane label uses.
OS_FAMILY = {
    "macosx": ("mac", "Mac OS X"), "macos": ("mac", "Mac OS X"), "osx": ("mac", "Mac OS X"), "mac": ("mac", "Mac OS X"),
    "windows": ("windows", "Windows"), "win": ("windows", "Windows"),
    "ubuntu": ("ubuntu", "ubuntu"), "azurelinux": ("azurelinux", "azurelinux"), "mariner": ("mariner", "mariner"),
    "debian": ("debian", "debian"), "alpine": ("alpine", "alpine"),
}


def os_family(os_value):
    """(family, OsName prefix, known) for an issue's Os value such as 'MacOSX1021'."""
    m = re.match(r"[A-Za-z]+", os_value or "")
    if not m:
        return None, None, False
    word = m.group(0).lower()
    if word in OS_FAMILY:
        return OS_FAMILY[word] + (True,)
    for k, v in OS_FAMILY.items():
        if word.startswith(k):
            return v + (True,)
    return word, word, False


def kql_string(value):
    return "'" + json.dumps(value, ensure_ascii=False)[1:-1].replace("'", "\\'") + "'"


def lane_of(data, queue=None):
    """Lane from the DATA block: what the lab ran, and a KQL filter selecting exactly those runs.

    Match repo, branch, architecture, OS family, the full Run Information queue when available,
    and the exact RunConfigurations bag. DATA Queue labels and legacy Queue rows such as 'ViperWindows'
    aren't RunQueue values. A queue can move between OS versions, so match the OS family only.
    Compare keys and values case-insensitively ('CodegenType' vs 'CodeGenType', 'Tiered' vs 'tiered').
    The exact key count matters:
    an ExperimentName (e.g. runtimeasync) or R2RType lane shares the queue and arch with plain tiered.
    """
    rt = (data or {}).get("RunType") or {}
    repo = rt.get("Repo")
    repo = BUILD_REPOS.get(repo, repo)
    branch = rt.get("Branch")
    configs = {}
    for c in rt.get("Configs") or []:
        k, _, v = c.partition(":")
        configs[k.strip()] = v.strip()
    arch = rt.get("Arch")
    osfam, osprefix, known = os_family(rt.get("Os"))
    normalized_configs = {k.lower(): v.lower() for k, v in configs.items()}
    cm = normalized_configs.get("compilationmode", "")
    runtime = normalized_configs.get("runtimetype", "")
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
        where.append(f"BuildArchitecture =~ {kql_string(arch)}")
    if osfam:
        # startswith is case-insensitive in KQL; the prefix is the lab's spelling ('Mac OS X 10.21')
        where.append(f"OsName startswith {kql_string(osprefix)}")
    lines = ["| where " + " and ".join(where)] if where else []
    build = [f"{column} == {kql_string(value)}"
             for column, value in (("BuildRepo", repo), ("BuildBranch", branch)) if value]
    if build:
        lines.append("| where " + " and ".join(build))
    run_queue = queue if queue and "." in queue else None
    if run_queue:
        lines.append(f"| where RunQueue =~ {kql_string(run_queue)}")
    if configs:
        lines.append(f"| where array_length(bag_keys(RunConfigurations)) == {len(normalized_configs)}")
        lines.append("| extend IssueRunConfigurations = parse_json(tolower(tostring(RunConfigurations)))")
        conds = []
        for key, value in normalized_configs.items():
            slot = f"IssueRunConfigurations[{kql_string(key)}]"
            if not value:
                conds.append(f"isnotnull({slot})")
            conds.append(f"tostring({slot}) == {kql_string(value)}")
        lines.append("| where " + "\n    and ".join(conds))
        lines.append("| project-away IssueRunConfigurations")
    out = {"profile": profile, "arch": arch, "os_family": osfam, "os": rt.get("Os"),
           "repo": repo, "branch": branch, "queue_label": rt.get("Queue"), "run_queue": run_queue, "configs": configs,
           "kql": "\n".join(lines)}
    if osfam and not known:
        out["warning"] = (f"unknown OS '{rt.get('Os')}': guessed OsName prefix '{osprefix}'. Check it against "
                          "'Measurements | where BuildTimeStamp > ago(3d) | distinct OsName' before trusting 0 rows")
    return out


def fetch_issue(number):
    out = subprocess.run(
        ["gh", "issue", "view", str(number), "-R", REPO, "--json", "number,title,url,body,comments,createdAt"],
        check=True, capture_output=True, encoding="utf-8", errors="replace").stdout
    return json.loads(out)


def parse_value(cell, units):
    m = VALUE_RE.match(cell)
    if not m or m.group(2) not in units:
        return None
    return float(m.group(1).replace(",", "")) * units[m.group(2)]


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
        base_cell, test_cell = (cells + ["", ""])[:2]
        base_ns, test_ns = (parse_value(cell, UNIT_NS) for cell in (base_cell, test_cell))
        base_bytes, test_bytes = (parse_value(cell, UNIT_BYTES) for cell in (base_cell, test_cell))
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
        if base_bytes is not None or test_bytes is not None:
            row.update(baseline_bytes=base_bytes, test_bytes=test_bytes)
        adx = ADX_RE.search(rest)
        if want_adx and adx:
            try:
                row["adx_kql"] = decode_adx(adx.group(1))
            except Exception as e:  # noqa: BLE001 - keep parsing other rows
                row["adx_error"] = str(e)
        rows.append(row)
    return rows


REPORT_RETENTION_DAYS = 5  # Helix keeps the lab's BDN report files about 5-7 days


def _days_since(stamp, now=None):
    if not stamp or stamp.startswith("0001"):
        return None
    try:
        t = datetime.datetime.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None
    now = now or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return (now - t).total_seconds() / 86400.0


def report_age(data, issue, now=None):
    """Days since the lab ran the compare build (RegressionDate = its commit time; it runs within hours),
    falling back to the issue's creation date. Helix retention counts from the run, not from filing:
    the autofiler can file a week after the step (#83137: step Nov 17, filed Nov 24)."""
    age = _days_since((data or {}).get("RegressionDate"), now)
    return age if age is not None else _days_since(issue.get("createdAt"), now)


def report_warning(age, filed_age=None):
    if age is None:
        return None
    late = (" (the issue was filed {:.1f} days after it)".format(age - filed_age)
            if filed_age is not None and age - filed_age > 1 else "")
    if age > REPORT_RETENTION_DAYS - 1:
        return ("the lab step ran {:.1f} days ago{}: its BDN reports (Helix keeps ~5-7 days) are probably gone or about "
                "to expire. Try fetch-bdn-reports.py right now; if it gets 403/404, use the KQL fallback (SKILL.md "
                "Step 4).".format(age, late))
    return ("the lab step ran {:.1f} days ago{}: fetch its BDN reports now (fetch-bdn-reports.py), before Helix "
            "expires them (~5-7 days).".format(age, late))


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
    queue = next((r["queue"] for r in runs if r.get("queue")), None)
    return {
        "number": issue.get("number"),
        "title": issue.get("title"),
        "url": issue.get("url"),
        "data": data,
        "regression_date": (data or {}).get("RegressionDate"),
        "created_at": issue.get("createdAt"),
        "step_age_days": (round(report_age(data, issue), 1) if report_age(data, issue) is not None else None),
        "report_warning": report_warning(report_age(data, issue), _days_since(issue.get("createdAt"))),
        "configs": ((data or {}).get("RunType") or {}).get("Configs"),
        "lane": lane_of(data, queue),
        "queue": queue,
        "ranges": [{"baseline": b, "compare": c} for b, c in ranges],
        "benchmark_count": len(rows),
        "shape": shape(rows),
        "example_adx_kql": first_adx,
        "benchmarks": rows,
    }


def _bin(rows):
    """Size bands, tiers and namespaces for one kind of row. Tiers use the magnitude of the change:
    after/before for regressions, before/after for improvements (so 2x faster lands in 1.5-10x)."""
    bands = []
    for lo, hi in SIZE_BANDS:
        sel = [r for r in rows if r["delta_ns"] is not None and r["baseline_ns"]
               and lo <= r["baseline_ns"] < hi]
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
    for r in rows:
        x = r["ratio"] or 0
        if r["kind"] == "improvement":
            x = 1 / x if x else 0
        tiers["gt10x" if x > 10 else "1.5-10x" if x >= 1.5 else "1.1-1.5x" if x >= 1.1 else "lt1.1x"] += 1
    ns = {}
    for r in rows:
        cls = r["class"] or r["name"]
        top = ".".join(cls.split(".")[:-1]) or cls
        ns[top] = ns.get(top, 0) + 1
    return bands, tiers, sorted(ns.items(), key=lambda kv: -kv[1])[:10]


def shape(rows):
    usable = [r for r in rows if (r["delta_ns"] is not None and r["baseline_ns"])
              or (r.get("baseline_bytes") is not None and r.get("test_bytes") is not None)]
    regs = [r for r in usable if r["kind"] == "regression"]
    imps = [r for r in usable if r["kind"] == "improvement"]
    bands, tiers, ns = _bin(regs)
    ibands, itiers, ins = _bin(imps)
    return {
        "regressions": len(regs),
        "improvements": sum(1 for r in rows if r["kind"] == "improvement"),
        "tiers": tiers,
        "by_size_band": bands,
        "top_namespaces": ns,
        "improvement_tiers": itiers,
        "improvement_by_size_band": ibands,
        "improvement_top_namespaces": ins,
    }


def print_summary(p, out):
    w = out.write
    w(f"#{p['number']}: {p['title']}\n")
    if p.get("report_warning"):
        w(f"  !! {p['report_warning']}\n")
    w(f"  configs: {', '.join(p['configs'] or [])}   queue: {p['queue']}   RegressionDate: {p['regression_date']}\n")
    ln = p["lane"]
    w(f"  lane: profile {ln['profile']}, {ln['arch']} {ln['os_family']}  (KQL filter: --lane-kql)\n")
    if ln["repo"] or ln["branch"]:
        w(f"  build: {ln['repo'] or '?'} @ {ln['branch'] or '?'}\n")
    if ln.get("warning"):
        w(f"  !! {ln['warning']}\n")
    for r in p["ranges"]:
        w(f"  range: {(r['baseline'] or '?')[:10]}..{(r['compare'] or '?')[:10]}\n")
    s = p["shape"]
    w(f"  benchmarks: {p['benchmark_count']} (regressions {s['regressions']}, improvements {s['improvements']})\n")
    for label, tiers, bands, ns in (("regressions", s["tiers"], s["by_size_band"], s["top_namespaces"]),
                                    ("improvements", s["improvement_tiers"], s["improvement_by_size_band"],
                                     s["improvement_top_namespaces"])):
        if not bands:
            continue
        w(f"  {label} tiers: {tiers}\n")
        w(f"  {'baseline band (ns)':>20} {'n':>5} {'median Δ ns':>12} {'median ratio':>13}\n")
        for b in bands:
            mr = b["median_ratio"] if b["median_ratio"] is not None else "-"
            w(f"  {b['band_ns']:>20} {b['n']:>5} {b['median_delta_ns']:>12} {mr:>13}\n")
        w(f"  {label} top namespaces: " + ", ".join(f"{k} ({v})" for k, v in ns) + "\n")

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
    for p in parsed:
        if p.get("report_warning") and not a.summary:
            print(f"#{p['number']}: {p['report_warning']}", file=sys.stderr)
        if p["lane"].get("warning") and not a.summary:
            print(f"#{p['number']}: {p['lane']['warning']}", file=sys.stderr)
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
