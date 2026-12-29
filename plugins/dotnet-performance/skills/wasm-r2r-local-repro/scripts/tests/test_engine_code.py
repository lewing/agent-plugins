"""Fixture tests for the engine machine-code scripts. Run: python3 -m unittest discover -s scripts/tests

Fixtures: V8 15.7.112 x64 TurboFan dumps (debug d8, --no-debug-code) of Ackermann.Acker and its ctor
compiled by the 0670977a wasm JIT, with and without dotnet/runtime#137465 (virtual-IP store elision).
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(SCRIPTS, "tests", "fixtures")


def run(script, *args, ok=True):
    p = subprocess.run([sys.executable, os.path.join(SCRIPTS, script), *args], capture_output=True, encoding="utf-8", errors="replace")
    if ok and p.returncode != 0:
        raise AssertionError(f"{script} failed: {p.stderr}")
    return p


class WasmCodeSplit(unittest.TestCase):
    def test_splits_v8_dump_with_stats(self):
        with tempfile.TemporaryDirectory() as out:
            run("wasm-code-split.py", os.path.join(FIX, "v8-acker-0670.txt"), "--out", out,
                "--select", "Acker$", "--tier", "turbofan", "--meta", "v8=15.7.112")
            s = json.loads(pathlib.Path(out, "summary.json").read_text())
            self.assertEqual(s["meta"], {"v8": "15.7.112"})
            [f] = s["functions"]
            self.assertEqual(f["name"], "benchlib_Benchstone_BenchI_Ackermann__Acker")
            self.assertEqual((f["code_bytes"], f["insns"], f["calls"]), (784, 183, 17))
            body = pathlib.Path(out, f["file"]).read_text()
            self.assertIn("push rbp", body)
            self.assertEqual(f["loops"], 0)  # Acker recurses; no loop

    def test_marks_loop_headers(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("wcs", os.path.join(SCRIPTS, "wasm-code-split.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        insns = [(0x10, "", "push rbp"), (0xbf, "", "nop"), (0xc0, "", "movl r8,[rbp-0x48]"),
                 (0xd0, "", "jnz 0x7d00  <+0x560>"), (0x401, "", "jnz 0x307c7398a40  <+0xc0>"), (0x407, "", "jmp 0x10")]
        self.assertEqual(m.loop_headers(insns), {0xc0: True, 0x10: False})

    def test_release_d8_without_disassembler_fails_loudly(self):
        with tempfile.TemporaryDirectory() as out:
            p = run("wasm-code-split.py", os.path.join(FIX, "v8-release-headers-only.txt"), "--out", out, ok=False)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no disassembler", p.stderr)

    def test_wasmtime_objdump(self):
        with tempfile.TemporaryDirectory() as out:
            run("wasm-code-split.py", os.path.join(FIX, "wasmtime-objdump.txt"), "--out", out, "--format", "wasmtime-cranelift")
            [f] = json.loads(pathlib.Path(out, "summary.json").read_text())["functions"]
        self.assertEqual((f["tier"], f["code_bytes"], f["insns"], f["mem_ops"], f["push_pop"]), ("cranelift", 12, 6, 0, 2))


class AsmDiff(unittest.TestCase):
    def split(self, name, out):
        run("wasm-code-split.py", os.path.join(FIX, name), "--out", out, "--tier", "turbofan")

    def test_only_the_virtual_ip_store_differs(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = os.path.join(tmp, "a"), os.path.join(tmp, "b")
            self.split("v8-acker-0670.txt", a)
            self.split("v8-acker-no-vip.txt", b)
            d = json.loads(run("asm-diff.py", a, b, "--json").stdout)
            text = run("asm-diff.py", a, b, "--select", "Acker$", "--top", "1").stdout
        acker = next(r for r in d["differ"] if r["name"].endswith("Acker"))
        self.assertEqual(acker["code_bytes"], [784, 792])
        self.assertEqual(acker["insns"], [183, 184])
        self.assertEqual(acker["calls"], [17, 17])
        self.assertEqual(acker["stack_slots"], [27, 27])
        self.assertIn("+movl [rdi+rax*1+0x4],0x1", text)
        self.assertNotIn("0x7", "".join(l for l in text.splitlines() if l.startswith(("+", "-")) and "ADDR" in l))

    def test_normalizes_short_branch_targets(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("asmdiff", os.path.join(SCRIPTS, "asm-diff.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        self.assertEqual(m.normalize("ja 0xe83"), m.normalize("ja 0xee5"))
        self.assertEqual(m.normalize("jna 0x18c460b0e7e2  <+0x262>"), "jna ADDR <+L>")
        self.assertNotEqual(m.normalize("addq $0x70, %r10"), m.normalize("addq $0x60, %r10"))

    def test_identical_after_address_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = os.path.join(tmp, "a"), os.path.join(tmp, "b")
            self.split("v8-acker-0670.txt", a)
            raw = pathlib.Path(FIX, "v8-acker-0670.txt").read_text().replace("0x18c460b0e", "0x2aa013370")  # code moved
            pathlib.Path(tmp, "moved.txt").write_text(raw)
            run("wasm-code-split.py", os.path.join(tmp, "moved.txt"), "--out", b, "--tier", "turbofan")
            d = json.loads(run("asm-diff.py", a, b, "--json").stdout)
        self.assertEqual(d["differ"], [])
        self.assertEqual(d["identical"], 2)


if __name__ == "__main__":
    unittest.main()
