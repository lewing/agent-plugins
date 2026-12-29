#!/usr/bin/env python3
"""Shrink a wasm module to a few functions without changing what those functions look like to an engine.

Every function body that isn't selected becomes `unreachable`; types, imports, the table, memory,
globals, elements, data and function indices stay as they are. So the kept functions still validate
and V8/wasmtime compile them exactly as they would in the full module (an R2R module calls everything
through call_indirect, so there's no cross-function inlining to lose in compile mode). Eagerly
compiling the stub takes seconds, where a whole System.Private.CoreLib takes minutes under a Rosetta
x64 debug d8.

Usage:
  wasm-stub-module.py MODULE.wasm --out STUB.wasm (--select REGEX | --names FILE) [--list]

--names FILE: one regex per line (e.g. from dasm-changed-methods.py --regex). Needs wasm-tools.
--list prints the kept function names. Exit 2 if nothing matched.
"""
import argparse
import re
import subprocess
import sys

FUNC_RE = re.compile(r"^  \(func (\$(?:\"(?:[^\"\\]|\\.)*\"|\S+))")
CLOSE = "  )"


def func_name(header):
    m = FUNC_RE.match(header)
    if not m:
        return None
    n = m.group(1)[1:]
    return n[1:-1] if n.startswith('"') else n


def split_funcs(wat_lines):
    """Yield ('other', [line]) or ('func', name, [lines]) from `wasm-tools print` output."""
    i, n = 0, len(wat_lines)
    while i < n:
        line = wat_lines[i]
        if line.startswith("  (func"):
            j = i
            # one-line func: "  (func $x (type 0))" or header + body + "  )"
            if line.rstrip().endswith(")") and line.count("(") == line.count(")"):
                yield ("func", func_name(line), [line])
                i += 1
                continue
            while j + 1 < n and wat_lines[j + 1].rstrip("\n") != CLOSE:
                j += 1
            yield ("func", func_name(line), wat_lines[i:j + 2])
            i = j + 2
        else:
            yield ("other", None, [line])
            i += 1


def body_ops(lines):
    """Instruction lines of a func block (no header, locals or closing paren)."""
    return [l.strip() for l in lines[1:-1] if l.strip() and not l.strip().startswith("(local")]


def stub_wat(wat_text, keep):
    """Return (new_wat_text, {name: ops}) keeping functions where keep(name) is true."""
    out, kept = [], {}
    for kind, name, lines in split_funcs(wat_text.splitlines()):
        if kind == "func" and len(lines) > 1:
            if name is not None and keep(name):
                kept[name] = body_ops(lines)
                out.extend(lines)
            else:
                # keep the signature line (params/results); drop locals and body
                out.extend([lines[0], "    unreachable", CLOSE])
        else:
            out.extend(lines)
    return "\n".join(out) + "\n", kept


def compile_matcher(select=None, names_file=None):
    rxs = []
    if select:
        rxs.append(re.compile(select))
    if names_file:
        with open(names_file, encoding="utf-8") as f:
            rxs += [re.compile(l.strip()) for l in f if l.strip() and not l.startswith("#")]
    return lambda n: any(r.search(n) for r in rxs)


def wasm_to_wat(path):
    return subprocess.run(["wasm-tools", "print", path], check=True, capture_output=True, encoding="utf-8", errors="replace").stdout


def wat_to_wasm(text, out):
    subprocess.run(["wasm-tools", "parse", "-", "-o", out], input=text, check=True, encoding="utf-8", errors="replace")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("module")
    ap.add_argument("--out", required=True)
    ap.add_argument("--select")
    ap.add_argument("--names")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if not a.select and not a.names:
        ap.error("need --select or --names")
    text, kept = stub_wat(wasm_to_wat(a.module), compile_matcher(a.select, a.names))
    if not kept:
        print("no function matched", file=sys.stderr)
        return 2
    wat_to_wasm(text, a.out)
    print(f"kept {len(kept)} function(s) -> {a.out}", file=sys.stderr)
    if a.list:
        print("\n".join(sorted(kept)))
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
