#!/usr/bin/env python3
"""List the methods whose wasm JIT disassembly differs between two .dasm sets, and map them to R2R
wasm function-name regexes for x64-asmdiffs.py / wasm-stub-module.py --names.

Inputs (BASE and DIFF are both files or both directories):
  - superpmi.py asmdiffs -target_arch wasm output: the base/ and diff/ directories of per-context
    .dasm files (paired by file name)
  - crossgen2 JitStdOutFile dumps, one per JIT: `--codegenopt:JitDisasm=<pattern>
    --codegenopt:JitStdOutFile=base.dasm` (methods paired by their "Assembly listing for method" name)

Normalization drops IN#### prefixes, `;; offset=` and other comments, reloc addresses and big
immediates (symbol handles for call_indirect types, globals and callees differ from run to run), so
what's left is the instruction stream.

Why it can't feed d8 directly: wasm JitDisasm is WAT-like text without the function's own signature,
and call_indirect / global.get print SuperPMI symbol handles instead of type and global indices, so it
doesn't reassemble into a valid module. Recompile the changed methods with crossgen2 and both JITs, then
run x64-asmdiffs.py on those modules with --names from this script's --regex output.

This is also the codegen-diff route when the R2R modules have no wasm name section (lab-style
composites): dump both JITs' listings with crossgen2 `--codegenopt:JitDisasm=<pattern>
--codegenopt:JitStdOutFile=<f>.dasm --parallelism:1` and diff those. --ops prints, per changed method,
the byte/instruction totals and the deltas of the opcodes that usually explain a change (linear-memory
loads/stores, locals, calls, globals, loops, branches), e.g. #137473's LinkedList<int>.Find: i32.load 15->7.

Usage:
  dasm-changed-methods.py BASE DIFF [--regex] [--prefix ASM_PREFIX]
  dasm-changed-methods.py BASE DIFF --ops [--select REGEX]
Output: TSV `method  base_bytes  diff_bytes  regex`, just the regexes with --regex, or the --ops report.
"""
import argparse
import collections
import os
import re
import sys

HEADER_RE = re.compile(r"^; Assembly listing for method (.+?) \(([^()]*)\)\s*$")
TOTAL_RE = re.compile(r"^; Total bytes of code (\d+)")
NORMALIZERS = [
    (re.compile(r"^IN[0-9a-f]{4}:\s*"), ""),
    (re.compile(r"\s*;;.*$"), ""),
    (re.compile(r"reloc 0x[0-9a-fA-F]+"), "reloc R"),
    (re.compile(r"\b(call_indirect|global\.get|global\.set|call|return_call) \d{5,}"), r"\1 H"),
    (re.compile(r"\bi(32|64)\.const -?\d{5,}"), r"i\1.const H"),
]


def split_methods(text):
    """{method: (bytes or None, [normalized instruction lines])} from a .dasm text."""
    out, cur, body, size = {}, None, [], None
    for raw in text.splitlines():
        m = HEADER_RE.match(raw)
        if m:
            if cur:
                out[cur] = (size, body)
            cur, body, size = m.group(1), [], None
            continue
        t = TOTAL_RE.match(raw)
        if t:
            size = int(t.group(1))
            continue
        if cur is None or not raw.strip() or raw.lstrip().startswith(";"):
            continue
        line = raw.strip()
        for rx, rep in NORMALIZERS:
            line = rx.sub(rep, line)
        if line:
            body.append(re.sub(r"\s+", " ", line))
    if cur:
        out[cur] = (size, body)
    return out


def load(path):
    if os.path.isdir(path):
        res = {}
        for fn in sorted(os.listdir(path)):
            if fn.endswith(".dasm"):
                with open(os.path.join(path, fn), encoding="utf-8", errors="replace") as f:
                    res.update(split_methods(f.read()))
        return res
    with open(path, encoding="utf-8", errors="replace") as f:
        return split_methods(f.read())


OPS = ["i32.load", "i32.store", "i64.load", "i64.store", "f32.load", "f64.load", "v128.load", "v128.store",
       "local.get", "local.set", "local.tee", "global.get", "global.set", "call", "call_indirect", "loop", "br_if", "br"]


def op_counts(body):
    """Opcode -> count from normalized listing lines (first token; labels and directives skipped)."""
    c = collections.Counter()
    for line in body:
        tok = line.split(" ", 1)[0]
        if tok.endswith(":") or tok in ("code.size", "local.cnt") or tok.startswith("local["):
            continue
        c[tok] += 1
    return c


def ops_report(changed, b, d, select=None):
    rx = re.compile(select) if select else None
    lines = []
    for m, p, q in changed:
        if rx and not rx.search(m):
            continue
        if m not in b or m not in d:
            lines.append("{}\n   only in {}".format(m, "base" if m in b else "diff"))
            continue
        ca, cb = op_counts(b[m][1]), op_counts(d[m][1])
        delta = ", ".join("{} {}->{}".format(k, ca[k], cb[k]) for k in OPS if ca[k] != cb[k])
        lines.append("{}\n   bytes {}->{}  instrs {}->{}  {}".format(
            m, p if p is not None else "-", q if q is not None else "-", sum(ca.values()), sum(cb.values()),
            delta or "(same opcode counts; order/operands differ)"))
    return lines


def method_regex(method, prefix=None):
    """`Ns.Type:Method(sig)` / `Ns.Type[T]:M[U](sig)` -> regex on R2R function names, which look
    like `<Asm>_Ns_Type__Method[<Generic_Args>][_N]` (all overloads of a name match)."""
    name = re.sub(r"\(.*$", "", method)
    typ, _, meth = name.rpartition(":")
    typ = re.sub(r"\[.*?\]", "", typ)
    meth = re.sub(r"\[.*?\]", "", meth)
    meth = meth.replace(".", "_")  # .ctor -> _ctor, explicit interface impls
    t = re.escape(typ.replace(".", "_").replace("+", "_"))
    head = re.escape(prefix) + "_" if prefix else "(^|_)"
    return f"{head}{t}__{re.escape(meth)}(<.*>)?(_\\d+)?$"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base")
    ap.add_argument("diff")
    ap.add_argument("--regex", action="store_true", help="print only the function-name regexes")
    ap.add_argument("--prefix", help="R2R name prefix, e.g. MicroBenchmarks or S_P_CoreLib")
    ap.add_argument("--ops", action="store_true", help="per-method byte/instruction totals and opcode deltas")
    ap.add_argument("--select", help="with --ops: regex on method name")
    a = ap.parse_args()
    b, d = load(a.base), load(a.diff)
    changed = []
    for m in sorted(set(b) | set(d)):
        x, y = b.get(m), d.get(m)
        if x and y and x[1] == y[1]:
            continue
        changed.append((m, x[0] if x else None, y[0] if y else None))
    print(f"methods: base {len(b)}, diff {len(d)}, changed {len(changed)}", file=sys.stderr)
    if a.ops:
        print("\n".join(ops_report(changed, b, d, a.select)))
        return 0
    seen = set()
    for m, p, q in changed:
        rx = method_regex(m, a.prefix)
        if a.regex:
            if rx not in seen:
                seen.add(rx)
                print(rx)
        else:
            print(f"{m}\t{p if p is not None else '-'}\t{q if q is not None else '-'}\t{rx}")
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
