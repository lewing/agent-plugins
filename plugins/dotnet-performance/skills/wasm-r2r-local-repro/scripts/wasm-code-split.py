#!/usr/bin/env python3
"""Split V8 `--print-wasm-code` output into one file per function, plus summary.json.

Usage:
  wasm-code-split.py DUMP.txt --out DIR [--select REGEX] [--index N[,N...]] [--tier turbofan|liftoff|any]
                     [--meta key=value ...]

Each `--- WebAssembly code --- ... --- End code ---` block becomes DIR/<index>-<name>.<tier>.s with the
instruction lines (address, offset, bytes, text), keeping the last block per (index, name, tier), since
a function can be printed more than once as it tiers up. summary.json records the meta values (V8
version, arch, flavor, flags) and, per function: name, index, compiler, code bytes, instruction
count, memory operands, stack-slot accesses, pushes/pops, calls, branches and loops. Backward-branch
targets are marked in the .s files: `; ---- loop header` when V8 padded them with alignment nops (a
real loop), `; ---- back-edge target` otherwise (usually a stack/interrupt-check slow path jumping
back). Cranelift doesn't pad loops, so its loops count is 0.

Exit 3 if blocks were found but none has instructions: that's a release d8, which has no
disassembler. Use a debug d8 (get-d8.py --flavor dbg) or Node.
"""
import argparse
import json
import os
import re
import sys

INSN_RE = re.compile(r"^0x[0-9a-f]+\s+([0-9a-f]+)\s+([0-9a-f]+)\s+(.+?)\s*$")
HDR_RE = re.compile(r"^(name|index|kind|compiler):\s*(.*)$")
SIZE_RE = re.compile(r"^Instructions \(size = (\d+)\)")
STACK_RE = re.compile(r"\[(?:rbp|rsp|ebp|esp|fp|sp|x29)\b|\(%(?:rbp|rsp)\b")
WT_FUNC_RE = re.compile(r"^(?:[0-9a-f]+\s+)?wasm\[\d+\]::function\[(\d+)\](?:::(.*?))?:\s*$")
WT_INSN_RE = re.compile(r"^\s+([0-9a-f]+):\s+((?:[0-9a-f]{2} )+)\s*(.+?)\s*$")


def parse(text):
    blocks, cur = [], None
    for line in text.splitlines():
        if line.startswith("--- WebAssembly code ---"):
            cur = {"name": None, "index": None, "kind": None, "compiler": None, "size": None, "insns": []}
            continue
        if cur is None:
            continue
        if line.startswith("--- End code ---"):
            blocks.append(cur)
            cur = None
            continue
        m = HDR_RE.match(line)
        if m and not cur["insns"]:
            k, v = m.groups()
            cur[k] = int(v) if k == "index" and v.lstrip("-").isdigit() else v.strip()
            continue
        m = SIZE_RE.match(line)
        if m:
            cur["size"] = int(m.group(1))
            continue
        m = INSN_RE.match(line)
        if m:
            cur["insns"].append((int(m.group(1), 16), m.group(2), m.group(3)))
    return blocks


def parse_wasmtime(text, compiler):
    """`wasmtime objdump` output: a `wasm[0]::function[N]::name:` header, then indented AT&T lines."""
    blocks, cur = [], None
    for line in text.splitlines():
        m = WT_FUNC_RE.match(line)
        if m:
            cur = {"name": m.group(2) or f"wasm-function[{m.group(1)}]", "index": int(m.group(1)),
                   "kind": "wasm function", "compiler": compiler, "size": None, "insns": []}
            blocks.append(cur)
            continue
        m = WT_INSN_RE.match(line)
        if cur is not None and m:
            by = m.group(2).replace(" ", "")
            cur["insns"].append((int(m.group(1), 16), by, m.group(3)))
            cur["size"] = (cur["size"] or 0) + len(by) // 2
    return blocks


def mnemonic(text):
    t = re.sub(r"^(REX\.W|lock|rep[a-z]*)\s+", "", text.strip())
    return t.split()[0].lower() if t else ""


def stats(insns):
    mn = [mnemonic(t) for _, _, t in insns]
    texts = [t for _, _, t in insns]
    return {"insns": len(insns),
            "mem_ops": sum(1 for t, m in zip(texts, mn) if not m.startswith("lea") and ("[" in t or re.search(r"\(%", t))),
            "stack_slots": sum(1 for t in texts if STACK_RE.search(t)),
            "push_pop": sum(1 for m in mn if m.startswith(("push", "pop")) or m in ("stp", "ldp")),
            "calls": sum(1 for m in mn if m.startswith("call") or m in ("bl", "blr")),
            "branches": sum(1 for m in mn if m.startswith("j") or m in ("b", "cbz", "cbnz", "tbz", "tbnz") or m.startswith("b.")),
            "loops": sum(1 for aligned in loop_headers(insns).values() if aligned)}


