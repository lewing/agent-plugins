#!/usr/bin/env python3
"""Diff two extracted browser-wasm runtime payloads component by component: did the code under test change?

Input: two directories with the same layout, e.g. the lab's BrowserWasmCoreCLR payload for the builds before and
after a step (perf-lab-probe's lab-payload.py extracts them), or two local runtime packs
(.../runtimes/browser-wasm). Answers, without building anything:
  - runtime: dotnet.native.wasm (with dotnet.native.js.symbols: which native functions changed, by symbol)
  - R2R images: native/r2r/*.wasm, one per framework assembly (they have a name section), compared function by
    function after wat-diff's normalization: "code identical (normalized)" = R2R codegen for that assembly didn't
    change, even though raw code bytes usually differ; "data only" = only the webcil payload (IL/metadata) changed
  - runtime layout: one line with the initial __stack_pointer (and mod 64), data size/end and table size of
    dotnet.native.wasm (wasm-layout.py; across many builds, run that directly).
  - IL: lib/**/*.dll, compared with the per-build stamps (timestamp, MVID, debug ids) zeroed. Layout shifts still
    make many differ, so only size changes are listed; the R2R rows are the reliable library-code signal
The perf lab's wasm r2r and r2r_composite lanes DON'T run the payload's native/r2r images: the benchmark app is
published with PublishReadyToRun + PublishTrimmed (dotnet/performance MicroBenchmarks.Wasm.targets), so crossgen2
recompiles the trimmed framework at publish time. Read the R2R rows as "did the framework's codegen change in
general"; for what the lab ran, do wasm-r2r-local-repro's publish-shaped compile (crossgen2 x framework IL, 2x2).

Usage:
  payload-diff.py pre/ post/                       # per-component summary + changed files
  payload-diff.py pre/ post/ --runtime-top 20      # + runtime functions by instruction delta (needs wasm-tools
                                                   #   or wasm2wat, and the .symbols files)
  payload-diff.py pre/ post/ --r2r-top 5 --json
Python 3.7+, stdlib only.
"""
import argparse
import concurrent.futures
import hashlib
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SECTIONS = {0: "custom", 1: "type", 2: "import", 3: "function", 7: "export", 10: "code", 11: "data"}


def leb(buf, i):
    out, shift = 0, 0
    while True:
        b = buf[i]
        i += 1
        out |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return out, i


def wasm_info(path):
    """{funcs, imported_funcs, code_bytes, code_sha, data_bytes, named} from a wasm module; None if not wasm."""
    with open(path, "rb") as f:
        buf = f.read()
    if buf[:4] != b"\0asm":
        return None
    i, info = 8, {"funcs": 0, "imported_funcs": 0, "code_bytes": 0, "code_sha": "", "data_bytes": 0, "named": False}
    while i < len(buf):
        sid = buf[i]
        size, j = leb(buf, i + 1)
        body = buf[j:j + size]
        if sid == 0:
            nl, k = leb(body, 0)
            if body[k:k + nl] == b"name":
                info["named"] = True
        elif sid == 2:
            n, k = leb(body, 0)
            for _ in range(n):
                for _ in range(2):  # module, field
                    ln, k = leb(body, k)
                    k += ln
                kind = body[k]
                k += 1
                if kind == 0:
                    _, k = leb(body, k)
                    info["imported_funcs"] += 1
                elif kind == 1:  # table: reftype + limits
                    k += 1
                    flag = body[k]
                    _, k = leb(body, k + 1)
                    if flag & 1:
                        _, k = leb(body, k)
                elif kind == 2:  # memory: limits
                    flag = body[k]
                    _, k = leb(body, k + 1)
                    if flag & 1:
                        _, k = leb(body, k)
                elif kind == 3:  # global: valtype + mut
                    k += 2
                elif kind == 4:  # tag: attribute + type
                    _, k = leb(body, k + 1)
        elif sid == 3:
            info["funcs"], _ = leb(body, 0)
        elif sid == 10:
            info["code_bytes"] = size
            info["code_sha"] = hashlib.sha256(body).hexdigest()
        elif sid == 11:
            info["data_bytes"] = size
        i = j + size
    return info


