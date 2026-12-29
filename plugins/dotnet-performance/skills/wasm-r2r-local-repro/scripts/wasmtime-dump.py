#!/usr/bin/env python3
"""Second opinion on ISA lowering: compile a module ahead of time with wasmtime (cross-compiling is
fine on any host), disassemble it, and write the same per-function layout as v8-dump-wasm-code.py
(DIR/<index>-<name>.cranelift.s + summary.json), so asm-diff.py can compare two builds.
This is Cranelift/Winch, NOT V8: use it to see what a function lowers to on x64, not to explain V8 timings.

Usage:
  wasmtime-dump.py --out DIR [--target x86_64-unknown-linux-gnu] [--compiler cranelift|winch] [--select REGEX] [--clif] MODULE.wasm
--clif also writes Cranelift IR to DIR/clif/. Needs wasmtime on PATH (https://wasmtime.dev).
Python 3.7+, stdlib only.
"""
import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import _repro_common as rc  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--target", default="x86_64-unknown-linux-gnu")
    ap.add_argument("--compiler", choices=["cranelift", "winch"], default="cranelift")
    ap.add_argument("--select")
    ap.add_argument("--clif", action="store_true")
    ap.add_argument("module")
    a = ap.parse_args()
    wt = rc.need("wasmtime", "install from https://wasmtime.dev")
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    extra = []
    if a.clif:
        os.makedirs(os.path.join(out, "clif"), exist_ok=True)
        extra = ["--emit-clif", os.path.join(out, "clif")]
    cwasm = os.path.join(out, "module.cwasm")
    # enable the proposals .NET wasm uses; older wasmtime ignores unknown ones with a warning
    subprocess.run([wt, "compile", "--target", a.target, "-C", "compiler=" + a.compiler, "-W", "all-proposals=y"]
                   + extra + [a.module, "-o", cwasm], check=True)
    raw = os.path.join(out, "raw.txt")
    with open(raw, "w", encoding="utf-8") as f:
        subprocess.run([wt, "objdump", "--addresses", "--bytes", cwasm], stdout=f, check=True)
    version = subprocess.run([wt, "--version"], capture_output=True, encoding="utf-8", errors="replace").stdout.split()
    split = [sys.executable, os.path.join(HERE, "wasm-code-split.py"), raw, "--out", out,
             "--format", "wasmtime-" + a.compiler,
             "--meta", "engine=wasmtime " + (version[1] if len(version) > 1 else "?"),
             "--meta", "target=" + a.target, "--meta", "compiler=" + a.compiler]
    if a.select:
        split += ["--select", a.select]
    rc_ = subprocess.run(split).returncode
    os.remove(cwasm)
    return rc_


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
