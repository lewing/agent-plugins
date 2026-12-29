#!/usr/bin/env python3
"""Does the perf lab's wasm R2R publish consume MIBC (profile-guided R2R)? A one-shot check for ruling out MIBC/pgo
data refreshes (e.g. dotnet/runtime#138580) as the cause of a wasm r2r/r2r_composite step.

The lab publishes the benchmarks with PublishReadyToRun (dotnet/performance MicroBenchmarks.Wasm.targets). crossgen2
gets MIBC only through PublishReadyToRunPgoFiles / PgoFiles / --mibc items, or from a "pgodata" asset in the runtime
pack (RuntimeList.xml). This checks both sides:
  - dotnet/performance: the wasm targets at a commit (the lab's RunPerfRepoHash; default main), from a local clone
    (--perf-repo PATH) or GitHub (gh api, the default);
  - the runtime pack: data/RuntimeList.xml (and any *.mibc) in one or more lab payloads (perf-lab-probe's
    lab-payload.py keeps RuntimeList.xml by default) or local runtime-pack directories.

  wasm-pgo-check.py [--perf-commit 262db80399] [--perf-repo ~/src/performance] [--payload p/pre p/post]
Exit 0: no MIBC input found (MIBC refreshes can't change the lab's R2R code); 1: some found (listed); 2: couldn't
check (no access). As of Dec 2026 neither side has any. Python 3.7+, stdlib only; gh for the GitHub route.
"""
import argparse
import base64
import glob
import json
import os
import re
import shutil
import subprocess
import sys

TARGETS = ("src/benchmarks/micro/MicroBenchmarks.Wasm.targets",)
PGO_RE = re.compile(r"PgoFiles|PublishReadyToRunPgo|\bmibc\b|\.mibc|--mibc|ReadyToRunUseCrossgen2Pgo|EmbedPgoData",
                    re.I)


def perf_files(commit, repo=None):
    """{path: text} of the wasm targets (and any other *Wasm*.targets/props) at commit."""
    out = {}
    if repo:
        ls = subprocess.run(["git", "-C", repo, "ls-tree", "-r", "--name-only", commit], capture_output=True,
                            encoding="utf-8", errors="replace")
        if ls.returncode != 0:
            raise RuntimeError("git ls-tree {} in {}: {}".format(commit, repo, ls.stderr.strip()[:200]))
        paths = [p for p in ls.stdout.splitlines() if re.search(r"wasm[^/]*\.(targets|props)$", p, re.I)]
        for p in sorted(set(paths) | set(TARGETS)):
            r = subprocess.run(["git", "-C", repo, "show", "{}:{}".format(commit, p)], capture_output=True,
                               encoding="utf-8", errors="replace")
            if r.returncode == 0:
                out[p] = r.stdout
        return out
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("gh not found; pass --perf-repo PATH (a dotnet/performance clone)")
    for p in TARGETS:
        r = subprocess.run([gh, "api", "repos/dotnet/performance/contents/{}?ref={}".format(p, commit)],
                           capture_output=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise RuntimeError("gh api {}@{}: {}".format(p, commit, (r.stderr or r.stdout).strip()[:200]))
        out[p] = base64.b64decode(json.loads(r.stdout)["content"]).decode("utf-8", "replace")
    return out


def grep(files):
    return ["{}:{}: {}".format(p, i, ln.strip()) for p, text in sorted(files.items())
            for i, ln in enumerate(text.splitlines(), 1) if PGO_RE.search(ln)]


def pack_hits(root):
    """MIBC evidence in a payload or runtime-pack directory: pgodata assets in RuntimeList.xml, *.mibc files."""
    lists = sorted(glob.glob(os.path.join(root, "**", "RuntimeList.xml"), recursive=True))
    hits = []
    for f in lists:
        with open(f, encoding="utf-8", errors="replace") as fh:
            for i, ln in enumerate(fh, 1):
                if re.search(r'Type="pgodata"|\.mibc"', ln, re.I):
                    hits.append("{}:{}: {}".format(f, i, ln.strip()[:160]))
    hits += sorted(glob.glob(os.path.join(root, "**", "*.mibc"), recursive=True))
    return lists, hits


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--perf-commit", default="main", help="dotnet/performance commit (Kusto RunPerfRepoHash)")
    ap.add_argument("--perf-repo", help="local dotnet/performance clone (default: GitHub via gh)")
    ap.add_argument("--payload", nargs="*", default=[], help="lab payload or runtime-pack directories to check")
    a = ap.parse_args(argv)
    found, unknown = False, False
    try:
        files = perf_files(a.perf_commit, a.perf_repo)
        hits = grep(files)
        print("dotnet/performance@{}: {} file(s) checked, {}".format(
            a.perf_commit, len(files), "MIBC/PGO references:" if hits else "no MIBC/PGO input"))
        for h in hits:
            print("  " + h)
        found |= bool(hits)
    except RuntimeError as e:
        print("dotnet/performance: not checked ({})".format(e), file=sys.stderr)
        unknown = True
    for root in a.payload:
        lists, hits = pack_hits(root)
        if not lists:
            print("{}: no RuntimeList.xml (re-extract with lab-payload.py; it keeps data/RuntimeList.xml)".format(root),
                  file=sys.stderr)
            unknown = True
            continue
        print("{}: {}".format(root, "pgodata/MIBC assets:" if hits else "no pgodata asset, no *.mibc"))
        for h in hits:
            print("  " + h)
        found |= bool(hits)
    if found:
        print("MIBC input exists: a MIBC refresh can change the lab's R2R code; diff the profiles across the step.")
        return 1
    if unknown:
        return 2
    print("No MIBC input: the lab's wasm R2R publish doesn't consume MIBC, so a MIBC refresh can't explain the step.")
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