def pe_stamp_free(buf):
    """PE/IL bytes with the per-build stamps zeroed: COFF timestamp, debug directory entries (timestamps and the
    CodeView/PDB-checksum data they point to) and the #GUID metadata heap (MVID). Every build stamps these, so a
    raw byte comparison says every assembly changed (#83228: 180/180 IL files differed by 72 bytes each)."""
    b = bytearray(buf)
    try:
        lfanew = struct.unpack_from("<I", b, 0x3C)[0]
        if b[lfanew:lfanew + 4] != b"PE\0\0":
            return bytes(b)
        nsec = struct.unpack_from("<H", b, lfanew + 6)[0]
        opt_size = struct.unpack_from("<H", b, lfanew + 20)[0]
        b[lfanew + 8:lfanew + 12] = b"\0\0\0\0"
        opt = lfanew + 24
        dd = opt + (96 if struct.unpack_from("<H", b, opt)[0] == 0x10B else 112)
        secs = [struct.unpack_from("<IIII", b, opt + opt_size + 40 * k + 8) for k in range(nsec)]

        def off(rva):
            for vsize, va, rsize, raw in secs:
                if va <= rva < va + max(vsize, rsize):
                    return raw + rva - va
            return None
        dbg_rva, dbg_size = struct.unpack_from("<II", b, dd + 8 * 6)
        o = off(dbg_rva) if dbg_rva else None
        if o is not None:
            for e in range(dbg_size // 28):
                eo = o + 28 * e
                b[eo + 4:eo + 8] = b"\0\0\0\0"
                size, _, ptr = struct.unpack_from("<III", b, eo + 16)
                if ptr and size and ptr + size <= len(b):
                    b[ptr:ptr + size] = bytes(size)
        cli_rva = struct.unpack_from("<I", b, dd + 8 * 14)[0]
        co = off(cli_rva) if cli_rva else None
        if co is not None:
            mo = off(struct.unpack_from("<I", b, co + 8)[0])
            if mo is not None and b[mo:mo + 4] == b"BSJB":
                vlen = struct.unpack_from("<I", b, mo + 12)[0]
                k = mo + 16 + vlen + 2
                nstreams = struct.unpack_from("<H", b, k)[0]
                k += 2
                for _ in range(nstreams):
                    s_off, s_size = struct.unpack_from("<II", b, k)
                    end = b.index(b"\0", k + 8)
                    name = bytes(b[k + 8:end])
                    k = (end + 4) & ~3
                    if name == b"#GUID":
                        b[mo + s_off:mo + s_off + s_size] = bytes(s_size)
    except (struct.error, ValueError, IndexError):
        pass
    return bytes(b)


def wat_diff_mod():
    spec = importlib.util.spec_from_file_location("wat_diff", os.path.join(HERE, "wat-diff.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def component(rel):
    r = rel.replace("\\", "/")
    if r.endswith("dotnet.native.wasm"):
        return "runtime"
    if "/r2r/" in "/" + r and r.endswith(".wasm"):
        return "r2r"
    if r.endswith(".dll"):
        return "il"
    if r.endswith((".js", ".symbols")):
        return "runtime-js"
    return "other"


def files(root):
    out = {}
    for d, _, fs in os.walk(root):
        for f in fs:
            p = os.path.join(d, f)
            out[os.path.relpath(p, root).replace("\\", "/")] = p
    return out


def compare(a_root, b_root):
    fa, fb = files(a_root), files(b_root)
    rows = []
    for rel in sorted(set(fa) | set(fb)):
        pa, pb = fa.get(rel), fb.get(rel)
        r = {"path": rel, "component": component(rel), "size_a": os.path.getsize(pa) if pa else None,
             "size_b": os.path.getsize(pb) if pb else None}
        if not pa or not pb:
            r["status"] = "only A" if pa else "only B"
        elif sha(pa) == sha(pb):
            r["status"] = "identical"
        elif rel.endswith(".dll"):
            with open(pa, "rb") as f1, open(pb, "rb") as f2:
                same = pe_stamp_free(f1.read()) == pe_stamp_free(f2.read())
            r["status"] = "build stamps only" if same else "bytes differ"
        else:
            r["status"] = "changed"
            wa, wb = (wasm_info(pa), wasm_info(pb)) if rel.endswith(".wasm") else (None, None)
            if wa and wb:
                r.update({"funcs_a": wa["funcs"], "funcs_b": wb["funcs"], "code_a": wa["code_bytes"],
                          "code_b": wb["code_bytes"], "named": wa["named"] and wb["named"]})
                r["status"] = "code bytes differ" if wa["code_sha"] != wb["code_sha"] else "data only"
        rows.append(r)
    return rows


def normalize_code(rows, fa, fb, jobs=4):
    """For wasm whose code bytes differ, compare normalized functions (wat-diff: indices, offsets and constants
    normalized; the runtime matched by its .symbols names). Raw code bytes differ between builds even when no
    function changed (#83228: 75 R2R images, System.Linq's functions all identical)."""
    wd = wat_diff_mod()
    todo = [r for r in rows if r["status"] == "code bytes differ"]
    if not todo:
        return
    if not (shutil.which("wasm-tools") or shutil.which("wasm2wat")):
        sys.stderr.write("no wasm-tools/wasm2wat: can't normalize; 'code bytes differ' may be index noise\n")
        return
    with concurrent.futures.ThreadPoolExecutor(jobs) as ex:
        texts = {r["path"]: (ex.submit(wd.to_wat, fa[r["path"]]), ex.submit(wd.to_wat, fb[r["path"]])) for r in todo}
        for r in todo:
            ta, tb = (x.result() for x in texts[r["path"]])
            na = nb = None
            if r["component"] == "runtime":
                sa, sb = symbols_for(fa[r["path"]]), symbols_for(fb[r["path"]])
                if sa and sb:
                    na, nb = wd.load_symbols(sa), wd.load_symbols(sb)
            fna, fnb = wd.functions(ta, False, na), wd.functions(tb, False, nb)
            common = set(fna) & set(fnb)
            differ = [k for k in common if fna[k] != fnb[k]]
            only_a, only_b = len(set(fna) - set(fnb)), len(set(fnb) - set(fna))
            r["functions_differ"], r["only_a"], r["only_b"] = len(differ), only_a, only_b
            r["instr_delta"] = (sum(map(wd.instructions, fnb.values())) - sum(map(wd.instructions, fna.values())))
            if not differ and not only_a and not only_b:
                r["status"] = "code identical (normalized)"
            else:
                r["status"] = "code changed: {} differ, -{} +{} functions".format(len(differ), only_a, only_b)
            r["top"] = sorted(differ, key=lambda k: -abs(wd.instructions(fnb[k]) - wd.instructions(fna[k])))[:3]


R2R_WARNING = ("Note: the perf lab's wasm r2r/r2r_composite lanes don't run these prebuilt native/r2r images; the "
               "benchmark app is published with PublishReadyToRun + PublishTrimmed, which recompiles the framework. "
               "For the lab's code, use wasm-r2r-local-repro's publish-shaped compile (crossgen2 x framework IL).\n")


def summary(rows, out):
    w = out.write
    comps = {}
    for r in rows:
        comps.setdefault(r["component"], []).append(r)
    for c in ("runtime", "r2r", "il", "runtime-js", "other"):
        rs = comps.get(c)
        if not rs:
            continue
        st = {}
        for r in rs:
            if r["status"].startswith("code changed"):
                r = dict(r, status="code changed")
            st[r["status"]] = st.get(r["status"], 0) + 1
        st2 = st
        st = {}
        st = st2
        w("{:<11} {:>4} files: {}\n".format(c, len(rs), ", ".join("{} {}".format(v, k) for k, v in sorted(st.items()))))
    if any(r["component"] == "r2r" for r in rows):
        w(R2R_WARNING)
    w("\n")
    changed = [r for r in rows if r["status"] != "identical" and r["component"] in ("runtime", "r2r", "il")]
    if not changed:
        w("No runtime, R2R or IL file differs: the code under test is the same; look at the engine, harness or lab.\n")
        return
    changed = [r for r in changed if r["status"] not in ("build stamps only", "code identical (normalized)", "data only")
               and not (r["component"] == "il" and r["size_a"] == r["size_b"])]
    if not changed:
        w("Only build stamps and index noise differ: the code under test is the same; look at the engine, "
          "harness or lab.\n")
        return
    w("IL is compared by bytes with build stamps zeroed; layout shifts still make many assemblies 'differ', so only "
      "size changes are listed. For library code, trust the R2R rows (normalized functions).\n")
    w("{:<58} {:>20} {:>12} {:>15}  {}\n".format("changed file", "size A -> B", "funcs", "code bytes", "status"))
    for r in sorted(changed, key=lambda r: (r["component"] != "runtime", r["component"],
                                            -abs((r.get("code_b") or 0) - (r.get("code_a") or 0)), r["path"])):
        funcs = "{}->{}".format(r["funcs_a"], r["funcs_b"]) if "funcs_a" in r else ""
        code = "{:+d}".format(r["code_b"] - r["code_a"]) if "code_a" in r else ""
        sizes = "{}->{}".format(r["size_a"] if r["size_a"] is not None else "-", r["size_b"] if r["size_b"] is not None else "-")
        w("{:<58} {:>20} {:>12} {:>15}  {}{}\n".format(
            r["path"][-58:], sizes, funcs, code, r["status"],
            " (instr {:+d}; e.g. {})".format(r["instr_delta"], ", ".join(x[:50] for x in r["top"])) if r.get("top") else ""))


def layout_line(pa, pb):
    """One line on the runtime's static layout (wasm-layout.py): initial __stack_pointer and its alignment, data size
    and end, table size. For the data-segment / stack-alignment hypothesis in the wasm profile."""
    spec = importlib.util.spec_from_file_location("wasm_layout", os.path.join(HERE, "wasm-layout.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    la, lb = m.layout(pa), m.layout(pb)

    def pair(k):
        x, y = la[k], lb[k]
        if x == y:
            return str(x)
        if x is None or y is None:
            return "{} -> {}".format(x, y)
        return "{} -> {} ({:+d})".format(x, y, y - x)
    return ("runtime layout: __stack_pointer {} (mod 64: {} -> {}); data bytes {}; data end {}; table {}\n"
            .format(pair("stack_pointer"), la["sp_mod64"], lb["sp_mod64"], pair("data_bytes"), pair("data_end"),
                    pair("table_min")))


def symbols_for(wasm_path):
    p = os.path.join(os.path.dirname(wasm_path), "dotnet.native.js.symbols")
    return p if os.path.exists(p) else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("a", help="payload directory before (e.g. pre/)")
    ap.add_argument("b", help="payload directory after")
    ap.add_argument("--runtime-top", type=int, default=0,
                    help="wat-diff the runtime by symbol and list the N functions with the largest instruction delta")
    ap.add_argument("--r2r-top", type=int, default=0,
                    help="wat-diff the N R2R images with the largest code change (they have a name section)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--quick", action="store_true", help="byte/section hashes only (no normalized function compare)")
    ap.add_argument("--jobs", type=int, default=4, help="parallel wasm printers (default 4)")
    a = ap.parse_args()
    rows = compare(a.a, a.b)
    if not a.quick:
        normalize_code(rows, files(a.a), files(a.b), a.jobs)
    if a.json:
        json.dump(rows, sys.stdout, indent=1)
        sys.stdout.write("\n")
        return 0
    summary(rows, sys.stdout)
    wat_diff = os.path.join(HERE, "wat-diff.py")
    fa, fb = files(a.a), files(a.b)
    for r in rows:
        if r["component"] == "runtime" and r["path"] in fa and r["path"] in fb:
            try:
                sys.stdout.write(layout_line(fa[r["path"]], fb[r["path"]]))
            except (ValueError, IndexError) as e:
                sys.stdout.write("runtime layout: unreadable ({})\n".format(e))
    if a.runtime_top:
        for r in rows:
            if r["component"] == "runtime" and r["status"].startswith("changed"):
                pa, pb = fa[r["path"]], fb[r["path"]]
                cmd = [sys.executable, wat_diff, pa, pb, "--top", str(a.runtime_top)]
                sa, sb = symbols_for(pa), symbols_for(pb)
                if sa and sb:
                    cmd += ["--symbols", sa, sb]
                else:
                    sys.stdout.write("(no dotnet.native.js.symbols next to {}: functions match by index only)\n".format(r["path"]))
                sys.stdout.write("\n== runtime {} by symbol\n".format(r["path"]))
                sys.stdout.flush()
                subprocess.run(cmd)
    if a.r2r_top:
        r2r = [r for r in rows if r["component"] == "r2r" and r["status"].startswith(("code changed", "code bytes"))]
        for r in sorted(r2r, key=lambda r: -abs(r["code_b"] - r["code_a"]))[:a.r2r_top]:
            sys.stdout.write("\n== R2R {}\n".format(r["path"]))
            sys.stdout.flush()
            subprocess.run([sys.executable, wat_diff, fa[r["path"]], fb[r["path"]], "--top", "10"])
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
