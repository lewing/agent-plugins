#!/usr/bin/env python3
"""Compile an app's IL to wasm R2R the way an R2R publish does, using a snapshot from
snapshot-browser-build.py, then lay out a directory corerun can run.

Usage:
  r2r-compile.py --snapshot SNAP --app DIR --out DIR [--jit JITLIB] [--corelib DLL] [--fx DIR] [--composite]
                 [--main NAME.dll] [--compile A.dll,B.dll] [-- extra crossgen2 args]

  - per-assembly (default, like R2RType=r2r): System.Private.CoreLib plus every app dll get their own .wasm
    (restrict with --compile; leave System.Private.CoreLib.dll in the list if you'll run the output: R2R app
    code against an IL-only CoreLib fails at run time with "function signature mismatch". A subset is
    fine for codegen-only use, e.g. x64-asmdiffs.py)
  - --composite (like R2RType=r2r_composite): one <main>.r2r.wasm with the framework as inputs. Like the lab
    it passes --wasm-debug-info=none, so the module has NO wasm name section and wat-diff/x64-asmdiffs can't
    find functions by name; add --names to keep them (codegen is unchanged; only the custom section differs).
--jit swaps a cross-JIT built by build-jit-variant.py into a private copy of crossgen2.
--corelib replaces the snapshot's System.Private.CoreLib IL (e.g. from build-corelib-variant.py).
--fx replaces the snapshot's whole framework IL with another build's (e.g. a lab payload's lib/net12.0 from
perf-lab-probe's lab-payload.py), so crossgen2 (snapshot) and framework IL can be varied independently. CoreLib's
IL comes from DIR or, as in a runtime pack, DIR/../../native/ (lab-payload extracts it); otherwise pass --corelib.
Prints output sizes, Code-section size and function count. Python 3.7+, stdlib only.
"""
import argparse
import glob
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _repro_common as rc  # noqa: E402

COMMON = ["--targetos:browser", "--targetarch:wasm", "-O", "--obj-format:wasm"]
JIT_SUFFIXES = (".dylib", ".so", ".dll")


def crossgen_dir(snap):
    d = os.path.join(snap, "crossgen2_inbuild", "wasm", "Release")
    if os.path.isdir(d):
        return d
    found = sorted(glob.glob(os.path.join(snap, "crossgen2_inbuild", "*", "Release")))
    if not found:
        sys.exit("no crossgen2_inbuild/*/Release in snapshot " + snap)
    return found[0]


def crossgen_cmd(cg):
    exe = rc.find_exe(cg, "crossgen2")
    if exe and (rc.WINDOWS or os.access(exe, os.X_OK)):
        return [exe]
    return [rc.need("dotnet"), os.path.join(cg, "crossgen2.dll")]


def jit_target(cg):
    libs = sorted(f for f in glob.glob(os.path.join(cg, "*clrjit_universal_wasm_*")) if f.endswith(JIT_SUFFIXES))
    if not libs:
        sys.exit("no wasm cross-JIT (*clrjit_universal_wasm_*) in " + cg)
    return libs[0]


def composite_rsp(out, main_dll, il_dlls, extra, names=False):
    lines = COMMON + ([] if names else ["--wasm-debug-info=none"]) + ["--strip-inlining-info", "--strip-debug-info", "--opt-cross-module:*",
                      "--composite", "--out:" + os.path.join(out, os.path.splitext(main_dll)[0] + ".r2r.wasm"),
                      os.path.join(out, "il", main_dll)]
    lines += ["-u:" + f for f in sorted(il_dlls) if os.path.basename(f) != main_dll]
    return lines + list(extra)


def fx_corelib(fx):
    """System.Private.CoreLib.dll for a --fx directory: in it, or in the runtime pack's native/ next to lib/<tfm>/."""
    for cand in (fx, os.path.join(fx, "..", "..", "native"), os.path.join(fx, "..", "native")):
        p = os.path.join(cand, "System.Private.CoreLib.dll")
        if os.path.isfile(p):
            return os.path.normpath(p)
    return None


