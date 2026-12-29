#!/usr/bin/env python3
"""Run git against the internal AzDO mirrors with an `az` token that never appears in argv or output.

Usage:
  lab-git.py [-C DIR] GIT_ARGS...
In GIT_ARGS, {RUNTIME_GIT}, {PERF_GIT} and {PROBE_PREFIX} are replaced by the internal dotnet-runtime
and dotnet-performance mirror URLs and your probe branch prefix. Example (pin a perf commit):
  lab-git.py -C ~/src/performance push -f {PERF_GIT} <perf-sha>:refs/heads/{PROBE_PREFIX}-perfpin-<short>
  lab-git.py ls-remote --heads {RUNTIME_GIT} "refs/heads/{PROBE_PREFIX}-*"
Python 3.7+, stdlib only; needs git and az (logged in).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lab_common as lab  # noqa: E402


def expand(args):
    values = {"RUNTIME_GIT": lab.RUNTIME_GIT, "PERF_GIT": lab.PERF_GIT, "PROBE_PREFIX": lab.PROBE_PREFIX}
    out = []
    for a in args:
        for k, v in values.items():
            a = a.replace("{" + k + "}", v)
        out.append(a)
    return out


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv else 2
    cwd = None
    if argv[0] == "-C":
        cwd, argv = argv[1], argv[2:]
    return lab.git(*expand(argv), cwd=cwd, check=False, capture=False, auth=True).returncode


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main(sys.argv[1:]))
