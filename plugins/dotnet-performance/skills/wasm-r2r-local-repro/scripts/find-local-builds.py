#!/usr/bin/env python3
"""Find local dotnet/runtime builds on each side of a lab step, for the publish-shaped 2x2 compile (SKILL.md §6b).

The lab payload's crossgen2 is the linux-x64 package, which doesn't run on a Mac without Docker, so the crossgen2/JIT
side of the 2x2 usually comes from local browser builds. This searches every worktree of --repo (plus --worktrees and
--snapshots) for a wasm crossgen2 + cross-JIT build and places it against the step LO..HI (the lab's before and after
commits):

  before   the build contains none of the step's commits
  after    the build contains all of them
  inside   some (useful for bisecting)

Local builds don't stamp their commit, and a worktree's HEAD often moves after a build, so the built commit is the
HEAD reflog entry current when the artifacts were written (_repro_common.built_commit); snapshots record it in
`commit`. For each build it reports the codegen drift: commits that differ from the side's reference commit (LO for
before, HI for after) in the JIT, crossgen2 or the JIT-EE interface, branch commits included. 0 means the build's
crossgen2 emits what one built at the reference commit would. Uncommitted changes under those paths are flagged
(their state at build time is unknown).

If the step itself has no codegen commits, any build with 0 drift serves both sides, and the IL-only corner (A->B)
needs just that one build. Each build is also checked against the reference commit's JIT-EE interface GUID
(src/coreclr/inc/jiteeversionguid.h): a JIT and a crossgen2 from different GUIDs don't load together.

When the step has codegen commits and no exact "after" build exists, it prints the JIT-only route: build the wasm
JIT on the best before build with the step's src/coreclr/jit commits applied (build-jit-variant.py --apply), valid
only if the step doesn't change the JIT-EE GUID (#83957: #139014 changed it and broke the first attempt).

Usage:
  find-local-builds.py f2af56e2b3 a8353f322c                       # worktrees of ~/src/runtime ($RUNTIME_REPO)
  find-local-builds.py LO HI --repo ~/src/runtime --snapshots ~/snaps --all --json
Then: snapshot-browser-build.py <worktree> snaps/pre --codegen-only (and the after build), and r2r-compile.py --fx.
Python 3.7+, stdlib only.
"""
import argparse
import concurrent.futures as cf
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _repro_common as rc  # noqa: E402


