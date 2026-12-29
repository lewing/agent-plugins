#!/usr/bin/env python3
"""Run an r2r-compile.py output directory with corerun under Node (corerun.js needs Node, not d8).

Usage:
  run-corerun.py DIR [APP.dll] [-- app args...]
Extra Node/V8 flags: NODE_FLAGS="--no-liftoff --trace-wasm-inlining" (env var), or --node-flags "...".
Python 3.7+, stdlib only.
"""
import os
import shlex
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _repro_common as rc  # noqa: E402


def build_cmd(node, directory, app="bench.dll", app_args=(), node_flags=""):
    d = os.path.abspath(directory)
    flags = shlex.split(node_flags, posix=not rc.WINDOWS) if node_flags else []
    return [node, "--experimental-wasm-exnref", "--stack-size=8192"] + flags + \
           ["corerun.js", "-c", d, os.path.join(d, app)] + list(app_args)


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if argv else 2
    node_flags = os.environ.get("NODE_FLAGS", "")
    if argv[0] == "--node-flags":
        node_flags, argv = argv[1], argv[2:]
    directory, rest = argv[0], argv[1:]
    app = "bench.dll"
    if rest and rest[0] != "--":
        app, rest = rest[0], rest[1:]
    if rest and rest[0] == "--":
        rest = rest[1:]
    env = dict(os.environ, DOTNET_SYSTEM_GLOBALIZATION_INVARIANT="1")
    cmd = build_cmd(rc.need("node"), directory, app, rest, node_flags)
    return subprocess.run(cmd, cwd=os.path.abspath(directory), env=env).returncode


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main(sys.argv[1:]))
