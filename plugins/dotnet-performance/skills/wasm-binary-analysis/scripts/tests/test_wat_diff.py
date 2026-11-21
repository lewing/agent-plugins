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


if __name__ == "__main__":
    unittest.main()
