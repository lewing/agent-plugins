#!/usr/bin/env python3
"""Rank the commits in a dotnet/runtime range by how likely they are to move one lab lane's perf.

Run inside a dotnet/runtime clone (or pass --repo). Lists first-parent commits
in BASE..HEAD, classifies the files each one touches, and scores them for the
lane's profile (and arch). It also reports confounders that change the
*measurement* rather than the product: dependency/SDK bumps, app-build/harness
changes and, for wasm profiles, the V8 version pinned in
eng/testing/BrowserVersions.props.

Profiles (perf-issue-parse.py prints the issue's lane.profile and arch):
  coreclr       native CoreCLR (JIT, tiering/PGO, VM, GC, CoreLib); use --arch x64|arm64|x86
  coreclr-wasm  CoreCLR on wasm (wasm JIT, crossgen2/R2R, interpreter, browser host, V8 pin)
  mono-wasm     Mono on wasm (Mono interpreter/AOT, browser host, V8 pin)
  mono          Mono native (Mono runtime/JIT/AOT)

The score is a triage aid, not a verdict. A high-ranked commit still needs
evidence (codegen diff, A/B, lab probe) before it is named as the cause.

Usage:
  commit-range-suspects.py BASE HEAD (--profile P [--arch A] | --issue issues.json) [--repo PATH] [--json]

Examples:
  commit-range-suspects.py a6f96e58 0670977a --profile coreclr-wasm      (#82841's step)
  commit-range-suspects.py 129ada6e62 f9b6d584af --issue 78368.json      (native Windows x64)
"""
import argparse
import json
import re
import subprocess
import sys

PROFILES = ["coreclr", "coreclr-wasm", "mono-wasm", "mono"]


def W(coreclr, coreclr_wasm, mono_wasm, mono):
    return dict(zip(PROFILES, (coreclr, coreclr_wasm, mono_wasm, mono)))


# (category, regex on path, weight per profile). First match wins, so specific rules go first.
# jit-arch is resolved per file against --arch (see classify).
RULES = [
    ("engine-version", r"^eng/testing/BrowserVersions\.props$", W(0, 5, 5, 0)),
    # How the benchmark app gets built (workload manifests, crossgen2/ILLink build tasks, SDK targets).
    # Only matters if the lab uses it: check the Helix console (fetch-bdn-reports.py --console).
    ("harness-build", r"Microsoft\.NET\.Workload\.|WorkloadManifest|^src/tasks/|Crossgen2Tasks|Microsoft\.NET\.Sdk\.WebAssembly|/build/.*\.(targets|props)(\.in)?$", W(1, 3, 3, 1)),
    ("jit-wasm", r"^src/coreclr/jit/.*wasm", W(0, 4, 0, 0)),
    ("jit-arch", r"^src/coreclr/jit/.*(xarch|amd64|x86|x64|arm64|armarch|arm|lsraarm|lsraxarch|riscv|loongarch)", W(4, 0, 0, 0)),
    ("jit", r"^src/coreclr/jit/", W(4, 3, 0, 0)),
    ("crossgen2-r2r", r"^src/coreclr/tools/(aot|Common)/|ReadyToRun|Crossgen2", W(1, 3, 0, 0)),
    ("vm-wasm", r"^src/coreclr/vm/.*(wasm|browser)", W(0, 3, 0, 0)),
    ("vm", r"^src/coreclr/vm/", W(3, 2, 0, 0)),
    ("interpreter", r"^src/coreclr/interpreter/", W(0, 2, 0, 0)),
    ("gc", r"^src/coreclr/gc/", W(3, 2, 0, 0)),
    ("nativeaot", r"^src/coreclr/nativeaot/", W(0, 0, 0, 0)),
    ("mono-wasm", r"^src/mono/(browser|wasm|mono/mini/interp|mono/mini/.*(wasm|llvm))", W(0, 0, 4, 1)),
    ("mono", r"^src/mono/", W(0, 0, 2, 4)),
    ("browser-host", r"^src/native/(libs/.*Browser|corehost/browserhost)|^src/native/libs/System\.Native\.Browser", W(0, 2, 2, 0)),
    ("native-build", r"^(eng/native|src/native/.*CMake|.*\.cmake$)", W(1, 2, 2, 1)),
    ("wasm-build", r"(Wasm|Browser|WebAssembly).*\.(targets|props)$|^src/mono/nuget/.*(wasm|browser)", W(0, 2, 2, 0)),
    ("corelib", r"^src/(coreclr|libraries|mono)/System\.Private\.CoreLib/", W(3, 2, 2, 3)),
    ("dependencies", r"^eng/(Version\.Details\.(xml|props)|Versions\.props)$|^global\.json$", W(1, 1, 1, 1)),
    ("common-src", r"^src/libraries/Common/src/", W(2, 2, 2, 2)),  # often compiled into CoreLib
    ("native-libs", r"^src/native/libs/", W(2, 1, 1, 2)),
    ("libraries", r"^src/libraries/[^/]+/src/", W(2, 1, 1, 2)),
    ("tests", r"(^src/tests/|/tests?/|\.Tests?/)", W(0, 0, 0, 0)),
    ("docs", r"(^docs/|\.md$)", W(0, 0, 0, 0)),
]
ARCH_RE = {"x64": r"xarch|amd64|x64", "x86": r"xarch|x86", "arm64": r"arm64|armarch|lsraarm", "arm": r"arm"}
COMPILED = [(c, re.compile(p, re.I), w) for c, p, w in RULES]
PR_RE = re.compile(r"\(#(\d+)\)\s*$")
V8_RE = re.compile(r"<linux_V8Version>([^<]+)</linux_V8Version>")


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, encoding="utf-8", errors="replace").stdout


