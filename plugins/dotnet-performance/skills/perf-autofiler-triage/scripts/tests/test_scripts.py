"""Fixture tests for the perf-autofiler-triage scripts. Run: python3 -m unittest discover -s scripts/tests"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
FIX = os.path.join(HERE, "fixtures")


def run(script, *args, cwd=None, ok=True):
    p = subprocess.run([sys.executable, os.path.join(SCRIPTS, script), *args],
                       capture_output=True, encoding="utf-8", errors="replace", cwd=cwd)
    if not ok:
        return p
    if p.returncode != 0:
        raise AssertionError(f"{script} failed: {p.stderr}")
    return p.stdout


class PerfIssueParse(unittest.TestCase):
    def test_current_format_body_and_comments(self):
        d = json.loads(run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-82841-trimmed.json"), "--adx"))
        self.assertEqual(d["configs"], ["CompilationMode:wasm", "R2RType:r2r", "RunKind:micro", "RuntimeType:coreclr"])
        self.assertEqual(d["ranges"], [{"baseline": "8ac60f59b9550d245caa345ad2a0f96406d73865",
                                        "compare": "d68a109cf959ce9d76aa68836457cf85b66c9eb5"}])
        self.assertEqual(d["benchmark_count"], 5)
        self.assertEqual({b["source"] for b in d["benchmarks"]}, {"body", "comment[0]"})
        first = d["benchmarks"][0]
        self.assertEqual(first["name"], "System.Numerics.Tests.Perf_Matrix3x2.CreateScaleFromScalarWithCenterBenchmark")
        self.assertAlmostEqual(first["baseline_ns"], 0.58)
        self.assertAlmostEqual(first["test_ns"], 5.25)
        self.assertAlmostEqual(first["ratio"], 9.10)
        self.assertIn("GetHistoricalDataWithComparisons", first["adx_kql"])
        self.assertIn("GetHistoricalDataWithComparisons", d["example_adx_kql"])

    def test_lane_filter_wasm_and_native(self):
        w = json.loads(run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-82841-trimmed.json")))["lane"]
        self.assertEqual((w["profile"], w["arch"], w["os_family"]), ("coreclr-wasm", "x64", "ubuntu"))
        self.assertIn("array_length(bag_keys(RunConfigurations)) == 4", w["kql"])
        self.assertIn("RunConfigurations['R2RType'])) == 'r2r'", w["kql"])
        # native Windows x64 tiered (#78368): exact 2-key bag excludes the runtimeasync/r2r_interpreter lanes
        n = json.loads(run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-78368-trimmed.json")))
        ln = n["lane"]
        self.assertEqual((ln["profile"], ln["arch"], ln["os_family"]), ("coreclr", "x64", "windows"))
        self.assertEqual(ln["configs"], {"CompilationMode": "tiered", "RunKind": "micro"})
        self.assertEqual(ln["kql"].splitlines()[0], "| where BuildArchitecture =~ 'x64' and OsName startswith 'windows'")
        self.assertIn("array_length(bag_keys(RunConfigurations)) == 2", ln["kql"])
        self.assertNotIn("wasm", ln["kql"])
        self.assertEqual(n["benchmarks"][0]["name"], "System.Reflection.Invoke.Field_Set_class")
        kql = run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-78368-trimmed.json"), "--lane-kql")
        self.assertEqual(kql.strip(), ln["kql"])

    def test_legacy_markdown_rows_and_units(self):
        d = json.loads(run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-82538-trimmed.json")))
        names = [b["name"] for b in d["benchmarks"]]
        self.assertIn("System.Text.Json.Tests.Perf_Reader.ReadSingleSpanSequenceEmptyLoop(IsDataCompact: True, TestCase: Json4KB)", names)
        b = d["benchmarks"][names.index(names[0])]
        self.assertAlmostEqual(b["baseline_ns"], 16600.0)  # 16.60 μs
        self.assertEqual(d["configs"][1], "R2RType:r2r_composite")

    def test_html_entities_in_names_are_unescaped(self):
        with open(os.path.join(FIX, "issue-82841-trimmed.json"), encoding="utf-8") as fh:
            issue = json.load(fh)
        issue["body"] = issue["body"].replace("System.Numerics.Tests.Perf_Matrix3x2.CreateScaleFromScalarWithCenterBenchmark — ",
                                              "System.Collections.CtorDefaultSize&lt;String&gt;.LinkedList — ", 1)
        with tempfile.TemporaryDirectory() as tmp:
            f = os.path.join(tmp, "i.json")
            with open(f, "w", encoding="utf-8") as fh:
                json.dump(issue, fh)
            d = json.loads(run("perf-issue-parse.py", "--file", f))
        self.assertEqual(d["benchmarks"][0]["name"], "System.Collections.CtorDefaultSize<String>.LinkedList")

    def test_summary_shows_size_bands(self):
        out = run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-82841-trimmed.json"), "--summary")
        self.assertIn("median Δ ns", out)
        self.assertIn("range: 8ac60f59b9..d68a109cf9", out)


class BdnOverheadCheck(unittest.TestCase):
    BEFORE = os.path.join(FIX, "bdn", "before")
    AFTER = os.path.join(FIX, "bdn", "after")

    def check(self, *args):
        return json.loads(run("bdn-overhead-check.py", "--json", *args))

    def test_overhead_only(self):
        d = self.check("--before", self.BEFORE, "--after", self.AFTER)
        s = d["summary"]
        self.assertLess(s["median_d_overhead_ns"], -2.5)
        self.assertEqual(s["counts"]["overhead-only"], s["benchmarks"])
        r = d["rows"][0]
        self.assertAlmostEqual(r["d_result"], r["workload_part"] + r["overhead_part"], places=6)

    def test_mixed_step_splits_real_regression(self):
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            after = os.path.join(tmp, "after")
            shutil.copytree(self.AFTER, after)
            f = os.path.join(after, "System.Threading.Tests.Perf_Interlocked-report-full.json")
            with open(f, encoding="utf-8") as fh:
                rep = json.load(fh)
            for m in rep["Benchmarks"][0]["Measurements"]:  # make one workload 2x slower
                if m["IterationMode"] == "Workload":
                    m["Nanoseconds"] *= 2
            with open(f, "w", encoding="utf-8") as fh:
                json.dump(rep, fh)
            d = self.check("--before", self.BEFORE, "--after", after)
        name = rep["Benchmarks"][0]["FullName"]
        s = d["summary"]
        self.assertEqual(s["workload_regressions"], [name])
        self.assertEqual(s["counts"]["both"], 1)  # tiny benchmark: the overhead shift is material too
        self.assertEqual(s["reported_regressions_real"], 1)
        self.assertEqual(s["reported_regressions_overhead_only"], s["benchmarks"] - 1)

    def _scaled_copy(self, tmp, name, factor, src=None):
        import shutil
        d = os.path.join(tmp, name)
        shutil.copytree(src or self.AFTER, d)
        f = os.path.join(d, "System.Threading.Tests.Perf_Interlocked-report-full.json")
        with open(f, encoding="utf-8") as fh:
            rep = json.load(fh)
        for m in rep["Benchmarks"][0]["Measurements"]:
            if m["IterationMode"] == "Workload":
                m["Nanoseconds"] *= factor
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(rep, fh)
        return d, rep["Benchmarks"][0]["FullName"]

    def test_multi_run_requires_non_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            a1, name = self._scaled_copy(tmp, "a1", 2.0)   # both after runs much slower: confirmed
            a2, _ = self._scaled_copy(tmp, "a2", 1.9)
            d = self.check("--before", self.BEFORE, "--before", self.BEFORE, "--after", a1, "--after", a2)
            self.assertTrue(d["summary"]["confirmed"])
            self.assertEqual(d["summary"]["workload_regressions"], [name])
            a3, _ = self._scaled_copy(tmp, "a3", 1.0, self.BEFORE)  # one after run at baseline: overlap
            d = self.check("--before", self.BEFORE, "--before", self.BEFORE, "--after", a1, "--after", a3)
            self.assertEqual(d["summary"]["workload_regressions"], [])

    def test_emits_low_overhead_benchmarks_for_kql(self):
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            b = os.path.join(tmp, "b")
            shutil.copytree(self.BEFORE, b)
            f = os.path.join(b, "System.Threading.Tests.Perf_Interlocked-report-full.json")
            with open(f, encoding="utf-8") as fh:
                rep = json.load(fh)
            for m in rep["Benchmarks"][0]["Measurements"]:  # OperationsPerInvoke-like: ~0 overhead per op
                if m["IterationMode"] == "Overhead":
                    m["Nanoseconds"] /= 100
            with open(f, "w", encoding="utf-8") as fh:
                json.dump(rep, fh)
            kql = os.path.join(tmp, "low.kql")
            out = run("bdn-overhead-check.py", "--before", b, "--after", self.AFTER, "--emit-low-overhead-kql", kql)
            text = pathlib.Path(kql).read_text()
        self.assertIn("1 benchmark(s) report < 1 ns overhead/op", out)
        self.assertIn('let low_overhead = dynamic(["%s"]);' % rep["Benchmarks"][0]["FullName"], text)

    def test_names_filter_from_issue_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            names = os.path.join(tmp, "issues.json")
            with open(names, "w", encoding="utf-8") as fh:
                json.dump([{"benchmarks": [{"name": "System.Threading.Tests.Perf_Interlocked.Increment_long"},
                                           {"name": "Not.In.Reports<String>.X"}]}], fh)
            d = self.check("--before", self.BEFORE, "--after", self.AFTER, "--names", names)
        self.assertEqual([r["name"] for r in d["rows"]], ["System.Threading.Tests.Perf_Interlocked.Increment_long"])
        self.assertEqual(d["summary"]["missing_names"], ["Not.In.Reports<String>.X"])

    def test_same_run_is_unchanged(self):
        d = self.check("--before", self.BEFORE, "--after", self.BEFORE)
        self.assertEqual(d["summary"]["counts"]["unchanged"], d["summary"]["benchmarks"])


class FetchBdnReports(unittest.TestCase):
    def test_report_stem_mapping(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("fbr", os.path.join(SCRIPTS, "fetch-bdn-reports.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        self.assertEqual(m.report_stem("System.Collections.IterateFor<Int32>.IList(Size: 512)"),
                         "System.Collections.IterateFor_Int32_")
        self.assertEqual(m.report_stem("System.Collections.ContainsKeyTrue<Int32, Int32>.SortedDictionary(Size: 512)"),
                         "System.Collections.ContainsKeyTrue_Int32, Int32_")
        self.assertEqual(m.report_stem("System.Linq.Tests.Perf_ImmutableArrayExtensions.SequenceEqual(input: ICollection)"),
                         "System.Linq.Tests.Perf_ImmutableArrayExtensions")
        self.assertEqual(m.report_stem('System.Tests.Perf_String.Trim(s: "a.b")'), "System.Tests.Perf_String")
        self.assertEqual(m.report_stem("Benchstone.BenchI.Ackermann.Test"), "Benchstone.BenchI.Ackermann")


class CommitRangeSuspects(unittest.TestCase):
    def test_ranks_jit_wasm_and_flags_engine(self):
        with tempfile.TemporaryDirectory() as repo:
            def git(*a):
                subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True)

            def commit(path, content, msg):
                full = os.path.join(repo, path)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as f:
                    f.write(content)
                git("add", "-A")
                git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)

            git("init", "-q")
            commit("eng/testing/BrowserVersions.props", "<linux_V8Version>15.6.75</linux_V8Version>", "base")
            commit("src/tests/foo/test.cs", "x", "Add a test (#1)")
            commit("src/coreclr/jit/fgwasm.cpp", "x", "[Wasm] JIT change (#2)")
            commit("src/mono/nuget/Microsoft.NET.Workload.Mono.Toolchain.Current.Manifest/WorkloadManifest.targets.in",
                   "x", "Workload manifest (#4)")
            commit("eng/testing/BrowserVersions.props", "<linux_V8Version>15.7.112</linux_V8Version>", "Bump V8 (#3)")
            commit("src/coreclr/jit/lowerarmarch.cpp", "x", "JIT: arm64 lowering (#5)")
            commit("src/coreclr/jit/lowerxarch.cpp", "x", "JIT: xarch lowering (#6)")
            commit("src/libraries/System.Private.CoreLib/src/System/Runtime/CompilerServices/CastCache.cs", "x",
                   "Use acquire reads for cast cache entries (#7)")
            base = subprocess.run(["git", "-C", repo, "rev-list", "--max-parents=0", "HEAD"],
                                  capture_output=True, encoding="utf-8", errors="replace").stdout.strip()
            self.assertNotEqual(run("commit-range-suspects.py", base, "HEAD", cwd=repo, ok=False).returncode, 0)
            d = json.loads(run("commit-range-suspects.py", base, "HEAD", "--json", "--profile", "coreclr-wasm", cwd=repo))
            self.assertEqual(d["commit_count"], 7)
            self.assertEqual(len(d["harness_build_commits"]), 1)
            self.assertTrue(d["v8_changed"])
            self.assertEqual(d["v8_version"], {"base": "15.6.75", "head": "15.7.112"})
            ranked = [c["pr"] for c in d["commits"]]
            self.assertEqual(ranked[:2], [3, 2])
            self.assertIn(1, ranked[-3:])  # tests and other-arch JIT files score 0 for wasm
            self.assertGreater(next(c["score"] for c in d["commits"] if c["pr"] == 4), 0)

            # native x64 (from an issue's lane): x64 JIT first, arm64-only JIT low, no V8 check, wasm JIT 0
            issue = os.path.join(repo, "issue.json")
            with open(issue, "w", encoding="utf-8") as f:
                json.dump({"lane": {"profile": "coreclr", "arch": "x64"}}, f)
            n = json.loads(run("commit-range-suspects.py", base, "HEAD", "--json", "--issue", issue, cwd=repo))
            score = {c["pr"]: c["score"] for c in n["commits"]}
            self.assertEqual((n["profile"], n["arch"]), ("coreclr", "x64"))
            self.assertEqual(n["commits"][0]["pr"], 6)
            self.assertGreater(score[7], score[5])
            self.assertEqual(score[2], 0)
            self.assertFalse(n["v8_changed"])


if __name__ == "__main__":
    unittest.main()
