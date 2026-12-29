#!/usr/bin/env python3
"""Build only the wasm cross-JIT (~1 min: build clr.wasmjit -c Release), optionally with the
src/coreclr/jit changes of each REVERT_SHA reverted (or of each --apply SHA applied, to add a suspect to an
older tree), and copy it to OUT_DIR/jit-LABEL.<ext>
(.dylib / .so / .dll). The JIT tree is restored afterwards. Requires a clean src/coreclr/jit
(refuses otherwise), because a dirty tree silently leaks a change into the "baseline" variant.

Usage:
  build-jit-variant.py RUNTIME_REPO LABEL OUT_DIR [REVERT_SHA...]
  build-jit-variant.py ~/src/runtime base   jits/
  build-jit-variant.py ~/src/runtime no-vip jits/ 1f6f3c0681e
  build-jit-variant.py ~/src/runtime with-138710 jits/ --apply 5c1f0e2a7b   # before build + the suspect's JIT change
--apply suits a JIT-only suspect when no local build exists after the step (find-local-builds.py suggests it). The
JIT must still match the crossgen2 it's loaded into: a suspect range that changes the JIT-EE interface
(src/coreclr/inc/jiteeversionguid.h) needs a crossgen2 built from it too.
Uses build.cmd on Windows, build.sh elsewhere. Python 3.7+, stdlib only.

Optional artifact cache (perf-lab-probe's perf-cache.py): with DOTNET_PERF_CACHE set, a JIT already
cached for this HEAD, host and revert set (key wasmjit/SHA-HOST-noREVERT...) is copied instead of
built. --cache-put stores a fresh build.
"""
import argparse
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _repro_common as rc  # noqa: E402

JIT = "src/coreclr/jit"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo")
    ap.add_argument("label")
    ap.add_argument("out")
    ap.add_argument("reverts", nargs="*")
    ap.add_argument("--apply", action="append", default=[], metavar="SHA",
                    help="apply this commit's src/coreclr/jit changes (repeatable, in order)")
    ap.add_argument("--cache-put", action="store_true", help="store the built JIT in the artifact cache")
    a = ap.parse_args()
    r = os.path.abspath(a.repo)
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    if rc.git(r, "status", "--porcelain", "--", JIT).stdout.strip():
        sys.exit("{} is dirty (or has untracked files) in {}; commit, stash or clean first".format(JIT, r))
    bindir, lib = rc.wasm_jit_lib()
    dest = os.path.join(out, "jit-{}{}".format(a.label, os.path.splitext(lib)[1]))
    info = "base {}\n".format(rc.git(r, "rev-parse", "HEAD").stdout.strip()) + "".join(
        "applied {}\n".format(s) for s in a.apply) + "".join("reverted {}\n".format(s) for s in a.reverts)
    for sha in a.apply:
        if rc.git(r, "diff", "--quiet", sha + "^", sha, "--", "src/coreclr/inc/jiteeversionguid.h",
                  check=False).returncode != 0:
            print("warning: {} changes the JIT-EE interface GUID: this JIT won't load into {}'s crossgen2; build "
                  "crossgen2 with it instead".format(sha, r), file=sys.stderr)
    key = None
    if a.apply and rc.cache_active(a.cache_put):
        print("not using the cache: --apply variants have no cache key", file=sys.stderr)
    elif rc.cache_active(a.cache_put):
        full = [rc.git(r, "rev-parse", s + "^{commit}").stdout.strip() for s in a.reverts]
        key = rc.cache_key("wasmjit", "--sha", info.split()[1], "--host", "-".join(rc.host()),
                           *[x for s in full for x in ("--revert", s)])
        hit = rc.cache_get(key)
        if hit and os.path.isfile(os.path.join(hit, lib)):
            shutil.copy2(os.path.join(hit, lib), dest)
            with open(os.path.join(out, "jit-{}.txt".format(a.label)), "w", encoding="utf-8") as f:
                f.write(info)
            print(dest)
            return 0
    try:
        for sha in a.apply:
            rc.apply_paths(r, sha, [JIT])
            print("applied {} changes of {}".format(JIT, rc.git(r, "log", "-1", "--format=%h %s", sha).stdout.strip()))
        for sha in a.reverts:
            rc.revert_paths(r, sha, [JIT])
            print("reverted {} changes of {}".format(JIT, rc.git(r, "log", "-1", "--format=%h %s", sha).stdout.strip()))
        log = os.path.join(out, "jit-{}.log".format(a.label))
        rc.run_logged([rc.build_script(r), "clr.wasmjit", "-c", "Release"], log, cwd=r)
    finally:
        rc.restore_paths(r, [JIT])
    built = os.path.join(r, "artifacts", "bin", "coreclr", bindir, lib)
    shutil.copy2(built, dest)
    with open(os.path.join(out, "jit-{}.txt".format(a.label)), "w", encoding="utf-8") as f:
        f.write(info)
    if a.cache_put and key and rc.git(r, "diff", "--quiet", "HEAD", check=False).returncode != 0:
        print("not caching: {} has uncommitted changes outside the reverts, so HEAD doesn't describe this JIT".format(r),
              file=sys.stderr)
    elif a.cache_put and key:
        with tempfile.TemporaryDirectory() as t:
            with open(os.path.join(t, "jit.txt"), "w", encoding="utf-8") as f:
                f.write(info)
            rc.cache_put(key, [built, os.path.join(t, "jit.txt")], ["label=" + a.label])
    print(dest)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