V8_TARGET_RE = re.compile(r"<\+0x([0-9a-f]+)>")              # V8: function-relative target annotation
ATT_TARGET_RE = re.compile(r"^j[a-z]+\s+0x([0-9a-f]+)\b")     # wasmtime objdump: function-relative operand


def loop_headers(insns):
    """{offset: aligned} for targets of a backward jump (V8 `<+0xNN>` or AT&T `jxx 0xNN` operands).

    aligned=True when the target is preceded by nop padding: V8 aligns loop headers, so those are
    loops. Unaligned backward targets are usually out-of-line slow paths (stack check, interrupt
    check) jumping back into the function.
    """
    heads = set()
    for off, _, text in insns:
        if not mnemonic(text).startswith("j"):
            continue
        m = V8_TARGET_RE.search(text) or ATT_TARGET_RE.search(text.strip())
        if m:
            tgt = int(m.group(1), 16)
            if tgt <= off:
                heads.add(tgt)
    prev = {}
    last = None
    for off, _, text in insns:
        prev[off] = last
        last = mnemonic(text)
    return {h: prev.get(h) == "nop" for h in heads}


def tier(compiler):
    c = (compiler or "").lower()
    for t in ("turbofan", "liftoff", "cranelift", "winch"):
        if t in c:
            return t
    return c or "unknown"


def safe(name):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name or "noname")[:120]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dump")
    ap.add_argument("--out", required=True)
    ap.add_argument("--select", help="regex on the function name")
    ap.add_argument("--index", help="comma-separated function indices")
    ap.add_argument("--tier", default="any", choices=["turbofan", "liftoff", "cranelift", "winch", "any"])
    ap.add_argument("--format", default="v8", choices=["v8", "wasmtime-cranelift", "wasmtime-winch"])
    ap.add_argument("--meta", action="append", default=[], help="key=value recorded in summary.json")
    a = ap.parse_args()

    with open(a.dump, encoding="utf-8", errors="replace") as f:
        text = f.read()
    blocks = parse(text) if a.format == "v8" else parse_wasmtime(text, a.format.split("-")[1])
    if blocks and not any(b["insns"] for b in blocks):
        sys.exit(f"{len(blocks)} code block(s) but no instructions: this d8 has no disassembler "
                 "(release build). Use get-d8.py --flavor dbg (with --no-debug-code) or Node.")
    rx = re.compile(a.select) if a.select else None
    idx = {int(x) for x in a.index.split(",")} if a.index else None
    chosen = {}
    for b in blocks:
        if b["kind"] and "wasm function" not in b["kind"]:
            continue
        if a.tier != "any" and tier(b["compiler"]) != a.tier:
            continue
        if rx and not rx.search(b["name"] or ""):
            continue
        if idx is not None and b["index"] not in idx:
            continue
        chosen[(b["index"], b["name"], tier(b["compiler"]))] = b
    os.makedirs(a.out, exist_ok=True)
    funcs = []
    for (i, name, t), b in sorted(chosen.items(), key=lambda kv: (kv[0][0] if kv[0][0] is not None else -1, kv[0][2])):
        fn = f"{i}-{safe(name)}.{t}.s"
        with open(os.path.join(a.out, fn), "w", encoding="utf-8") as f:
            f.write(f"; {name} index={i} compiler={b['compiler']} size={b['size']}\n")
            heads = loop_headers(b["insns"])
            for off, by, text in b["insns"]:
                if off in heads:
                    f.write(f"; ---- loop header @{off:x} (aligned)\n" if heads[off]
                            else f"; ---- back-edge target @{off:x} (unaligned: likely a slow-path re-entry)\n")
                f.write(f"{off:6x}  {by:<24} {text}\n")
        funcs.append(dict(name=name, index=i, tier=t, compiler=b["compiler"], code_bytes=b["size"], file=fn, **stats(b["insns"])))
    meta = dict(kv.split("=", 1) for kv in a.meta if "=" in kv)
    with open(os.path.join(a.out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "functions": funcs}, f, indent=1)
    print(f"{a.out}: {len(funcs)} function(s) of {len(blocks)} block(s)")
    if not funcs:
        sys.exit(1)


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