def count(repo, *args):
    p = rc.git(repo, "rev-list", "--count", *args, check=False)
    return int(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip().isdigit() else None


def drift(repo, sha, ref, paths=()):
    """Commits in the symmetric difference sha...ref (optionally limited to paths)."""
    args = ["{}...{}".format(sha, ref)] + (["--"] + list(paths) if paths else [])
    return count(repo, *args)


GUID = "src/coreclr/inc/jiteeversionguid.h"


def same_file(repo, a, b, path=GUID):
    return rc.git(repo, "diff", "--quiet", a, b, "--", path, check=False).returncode == 0


def has_commit(repo, sha):
    return rc.git(repo, "cat-file", "-e", sha + "^{commit}", check=False).returncode == 0


def worktrees(repo):
    p = rc.git(repo, "worktree", "list", "--porcelain", check=False)
    return [ln[9:] for ln in (p.stdout or "").splitlines() if ln.startswith("worktree ")] or [repo]


def candidate_worktree(path):
    b = rc.browser_build(path)
    if not (b["crossgen2"] and b["jit"]):
        return None
    files = [os.path.join(b["crossgen2"], "crossgen2.dll"), b["jit"], b["corelib"]]
    sha, note = rc.built_commit(path, [f for f in files if f and os.path.exists(f)])
    st = rc.git(path, "status", "--porcelain", "-uno", "--", *rc.CODEGEN_PATHS, check=False).stdout or ""
    return {"kind": "worktree", "path": path, "built": sha, "note": note,
            "dirty_codegen": bool(st.strip()), "has": [k for k in ("fx", "corelib", "corerun") if b[k]]}


def candidate_snapshot(path):
    commit = os.path.join(path, "commit")
    if not (os.path.isfile(commit) and glob.glob(os.path.join(path, "crossgen2_inbuild", "*", "Release"))):
        return None
    with open(commit, encoding="utf-8") as f:
        sha = f.read().strip()
    patch = os.path.join(path, "dirty.patch")
    dirty = False
    if os.path.isfile(patch):
        with open(patch, encoding="utf-8", errors="replace") as f:
            dirty = any(ln.startswith("diff --git a/" + p) for ln in f for p in rc.CODEGEN_PATHS)
    has = (["fx"] if glob.glob(os.path.join(path, "fx", "*.dll")) else []) + \
        (["corerun"] if os.path.exists(os.path.join(path, "corerun.wasm")) else [])
    return {"kind": "snapshot", "path": path, "built": sha, "note": "", "dirty_codegen": dirty, "has": has}


def place(repo, c, lo, hi, n_step, main):
    sha = c["built"]
    if not has_commit(repo, sha):
        c.update(side="unknown", note=(c["note"] + "; " if c["note"] else "") + "commit not in --repo (fetch?)")
        return c
    missing = count(repo, "{}..{}".format(lo, hi), "^" + sha)
    c["side"] = "before" if missing == n_step else "after" if missing == 0 else "inside"
    ref = hi if c["side"] == "after" else lo
    c["ref"] = ref
    c["distance"] = drift(repo, sha, ref)
    c["codegen_drift"] = drift(repo, sha, ref, rc.CODEGEN_PATHS)
    c["branch_commits"] = count(repo, "{}..{}".format(main, sha)) if main else None
    c["jitee_matches_ref"] = same_file(repo, sha, ref)
    return c


def rank(c):
    return (c["codegen_drift"] if c.get("codegen_drift") is not None else 1 << 30, c["dirty_codegen"],
            not c.get("jitee_matches_ref", True), c.get("distance") or 0)


def jit_only_route(repo, lo, hi, best_before):
    """Advice for a JIT-only suspect when no exact after build exists: build the wasm JIT on the before build with
    the step's JIT commits applied. Valid only while the JIT-EE interface GUID is the same at the before build and
    across the step (a GUID change means crossgen2 must be rebuilt too)."""
    jit_commits = rc.git(repo, "rev-list", "--reverse", "{}..{}".format(lo, hi), "--", "src/coreclr/jit",
                         check=False).stdout.split()
    guid_step = [x for x in rc.git(repo, "rev-list", "{}..{}".format(lo, hi), "--", GUID, check=False).stdout.split()]
    lines = []
    if not jit_commits:
        return ["no src/coreclr/jit commit in the step: there is no JIT-only route"]
    if guid_step:
        return ["JIT-only route unavailable: the step changes the JIT-EE interface ({} {}), so crossgen2 must be "
                "built after it".format(GUID, ", ".join(x[:10] for x in guid_step))]
    if best_before is None:
        return ["JIT-only route: no before build to start from"]
    b = best_before
    if not same_file(repo, b["built"], lo):
        lines.append("!! {} has a different JIT-EE interface GUID than {} ({}): a JIT built from the step won't "
                     "load into its crossgen2; pick a build with matching GUID or build one at {}".format(
                         b["path"], lo[:10], GUID, lo[:10]))
        return lines
    wt = b["path"]
    head = rc.git(wt, "rev-parse", "HEAD", check=False).stdout.strip() if b["kind"] == "worktree" else ""
    lines.append("JIT-only route (the step's {} JIT commit(s), JIT-EE GUID unchanged):".format(len(jit_commits)))
    if b["kind"] == "worktree" and head and head != b["built"]:
        lines.append("  git -C {} checkout {}   # HEAD moved after the build; build the JIT from the built commit"
                     .format(wt, b["built"][:10]))
    src = wt if b["kind"] == "worktree" else "<a checkout at {}>".format(b["built"][:10])
    lines.append("  build-jit-variant.py {} base jits/".format(src))
    lines.append("  build-jit-variant.py {} with-step jits/ {}".format(
        src, " ".join("--apply " + x[:10] for x in jit_commits)))
    lines.append("  then r2r-compile.py --snapshot <snapshot of {}> --jit jits/jit-with-step.<ext> (one suspect at a "
                 "time: one --apply each)".format(b["path"]))
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("lo", help="the lab step's before commit (last good)")
    ap.add_argument("hi", help="the lab step's after commit (first bad)")
    ap.add_argument("--repo", default=os.environ.get("RUNTIME_REPO", os.path.expanduser("~/src/runtime")),
                    help="dotnet/runtime clone; all its worktrees are searched (default $RUNTIME_REPO or ~/src/runtime)")
    ap.add_argument("--worktrees", nargs="*", default=[], help="more runtime checkouts to search")
    ap.add_argument("--snapshots", nargs="*", default=[], help="directories holding snapshot-browser-build.py outputs")
    ap.add_argument("--main", default="origin/main", help="mainline ref for branch-commit counts (default origin/main)")
    ap.add_argument("--all", action="store_true", help="also list 'inside' and unplaceable builds")
    ap.add_argument("--top", type=int, default=5, help="builds listed per side (default 5)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    repo = os.path.abspath(os.path.expanduser(a.repo))
    for ref in (a.lo, a.hi):
        if not has_commit(repo, ref):
            sys.exit("{} isn't in {}; fetch first (git -C {} fetch origin main)".format(ref, repo, repo))
    lo = rc.git(repo, "rev-parse", a.lo + "^{commit}").stdout.strip()
    hi = rc.git(repo, "rev-parse", a.hi + "^{commit}").stdout.strip()
    n_step = count(repo, "{}..{}".format(lo, hi))
    if not n_step:
        sys.exit("{}..{} is empty: give the step's before commit first".format(a.lo, a.hi))
    step_cg = count(repo, "{}..{}".format(lo, hi), "--", *rc.CODEGEN_PATHS)
    main_ref = a.main if has_commit(repo, a.main) else None

    paths = sorted(set(worktrees(repo) + [os.path.abspath(os.path.expanduser(w)) for w in a.worktrees]))
    snaps = []
    for d in a.snapshots:
        d = os.path.abspath(os.path.expanduser(d))
        snaps += [d] if os.path.isfile(os.path.join(d, "commit")) else sorted(glob.glob(os.path.join(d, "*")))
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        found = [c for c in ex.map(candidate_worktree, paths) if c]
        found += [c for c in map(candidate_snapshot, snaps) if c]
        placed = list(ex.map(lambda c: place(repo, c, lo, hi, n_step, main_ref), found))

    if a.json:
        exact_after = [c for c in placed if c["side"] == "after" and c.get("codegen_drift") == 0
                       and not c["dirty_codegen"]]
        befores = sorted((c for c in placed if c["side"] == "before"), key=rank)
        route = jit_only_route(repo, lo, hi, befores[0] if befores else None) if step_cg and not exact_after else []
        json.dump({"lo": lo, "hi": hi, "step_commits": n_step, "step_codegen_commits": step_cg, "jit_only_route": route,
                   "builds": sorted(placed, key=lambda c: (c["side"], rank(c)))}, sys.stdout, indent=1)
        sys.stdout.write("\n")
        return 0
    print("step {}..{}: {} commits, {} touching the JIT/crossgen2/JIT-EE interface; {} builds with a wasm crossgen2 "
          "among {} worktrees and {} snapshot dirs".format(lo[:10], hi[:10], n_step, step_cg, len(found), len(paths),
                                                          len(snaps)))
    sides = ["before", "after"] + (["inside", "unknown"] if a.all else [])
    best = {}
    for side in sides:
        rows = sorted((c for c in placed if c["side"] == side), key=rank)
        print("\n{} ({}):".format(side, len(rows)))
        if rows:
            best[side] = rows[0]
        for c in rows[:a.top]:
            flags = ["codegen drift {}".format(c.get("codegen_drift"))] if "codegen_drift" in c else []
            if c.get("distance") is not None:
                flags.append("{} commits from {}".format(c["distance"], c["ref"][:10]))
            if c.get("branch_commits"):
                flags.append("{} off-main".format(c["branch_commits"]))
            if c["dirty_codegen"]:
                flags.append("DIRTY jit/crossgen2")
            if c.get("jitee_matches_ref") is False:
                flags.append("JIT-EE GUID differs from {}".format(c["ref"][:10]))
            if c["note"]:
                flags.append(c["note"])
            print("  {}  {:<9} {:<30} {}\n      {}".format(
                c["built"][:10], c["kind"], "+".join(["crossgen2"] + c["has"]), "; ".join(flags), c["path"]))
    exact = [c for c in placed if c.get("codegen_drift") == 0 and not c["dirty_codegen"]]
    exact_after = [c for c in exact if c["side"] == "after"]
    print()
    if step_cg == 0 and exact:
        print("The step has no codegen commits, so one build with 0 drift serves both crossgen2 rows; the IL-only "
              "corner (A->B) needs only it: {}".format(exact[0]["path"]))
    for side in ("before", "after"):
        c = best.get(side)
        if c and c.get("codegen_drift") == 0 and not c["dirty_codegen"]:
            print("{}: {} matches {}'s codegen".format(side, c["path"], c["ref"][:10]))
        elif c:
            print("{}: closest is {} ({} codegen commits apart); build {} for an exact match".format(
                side, c["path"], c.get("codegen_drift"), c.get("ref", "")[:10]))
        else:
            print("{}: no local build; build at {} (./build.sh clr+libs -os browser -c Release, then snapshot it)".format(
                side, (lo if side == "before" else hi)[:10]))
    if step_cg and not exact_after:
        print()
        for ln in jit_only_route(repo, lo, hi, best.get("before")):
            print(ln)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
