#!/usr/bin/env python3
"""For suspects that only change managed CoreLib code (src/libraries/System.Private.CoreLib,
src/coreclr/System.Private.CoreLib, or src/libraries/Common/src compiled into it): rebuild only
CoreLib for browser (build clr.corelib -os browser -c Release) with each REVERT_SHA's non-test src/
changes reverted, and copy it to OUT_DIR/corelib-LABEL.dll. Then pass it to r2r-compile.py --corelib,
together with a snapshot taken from the same worktree, so you avoid a second full browser build (~17 GB).

RUNTIME_REPO must already have a full browser Release build (the one you snapshot). The reverted paths
are restored afterwards; refuses to start if they are dirty or have untracked files.

Usage:
  build-corelib-variant.py RUNTIME_REPO LABEL OUT_DIR [REVERT_SHA...]
  build-corelib-variant.py ~/src/runtime base       corelibs/
  build-corelib-variant.py ~/src/runtime no-137490  corelibs/ ca14deab2f
Uses build.cmd on Windows, build.sh elsewhere. Python 3.7+, stdlib only.
"""
import argparse
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _repro_common as rc  # noqa: E402

SKIP = re.compile(r"/tests?/|\.md$")


def src_paths(names):
    """Non-test files under src/ from `git diff-tree --name-only` output."""
    return [f for f in names if f.startswith("src/") and not SKIP.search(f)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo")
    ap.add_argument("label")
    ap.add_argument("out")
    ap.add_argument("reverts", nargs="*")
    a = ap.parse_args()
    r = os.path.abspath(a.repo)
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    il = os.path.join(r, "artifacts", "bin", "coreclr", "browser.wasm.Release", "IL", "System.Private.CoreLib.dll")
    if not os.path.isfile(il):
        sys.exit("no browser Release build in {} (missing {}); build it first: build clr+libs -os browser -c Release"
                 .format(r, il))
    per_sha = {}
    for sha in a.reverts:
        names = rc.git(r, "diff-tree", "--no-commit-id", "-r", "--name-only", sha + "^", sha).stdout.split()
        per_sha[sha] = src_paths(names)
        if not per_sha[sha]:
            sys.exit("{} changes nothing under src/ outside tests".format(sha))
    paths = sorted({p for ps in per_sha.values() for p in ps})
    if paths and rc.git(r, "status", "--porcelain", "--", *paths).stdout.strip():
        sys.exit("reverted paths are dirty in {}; commit, stash or clean first".format(r))
    try:
        for sha in a.reverts:
            rc.revert_paths(r, sha, per_sha[sha])
            print("reverted {} ({} file(s))".format(rc.git(r, "log", "-1", "--format=%h %s", sha).stdout.strip(),
                                                    len(per_sha[sha])))
        log = os.path.join(out, "corelib-{}.log".format(a.label))
        rc.run_logged([rc.build_script(r), "clr.corelib", "-os", "browser", "-c", "Release"], log, cwd=r)
    finally:
        if paths:
            rc.restore_paths(r, paths)
    dest = os.path.join(out, "corelib-{}.dll".format(a.label))
    shutil.copy2(il, dest)
    with open(os.path.join(out, "corelib-{}.txt".format(a.label)), "w", encoding="utf-8") as f:
        f.write("base {}\n".format(rc.git(r, "rev-parse", "HEAD").stdout.strip()))
        f.writelines("reverted {}\n".format(s) for s in a.reverts)
    print(dest)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
