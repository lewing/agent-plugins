#!/usr/bin/env python3
"""Function-level diff of two wasm modules with index/address normalization.

Answers "is the hot code byte-identical between build A and build B?" after
link-order noise is removed. Function, type, global and data indices and
memory offsets shift whenever anything else in the module changes. This
script normalizes them, then compares function bodies by name.

Inputs can be .wasm (printed with `wasm-tools print`, or `wasm2wat` as a
fallback) or already-printed .wat text. Functions are matched by their name
section names ($name). Unnamed functions ((;N;)) are matched by index, which
is only meaningful when the modules are near-identical.

Usage:
  wat-diff.py A.wasm B.wasm                        # summary
  wat-diff.py A.wasm B.wasm --filter 'Overhead|ILogB' --list 20
  wat-diff.py A.wasm B.wasm --show 'Runnable_0__Overhead'   # unified diff of matching functions
  wat-diff.py A.wat B.wat --keep-consts            # don't normalize i32/i64.const (exact constants)
"""
import argparse
import difflib
import os
import re
import shutil
import subprocess
import sys

FUNC_RE = re.compile(r'^  \(func (\$"(?:[^"\\]|\\.)*"|\$\S+|\(;\d+;\))')
NORMALIZERS = [
    (re.compile(r"\(;\d+;\)"), ""),
    (re.compile(r"\(type \d+\)"), "(type T)"),
    (re.compile(r"\boffset=\d+"), "offset=N"),
    (re.compile(r"\b(call|return_call|ref\.func|global\.get|global\.set|table\.get|table\.set|call_indirect|return_call_indirect|memory\.init|data\.drop) \d+\b"), r"\1 N"),
]
CONST_RE = re.compile(r"\b(i32|i64)\.const -?\d+\b")


def to_wat(path):
    if not path.endswith(".wasm"):
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    for tool, args in (("wasm-tools", ["print"]), ("wasm2wat", ["--enable-all"])):
        exe = shutil.which(tool)
        if exe:
            p = subprocess.run([exe, *args, path], capture_output=True, encoding="utf-8", errors="replace")
            if p.returncode == 0:
                return p.stdout
    sys.exit("need wasm-tools (cargo install wasm-tools) or wabt's wasm2wat to print .wasm input")


def functions(text, keep_consts):
    funcs, order, name, buf = {}, [], None, []
    for line in text.splitlines(keepends=True):
        m = FUNC_RE.match(line)
        ends_func = name is not None and not line.startswith("   ") and line.strip() != ""
        if m or ends_func:
            if name is not None:
                funcs[name] = "".join(buf)
            name, buf = None, []
            if not m:
                continue
            name = m.group(1)
            if name.startswith("(;"):
                name = f"#{name[2:-2]}"
            order.append(name)
        if name is None:
            continue
        for rx, rep in NORMALIZERS:
            line = rx.sub(rep, line)
        if not keep_consts:
            line = CONST_RE.sub(r"\1.const N", line)
        buf.append(line)
    if name is not None:
        funcs[name] = "".join(buf)
    return funcs


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--filter", help="regex: only consider functions whose name matches")
    ap.add_argument("--list", type=int, default=0, help="list up to N differing / added / removed names")
    ap.add_argument("--show", help="regex: print a unified diff for each matching function")
    ap.add_argument("--keep-consts", action="store_true", help="compare i32/i64.const values exactly")
    a = ap.parse_args()

    fa, fb = functions(to_wat(a.a), a.keep_consts), functions(to_wat(a.b), a.keep_consts)
    if a.filter:
        rx = re.compile(a.filter)
        fa = {k: v for k, v in fa.items() if rx.search(k)}
        fb = {k: v for k, v in fb.items() if rx.search(k)}
    common = sorted(set(fa) & set(fb))
    differ = [k for k in common if fa[k] != fb[k]]
    only_a, only_b = sorted(set(fa) - set(fb)), sorted(set(fb) - set(fa))

    print(f"A: {os.path.basename(a.a)}  functions={len(fa)}  normalized_bytes={sum(map(len, fa.values()))}")
    print(f"B: {os.path.basename(a.b)}  functions={len(fb)}  normalized_bytes={sum(map(len, fb.values()))}")
    print(f"common={len(common)}  identical={len(common) - len(differ)}  differ={len(differ)}  "
          f"onlyA={len(only_a)}  onlyB={len(only_b)}")
    if a.list:
        for label, names in (("differ", differ), ("onlyA", only_a), ("onlyB", only_b)):
            for k in names[:a.list]:
                print(f"  {label:6} {k[:140]}")
    if a.show:
        rx = re.compile(a.show)
        for k in [k for k in sorted(set(fa) | set(fb)) if rx.search(k)]:
            sys.stdout.writelines(difflib.unified_diff(
                fa.get(k, "").splitlines(keepends=True), fb.get(k, "").splitlines(keepends=True),
                fromfile=f"A {k}", tofile=f"B {k}"))
    sys.exit(0)


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
