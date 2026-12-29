#!/usr/bin/env python3
"""Queue a dotnet-runtime-perf (pipeline 702) run of a modified dotnet/runtime commit on the real perf lab.

Usage:
  lab-probe-queue.py --runtime-repo PATH --base SHA --name NAME [changes...] [--perf-ref BRANCH] [--dry-run]

Changes applied on top of --base (any combination, in the order given):
  --revert SHA             git revert --no-edit SHA (the whole commit)
  --revert-path SHA:PATH   revert only PATH's changes from SHA (e.g. 1f6f3c0681e:src/coreclr/jit)
  --patch FILE             git apply FILE
  --v8 VERSION             set <linux_V8Version> in eng/testing/BrowserVersions.props (wasm lanes)
With no changes it queues --base as-is (a control run, e.g. to re-measure a main commit).

The commit is pushed to refs/heads/$PROBE_PREFIX-NAME on the internal dotnet-runtime mirror
(PROBE_PREFIX defaults to <user>/viper). --perf-ref selects a dotnet-performance branch on the
internal mirror (pin a perf commit or trim jobs there first; see references/probe-recipes.md).
Prints: NAME SHA build=<id> url=<build url>. Results land in Kusto with BuildName = the build number.
--dry-run builds and shows the probe commit locally but does not push or queue.
Python 3.7+, stdlib only; needs git, and az (logged in) unless --dry-run.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lab_common as lab  # noqa: E402


class Change(argparse.Action):
    def __call__(self, parser, ns, value, option_string=None):
        if option_string == "--patch":
            if not os.path.isfile(value):
                parser.exit(2, "patch not found: {}\n".format(value))
            value = os.path.abspath(value)
        ns.changes.append((option_string, value))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runtime-repo", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--name", required=True)
    for opt in ("--revert", "--revert-path", "--patch", "--v8"):
        ap.add_argument(opt, action=Change, dest="unused")
    ap.add_argument("--perf-ref")
    ap.add_argument("--dry-run", action="store_true")
    ap.set_defaults(changes=[])
    a = ap.parse_args()
    if not re.match(r"^[A-Za-z0-9._-]+$", a.name):
        ap.exit(2, "--name must be [A-Za-z0-9._-]+\n")

    repo = os.path.abspath(a.runtime_repo)
    branch = "{}-{}".format(lab.PROBE_PREFIX, a.name)
    w = tempfile.mkdtemp(prefix="probe-")
    os.rmdir(w)  # git worktree add wants to create it
    lab.git("worktree", "add", "-q", "--detach", w, a.base, cwd=repo)
    try:
        desc = []
        for op, arg in a.changes:
            if op == "--revert":
                lab.git("-c", "user.name=probe", "-c", "user.email=probe@localhost", "revert", "--no-edit", arg, cwd=w)
                desc.append("revert " + lab.git("log", "-1", "--format=%h", arg, cwd=w).stdout.strip())
            elif op == "--revert-path":
                sha, _, path = arg.partition(":")
                diff = subprocess.run([lab.tool("git"), "-C", w, "diff-tree", "-p", "--binary", "--no-color", "--no-ext-diff",
                                       "--src-prefix=a/", "--dst-prefix=b/", sha + "^", sha, "--", path],
                                      capture_output=True, check=True).stdout
                p = subprocess.run([lab.tool("git"), "-C", w, "apply", "-R", "--index"], input=diff, capture_output=True)
                if p.returncode != 0:
                    sys.exit("reverting {} failed: {}".format(arg, p.stderr.decode(errors="replace").strip()))
                desc.append("revert {} -- {}".format(sha, path))
            elif op == "--patch":
                lab.git("apply", "--index", arg, cwd=w)
                desc.append("patch " + os.path.basename(arg))
            elif op == "--v8":
                f = os.path.join(w, "eng", "testing", "BrowserVersions.props")
                with open(f, encoding="utf-8", newline="") as fh:
                    text = fh.read()
                new = re.sub(r"<linux_V8Version>[^<]*</linux_V8Version>",
                             "<linux_V8Version>{}</linux_V8Version>".format(arg), text)
                if "<linux_V8Version>{}<".format(arg) not in new:
                    sys.exit("failed to set V8 " + arg)
                with open(f, "w", encoding="utf-8", newline="") as fh:
                    fh.write(new)
                lab.git("add", f, cwd=w)
                desc.append("V8 " + arg)
        if lab.git("diff", "--cached", "--quiet", cwd=w, check=False).returncode != 0:
            name = lab.git("config", "user.name", cwd=repo, check=False).stdout.strip() or "probe"
            email = lab.git("config", "user.email", cwd=repo, check=False).stdout.strip() or "probe@localhost"
            lab.git("-c", "user.name=" + name, "-c", "user.email=" + email, "commit", "-q",
                    "-m", "DO NOT MERGE: perf lab probe " + a.name,
                    "-m", "Base {}; {}".format(a.base, " ".join(desc) or "no changes"), cwd=w)
        sha = lab.git("rev-parse", "HEAD", cwd=w).stdout.strip()
        print("probe {}: {} on {} [{}]".format(
            a.name, lab.git("log", "-1", "--format=%h %s", sha, cwd=w).stdout.strip(),
            lab.git("rev-parse", "--short", a.base, cwd=repo).stdout.strip(), " ".join(desc) or "control"))
        stat = lab.git("--no-pager", "diff", "--stat", a.base, sha, cwd=w).stdout.splitlines()
        print("\n".join(stat[-3:]))
        if a.dry_run:
            print("dry run: would push {} to {} and queue pipeline {}{}".format(
                sha, branch, lab.PIPELINE_ID, " with performance=" + a.perf_ref if a.perf_ref else ""))
            return 0
        lab.git("push", "-q", "-f", lab.RUNTIME_GIT, "{}:refs/heads/{}".format(sha, branch), cwd=w, auth=True)
        repos = {"self": {"refName": "refs/heads/" + branch}}
        if a.perf_ref:
            repos["performance"] = {"refName": a.perf_ref if a.perf_ref.startswith("refs/") else "refs/heads/" + a.perf_ref}
        resp = lab.ado_request("{}/_apis/pipelines/{}/runs?api-version=7.1".format(lab.ADO, lab.PIPELINE_ID),
                               method="POST", body={"resources": {"repositories": repos}})
        bid = resp.get("id") or "ERROR: " + str(resp.get("message"))
        print("{} {} build={} url={}/_build/results?buildId={}".format(a.name, sha, bid, lab.ADO, bid))
        return 0
    finally:
        lab.git("worktree", "remove", "--force", w, cwd=repo, check=False)
        shutil.rmtree(w, ignore_errors=True)


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
