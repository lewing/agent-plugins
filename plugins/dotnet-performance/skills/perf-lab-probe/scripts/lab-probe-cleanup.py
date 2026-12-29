#!/usr/bin/env python3
"""List this user's probe branches ($PROBE_PREFIX-*) on the internal dotnet-runtime and
dotnet-performance mirrors. Deletes them only with --delete. Clean up when an investigation is finished.

Usage:
  lab-probe-cleanup.py [--match REGEX] [--branch NAME]...           list (default; nothing is deleted)
  lab-probe-cleanup.py --delete (--match REGEX | --branch NAME... | --all)

--match is searched in the branch name (without refs/heads/), e.g. --match '83946' or --match '-i83946-(ctl|rev)$'.
--branch takes a full name ($PROBE_PREFIX-ctl) or just the part after the prefix (ctl); repeatable.
--match and --branch combine (a branch matching either is selected), on both mirrors. --delete without either
needs --all, which deletes every $PROBE_PREFIX-* branch.
Python 3.7+, stdlib only; needs git and az (logged in).
"""
import argparse
import os
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lab_common as lab  # noqa: E402


def probe_refs(ls_remote_out, prefix):
    want = "refs/heads/{}-".format(prefix)
    return [ln.split()[1] for ln in ls_remote_out.splitlines()
            if len(ln.split()) == 2 and ln.split()[1].startswith(want)]


def other_prefixes(ls_remote_out, prefix):
    """{prefix: count} of the other '<namespace>/<word>-*' branch prefixes in prefix's namespace (e.g. lewing/)."""
    ns = prefix.rsplit("/", 1)[0] + "/" if "/" in prefix else ""
    out = {}
    for ln in ls_remote_out.splitlines():
        parts = ln.split()
        if len(parts) != 2 or not parts[1].startswith("refs/heads/" + ns):
            continue
        rest = parts[1][len("refs/heads/" + ns):]
        if parts[1].startswith("refs/heads/{}-".format(prefix)):
            continue
        if "-" in rest and "/" not in rest.split("-", 1)[0]:
            p = ns + rest.split("-", 1)[0]
            if p != prefix:
                out[p] = out.get(p, 0) + 1
    return out


def select_refs(refs, prefix, match=None, branches=None):
    """The refs selected by --match (regex searched in the branch name) or --branch (full name or the part after
    '<prefix>-'); all refs when neither is given."""
    if not match and not branches:
        return list(refs)
    rx = re.compile(match) if match else None
    names = set()
    for b in branches or []:
        b = b[len("refs/heads/"):] if b.startswith("refs/heads/") else b
        names.update((b, "{}-{}".format(prefix, b)))
    out = []
    for r in refs:
        name = r[len("refs/heads/"):]
        if name in names or (rx and rx.search(name)):
            out.append(r)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--delete", action="store_true", help="delete the selected branches (default: list only)")
    ap.add_argument("--match", metavar="REGEX", help="select branches whose name matches (re.search)")
    ap.add_argument("--branch", action="append", metavar="NAME",
                    help="select this branch (full name or the part after the prefix); repeatable")
    ap.add_argument("--all", action="store_true", help="with --delete and no --match/--branch: delete every probe branch")
    ap.add_argument("--prefix", default=lab.PROBE_PREFIX,
                    help="branch prefix to search (default $PROBE_PREFIX or <user>/viper: %(default)s)")
    a = ap.parse_args()
    prefix = a.prefix
    if a.match:
        try:
            re.compile(a.match)
        except re.error as e:
            ap.error("--match {!r}: {}".format(a.match, e))
    if a.delete and not (a.match or a.branch or a.all):
        ap.error("--delete needs --match REGEX or --branch NAME to pick an investigation's branches, "
                 "or --all to delete every {}-* branch".format(prefix))
    if a.all and (a.match or a.branch):
        ap.error("--all can't be combined with --match/--branch")
    failed, unmatched, total, others = False, set(a.branch or []), 0, {}
    print("prefix: {}-*".format(prefix))
    for url in (lab.RUNTIME_GIT, lab.PERF_GIT):
        heads = lab.git("ls-remote", "--heads", url, auth=True).stdout
        found = probe_refs(heads, prefix)
        total += len(found)
        for k, v in other_prefixes(heads, prefix).items():
            others[k] = others.get(k, 0) + v
        refs = select_refs(found, prefix, a.match, a.branch)
        for b in list(unmatched):
            if select_refs(found, prefix, branches=[b]):
                unmatched.discard(b)
        if not refs:
            print("{}: none{}".format(url, " selected ({} probe branch(es) total)".format(len(found))
                                       if found and (a.match or a.branch) else ""))
            continue
        print(url + ":")
        for r in refs:
            print("  " + r)
        if a.delete:
            # push needs a repository; use a throwaway one so this works from any directory
            tmp = tempfile.mkdtemp()
            try:
                lab.git("init", "-q", "--bare", tmp)
                p = lab.git("push", "-q", url, *[":" + r for r in refs], cwd=tmp, auth=True, check=False)
                if p.returncode == 0:
                    print("  deleted")
                else:
                    failed = True
                    print("  delete failed: " + (p.stderr or "").strip(), file=sys.stderr)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
    sys.stdout.flush()
    if not total and others:
        print("no {}-* branches; other prefixes on the mirrors: {} (pass --prefix or set PROBE_PREFIX)".format(
            prefix, ", ".join("{} ({})".format(k, v) for k, v in sorted(others.items()))), file=sys.stderr)
    for b in sorted(unmatched):
        print("warning: --branch {} matched nothing on either mirror".format(b), file=sys.stderr)
    if not a.delete:
        print("(list only; pass --delete with --match/--branch, or --all, to remove)")
    return 1 if failed else 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
