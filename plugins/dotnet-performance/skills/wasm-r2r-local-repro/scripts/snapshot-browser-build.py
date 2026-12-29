#!/usr/bin/env python3
"""Save what an R2R A/B needs from a dotnet/runtime browser-wasm Release build, so the worktree can
move on to another commit: crossgen2_inbuild (with its wasm cross-JIT), framework IL, CoreLib IL,
corerun.{js,wasm}, and the commit sha.

Usage:
  snapshot-browser-build.py RUNTIME_REPO OUT_DIR [--cache-put]
  snapshot-browser-build.py RUNTIME_REPO OUT_DIR --codegen-only   # crossgen2 + wasm JIT (+ framework IL if built)
  snapshot-browser-build.py RUNTIME_REPO OUT_DIR --from-cache REV   # no build needed; exit 3 if not cached

Produce the build first (20-40 min, ~17 GB):
  ./build.sh clr+libs -os browser -c Release        (Windows: build.cmd clr+libs -os browser -c Release)

--codegen-only is for the publish-shaped 2x2 compile (SKILL.md §6b), which takes the framework IL from the lab
payload (r2r-compile.py --fx) and never runs corerun: it needs only crossgen2_inbuild with its wasm cross-JIT, and
copies the framework and CoreLib IL when the build has them. Its output can't be run with run-corerun.py.

The recorded commit is the one the artifacts were built from (the HEAD reflog entry current when they were written),
not necessarily today's HEAD; find-local-builds.py uses the same rule.

Optional artifact cache (perf-lab-probe's perf-cache.py, key runtime-snapshot/SHA-browser-wasm-HOST):
try --from-cache REV before spending 20-40 min on a build. --cache-put stores a full snapshot only when its
commit is certain (built at today's HEAD, clean tree); --codegen-only snapshots are never cached.
Python 3.7+, stdlib only.
"""
import argparse
import glob
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _repro_common as rc  # noqa: E402


def dir_size(path):
    return sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(path) for f in fs)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo")
    ap.add_argument("out")
    ap.add_argument("--codegen-only", action="store_true",
                    help="crossgen2 + wasm JIT (+ framework/CoreLib IL when built); no corerun needed")
    ap.add_argument("--from-cache", metavar="REV", help="copy REV's snapshot from the artifact cache instead")
    ap.add_argument("--cache-put", action="store_true", help="store the snapshot in the artifact cache (clean HEAD only)")
    a = ap.parse_args()
    r = os.path.abspath(a.repo)
    host = "-".join(rc.host())
    if a.from_cache:
        sha = rc.git(r, "rev-parse", a.from_cache + "^{commit}").stdout.strip()
        hit = rc.cache_get(rc.cache_key("runtime-snapshot", "--sha", sha, "--host", host))
        if not hit:
            print("{} is not cached; build it and snapshot it with --cache-put".format(sha[:10]), file=sys.stderr)
            return rc.CACHE_MISS
        out = os.path.abspath(a.out)
        shutil.rmtree(out, ignore_errors=True)
        shutil.copytree(hit, out, symlinks=True, ignore=shutil.ignore_patterns(".perf-cache.json"))
        print("{}: {} {:.1f} GB (from cache)".format(out, sha[:10], dir_size(out) / 1e9))
        return 0
    b = os.path.join(r, "artifacts", "bin")
    clr = os.path.join(b, "coreclr", "browser.wasm.Release")
    cg = os.path.join(b, "crossgen2_inbuild")
    bb = rc.browser_build(r)
    fx, corelib = bb["fx"], bb["corelib"]
    if a.codegen_only:
        need = [(bb["crossgen2"], os.path.join(cg, "wasm", "Release", "crossgen2.dll")),
                (bb["jit"], os.path.join(cg, "wasm", "Release", "*clrjit_universal_wasm_*"))]
    else:
        need = [(bb["corerun"], os.path.join(clr, "corerun.wasm")),
                (corelib, os.path.join(clr, "IL", "System.Private.CoreLib.dll")),
                (os.path.isdir(cg) and cg, cg), (fx, "<framework lib/net*>")]
    for have, p in need:
        if not have:
            sys.exit("missing {} - is there a browser Release build in {}?{}".format(
                p, r, "" if a.codegen_only else " (--codegen-only needs just crossgen2 and the wasm JIT)"))
    out = os.path.abspath(a.out)
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(os.path.join(out, "fx"))
    shutil.copytree(cg, os.path.join(out, "crossgen2_inbuild"), symlinks=True)
    for f in glob.glob(os.path.join(fx, "*.dll")) if fx else []:
        shutil.copy2(f, os.path.join(out, "fx"))
    if corelib:
        shutil.copy2(corelib, os.path.join(out, "fx"))
    if a.codegen_only:
        if not (fx and corelib):
            print("note: no {} in this build; pass the lab payload's IL with r2r-compile.py --fx".format(
                "framework IL" if not fx else "CoreLib IL"), file=sys.stderr)
        with open(os.path.join(out, "codegen-only"), "w", encoding="utf-8") as f:
            f.write("crossgen2 + JIT only: no corerun\n")
    else:
        for f in ("corerun.js", "corerun.wasm"):
            shutil.copy2(os.path.join(clr, f), out)
    artifacts = [os.path.join(cg, "wasm", "Release", "crossgen2.dll"), bb["jit"], corelib]
    sha, note = rc.built_commit(r, [f for f in artifacts if f and os.path.exists(f)])
    if note:
        print("note: built commit {}: {}".format(sha[:10], note), file=sys.stderr)
    with open(os.path.join(out, "commit"), "w", encoding="utf-8") as f:
        f.write(sha + "\n")
    dirty = rc.git(r, "diff", "--quiet", "HEAD", check=False).returncode != 0
    if dirty:
        print("warning: {} has uncommitted changes; recording them in {}".format(r, os.path.join(out, "dirty.patch")),
              file=sys.stderr)
        with open(os.path.join(out, "dirty.patch"), "w", encoding="utf-8", newline="") as f:
            f.write(rc.git(r, "diff", "HEAD").stdout)
    print("{}: {} {:.1f} GB".format(out, sha[:10], dir_size(out) / 1e9))
    why_not = ("--codegen-only snapshots aren't cached" if a.codegen_only else
               "the snapshot has uncommitted changes, so its commit doesn't describe it" if dirty else
               "its commit is uncertain ({})".format(note) if note else None)
    if a.cache_put and why_not:
        print("not caching: " + why_not, file=sys.stderr)
    elif a.cache_put:
        rc.cache_put(rc.cache_key("runtime-snapshot", "--sha", sha, "--host", host), [out])
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
