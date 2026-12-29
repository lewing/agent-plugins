"""Fixture tests for wasm-binary-analysis scripts. Run: python3 -m unittest discover -s scripts/tests

Fixtures are excerpts of a BDN-shaped R2R module compiled with the dotnet/runtime
0670977a wasm JIT, with and without dotnet/runtime#137465 (virtual-IP store elision).
"""
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "wat-diff.py")
A = os.path.join(HERE, "fixtures", "bench-0670.wat")
B = os.path.join(HERE, "fixtures", "bench-no-vip.wat")


def run(*args):
    p = subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise AssertionError(p.stderr)
    return p.stdout


class WatDiff(unittest.TestCase):
    def test_identical_to_itself(self):
        self.assertIn("common=4  identical=4  differ=0", run(A, A))

    def test_detects_prolog_store_and_handles_quoted_names(self):
        out = run(A, B, "--list", "10")
        self.assertIn("common=4  identical=2  differ=2", out)
        self.assertIn("differ $bench_Runnable_0__Overhead", out)
        self.assertNotIn("WasmClosedStaticRetBufThunk", out)  # quoted name matched and identical

    def test_show_prints_normalized_diff(self):
        out = run(A, B, "--show", "Runnable_0__Overhead$")
        self.assertIn("+    i32.store offset=N align=1", out)

    def test_filter(self):
        self.assertIn("common=1  identical=1  differ=0", run(A, B, "--filter", "getWebcilSize"))

    def test_warns_loudly_without_name_section(self):
        import re
        import tempfile
        with open(A, encoding="utf-8") as f:
            text = f.read()
        n = iter(range(1000))
        stripped = re.sub(r'^(  \(func )(\$"(?:[^"\\]|\\.)*"|\$\S+)', lambda m: m.group(1) + "(;{};)".format(next(n)),
                          text, flags=re.M)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "noname.wat")
            with open(p, "w", encoding="utf-8") as f:
                f.write(stripped)
            r = subprocess.run([sys.executable, SCRIPT, p, p], capture_output=True, encoding="utf-8")
            self.assertEqual(r.returncode, 0)
            self.assertIn("no wasm name section", r.stderr)
            r = subprocess.run([sys.executable, SCRIPT, p, p, "--filter", "Overhead"], capture_output=True, encoding="utf-8")
            self.assertEqual(r.returncode, 3)
            self.assertIn("r2r-compile.py --names", r.stderr)


if __name__ == "__main__":
    unittest.main()


class WatDiffSymbols(unittest.TestCase):
    """dotnet.native.wasm-style modules (no name section) matched through .symbols files; the B side inlines a
    helper and gains a prologue shadow-stack frame (the #83228 pattern), and the helper indices shift."""
    FX = os.path.join(HERE, "fixtures")

    def args(self, *extra):
        return (os.path.join(self.FX, "runtime-a.wat"), os.path.join(self.FX, "runtime-b.wat"), "--symbols",
                os.path.join(self.FX, "runtime-a.symbols"), os.path.join(self.FX, "runtime-b.symbols")) + extra

    def test_symbols_match_across_index_shifts(self):
        out = run(*self.args("--list", "5"))
        # ~CLRException moved from index 3 to 1 and lost its build-specific suffix: still matched, identical
        self.assertIn("common=2  identical=1  differ=1  onlyA=1  onlyB=0", out)
        self.assertIn("onlyA  GetCookieForManagedMethod(MethodDesc*)", out)

    def test_top_marks_frame_and_inlined_callee(self):
        out = run(*self.args("--top", "5"))
        self.assertIn("InvokeManagedMethod(MethodDesc*)  [+shadow-stack frame in prologue; inlined (callee gone from B): "
                      "GetCookieForManagedMethod(MethodDesc*)]", out)
        self.assertIn("functions that gained a prologue shadow-stack frame: 1", out)

    def test_without_symbols_warns(self):
        p = subprocess.run([sys.executable, SCRIPT, os.path.join(self.FX, "runtime-a.wat"),
                            os.path.join(self.FX, "runtime-b.wat")], capture_output=True, encoding="utf-8")
        self.assertIn("--symbols", p.stderr)


