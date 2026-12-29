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

The runtime (dotnet.native.wasm) has no name section, but the runtime pack ships
dotnet.native.js.symbols ("index:name" per line). --symbols A.symbols B.symbols names
functions and call targets from it, so functions match by symbol even when others were
added or removed. Emscripten's duplicate-name suffixes ("..._14988") change from build to
build and are stripped; repeated names are numbered in index order.

Usage:
  wat-diff.py A.wasm B.wasm                        # summary
  wat-diff.py A.wasm B.wasm --filter 'Overhead|ILogB' --list 20
  wat-diff.py A.wasm B.wasm --show 'Runnable_0__Overhead'   # unified diff of matching functions
  wat-diff.py A.wat B.wat --keep-consts            # don't normalize i32/i64.const (exact constants)
  wat-diff.py A.wasm B.wasm --all > full.txt      # every differing/renamed/added/removed function, untruncated

Added and removed functions that are really renames are paired ("renamed", with whether the body is identical):
same name once numbers are ignored (generated stubs like `..._PInvoke_96_0` -> `_97_0` shift when a new one is
added), else a body that's unique and identical on both sides. --no-renames turns this off. --list/--top lists are
truncated; the output says how many are hidden.
  wat-diff.py pre/dotnet.native.wasm post/dotnet.native.wasm \
      --symbols pre/dotnet.native.js.symbols post/dotnet.native.js.symbols --top 20   # by instruction delta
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
CALL_RE = re.compile(r"\b(call|return_call|ref\.func) (\d+)\b")
DEDUP_SUFFIX = re.compile(r"(\))_\d+$")