def classify(path, profile, arch=None):
    for cat, rx, w in COMPILED:
        if rx.search(path):
            if cat == "jit-arch":
                if profile != "coreclr":
                    return cat, 0
                # arch-specific JIT code: full weight for the lane's arch, low for other archs
                hit = arch and re.search(ARCH_RE.get(arch, arch), path.rsplit("/", 1)[-1], re.I)
                return ("jit-arch" if hit or not arch else "jit-other-arch"), (w[profile] if hit or not arch else 1)
            return cat, w[profile]
    return "other", 0


def v8_version(repo, rev):
    try:
        m = V8_RE.search(git(repo, "show", f"{rev}:eng/testing/BrowserVersions.props"))
        return m.group(1) if m else None
    except subprocess.CalledProcessError:
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base")
    ap.add_argument("head")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--profile", "--lane", choices=PROFILES, help="lane profile (perf-issue-parse.py lane.profile)")
    ap.add_argument("--arch", help="lane arch for arch-specific JIT files (x64, arm64, x86)")
    ap.add_argument("--issue", help="perf-issue-parse.py JSON: takes profile and arch from the issue's lane")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if a.issue:
        with open(a.issue, encoding="utf-8") as f:
            d = json.load(f)
        lane = (d[0] if isinstance(d, list) else d).get("lane") or {}
        a.profile = a.profile or lane.get("profile")
        a.arch = a.arch or lane.get("arch")
    if not a.profile:
        ap.error("give --profile (coreclr, coreclr-wasm, mono-wasm, mono) or --issue")
    wasm = a.profile.endswith("wasm")

    log = git(a.repo, "log", "--first-parent", "--format=%H%x09%cI%x09%s", f"{a.base}..{a.head}")
    commits = []
    for line in log.splitlines():
        sha, date, subject = line.split("\t", 2)
        files = git(a.repo, "diff-tree", "--no-commit-id", "-r", "--name-only", "-m", "--first-parent", sha).split()
        cats = {}
        for f in files:
            c, w = classify(f, a.profile, a.arch)
            old_w, old_n = cats.get(c, (0, 0))
            cats[c] = (max(old_w, w), old_n + 1)
        weights = sorted((w for w, _ in cats.values()), reverse=True)
        score = (weights[0] if weights else 0) + 0.5 * sum(1 for w in weights[1:] if w > 0)
        pr = PR_RE.search(subject)
        commits.append({"sha": sha, "date": date, "pr": int(pr.group(1)) if pr else None, "subject": subject,
                        "score": score, "files": len(files),
                        "categories": {c: n for c, (w, n) in sorted(cats.items(), key=lambda kv: -kv[1][0])}})

    v8 = {"base": v8_version(a.repo, a.base), "head": v8_version(a.repo, a.head)} if wasm else {"base": None, "head": None}
    deps = [c["sha"][:10] for c in commits if "dependencies" in c["categories"]]
    harness = [c["sha"][:10] for c in commits if "harness-build" in c["categories"]]
    result = {"base": a.base, "head": a.head, "profile": a.profile, "arch": a.arch, "commit_count": len(commits),
              "v8_version": v8, "v8_changed": v8["base"] != v8["head"], "dependency_commits": deps,
              "harness_build_commits": harness,
              "commits": sorted(commits, key=lambda c: -c["score"])}
    if a.json:
        json.dump(result, sys.stdout, indent=1)
        sys.stdout.write("\n")
        return

    print(f"{a.base}..{a.head}: {len(commits)} first-parent commits, profile {a.profile}{' ' + a.arch if a.arch else ''}")
    if wasm:
        flag = "  <-- ENGINE CHANGED: check this before blaming product code" if result["v8_changed"] else ""
        print(f"V8 (linux_V8Version): {v8['base']} -> {v8['head']}{flag}")
    if deps:
        print(f"dependency/SDK bumps: {', '.join(deps)}")
    if harness:
        print(f"app-build/harness changes: {', '.join(harness)}  <-- check whether the lab uses them: "
              "fetch-bdn-reports.py <job> --partitions 0 --prefix <workitem-prefix> out --console, then grep "
              "the SDK/workload/package versions the lab installed (see the lane profile)")
    print()
    print(f"{'score':>5}  {'sha':10}  {'PR':>7}  {'categories':40}  subject")
    for c in result["commits"]:
        cats = ",".join(f"{k}:{v}" for k, v in c["categories"].items())
        pr = f"#{c['pr']}" if c["pr"] else ""
        print(f"{c['score']:5.1f}  {c['sha'][:10]}  {pr:>7}  {cats[:40]:40}  {c['subject'][:80]}")


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
