#!/usr/bin/env python3
"""x64 asmdiffs for wasm JIT changes: what does the engine make of the wasm diff?

Given two R2R wasm modules for the same assembly (crossgen2 with a base JIT and a diff JIT, built
with names), this:
  1. finds the functions whose wasm differs (normalized: type/function indices and relocated
     constants ignored) - the same set wasm SuperPMI asmdiffs reports; or takes the set from
     --select / --names (e.g. `dasm-changed-methods.py BASE DIFF --regex` over SPMI .dasm dirs);
  2. stubs every other function body to `unreachable` (wasm-stub-module.py), keeping indices,
     signatures, imports and tables, so the kept ones validate and compile exactly as in the full
     module, in seconds;
  3. eagerly compiles both stubs with a debug d8 (v8-dump-wasm-code.py compile) per tier
     (TurboFan via --no-liftoff, Liftoff via --liftoff-only) and optionally with wasmtime/Cranelift;
  4. pairs functions by name and writes OUT/summary.md + summary.json: per method the wasm op
     delta next to the x64 deltas (bytes, insns, memory operands, stack-slot accesses, calls,
     branches, loops), flags (`wasm-smaller-x64-not`, `more-stack-traffic`, `x64-identical`, `loop-alignment` when only
     loop padding moved, `loop-shape` when branches changed too), and side-by-side
     wasm and x64 unified diffs for the top N.

Scope: per-method, instruction-level effects only (register allocation, spills, bounds/stack checks,
loop shape within one function). It can't show V8's cross-function inlining (size-budget and
feedback-driven), tier-up timing, or code placement/alignment across the module; for those use
whole-module dumps (v8-dump-wasm-code.py run / compile on the full module) and a lab probe.

Usage:
  x64-asmdiffs.py --d8 D8 --base BASE.wasm --diff DIFF.wasm --out DIR
                  [--select REGEX | --names FILE] [--tiers turbofan,liftoff] [--cranelift]
                  [--top N] [--max-funcs N]
Needs wasm-tools, and a d8 with a disassembler (get-d8.py --flavor dbg).
"""
import argparse
import difflib
import importlib.util
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STATS = ["code_bytes", "insns", "mem_ops", "stack_slots", "push_pop", "calls", "branches", "loops"]
WASM_NORMALIZERS = [
    (re.compile(r"\(;\d+;\)\s*"), ""),
    (re.compile(r"\(type \d+\)"), "(type T)"),
    (re.compile(r"\bcall \d+"), "call F"),
    (re.compile(r"\b(i32|i64)\.const -?\d{5,}"), r"\1.const K"),
    (re.compile(r"\boffset=\d{5,}"), "offset=K"),
]


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


stubmod = _load("wasm_stub_module", "wasm-stub-module.py")
asmdiff = _load("asm_diff", "asm-diff.py")


def norm_wasm(ops):
    out = []
    for o in ops:
        for rx, rep in WASM_NORMALIZERS:
            o = rx.sub(rep, o)
        out.append(o)
    return out


def wasm_funcs(wat_text):
    return {name: ops for kind, name, ops in
            ((k, n, stubmod.body_ops(l)) for k, n, l in stubmod.split_funcs(wat_text.splitlines()))
            if kind == "func" and name is not None}


def changed_funcs(base, diff):
    """Names whose normalized wasm differs (or that exist on one side only)."""
    return sorted(n for n in set(base) | set(diff)
                  if n not in base or n not in diff or norm_wasm(base[n]) != norm_wasm(diff[n]))


def flags(wasm_delta, tf):
    """Classify one method from its wasm op delta and its TurboFan stat pairs (None if no TF dump)."""
    out = []
    if tf is None:
        return out
    if tf.get("identical"):
        return ["x64-identical"]
    d = {s: (tf[s][1] or 0) - (tf[s][0] or 0) for s in STATS if s in tf}
    if wasm_delta < 0 and (d.get("insns", 0) > 0 or d.get("stack_slots", 0) > 0 or d.get("code_bytes", 0) > 0):
        out.append("wasm-smaller-x64-not")
    if wasm_delta > 0 and d.get("insns", 0) < 0:
        out.append("wasm-larger-x64-smaller")
    if d.get("stack_slots", 0) > 0:
        out.append("more-stack-traffic")
    if d.get("loops", 0) != 0:
        # loops counts nop-padded loop headers: if no branch changed, only the padding moved
        out.append("loop-alignment" if tf.get("branches_same") else "loop-shape")
    return out


def _branch_lines(body):
    return [l for l in body if re.match(r"(j[a-z]+|b\.?[a-z]*|br[a-z]*)\s", l)]


def summarize(selected, wbase, wdiff, tiers):
    """tiers: {tier: (before_funcs, after_funcs)} as returned by asm-diff.load. Returns rows."""
    rows = []
    for n in selected:
        wb, wd = wbase.get(n), wdiff.get(n)
        row = {"name": n, "wasm_ops": (len(wb) if wb is not None else None, len(wd) if wd is not None else None)}
        row["wasm_delta"] = (row["wasm_ops"][1] or 0) - (row["wasm_ops"][0] or 0)
        for t, (b, c) in tiers.items():
            x, y = b.get((n, t)), c.get((n, t))
            if not x and not y:
                continue
            st = {s: ((x or {}).get(s), (y or {}).get(s)) for s in STATS}
            st["identical"] = bool(x and y and x["body"] == y["body"])
            if x and y and not st["identical"]:
                st["branches_same"] = _branch_lines(x["body"]) == _branch_lines(y["body"])
            row[t] = st
        row["flags"] = flags(row["wasm_delta"], row.get("turbofan"))
        rows.append(row)

    def key(r):
        tf = r.get("turbofan") or {}
        p, q = tf.get("code_bytes", (0, 0))
        return (-abs((q or 0) - (p or 0)), -abs(r["wasm_delta"]), r["name"])
    rows.sort(key=key)
    return rows