def load_symbols(path):
    """{function index: stable name} from an emscripten .symbols file ("index:name" lines)."""
    names, seen = {}, {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            idx, sep, name = line.rstrip("\n").partition(":")
            if not sep or not idx.strip().isdigit():
                continue
            name = DEDUP_SUFFIX.sub(r"\1", name.strip()) or "?"
            k = seen[name] = seen.get(name, 0) + 1
            names[int(idx)] = name if k == 1 else "{} #{}".format(name, k)
    return names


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


def instructions(body):
    """Instruction lines of a printed function body (not the header, locals or closing parens)."""
    n = 0
    for line in body.splitlines()[1:]:
        t = line.strip()
        if t and not t.startswith(("(local", "(param", "(result", "(type", ";;")) and t.strip(")"):
            n += 1
    return n


FRAME_RE = re.compile(r"^\s*global\.get \S+\s*\n\s*i32\.const \S+\s*\n\s*i32\.sub\b", re.M)
CALLEE_RE = re.compile(r"\b(?:call|return_call) <([^>]*)>")


def has_frame(body, window=8):
    """A shadow-stack frame set up in the prologue (global.get __stack_pointer; i32.const; i32.sub in the first
    instructions). LLVM allocates it on entry, so every call pays for it even when only a cold path needs it."""
    lines = [l for l in body.splitlines()[1:] if l.strip() and not l.strip().startswith(("(local", "(param", "(result"))]
    return bool(FRAME_RE.search("\n".join(lines[:window])))


def callees(body):
    return set(CALLEE_RE.findall(body))


def notes(k, fa, fb):
    """Why a differing function changed, when it's one of the costly patterns: a newly inlined callee (called in A,
    gone from module B) and a prologue frame that A didn't have (#83228: GetCookieForManagedMethod inlined into
    InvokeManagedMethod brought a MetaSig object onto the shadow stack of every call)."""
    out = []
    if has_frame(fb[k]) and not has_frame(fa[k]):
        out.append("+shadow-stack frame in prologue")
    elif has_frame(fa[k]) and not has_frame(fb[k]):
        out.append("-shadow-stack frame")
    inl = sorted(c for c in callees(fa[k]) - callees(fb[k]) if c not in fb and c != "?")
    if inl:
        out.append("inlined (callee gone from B): " + ", ".join(x[:60] for x in inl[:3]))
    return out


def functions(text, keep_consts, names=None):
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
                idx = int(name[2:-2])
                name = names[idx] if names and idx in names else f"#{idx}"
            order.append(name)
        if name is None:
            continue
        if names:  # call targets by symbol, before the index normalizer erases them
            line = CALL_RE.sub(lambda mm: "{} <{}>".format(mm.group(1), names.get(int(mm.group(2)), "?")), line)
        for rx, rep in NORMALIZERS:
            line = rx.sub(rep, line)
        if not keep_consts:
            line = CONST_RE.sub(r"\1.const N", line)
        buf.append(line)
    if name is not None:
        funcs[name] = "".join(buf)
    return funcs


NUM_RE = re.compile(r"\d+")


def body_key(name, text):
    """A function's normalized body without its own name (the first line names it)."""
    return text.replace(name, "", 1)


def natural(name):
    return [int(x) for x in NUM_RE.findall(name)], name


def match_renames(only_a, only_b, fa, fb):
    """Pair functions that exist on both sides under another name: [(a, b, same_body)], then the rest of A and B.
    1. Same name once numbers are ignored (generated PInvoke stubs `..._PInvoke_96_0` -> `_97_0`, unnamed
       `#123` -> `#124`), paired in numeric order when both sides have the same count.
    2. Otherwise an identical body that occurs exactly once among the leftovers of each side."""
    pairs, ra, rb = [], set(only_a), set(only_b)
    ga, gb = {}, {}
    for k in ra:
        ga.setdefault(NUM_RE.sub("N", k), []).append(k)
    for k in rb:
        gb.setdefault(NUM_RE.sub("N", k), []).append(k)
    for key, xs in ga.items():
        ys = gb.get(key)
        if ys and len(xs) == len(ys) and not key.startswith("#"):
            for x, y in zip(sorted(xs, key=natural), sorted(ys, key=natural)):
                pairs.append((x, y, body_key(x, fa[x]) == body_key(y, fb[y])))
                ra.discard(x)
                rb.discard(y)
    ha, hb = {}, {}
    for k in ra:
        ha.setdefault(body_key(k, fa[k]), []).append(k)
    for k in rb:
        hb.setdefault(body_key(k, fb[k]), []).append(k)
    for body, xs in ha.items():
        ys = hb.get(body)
        if ys and len(xs) == 1 and len(ys) == 1:
            pairs.append((xs[0], ys[0], True))
            ra.discard(xs[0])
            rb.discard(ys[0])
    return sorted(pairs, key=lambda p: natural(p[0])), sorted(ra), sorted(rb)


def unnamed_share(funcs):
    return sum(1 for k in funcs if k.startswith("#")) / len(funcs)


def truncated(label, total, shown):
    if shown is not None and total > shown:
        print(f"  ... {total - shown} more {label} not shown (--all lists every function)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--filter", help="regex: only consider functions whose name matches")
    ap.add_argument("--list", type=int, default=0, help="list up to N differing / added / removed names")
    ap.add_argument("--show", help="regex: print a unified diff for each matching function")
    ap.add_argument("--keep-consts", action="store_true", help="compare i32/i64.const values exactly")
    ap.add_argument("--symbols", nargs=2, metavar=("A_SYMBOLS", "B_SYMBOLS"),
                    help="emscripten .symbols files (dotnet.native.js.symbols) naming the functions of A and B")
    ap.add_argument("--top", type=int, default=0,
                    help="list the N differing functions with the largest instruction-count change")
    ap.add_argument("--all", action="store_true",
                    help="list every differing, renamed, added and removed function (no truncation)")
    ap.add_argument("--no-renames", action="store_true",
                    help="don't pair added/removed functions as renames (same name modulo numbers, or same body)")
    a = ap.parse_args()

    na, nb = (load_symbols(a.symbols[0]), load_symbols(a.symbols[1])) if a.symbols else (None, None)
    fa, fb = functions(to_wat(a.a), a.keep_consts, na), functions(to_wat(a.b), a.keep_consts, nb)
    unnamed = [p for p, f in ((a.a, fa), (a.b, fb)) if f and unnamed_share(f) > 0.5]
    if unnamed:
        msg = ("WARNING: {} has no wasm name section (most functions are unnamed), so functions are matched by "
               "index and --filter/--show can't find methods by name. For dotnet.native.wasm pass "
               "--symbols with the dotnet.native.js.symbols files next to it. R2R composites built like the lab "
               "(--wasm-debug-info=none) have no names: rebuild with r2r-compile.py --names, or diff the JIT's "
               "own per-method output instead (JitDisasm + JitStdOutFile, then dasm-changed-methods.py; see "
               "wasm-r2r-local-repro).".format(" and ".join(os.path.basename(p) for p in unnamed)))
        print(msg, file=sys.stderr)
        if a.filter or a.show:
            sys.exit(3)
    if a.filter:
        rx = re.compile(a.filter)
        fa = {k: v for k, v in fa.items() if rx.search(k)}
        fb = {k: v for k, v in fb.items() if rx.search(k)}
    common = sorted(set(fa) & set(fb))
    differ = [k for k in common if fa[k] != fb[k]]
    only_a, only_b = sorted(set(fa) - set(fb)), sorted(set(fb) - set(fa))
    renamed = []
    if not a.no_renames:
        renamed, only_a, only_b = match_renames(only_a, only_b, fa, fb)
    width = None if a.all else 140

    print(f"A: {os.path.basename(a.a)}  functions={len(fa)}  normalized_bytes={sum(map(len, fa.values()))}")
    print(f"B: {os.path.basename(a.b)}  functions={len(fb)}  normalized_bytes={sum(map(len, fb.values()))}")
    ren = f"renamed={len(renamed)} (same body {sum(1 for r in renamed if r[2])})  " if renamed else ""
    print(f"common={len(common)}  identical={len(common) - len(differ)}  differ={len(differ)}  {ren}"
          f"onlyA={len(only_a)}  onlyB={len(only_b)}")
    if a.list or a.all:
        n = None if a.all else a.list
        rows = [("differ", [k[:width] if width else k for k in differ]),
                ("renamed", ["{} -> {}{}".format(x, y, "" if same else "  (body differs)") for x, y, same in renamed]),
                ("onlyA", only_a), ("onlyB", only_b)]
        for label, names in rows:
            for k in names[:n]:
                print(f"  {label:6} {k}")
            truncated(label, len(names), n)
    if a.top:
        ia = {k: instructions(fa[k]) for k in differ}
        ib = {k: instructions(fb[k]) for k in differ}
        print(f"instructions: A={sum(map(instructions, fa.values()))}  B={sum(map(instructions, fb.values()))}")
        for k in sorted(differ, key=lambda k: (-abs(ib[k] - ia[k]), k))[:a.top]:
            note = notes(k, fa, fb) if a.symbols or not k.startswith("#") else []
            print(f"  {ia[k]:7} -> {ib[k]:7} ({ib[k] - ia[k]:+6})  {k[:140]}" + ("  [" + "; ".join(note) + "]" if note else ""))
        framed = [k for k in differ if has_frame(fb[k]) and not has_frame(fa[k])]
        if framed:
            print(f"functions that gained a prologue shadow-stack frame: {len(framed)}")
            for k in sorted(framed, key=lambda k: -(ib[k] - ia[k]))[:a.top]:
                print(f"  +frame  {k[:140]}  [" + "; ".join(notes(k, fa, fb)) + "]")
        shown = sorted(differ, key=lambda k: (-abs(ib[k] - ia[k]), k))
        truncated("differ", len(shown), a.top)
        changed_renames = [r for r in renamed if not r[2]]
        for x, y, _ in changed_renames[:a.top]:
            print(f"  renamed {instructions(fa[x]):7} -> {instructions(fb[y]):7}  {x[:70]} -> {y[:70]}")
        truncated("renamed with a changed body", len(changed_renames), a.top)
        if renamed and not a.all:
            print(f"  ({len(renamed) - len(changed_renames)} renamed functions have identical bodies; --all lists them)")
        n_only = max(3, a.top // 4)
        for label, names, src in (("onlyA", only_a, fa), ("onlyB", only_b, fb)):
            for k in sorted(names, key=lambda k: -instructions(src[k]))[:n_only]:
                print(f"  {label}  {instructions(src[k]):7}  {k[:140]}")
            truncated(label, len(names), n_only)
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
