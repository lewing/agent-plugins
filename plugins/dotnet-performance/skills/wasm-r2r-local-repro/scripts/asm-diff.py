#!/usr/bin/env python3
"""Diff engine machine code between two dumps (v8-dump-wasm-code.py or wasmtime-dump.py output dirs).

Pairs functions by (name, tier), not by index (indices shift when anything else changes). Before
comparing, it normalizes code addresses, offsets, raw bytes, pc-relative targets (`<+0x1f>`,
`0x7d6a1fba8f`) and large immediates that are really addresses. Then it prints a table with Δbytes,
Δinsns, Δmemory operands, Δstack-slot accesses, Δpush/pop, Δcalls and Δbranches for every function
whose normalized code differs, sorted by |Δbytes|, plus a unified diff for the top N.

Usage:
  asm-diff.py BEFORE_DIR AFTER_DIR [--select REGEX] [--tier turbofan|liftoff] [--top N] [--context N] [--json]
"""
import argparse
import difflib
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

LINE_RE = re.compile(r"^\s*[0-9a-f]+\s+[0-9a-f]+\s+(.*)$")
NORMALIZERS = [
    (re.compile(r"<\+0x[0-9a-f]+>"), "<+L>"),                 # V8 branch target annotation
    (re.compile(r"\b0x[0-9a-f]{6,}\b"), "ADDR"),              # absolute code/stub/constant addresses
    (re.compile(r"\(addr 0x[0-9a-f]+\)"), "(addr ADDR)"),
    (re.compile(r"\bpc\+\d+\b|\bpc-\d+\b"), "pc+N"),         # arm64 literal pool
    (re.compile(r"(\bb(?:\.[a-z]+)?|\bcbn?z|\btbn?z)\s+#[+-]0x[0-9a-f]+"), r"\1 #L"),
    (re.compile(r"^(j[a-z]+|callq?)\s+0x[0-9a-f]+\b"), r"\1 L"),  # wasmtime/AT&T direct targets
]


def normalize(text):
    for rx, rep in NORMALIZERS:
        text = rx.sub(rep, text)
    return re.sub(r"\s+", " ", text).strip()


def load(d):
    with open(os.path.join(d, "summary.json"), encoding="utf-8") as f:
        s = json.load(f)
    out = {}
    for fn in s["functions"]:
        with open(os.path.join(d, fn["file"]), encoding="utf-8") as f:
            lines = [("; ---- loop header" if l.startswith("; ---- loop header") else l.rstrip("\n"))
                     for l in f if not l.startswith(";") or l.startswith("; ---- loop header")]  # keep loop markers
        body = []
        for l in lines:
            m = LINE_RE.match(l)
            body.append(normalize(m.group(1) if m else l))
        out[(fn["name"], fn["tier"])] = dict(fn, body=body)
    return s.get("meta", {}), out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("before")
    ap.add_argument("after")
    ap.add_argument("--select", help="regex on function name")
    ap.add_argument("--tier", choices=["turbofan", "liftoff", "cranelift", "winch"])
    ap.add_argument("--top", type=int, default=3, help="unified diffs to print")
    ap.add_argument("--context", type=int, default=3)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    mb, b = load(a.before)
    ma, c = load(a.after)
    rx = re.compile(a.select) if a.select else None
    keys = sorted(k for k in set(b) | set(c)
                  if (not rx or rx.search(k[0] or "")) and (not a.tier or k[1] == a.tier))
    keys_stats = ["code_bytes", "insns", "mem_ops", "stack_slots", "push_pop", "calls", "branches", "loops"]
    rows = []
    for k in keys:
        x, y = b.get(k), c.get(k)
        if x and y and x["body"] == y["body"]:
            continue
        row = {"name": k[0], "tier": k[1], "status": "changed" if x and y else ("only-before" if x else "only-after")}
        for s in keys_stats:
            row[s] = ((x or {}).get(s), (y or {}).get(s))
        rows.append(row)

    def dbytes(r):
        p, q = r["code_bytes"]
        return abs((q or 0) - (p or 0))
    rows.sort(key=lambda r: (-dbytes(r), r["name"] or ""))
    identical = sum(1 for k in keys if k in b and k in c and b[k]["body"] == c[k]["body"])
    if a.json:
        json.dump({"before": mb, "after": ma, "identical": identical, "differ": rows}, sys.stdout, indent=1)
        sys.stdout.write("\n")
        return
    print(f"before: {mb}\nafter:  {ma}")
    print(f"functions compared: {len(keys)}; identical after normalization: {identical}; different: {len(rows)}")
    if rows:
        print(f"\n{'function':60} {'tier':8} " + " ".join(f"{s:>14}" for s in keys_stats))
        for r in rows:
            cells = []
            for s in keys_stats:
                p, q = r[s]
                cells.append(f"{p if p is not None else '-'}->{q if q is not None else '-'}".rjust(14))
            print(f"{(r['name'] or '')[:60]:60} {r['tier']:8} " + " ".join(cells))
    for r in rows[:a.top]:
        k = (r["name"], r["tier"])
        if k in b and k in c:
            print(f"\n=== {k[0]} [{k[1]}]")
            sys.stdout.writelines(l + "\n" for l in difflib.unified_diff(
                b[k]["body"], c[k]["body"], "before", "after", n=a.context, lineterm=""))


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
