#!/usr/bin/env python3
"""Download BenchmarkDotNet *-report-full.json files (and console logs) from perf-lab Helix work items.

Get the Helix job id (Kusto `RunCorrelationId`) and work items (`RunWorkItemName`, e.g.
x64.micro.net11.0.Partition5, arm64.micro.net12.0.Partition3, wasm.x64.micro.net12.0.Partition12) from KQL
template 1 or 5. --partitions needs --prefix: the work item name without its trailing number.

Uses `hlx files <job> <workitem> --json`, which returns SAS URIs that download without further
auth. (`hlx download` with a pattern has been unreliable for internal work items.) hlx must be
authenticated for internal Helix jobs: `hlx login`, or HELIX_ACCESS_TOKEN in the environment.
Never print the token. Listings and downloads run in parallel (--jobs).

Usage:
  fetch-bdn-reports.py JOB WORKITEM OUTDIR [--pattern REGEX]
  fetch-bdn-reports.py JOB --partitions 0-14 --prefix x64.micro.net11.0.Partition OUTDIR   # every report, one dir per partition
  fetch-bdn-reports.py JOB --partitions 0-14 --prefix P OUTDIR --names issues.json         # only the filed tests' reports
  fetch-bdn-reports.py JOB --partitions 0-14 --prefix P OUTDIR --console                   # console logs (lab config check)

--names takes perf-issue-parse.py JSON or a text file with one benchmark full name per line, and
downloads only the report files of those benchmarks' classes (much faster than whole partitions).
--console downloads each work item's console log. Grep it for what the lab really used, e.g.
  grep -hiE "dotnet --version|Microsoft.NETCore.App|DOTNET_[A-Za-z]+=|BenchmarkDotNet v" OUTDIR/*/console*.log | sort -u   # any lane
  grep -hE "installed workloads|PERFLAB_WASM_PACKAGE_VERSION|CROSSGEN2_TASKS|V8 version|READY_TO_RUN" OUTDIR/*/console*.log | sort -u   # wasm
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

REPORT = r"report-full\.json$"
CONSOLE = r"^console.*\.log$"


def hlx_path():
    p = os.environ.get("HLX") or shutil.which("hlx")
    if not p:
        for cand in (os.path.expanduser("~/.dotnet/tools/hlx"), os.path.expanduser("~/.dotnet/tools/hlx.exe")):
            if os.path.exists(cand):
                p = cand
                break
    if not p:
        sys.exit("hlx not found: dotnet tool install -g lewing.helix.mcp (or set HLX=/path/to/hlx)")
    return p


def hlx_files(hlx, job, wi):
    p = subprocess.run([hlx, "files", job, wi, "--json"], capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"hlx files {job} {wi} failed ({p.returncode}): {(p.stderr or p.stdout).strip()[:300]}")
    listing = json.loads(p.stdout)
    groups = listing.values() if isinstance(listing, dict) else [listing]
    for g in groups:
        if isinstance(g, list):
            for f in g:
                name, uri = f.get("Name") or f.get("name"), f.get("Uri") or f.get("uri")
                if name and uri:
                    yield os.path.basename(name), uri


def split_top(s, sep_chars):
    """Yield indexes of sep_chars in s that are outside <...>."""
    depth = 0
    for i, ch in enumerate(s):
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        elif depth == 0 and ch in sep_chars:
            yield i


def report_stem(benchmark):
    """BDN report file stem for a benchmark full name: class name with <> replaced by _."""
    paren = next(split_top(benchmark, "("), len(benchmark))
    no_params = benchmark[:paren]
    dots = list(split_top(no_params, "."))
    cls = no_params[:dots[-1]] if dots else no_params
    return cls.replace("<", "_").replace(">", "_")


def load_names(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        d = json.loads(text)
    except json.JSONDecodeError:
        return {l.strip() for l in text.splitlines() if l.strip()}
    issues = d if isinstance(d, list) else [d]
    return {b["name"] for i in issues for b in i.get("benchmarks", [])}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job")
    ap.add_argument("workitem", nargs="?", help="work item name (omit with --partitions)")
    ap.add_argument("out")
    ap.add_argument("--pattern", help=f"regex on file names (default {REPORT!r})")
    ap.add_argument("--names", help="only reports for these benchmarks (perf-issue-parse.py JSON or text list)")
    ap.add_argument("--console", action="store_true", help="download console logs instead of reports")
    ap.add_argument("--partitions", help="range like 0-14 or list like 0,7,12")
    ap.add_argument("--prefix", help="work item name minus the partition number, e.g. x64.micro.net11.0.Partition")
    ap.add_argument("--jobs", type=int, default=16, help="parallel downloads")
    a = ap.parse_args()

    if a.partitions:
        if not a.prefix:
            ap.error("--partitions needs --prefix (RunWorkItemName without its number, from KQL 1/5)")
        parts = []
        for tok in a.partitions.split(","):
            lo, _, hi = tok.partition("-")
            parts += list(range(int(lo), int(hi or lo) + 1))
        items = [(f"{a.prefix}{p}", os.path.join(a.out, f"p{p}")) for p in parts]
    elif a.workitem:
        items = [(a.workitem, a.out)]
    else:
        ap.error("give WORKITEM or --partitions")

    pattern = re.compile(a.pattern or (CONSOLE if a.console else REPORT))
    stems = None
    if a.names:
        stems = {report_stem(n) + "-report-full.json" for n in load_names(a.names)}

    hlx = hlx_path()
    todo, failures = [], []
    with cf.ThreadPoolExecutor(max_workers=min(a.jobs, len(items))) as ex:
        listings = {ex.submit(lambda wi: list(hlx_files(hlx, a.job, wi)), wi): (wi, d) for wi, d in items}
        for fut in cf.as_completed(listings):
            wi, d = listings[fut]
            try:
                files = fut.result()
            except Exception as e:  # noqa: BLE001
                failures.append(str(e))
                continue
            for name, uri in files:
                if pattern.search(name) and (stems is None or name in stems):
                    todo.append((wi, d, name, uri))

    def get(t):
        _, d, name, uri = t
        os.makedirs(d, exist_ok=True)
        dest = os.path.join(d, name)
        for attempt in range(4):  # blob downloads occasionally time out; retry with backoff
            try:
                with urllib.request.urlopen(uri, timeout=60) as r, open(dest + ".part", "wb") as f:
                    shutil.copyfileobj(r, f)
                os.replace(dest + ".part", dest)
                return None
            except OSError as e:
                err = e
                time.sleep(2 ** attempt)
        return f"{t[0]}/{name}: {err}"

    per_wi = {}
    with cf.ThreadPoolExecutor(max_workers=a.jobs) as ex:
        for t, err in zip(todo, ex.map(get, todo)):
            if err:
                failures.append(err)
            else:
                per_wi[t[0]] = per_wi.get(t[0], 0) + 1
    for wi, d in items:
        if per_wi.get(wi):
            print(f"{wi}: {per_wi[wi]} file(s) -> {d}")
    if stems is not None:
        found = {t[2] for t in todo}
        missing = sorted(stems - found)
        print(f"--names: {len(stems)} report file(s) wanted, {len(found)} found" +
              (f"; not in these work items: {', '.join(missing[:5])}{' ...' if len(missing) > 5 else ''}" if missing else ""))
    for f in failures[:20]:
        print(f, file=sys.stderr)
    if len(failures) > 20:
        print(f"... {len(failures) - 20} more failure(s)", file=sys.stderr)
    if failures and all("403" in f for f in failures):
        print("All downloads were refused (403). Helix result storage for older jobs expires (an Aug 2026 job "
              "failed in Nov while recent ones worked) even though `hlx files` still lists them. Use Kusto "
              "(KQL 1/7) for these builds, or pick newer builds of the same lane.", file=sys.stderr)
    if not todo:
        sys.exit("no matching files")
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