def fmt_pair(p):
    a, b = p
    if a is None or b is None:
        return f"{a if a is not None else '-'}→{b if b is not None else '-'}"
    d = b - a
    return f"{a}→{b} ({d:+d})" if d else f"{a}"


def render_md(meta, rows, tiers, wbase, wdiff, tierfuncs, top, context=3):
    out = [f"# x64 asmdiffs\n", f"engine: {json.dumps(meta)}\n"]
    n_x64 = {t: sum(1 for r in rows if t in r and not r[t]["identical"]) for t in tiers}
    out.append(f"wasm-changed methods: {len(rows)}; x64-changed: "
               + ", ".join(f"{t} {n_x64[t]}" for t in tiers)
               + f"; wasm-only (x64 identical in TurboFan): {sum('x64-identical' in r['flags'] for r in rows)}\n")
    cols = ["wasm ops"] + [f"{t} {s}" for t in tiers for s in ("code_bytes", "insns", "stack_slots", "loops")]
    out.append("| method | " + " | ".join(cols) + " | flags |")
    out.append("|---|" + "---|" * len(cols) + "---|")
    for r in rows:
        cells = [fmt_pair(r["wasm_ops"])]
        for t in tiers:
            st = r.get(t)
            for s in ("code_bytes", "insns", "stack_slots", "loops"):
                cells.append("=" if st and st["identical"] else (fmt_pair(st[s]) if st else "-"))
        out.append(f"| {r['name']} | " + " | ".join(cells) + f" | {' '.join(r['flags'])} |")
    shown = [r for r in rows if "x64-identical" not in r["flags"]][:top]
    for r in shown:
        n = r["name"]
        out.append(f"\n## {n}\n\n### wasm\n```diff")
        out += list(difflib.unified_diff(norm_wasm(wbase.get(n, [])), norm_wasm(wdiff.get(n, [])),
                                         "base", "diff", n=context, lineterm=""))
        out.append("```")
        for t in tiers:
            b, c = tierfuncs[t]
            x, y = b.get((n, t)), c.get((n, t))
            if x and y and x["body"] != y["body"]:
                out.append(f"\n### {t}\n```diff")
                out += list(difflib.unified_diff(x["body"], y["body"], "base", "diff", n=context, lineterm=""))
                out.append("```")
    return "\n".join(out) + "\n"


def run(cmd):
    print("+ " + " ".join(cmd), file=sys.stderr)
    subprocess.run(cmd, check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--d8", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--diff", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--select", help="regex on function name (default: every wasm-changed function)")
    ap.add_argument("--names", help="file of function-name regexes (dasm-changed-methods.py --regex)")
    ap.add_argument("--tiers", default="turbofan,liftoff")
    ap.add_argument("--cranelift", action="store_true", help="also compile with wasmtime-dump.py (x86_64 Cranelift)")
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--max-funcs", type=int, default=5000)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    wat = {side: stubmod.wasm_to_wat(p) for side, p in (("base", a.base), ("diff", a.diff))}
    wbase, wdiff = wasm_funcs(wat["base"]), wasm_funcs(wat["diff"])
    selected = changed_funcs(wbase, wdiff)
    if a.select or a.names:
        m = stubmod.compile_matcher(a.select, a.names)
        selected = [n for n in sorted(set(wbase) | set(wdiff)) if m(n)]
    print(f"functions: base {len(wbase)}, diff {len(wdiff)}; selected {len(selected)}", file=sys.stderr)
    if not selected:
        print("nothing to compare", file=sys.stderr)
        return 2
    if len(selected) > a.max_funcs:
        print(f"capping to --max-funcs {a.max_funcs}", file=sys.stderr)
        selected = selected[:a.max_funcs]
    keep = set(selected)
    sel_rx = "^(?:" + "|".join(re.escape(n) for n in selected) + ")$"

    tiers = [t for t in a.tiers.split(",") if t]
    tierfuncs, meta = {}, {}
    for side, w in (("base", wat["base"]), ("diff", wat["diff"])):
        text, _ = stubmod.stub_wat(w, lambda n: n in keep)
        stub = os.path.join(a.out, f"{side}.stub.wasm")
        stubmod.wat_to_wasm(text, stub)
        for t in tiers:
            run([sys.executable, os.path.join(HERE, "v8-dump-wasm-code.py"), "--d8", a.d8, "--out", os.path.join(a.out, f"{side}-{t}"),
                 "--tier", t, "--select", sel_rx, "compile", stub])
        if a.cranelift:
            run([sys.executable, os.path.join(HERE, "wasmtime-dump.py"), "--out", os.path.join(a.out, f"{side}-cranelift"),
                 "--select", sel_rx, stub])
    if a.cranelift:
        tiers.append("cranelift")
    for t in tiers:
        mb, b = asmdiff.load(os.path.join(a.out, f"base-{t}"))
        _, c = asmdiff.load(os.path.join(a.out, f"diff-{t}"))
        tierfuncs[t] = (b, c)
        meta[t] = mb

    rows = summarize(selected, wbase, wdiff, tierfuncs)
    with open(os.path.join(a.out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump({"engine": meta, "base": a.base, "diff": a.diff, "methods": rows}, f, indent=1)
    md = render_md(meta, rows, tiers, wbase, wdiff, tierfuncs, a.top)
    with open(os.path.join(a.out, "summary.md"), "w", encoding="utf-8") as f:
        f.write(md)
    sys.stdout.write(md.split("\n## ", 1)[0])
    print(f"\nfull report: {os.path.join(a.out, 'summary.md')}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
