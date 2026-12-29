#!/usr/bin/env python3
"""Dump V8's machine code for wasm functions, one file per function plus DIR/summary.json (wasm-code-split.py).

Usage:
  v8-dump-wasm-code.py --d8 D8 --out DIR [--tier turbofan|liftoff] [--select REGEX] [--index N] [--flags "..."] compile MODULE.wasm
  v8-dump-wasm-code.py --d8 D8 --out DIR [--tier ...] [--select REGEX] [--flags "..."] run -- D8_ARGS...

Always passes --no-debug-code (a debug d8 otherwise inserts assertion code).
  compile: eagerly compile a module without instantiating it (--no-wasm-lazy-compilation); no imports
           needed. Note TurboFan's speculative inlining needs runtime feedback, which compile mode doesn't have.
  run:     run a real app and dump what actually got compiled with runtime feedback (feedback-driven
           inlining, as in the lab). The corerun.js host needs Node (it requires node:fs/node:path), so
           pass node as --d8: `--d8 node run -- corerun.js -c DIR DIR/bench.dll 3 50ms`.
           That's Node's V8 version and host arch, not the lab's; use it for tier-up/inlining behaviour,
           and compile mode with the lab's d8 for version-exact x64 code. --tier liftoff uses --liftoff-only.
--index N keeps one function index (also passed as --print-wasm-code-function-index, which 15.7 ignores
in compile mode; filtering happens in the splitter). Eager compile is fast even for big modules: the
2.5 MB System.Security.Cryptography.wasm took ~11 s under a Rosetta x64 debug d8.
Needs a d8 with a disassembler: get-d8.py --flavor dbg. An x86_64-only d8 on Apple silicon is run
under `arch -x86_64` automatically (disassembly only; don't time it).
compile: forces the tier. run turbofan: lets dynamic tiering happen (Liftoff collects the feedback that
speculative inlining needs) and keeps only the TurboFan blocks. Never --liftoff --no-wasm-tier-up.
Python 3.7+, stdlib only.
"""
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import _repro_common as rc  # noqa: E402


def v8_flags(mode, tier, index=None, extra=""):
    flags = ["--no-debug-code", "--print-wasm-code"]
    if tier == "turbofan" and mode == "compile":
        flags.append("--no-liftoff")
    elif tier == "liftoff":
        flags.append("--liftoff-only")
    if index is not None:
        flags.append("--print-wasm-code-function-index={}".format(index))
    if extra:
        flags += shlex.split(extra, posix=not rc.WINDOWS)
    return flags


def compile_js(wasm_path):
    """d8 script that compiles (not instantiates) the module; json.dumps escapes Windows backslashes."""
    return "new WebAssembly.Module(readbuffer({}));\n".format(json.dumps(wasm_path))


def resolve(exe):
    if os.path.sep in exe or (rc.WINDOWS and "/" in exe) or os.path.isfile(exe):
        return os.path.abspath(exe)
    p = shutil.which(exe)
    if not p:
        sys.exit("not found: " + exe)
    return p


def version_of(cmd, exe):
    if os.path.basename(exe).lower().startswith("node"):
        v8 = subprocess.run(cmd + ["-p", "process.versions.v8"], capture_output=True, encoding="utf-8", errors="replace").stdout.strip()
        node = subprocess.run(cmd + ["--version"], capture_output=True, encoding="utf-8", errors="replace").stdout.strip()
        return "{} (node {})".format(v8, node)
    out = subprocess.run(cmd + ["--version"], capture_output=True, encoding="utf-8", errors="replace").stdout
    m = re.search(r"^V8 version (\S+)", out, re.M)
    return m.group(1) if m else ""


def main():
    argv = sys.argv[1:]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--d8", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--tier", choices=["turbofan", "liftoff"], default="turbofan")
    ap.add_argument("--select")
    ap.add_argument("--index", type=int)
    ap.add_argument("--flags", default="")
    ap.add_argument("mode", choices=["compile", "run"])
    ap.add_argument("rest", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    rest = a.rest[1:] if a.rest[:1] == ["--"] else a.rest
    if a.mode == "compile" and len(rest) != 1:
        ap.error("compile takes exactly one MODULE.wasm")
    if a.mode == "run" and not rest:
        ap.error("run needs D8_ARGS after --")

    d8 = resolve(a.d8)
    prefix = ["arch", "-x86_64"] if rc.needs_rosetta(d8) else []
    flags = v8_flags(a.mode, a.tier, a.index, a.flags)
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    raw = os.path.join(out, "raw.txt")
    cmd = prefix + [d8]
    if a.mode == "compile":
        js = os.path.join(out, "compile.js")
        with open(js, "w", encoding="utf-8") as f:
            f.write(compile_js(os.path.abspath(rest[0])))
        with open(raw, "w", encoding="utf-8", errors="replace") as f:
            p = subprocess.run(cmd + flags + ["--no-wasm-lazy-compilation", js], stdout=f, stderr=subprocess.STDOUT)
        if p.returncode != 0:
            with open(raw, encoding="utf-8", errors="replace") as f:
                sys.stderr.write("".join(f.readlines()[-5:]))
            sys.exit(1)
    else:
        with open(raw, "w", encoding="utf-8", errors="replace") as f:
            p = subprocess.run(cmd + flags + rest, stdout=f, stderr=subprocess.STDOUT)
        if p.returncode != 0:
            print("d8 exited non-zero (continuing; see {})".format(raw), file=sys.stderr)

    archs = rc.binary_archs(d8)
    arch = "x86_64" if prefix else (sorted(archs)[0] if len(archs) == 1 else ",".join(sorted(archs)))
    split = [sys.executable, os.path.join(HERE, "wasm-code-split.py"), raw, "--out", out, "--tier", a.tier,
             "--meta", "v8=" + version_of(cmd, d8), "--meta", "arch=" + arch, "--meta", "mode=" + a.mode,
             "--meta", "flags=" + " ".join(flags)]
    if a.select:
        split += ["--select", a.select]
    if a.index is not None:
        split += ["--index", str(a.index)]
    return subprocess.run(split).returncode


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