def main():
    argv = sys.argv[1:]
    extra = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--snapshot", required=True)
    ap.add_argument("--app", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--jit")
    ap.add_argument("--corelib")
    ap.add_argument("--fx", help="framework IL directory to use instead of the snapshot's fx/")
    ap.add_argument("--composite", action="store_true")
    ap.add_argument("--main")
    ap.add_argument("--compile", help="comma-separated assemblies (per-assembly mode)")
    ap.add_argument("--names", action="store_true", help="composite: keep the wasm name section (no --wasm-debug-info=none)")
    a = ap.parse_args(argv)
    if a.composite and not a.main:
        ap.error("--composite needs --main app.dll")
    snap, app, out = (os.path.abspath(p) for p in (a.snapshot, a.app, a.out))
    cgdir = crossgen_dir(snap)
    il = os.path.join(out, "il")
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(il)
    fx = os.path.abspath(a.fx) if a.fx else os.path.join(snap, "fx")
    if not glob.glob(os.path.join(fx, "*.dll")):
        sys.exit("no framework IL (*.dll) in " + fx)
    corelib = a.corelib
    if a.fx and not corelib:
        corelib = fx_corelib(fx)
        if corelib is None:
            sys.exit("--fx {}: no System.Private.CoreLib.dll there or in a sibling native/ directory (a runtime "
                     "pack keeps CoreLib's IL in runtimes/<rid>/native/; lab-payload.py extracts it by default). "
                     "Pass --corelib PATH to the CoreLib IL of the same build.".format(fx))
        if os.path.dirname(corelib) != fx:
            print("--fx: CoreLib IL from " + corelib, file=sys.stderr)
    for f in glob.glob(os.path.join(fx, "*.dll")) + glob.glob(os.path.join(app, "*.dll")):
        shutil.copy2(f, il)
    if corelib:
        shutil.copy2(corelib, os.path.join(il, "System.Private.CoreLib.dll"))
    if os.path.exists(os.path.join(snap, "corerun.wasm")):
        for f in ("corerun.js", "corerun.wasm"):
            shutil.copy2(os.path.join(snap, f), out)
    else:
        print("note: codegen-only snapshot (no corerun): the output is for diffing, not for run-corerun.py",
              file=sys.stderr)
    cg = cgdir
    if a.jit:
        cg = os.path.join(out, ".crossgen2")
        shutil.copytree(cgdir, cg, symlinks=True)
        shutil.copy2(a.jit, jit_target(cg))
    cg2 = crossgen_cmd(cg)
    il_dlls = glob.glob(os.path.join(il, "*.dll"))
    if a.composite:
        rsp = os.path.join(out, "cg2.rsp")
        with open(rsp, "w", encoding="utf-8") as f:
            f.write("\n".join(composite_rsp(out, a.main, il_dlls, extra, a.names)) + "\n")
        rc.run_logged(cg2 + ["@" + rsp], os.path.join(out, "cg2.log"))
    else:
        asms = a.compile.split(",") if a.compile else \
            ["System.Private.CoreLib.dll"] + sorted(os.path.basename(f) for f in glob.glob(os.path.join(app, "*.dll")))
        for asm in asms:
            stem = os.path.splitext(asm)[0]
            rc.run_logged(cg2 + [os.path.join(il, asm), "-o:" + os.path.join(out, stem + ".wasm")] + COMMON +
                          ["-r:" + os.path.join(il, "*.dll")] + extra, os.path.join(out, "cg2-{}.log".format(stem)))
    for f in il_dlls:
        shutil.copy2(f, out)
    shutil.rmtree(il, ignore_errors=True)
    shutil.rmtree(os.path.join(out, ".crossgen2"), ignore_errors=True)
    for w in sorted(glob.glob(os.path.join(out, "*.wasm"))):
        if os.path.basename(w) == "corerun.wasm":
            continue
        st = rc.wasm_code_stats(w)
        print("{} bytes={}{}".format(os.path.basename(w), os.path.getsize(w),
                                     " code_bytes={} funcs={}".format(*st) if st else ""))
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