class WatDiffRenames(unittest.TestCase):
    STUB = "  (func ${} (type 1) (param i32) (result i32)\n    local.get 0\n    call $pal_{}\n  )\n"

    def module(self, d, name, stubs, extra=""):
        body = "(module\n" + "".join(self.STUB.format(n, t) for n, t in stubs) + extra + ")\n"
        path = os.path.join(d, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        return path

    def test_renumbered_stubs_pair_and_truncation_is_reported(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            stubs = list(zip(["PRead", "PReadV", "PWrite", "PWriteV", "LSeek"], range(94, 99)))
            a = self.module(d, "a.wat", [("Interop_{}_PInvoke_{}_0".format(n, i), n) for n, i in stubs]
                            + [("Old_unique", "gone")])
            b = self.module(d, "b.wat", [("Interop_{}_PInvoke_{}_0".format(n, i + 1), n) for n, i in stubs]
                            + [("Moved_unique", "gone"), ("GetCommandLineArgsNative", "new")])
            out = run(a, b, "--list", "2")
            self.assertIn("renamed=6 (same body 6)  onlyA=0  onlyB=1", out)
            self.assertIn("renamed $Interop_PRead_PInvoke_94_0 -> $Interop_PRead_PInvoke_95_0", out)
            self.assertIn("... 4 more renamed not shown", out)
            full = run(a, b, "--all")
            self.assertIn("$Old_unique -> $Moved_unique", full)
            self.assertNotIn("more renamed", full)
            self.assertIn("onlyB  $GetCommandLineArgsNative", full)
            self.assertIn("differ=0  onlyA=6  onlyB=7", run(a, b, "--no-renames"))


class WasmLayout(unittest.TestCase):
    SCRIPT = os.path.join(os.path.dirname(HERE), "wasm-layout.py")

    @staticmethod
    def uleb(n):
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            out.append(b | (0x80 if n else 0))
            if not n:
                return bytes(out)

    @staticmethod
    def sleb(n):
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            done = (n == 0 and not b & 0x40) or (n == -1 and b & 0x40)
            out.append(b | (0 if done else 0x80))
            if done:
                return bytes(out)

    def module(self, sp, segs, table=10, name_sp=False):
        """Globals: 0 = i32 7 (mutable only when name_sp), 1 = mutable i32 sp; name_sp names global 1."""
        u, sl = self.uleb, self.sleb

        def sec(i, body):
            return bytes([i]) + u(len(body)) + body
        imports = u(1) + u(3) + b"env" + u(9) + b"__memory_" + bytes([2, 0]) + u(1)  # imported memory, no global
        tables = u(1) + bytes([0x70, 0]) + u(table)
        globs = u(2) + bytes([0x7F, 1 if name_sp else 0]) + b"\x41" + sl(7) + b"\x0b" + bytes([0x7F, 1]) + b"\x41" + sl(sp) + b"\x0b"
        data = u(len(segs)) + b"".join(u(0) + b"\x41" + sl(off) + b"\x0b" + u(n) + b"\0" * n for off, n in segs)
        out = b"\0asm\x01\0\0\0" + sec(2, imports) + sec(4, tables) + sec(6, globs) + sec(11, data)
        if name_sp:  # name section, global names subsection (7)
            sub = u(1) + u(1) + u(15) + b"__stack_pointer"
            out += sec(0, u(4) + b"name" + bytes([7]) + u(len(sub)) + sub)
        return out

    def test_stack_pointer_segments_and_deltas(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            for name, sp, segs in (("pre", 3277552, [(1024, 100), (2048, 32)]), ("post", 3277264, [(1024, 68)])):
                os.makedirs(os.path.join(d, name, "native"))
                with open(os.path.join(d, name, "native", "dotnet.native.wasm"), "wb") as f:
                    f.write(self.module(sp, segs))
            out = subprocess.run([sys.executable, self.SCRIPT, os.path.join(d, "pre"), os.path.join(d, "post"),
                                  "--json"], capture_output=True, encoding="utf-8")
            self.assertEqual(out.returncode, 0, out.stderr)
            pre, post = json.loads(out.stdout)
            self.assertEqual((pre["stack_pointer"], pre["sp_mod16"], pre["sp_mod64"]), (3277552, 0, 48))
            self.assertEqual((post["stack_pointer"], post["sp_mod64"]), (3277264, 16))
            self.assertEqual((pre["segments"], pre["data_bytes"], pre["data_end"], pre["table_min"]), (2, 132, 2080, 10))
            self.assertEqual(pre["globals"], 2)
            txt = subprocess.run([sys.executable, self.SCRIPT, os.path.join(d, "pre"), os.path.join(d, "post")],
                                 capture_output=True, encoding="utf-8").stdout
            self.assertIn("3277264 (-288)", txt)
            p = os.path.join(d, "named.wasm")
            with open(p, "wb") as f:
                f.write(self.module(3277296, [(0, 1)], name_sp=True))
            import importlib.util
            spec = importlib.util.spec_from_file_location("wl", self.SCRIPT)
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            r = m.layout(p)
            self.assertEqual((r["stack_pointer"], r["sp_named"]), (3277296, True))  # name beats "first mutable i32"


class WasmLayoutCorrelate(unittest.TestCase):
    def test_exact_stack_pointer_separates_slow_builds(self):
        import tempfile
        lane_i = "x64 ubuntu CompilationMode=wasm,RunKind=micro,RuntimeType=coreclr"
        lane_r = "x64 ubuntu CompilationMode=wasm,R2RType=r2r,RunKind=micro,RuntimeType=coreclr"
        builds = [("20261208.{}".format(i), sp) for i, sp in
                  ((1, 3277296), (2, 3277296), (4, 3277104), (5, 3277104), (9, 3277040), (10, 3277040),
                   (11, 3277168), (12, 3277104))]
        slow = {"20261208.4", "20261208.5", "20261208.12"}
        with tempfile.TemporaryDirectory() as d:
            rows = ["Lane\tTestName\tBuildTimeStamp\tBuildName\tCommit\tV"]
            for b, sp in builds:
                os.makedirs(os.path.join(d, "sp", b, "native"))
                with open(os.path.join(d, "sp", b, "native", "dotnet.native.wasm"), "wb") as f:
                    f.write(WasmLayout().module(sp, [(1024, 16)]))
                for t in range(5):
                    v = 100.0 * (t + 1) * (1.25 if b in slow else 1.0)
                    rows.append("\t".join([lane_i, "T{}".format(t), "x", b, "c", str(v)]))
                    rows.append("\t".join([lane_r, "T{}".format(t), "x", b, "c", str(100.0 * (t + 1))]))
            series = os.path.join(d, "series.tsv")
            with open(series, "w", encoding="utf-8") as f:
                f.write("\n".join(rows) + "\n")
            mods = [os.path.join(d, "sp", b) for b, _ in builds]
            out = subprocess.run([sys.executable, WasmLayout.SCRIPT, *mods, "--correlate", series, "--lane", "interp"],
                                 capture_output=True, encoding="utf-8")
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("3 slow of 8 builds", out.stdout)
            self.assertIn("exact   3277104: 3/3 slow builds, 0/5 normal", out.stdout)
            self.assertIn("Separates slow from normal: exact = 3277104", out.stdout)
            self.assertIn("mod64        48: 3/3 slow builds, 5/5 normal", out.stdout)  # mod 64 alone separates nothing
            r = subprocess.run([sys.executable, WasmLayout.SCRIPT, *mods, "--correlate", series, "--lane", "r2r"],
                               capture_output=True, encoding="utf-8")
            self.assertIn("0 slow of 8 builds", r.stdout)
            r = subprocess.run([sys.executable, WasmLayout.SCRIPT, *mods, "--correlate", series, "--lane", "ubuntu"],
                               capture_output=True, encoding="utf-8")
            self.assertIn("matches 2 lanes", r.stderr)


class PayloadDiff(unittest.TestCase):
    SCRIPT = os.path.join(os.path.dirname(HERE), "payload-diff.py")

    def mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("pd", self.SCRIPT)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    @staticmethod
    def wasm(code, data=b"\x00"):
        """A minimal module: one func type, one function with `code` as its body, one data section blob."""
        def sec(i, body):
            return bytes([i, len(body)]) + body
        body = bytes([len(code) + 1, 0]) + code  # size, no locals, instructions
        return (b"\0asm\x01\0\0\0" + sec(1, b"\x01\x60\x00\x00") + sec(3, b"\x01\x00") +
                sec(10, b"\x01" + body) + sec(11, b"\x01\x01" + bytes([len(data)]) + data))

    def test_wasm_info_and_components(self):
        import tempfile
        m = self.mod()
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, "a"), os.path.join(d, "b")
            for root, code, data, extra in ((a, b"\x0b", b"x", b"\x0b"), (b, b"\x0b", b"y", b"\x01\x0b")):
                os.makedirs(os.path.join(root, "native", "r2r"))
                os.makedirs(os.path.join(root, "lib"))
                with open(os.path.join(root, "native", "r2r", "Same.wasm"), "wb") as f:
                    f.write(self.wasm(b"\x0b"))
                with open(os.path.join(root, "native", "r2r", "DataOnly.wasm"), "wb") as f:
                    f.write(self.wasm(code, data))
                with open(os.path.join(root, "native", "dotnet.native.wasm"), "wb") as f:
                    f.write(self.wasm(extra))
            import shutil
            shutil.copy(os.path.join(HERE, "fixtures", "FileVersionInfo-a.dll"), os.path.join(a, "lib", "F.dll"))
            shutil.copy(os.path.join(HERE, "fixtures", "FileVersionInfo-b.dll"), os.path.join(b, "lib", "F.dll"))
            info = m.wasm_info(os.path.join(a, "native", "r2r", "Same.wasm"))
            self.assertEqual((info["funcs"], info["imported_funcs"], info["named"]), (1, 0, False))
            rows = {r["path"]: r for r in m.compare(a, b)}
            self.assertEqual(rows["native/r2r/Same.wasm"]["status"], "identical")
            self.assertEqual(rows["native/r2r/DataOnly.wasm"]["status"], "data only")
            self.assertEqual(rows["native/dotnet.native.wasm"]["status"], "code bytes differ")
            self.assertEqual(rows["native/dotnet.native.wasm"]["component"], "runtime")
            # two lab builds of the same assembly: 72 bytes differ, all build stamps (timestamp, MVID, debug ids)
            self.assertEqual(rows["lib/F.dll"]["status"], "build stamps only")
            out = subprocess.run([sys.executable, self.SCRIPT, a, b, "--quick"], capture_output=True, encoding="utf-8")
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("runtime        1 files: 1 code bytes differ", out.stdout)
            self.assertIn("il             1 files: 1 build stamps only", out.stdout)
            self.assertIn("don't run these prebuilt native/r2r images", out.stdout)
