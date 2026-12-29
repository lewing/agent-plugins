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
        self.assertIn("IssueRunConfigurations['r2rtype']) == 'r2r'", w["kql"])
        # native Windows x64 tiered (#78368): exact 2-key bag excludes the runtimeasync/r2r_interpreter lanes
        n = json.loads(run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-78368-trimmed.json")))
        ln = n["lane"]
        self.assertEqual((ln["profile"], ln["arch"], ln["os_family"]), ("coreclr", "x64", "windows"))
        self.assertEqual(ln["configs"], {"CompilationMode": "tiered", "RunKind": "micro"})
        self.assertEqual(ln["kql"].splitlines()[0], "| where BuildArchitecture =~ 'x64' and OsName startswith 'Windows'")
        self.assertNotIn("RunQueue", ln["kql"])  # legacy ViperWindows label is not a lab queue
        self.assertIn("array_length(bag_keys(RunConfigurations)) == 2", ln["kql"])
        self.assertNotIn("wasm", ln["kql"])
        self.assertEqual(n["benchmarks"][0]["name"], "System.Reflection.Invoke.Field_Set_class")
        kql = run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-78368-trimmed.json"), "--lane-kql")
        self.assertEqual(kql.strip(), ln["kql"])

    def test_os_values_map_to_lab_osname(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("pip_", os.path.join(SCRIPTS, "perf-issue-parse.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        # issue DATA Os -> real OsName (lab, Nov 2026); KQL startswith is case-insensitive
        for os_value, osname, fam in (("MacOSX1021", "Mac OS X 10.21", "mac"), ("MacOSX13", "Mac OS X 10.21", "mac"),
                                      ("Ubuntu2204", "ubuntu 22.04", "ubuntu"), ("AzureLinux3", "azurelinux 3.0", "azurelinux"),
                                      ("Windows1022631", "Windows 10.0.22621", "windows")):
            ln = m.lane_of({"RunType": {"Arch": "ARM64", "Os": os_value, "Configs": ["CompilationMode:tiered"]}})
            prefix = ln["kql"].split("OsName startswith '")[1].split("'")[0]
            self.assertTrue(osname.lower().startswith(prefix.lower()), (os_value, prefix))
            self.assertEqual(ln["os_family"], fam)  # = the first OsName word, as in KQL 11's Lane label
            self.assertNotIn("warning", ln)
        self.assertIn("unknown OS", m.lane_of({"RunType": {"Os": "Fedora41"}})["warning"])

    def test_android_lane_matches_config_key_and_value_without_case(self):
        fixture = os.path.join(FIX, "issue-83963-trimmed.json")
        kql = run("perf-issue-parse.py", "--file", fixture, "--lane-kql")
        self.assertIn("| where BuildRepo == 'dotnet/runtime' and BuildBranch == 'refs/heads/main'", kql)
        self.assertIn("array_length(bag_keys(RunConfigurations)) == 5", kql)
        self.assertIn("IssueRunConfigurations = parse_json(tolower(tostring(RunConfigurations)))", kql)
        self.assertIn("tostring(IssueRunConfigurations['codegentype']) == 'jit'", kql)

    def test_android_lane_filters_device_queue_without_pinning_os_version(self):
        fixture = os.path.join(FIX, "issue-83963-trimmed.json")
        lane = json.loads(run("perf-issue-parse.py", "--file", fixture))["lane"]
        self.assertEqual(lane["queue_label"], "Pixel")
        self.assertEqual(lane["run_queue"], "Windows.11.Amd64.Pixel.Perf")
        self.assertIn("| where RunQueue =~ 'Windows.11.Amd64.Pixel.Perf'", lane["kql"].splitlines())
        self.assertIn("OsName startswith 'Windows'", lane["kql"])
        self.assertNotIn("22621", lane["kql"])

    def test_apk_size_regressions_are_bytes_not_timing_bands(self):
        fixture = os.path.join(FIX, "issue-83963-trimmed.json")
        d = json.loads(run("perf-issue-parse.py", "--file", fixture))
        self.assertEqual(len(d["benchmarks"]), 4)
        for b in d["benchmarks"]:
            self.assertAlmostEqual(b["baseline_bytes"], 15.41 * 1024**2)
            self.assertAlmostEqual(b["test_bytes"], 15.43 * 1024**2)
            self.assertIsNone(b["baseline_ns"])
            self.assertIsNone(b["test_ns"])
            self.assertIsNone(b["delta_ns"])
            self.assertEqual(b["ratio"], 1.0)  # the filed ratio is rounded
        self.assertEqual(d["shape"]["by_size_band"], [])
        summary = run("perf-issue-parse.py", "--file", fixture, "--summary")
        self.assertIn("regressions 4, improvements 0", summary)

    def test_sdk_lanes_use_sdk_repo_and_filed_branch(self):
        for number, arch, kind in ((83971, "x64", "bepuphysics"), (83965, "x86", "sdk_scenarios")):
            with self.subTest(number=number):
                fixture = os.path.join(FIX, f"issue-{number}-trimmed.json")
                d = json.loads(run("perf-issue-parse.py", "--file", fixture))
                lane = d["lane"]
                self.assertEqual((lane["repo"], lane["branch"], lane["arch"]), ("dotnet/sdk", "11.0", arch))
                self.assertEqual(lane["configs"]["RunKind"], kind)
                self.assertIn("| where BuildRepo == 'dotnet/sdk' and BuildBranch == '11.0'", lane["kql"])
                self.assertIn("| where RunQueue =~ 'Windows.11.Amd64.Viper.Perf'", lane["kql"].splitlines())
                if number == 83965:
                    self.assertEqual({b["counter"]: b["baseline_ns"] for b in d["benchmarks"]},
                                     {"Process Time": 365670000, "Time on Thread": 292950000})

    def test_improvement_issue_is_binned(self):
        d = json.loads(run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-83135-trimmed.json")))
        sh = d["shape"]
        self.assertEqual((sh["regressions"], sh["improvements"]), (0, 12))
        self.assertEqual(sh["by_size_band"], [])
        self.assertEqual(sum(b["n"] for b in sh["improvement_by_size_band"]), 12)
        # tiers use the size of the speedup: 0.52x (130.76 -> 68.21 ns) is a 1.9x improvement
        self.assertEqual(sh["improvement_tiers"], {"gt10x": 0, "1.5-10x": 5, "1.1-1.5x": 6, "lt1.1x": 1})
        band = next(b for b in sh["improvement_by_size_band"] if b["band_ns"] == "100-300")
        self.assertEqual(band["n"], 3)
        self.assertLess(band["median_delta_ns"], 0)
        summary = run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-83135-trimmed.json"), "--summary")
        self.assertIn("improvements tiers:", summary)
        self.assertIn("100-300", summary)

    def test_report_age_counts_from_the_step_not_the_filing(self):
        import datetime
        import importlib.util
        spec = importlib.util.spec_from_file_location("pip", os.path.join(SCRIPTS, "perf-issue-parse.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        now = datetime.datetime(2026, 11, 24, 15, 0)
        # #83137: step Nov 17, filed Nov 24 - reports are already gone on the day it was filed
        data = {"RegressionDate": "2026-11-17T16:07:03"}
        issue = {"createdAt": "2026-11-24T11:12:58Z"}
        age = m.report_age(data, issue, now)
        self.assertAlmostEqual(age, 6.95, places=1)
        w = m.report_warning(age, m._days_since(issue["createdAt"], now))
        self.assertIn("probably gone", w)
        self.assertIn("filed 6.8 days after it", w)
        fresh = m.report_warning(m.report_age({"RegressionDate": "2026-11-23T10:00:00"}, {}, now))
        self.assertIn("fetch its BDN reports now", fresh)
        # no usable RegressionDate (some native issues have 0001-01-01): fall back to createdAt
        self.assertAlmostEqual(m.report_age({"RegressionDate": "0001-01-01T00:00:00"}, issue, now), 0.16, places=1)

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

    def test_names_kinds_and_empty_selection(self):
        rows = self.check("--before", self.BEFORE, "--after", self.AFTER)["rows"]
        with tempfile.TemporaryDirectory() as tmp:
            issue = os.path.join(tmp, "improvements.json")
            with open(issue, "w", encoding="utf-8") as f:
                json.dump({"number": 83957, "benchmarks": [{"name": rows[0]["name"], "kind": "improvement"}]}, f)
            d = self.check("--before", self.BEFORE, "--after", self.AFTER, "--names", issue)
            self.assertEqual([r["name"] for r in d["rows"]], [rows[0]["name"]])  # improvements count by default
            p = run("bdn-overhead-check.py", "--before", self.BEFORE, "--after", self.AFTER, "--names", issue,
                    "--kind", "regression", ok=False)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("no regression benchmarks (1 benchmarks in the file, kinds: improvement)", p.stderr)
            empty = os.path.join(tmp, "empty.txt")
            open(empty, "w").close()
            p = run("bdn-overhead-check.py", "--before", self.BEFORE, "--after", self.AFTER, "--names", empty, ok=False)
            self.assertIn("no benchmark names in the file", p.stderr)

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
            same = self.check("--before", self.BEFORE, self.BEFORE, "--after", a1, a2)  # one flag, two runs each
            self.assertEqual((same["summary"]["runs_before"], same["summary"]["runs_after"]), (2, 2))
            self.assertEqual(same["summary"]["counts"], d["summary"]["counts"])
            one = self.check("--before", self.BEFORE, "--after", a1 + "+" + a2)  # one run in two places
            self.assertEqual(one["summary"]["runs_after"], 1)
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


PERF_CACHE = os.path.join(SCRIPTS, "..", "..", "perf-lab-probe", "scripts", "perf-cache.py")
FAKE_HLX = """
import json, os, pathlib, sys
with open(os.environ["FAKE_HLX_LOG"], "a", encoding="utf-8") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
if os.environ.get("FAKE_HLX_FAIL"):
    sys.exit("hlx: should not be called")
d = os.path.join(os.environ["FAKE_HELIX"], sys.argv[3])
print(json.dumps({"files": [{"Name": n, "Uri": pathlib.Path(d, n).as_uri()} for n in sorted(os.listdir(d))]}))
"""


@unittest.skipUnless(os.path.isfile(PERF_CACHE), "perf-cache.py (perf-lab-probe) is not next to this skill")
class FetchBdnReportsCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        for p in (0, 1):
            d = os.path.join(t, "helix", f"wasm.P{p}")
            os.makedirs(d)
            for n in (f"Ns.C{p}-report-full.json", f"Ns.Other{p}-report-full.json", "console.abc.log", "other.txt"):
                pathlib.Path(d, n).write_text(self.report(True) if n.endswith(".json") else n)
        bindir = os.path.join(t, "bin")
        os.makedirs(bindir)
        script = os.path.join(bindir, "hlx.py")
        pathlib.Path(script).write_text(FAKE_HLX)
        if os.name == "nt":
            hlx = os.path.join(bindir, "hlx.cmd")
            pathlib.Path(hlx).write_text(f'@"{sys.executable}" "{script}" %*\r\n')
        else:
            hlx = os.path.join(bindir, "hlx")
            pathlib.Path(hlx).write_text(f"#!{sys.executable}\n" + FAKE_HLX)
            os.chmod(hlx, 0o755)
        self.names = os.path.join(t, "names.txt")
        pathlib.Path(self.names).write_text("Ns.C1.Method(x: 1)\n")
        self.cache = os.path.join(t, "cache")
        self.log = os.path.join(t, "hlx.log")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("DOTNET_PERF_CACHE")}
        self.env.update(HLX=hlx, FAKE_HELIX=os.path.join(t, "helix"), FAKE_HLX_LOG=self.log,
                        DOTNET_PERF_CACHE="local:" + self.cache)

    @staticmethod
    def report(overhead):
        ms = [{"IterationMode": "Workload", "IterationStage": "Actual", "Operations": 8, "Nanoseconds": 80}]
        if overhead:
            ms.append({"IterationMode": "Overhead", "IterationStage": "Actual", "Operations": 8, "Nanoseconds": 8})
        return json.dumps({"Benchmarks": [{"DisplayInfo": "Job(EvaluateOverhead=False)" if not overhead else "Job",
                                           "Measurements": ms}]})

    def fetch(self, out, *extra, ok=True, **env):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "fetch-bdn-reports.py"), "JOB-1", "--partitions", "0-1",
                            "--prefix", "wasm.P", os.path.join(self.tmp.name, out), "--no-preflight", *extra],
                           capture_output=True, encoding="utf-8", errors="replace", env=dict(self.env, **env))
        if ok:
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        return p

    def test_put_then_serve_from_cache(self):
        # --names delivers one report, but the cache gets each partition's complete set
        self.fetch("a", "--names", self.names, "--lane", "Wasm Linux R2R", "--build", "20261113.5", "--cache-put")
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, "a", "p1")), ["Ns.C1-report-full.json"])
        entry = os.path.join(self.cache, "bdn", "wasm-linux-r2r", "20261113.5", "wasm.P1")
        self.assertEqual(sorted(n for n in os.listdir(entry) if not n.startswith(".")),
                         ["Ns.C1-report-full.json", "Ns.Other1-report-full.json", "console.abc.log"])
        self.assertTrue(os.path.isfile(os.path.join(self.cache, "bdn-job", "job-1", "ref")))
        # later: Helix is gone; the job index finds the entries without --lane/--build
        p = self.fetch("b", "--console", FAKE_HLX_FAIL="1")
        self.assertIn("2 of 2 work item(s) served", p.stderr)
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, "b", "p0")), ["console.abc.log"])
        self.assertEqual(len(pathlib.Path(self.log).read_text().splitlines()), 2)  # only the first run listed

    def test_default_is_unchanged_and_missing_tool_is_a_note(self):
        del self.env["DOTNET_PERF_CACHE"]
        self.fetch("a")
        self.assertFalse(os.path.exists(self.cache))
        p = self.fetch("b", DOTNET_PERF_CACHE="local:" + self.cache, DOTNET_PERF_CACHE_TOOL=os.path.join(self.tmp.name, "nope.py"))
        self.assertIn("perf-cache.py was not found", p.stderr)
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp.name, "b", "p0"))),
                         ["Ns.C0-report-full.json", "Ns.Other0-report-full.json"])
        p = self.fetch("c", "--cache-put", ok=False)
        self.assertIn("--cache-put needs --lane and --build", p.stderr)

    def test_runs_without_overhead_evaluation_are_not_stored(self):
        for n in ("Ns.C0-report-full.json", "Ns.Other0-report-full.json"):
            pathlib.Path(self.tmp.name, "helix", "wasm.P0", n).write_text(self.report(False))
        p = self.fetch("a", "--lane", "x64 ubuntu tiered", "--build", "1", "--cache-put")
        self.assertIn("not storing 1 work item(s) without BDN overhead evaluation", p.stderr)
        lane = os.path.join(self.cache, "bdn", "x64-ubuntu-tiered", "1")
        self.assertEqual(os.listdir(lane), ["wasm.P1"])
        self.assertEqual(len(os.listdir(os.path.join(self.tmp.name, "a", "p0"))), 2)  # still delivered
class LabStepsPlotTestMatching(unittest.TestCase):
    NAMES = ["System.Collections.Perf_Frozen<ReferenceType>.Contains_True(Count: 4)",
             "System.Collections.Perf_Frozen<ReferenceType>.Contains_True(Count: 64)",
             "System.Tests.Perf_Array.Reverse(Int32[])",
             "System.Memory.Span<Byte>.Clear(Size: 33)"]

    def mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lsp", os.path.join(SCRIPTS, "lab-steps-plot.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_pasted_names_regexes_and_near_misses(self):
        m, n = self.mod(), self.NAMES
        self.assertEqual(m.match_tests(n[0], n), [n[0]])  # exact name, despite (): regex would miss it
        self.assertEqual(m.match_tests("Contains_True(Count: 64)", n), [n[1]])  # substring fallback
        self.assertEqual(m.match_tests("Reverse(Int32[])", n), [n[2]])  # doesn't compile as a regex
        self.assertEqual(m.match_tests(r"Clear\(Size: \d+\)", n), [n[3]])  # still a regex
        self.assertEqual(m.match_tests(r"Clear\(Size", n, literal=True), [])
        self.assertIn(n[0], m.near_misses("Perf_Frozen<ReferenceType>.Contains_False(Count: 4)", n))
        self.assertEqual(m.near_misses("zzz", n), [])


class FetchBdnReportsOutage(unittest.TestCase):
    def mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("fbr2", os.path.join(SCRIPTS, "fetch-bdn-reports.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    @staticmethod
    def closed_port():
        import socket
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0))
            return sk.getsockname()[1]

    def test_failure_kinds(self):
        m = self.mod()
        self.assertEqual(m.failure_kind("p3/x.json: HTTP Error 404: The specified blob does not exist."), "expired")
        self.assertEqual(m.failure_kind("hlx files J W timed out after 60s (Helix unreachable?)"), "unreachable")
        self.assertEqual(m.failure_kind("p3/x.json: <urlopen error [Errno 61] Connection refused>"), "unreachable")
        self.assertEqual(m.failure_kind("hlx files J W failed (1): 503 Service Unavailable"), "unreachable")
        self.assertEqual(m.failure_kind("hlx files J W failed (1): bad json"), "other")
        self.assertIsNotNone(m.preflight("http://127.0.0.1:{}/".format(self.closed_port()), timeout=5))

    def test_unreachable_helix_exits_3_with_its_own_message(self):
        env = dict(os.environ, HELIX_URL="http://127.0.0.1:{}/".format(self.closed_port()), HLX=sys.executable)
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "fetch-bdn-reports.py"), "job", "wi", d],
                               capture_output=True, encoding="utf-8", env=env, timeout=60)
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("Helix unreachable (outage?), not expired", p.stderr)
        self.assertNotIn("has expired", p.stderr)

    @unittest.skipIf(os.name == "nt", "fake hlx is a shell script")
    def test_hung_hlx_times_out(self):
        with tempfile.TemporaryDirectory() as d:
            hlx = pathlib.Path(d, "hlx")
            hlx.write_text("#!/bin/sh\nsleep 30\n")
            hlx.chmod(0o755)
            env = dict(os.environ, HLX=str(hlx))
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "fetch-bdn-reports.py"), "job",
                                "--partitions", "0-1", "--prefix", "wasm.Partition", os.path.join(d, "out"),
                                "--no-preflight", "--timeout", "1"], capture_output=True, encoding="utf-8", env=env,
                               timeout=60)
        self.assertEqual(p.returncode, 3, p.stderr)
        self.assertIn("timed out after 1.0s", p.stderr)
        self.assertIn("2 of 2 failure(s) were timeouts", p.stderr)


class ModeSplit(unittest.TestCase):
    @staticmethod
    def rows(test, comp, r2r, interp, r2r_after, interp_after=None, comp_after=None):
        out = []
        for lane, b, a in (("r2r_composite", comp, comp_after or comp), ("r2r", r2r, r2r_after),
                           ("interp", interp, interp_after or interp)):
            out.append("\t".join(map(str, [lane, test, b * 0.99, b * 1.01, b, 3, a * 0.99, a * 1.01, a, 3])))
        return out

    def test_r2r_skew_in_mostly_interpreted_tests(self):
        lines = ["Lane\tTestName\tBLo\tBHi\tBMed\tBN\tALo\tAHi\tAMed\tAN"]
        for i in range(12):  # mostly interpreted on r2r (r2r ~ interp >> composite), regress on r2r only
            lines += self.rows("NS.A.T{}(x: {})".format(i, i), 100, 3000, 3100, 3300)
        for i in range(12):  # precompiled (r2r ~ composite), flat on r2r, mixed on the interpreter
            lines += self.rows("NS.B.T{}".format(i), 100, 105, 3000, 105, 3300 if i % 2 else 2700)
        lines += self.rows("NS.C.Same", 100, 120, 150, 120)  # composite ~ interp: undetermined
        lines.append("r2r\tNS.D.Bad\tx\t\t0\t3\t1\t1\t1\t3")  # unparsable: dropped
        with tempfile.TemporaryDirectory() as d:
            tsv = os.path.join(d, "perlane.tsv")
            with open(tsv, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            out = run("mode-split.py", tsv, "--namespaces", "3")
            self.assertRegex(out, r"mostly interpreted\s+r2r\s+12\s+12\s+0")
            self.assertRegex(out, r"precompiled\s+interp\s+12\s+6\s+6")
            self.assertRegex(out, r"undetermined\s+r2r\s+1\s")
            self.assertIn("r2r regressions concentrate in mostly-interpreted tests: 12/0", out)
            self.assertIn("  12  NS", out)
            j = json.loads(run("mode-split.py", tsv, "--json"))
            self.assertIn("concentrate", j["verdict"])
            pairs = os.path.join(d, "pairs.tsv")
            with open(pairs, "w", encoding="utf-8") as f:
                f.write("Lane\tPair\tN\tGeoMean\tUp10\tDown10\tAt\n")
                for lane, gs in (("interp", [1.0, 1.17, 1.0, 0.86, 1.0]), ("r2r", [1.0, 1.06, 1.0, 1.0, 1.0])):
                    for k, g in enumerate(gs):
                        f.write("{}\tb{}->b{}\t5000\t{}\t0\t0\t2026-12-0{}\n".format(lane, k, k + 1, g, k + 1))
                f.write("interp\tb1->b3\t300\t1.5\t0\t0\t2026-12-03\n")  # skips a build: ignored
            out = run("mode-split.py", tsv, "--pairs", pairs, "--before", "b0,b1", "--after", "b2,b3")
            self.assertIn("interp: lane-wide x1.17 at b1->b2, reverted at b3->b4 (excursion builds b2, b3); "
                          "KQL 14 uses b2, b3", out)
            self.assertIn("r2r: lane-wide x1.06 at b1->b2, persists", out)
            self.assertIn("CAUTION: lane-wide excursion on interp", out)
            out = run("mode-split.py", tsv, "--pairs", pairs, "--before", "b0", "--after", "b5")
            self.assertNotIn("CAUTION", out)  # the excursion is outside KQL 14's builds
            stopped = os.path.join(d, "stopped.tsv")  # the interpreter lane has before values only
            with open(stopped, "w", encoding="utf-8") as f:
                for ln in lines:
                    c = ln.split("\t")
                    if c[0] == "interp":
                        c[6:10] = ["", "", "", ""]
                    f.write("\t".join(c) + "\n")
            out = run("mode-split.py", stopped)
            self.assertRegex(out, r"mostly interpreted\s+r2r\s+12\s+12\s+0")
            self.assertNotRegex(out, r"\binterp\s+\d+\s+\d+")
            self.assertIn("No after-step data for interp", out)
            noint = os.path.join(d, "noint.tsv")
            with open(noint, "w", encoding="utf-8") as f:
                f.write("\n".join(l for l in lines if not l.startswith("interp")) + "\n")
            p = run("mode-split.py", noint, ok=False)
            self.assertIn("no rows for lane(s) interp", p.stderr)
            ref = os.path.join(d, "interp-before.tsv")
            with open(ref, "w", encoding="utf-8") as f:
                f.write("TestName\tIMed\n" + "".join("NS.A.T{}(x: {})\t3100\n".format(i, i) for i in range(12)))
            out = run("mode-split.py", noint, "--lane-ref", "interp=" + ref)
            self.assertRegex(out, r"mostly interpreted\s+r2r\s+12\s+12\s+0")
            import random
            rnd = random.Random(7)
            sig = {"NS.A.T{}(x: {})".format(i, i): 1.1 + 0.05 * (i % 5) for i in range(12)}

            def kql14(path, factor, noise=0.01):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(lines[0] + "\n")
                    for t, k in sig.items():
                        for lane, b in (("r2r_composite", 100.0), ("r2r", 3000.0), ("interp", 3100.0)):
                            a = b * (k ** factor if lane == "interp" else 1.0) * (1 + rnd.uniform(-noise, noise))
                            f.write("\t".join(map(str, [lane, t, b, b, b, 3, a, a, a, 3])) + "\n")
            now, exc, rev = (os.path.join(d, x + ".tsv") for x in ("now", "exc", "rev"))
            kql14(now, 1)
            kql14(exc, 1)
            kql14(rev, -1)
            out = run("mode-split.py", now, "--compare", exc, "--ceiling", rev)
            self.assertRegex(out, r"interp\s+n=\s+12 r=\+0\.9\d \(ceiling \+0\.9\d\)\s+this/earlier median (0\.99|1\.0)")
            self.assertIn("SAME SIGNATURE", out)
            self.assertEqual(out.count("SAME SIGNATURE"), 1)  # the flat R2R lanes don't share a move
            p = run("mode-split.py", tsv, "--target", "nope", ok=False)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("no rows for lane(s) nope", p.stderr)


class FetchBdnReportsFanOut(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "fake hlx is a shell script")
    def test_jobs_tsv_fetches_every_lane_and_build_and_waits(self):
        with tempfile.TemporaryDirectory() as d:
            src = pathlib.Path(d, "src")
            src.mkdir()
            (src / "A-report-full.json").write_text("{}")
            hlx = pathlib.Path(d, "hlx")  # lists one report per work item; job 'bad' fails like an expired job
            hlx.write_text("#!/bin/sh\n[ \"$2\" = bad ] && { echo 'HTTP 404' >&2; exit 1; }\n"
                           "sleep 1\necho '[{\"Name\": \"A-report-full.json\", \"Uri\": \"%s\"}]'\n"
                           % (src / "A-report-full.json").as_uri())
            hlx.chmod(0o755)
            tsv = pathlib.Path(d, "jobs.tsv")
            tsv.write_text("Lane\tBuildName\tHelixJobs\n"
                           "r2r\t20261214.1\t[\"j1\"]\nr2r\t20261214.3\tj2\n"
                           "r2r_composite\t20261214.1\t[\"j3\", \"j4\"]\ninterp\t20261214.1\tbad\n")
            out = os.path.join(d, "out")
            env = dict(os.environ, HLX=str(hlx))
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "fetch-bdn-reports.py"), "--jobs-tsv", str(tsv),
                                out, "--partitions", "0-1", "--prefix", "wasm.Partition", "--no-preflight",
                                "--parallel", "8"], capture_output=True, encoding="utf-8", env=env, timeout=120)
            lines = sorted(p.stdout.splitlines())
            self.assertEqual(len(lines), 5, p.stdout + p.stderr)
            self.assertEqual(p.returncode, 1)  # one job expired
            self.assertTrue(any(l.startswith("interp\t20261214.1\tbad\texpired") for l in lines), lines)  # 404
            for rel in ("r2r/20261214.1/p0", "r2r/20261214.3/p1", "r2r_composite/20261214.1/j3/p0",
                        "r2r_composite/20261214.1/j4/p1"):
                self.assertTrue(os.path.isfile(os.path.join(out, rel, "A-report-full.json")), rel)  # all finished
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "fetch-bdn-reports.py"), "--jobs-tsv", str(tsv),
                                out, "--prefix", "P", "--partitions", "0", "--lanes", "r2r", "--builds", "20261214.3",
                                "--no-preflight"], capture_output=True, encoding="utf-8", env=env, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(len(p.stdout.splitlines()), 1)


class GcCost(unittest.TestCase):
    def test_per_gc_cost_signature(self):
        rows = ["Lane\tTestName\tD\tDA\tG0\tG0A\tAl"]
        for lane, cost_ns, shift in (("r2r_composite", 7000.0, 1.0), ("r2r", -4000.0, 1.0), ("interp", 0.0, 1.15)):
            for i, g0 in enumerate([0, 0, 0, 0.5, 0.5, 5, 5, 50, 50, 500, 500]):
                d = 1000.0 + 100 * i + g0 * 1000
                rows.append("\t".join(map(str, [lane, "T{}".format(i), d, d * shift + cost_ns * g0 / 1000, g0, g0, 0])))
        with tempfile.TemporaryDirectory() as tmp:
            tsv = os.path.join(tmp, "gc.tsv")
            with open(tsv, "w", encoding="utf-8") as f:
                f.write("\n".join(rows) + "\n")
            out = run("gc-cost.py", tsv, "--lanes", "r2r_composite,r2r,interp")
            self.assertIn("r2r_composite: per-GC cost change, +7.0 us per gen0 GC", out)
            self.assertIn("r2r: per-GC cost change, -4.0 us per gen0 GC", out)
            # a proportional lane-wide shift grows in ns with the band too: the flat no-GC band is what rules it out
            self.assertIn("interp: no per-GC cost signature (tests without GCs moved too (median x1.150))", out)
            j = json.loads(run("gc-cost.py", tsv, "--json"))
            self.assertAlmostEqual(j["lanes"]["r2r_composite"]["bands"][">=100"]["median_delta_ns"], 3500.0)
            self.assertEqual(j["lanes"]["r2r_composite"]["gen0_ratio"], 1.0)
            p = run("gc-cost.py", tsv, "--lanes", "nope", ok=False)
            self.assertIn("no rows for lane(s) nope", p.stderr)


class WasmPgoCheck(unittest.TestCase):
    def test_perf_targets_and_pack_assets(self):
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "performance")
            t = pathlib.Path(repo, "src", "benchmarks", "micro", "MicroBenchmarks.Wasm.targets")
            t.parent.mkdir(parents=True)
            t.write_text("<Project><PropertyGroup><PublishReadyToRun>true</PublishReadyToRun></PropertyGroup></Project>\n")
            g = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t"]
            subprocess.run(["git", "init", "-q", repo], check=True)
            subprocess.run(g + ["add", "-A"], check=True)
            subprocess.run(g + ["commit", "-qm", "a"], check=True)
            pack = pathlib.Path(d, "payload", "data")
            pack.mkdir(parents=True)
            (pack / "RuntimeList.xml").write_text('<FileList><File Type="Runtime" Path="x.dll" /></FileList>\n')
            args = ["--perf-repo", repo, "--perf-commit", "HEAD", "--payload", str(pack.parent)]
            p = run("wasm-pgo-check.py", *args, ok=False)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("no pgodata asset", p.stdout)
            (pack / "RuntimeList.xml").write_text('<FileList><File Type="pgodata" Path="StandardOptimizationData.mibc" />'
                                                  '</FileList>\n')
            t.write_text(t.read_text() + "<ItemGroup><PublishReadyToRunPgoFiles Include='x.mibc' /></ItemGroup>\n")
            subprocess.run(g + ["commit", "-qam", "b"], check=True)
            p = run("wasm-pgo-check.py", *args, ok=False)
            self.assertEqual(p.returncode, 1)
            self.assertIn("PublishReadyToRunPgoFiles", p.stdout)
            self.assertIn('Type="pgodata"', p.stdout)
            p = run("wasm-pgo-check.py", "--perf-repo", repo, "--payload", os.path.join(d, "nothing"), ok=False)
            self.assertEqual(p.returncode, 2)


class PerfReportHtml(unittest.TestCase):
    def test_report_from_lab_steps_with_figure_bdn_and_provenance(self):
        import re
        with tempfile.TemporaryDirectory() as d:
            series = os.path.join(FIX, "lab-series-83138.tsv")
            steps = os.path.join(d, "steps.json")
            with open(steps, "w", encoding="utf-8") as f:
                f.write(run("lab-steps.py", series, "--issue", os.path.join(FIX, "issue-83138-parsed-trimmed.json"),
                            "--json"))
            bdn = os.path.join(d, "bdn.json")
            with open(bdn, "w", encoding="utf-8") as f:
                f.write(run("bdn-overhead-check.py", "--json", "--before", os.path.join(FIX, "bdn", "before"),
                            "--after", os.path.join(FIX, "bdn", "after")))
            summary = os.path.join(d, "summary.md")
            with open(summary, "w", encoding="utf-8") as f:
                f.write("**Verdict:** step E is dotnet/runtime#137473.\n\n- one\n- `two` [link](https://github.com/dotnet/runtime/pull/1)\n")
            out = os.path.join(d, "rep", "83138")
            p = run("perf-report-html.py", steps, "--out", out, "--series", series, "--summary", summary,
                    "--bdn", bdn, "--step-note", "20261117.9=dotnet/runtime#137473 (high)", "--kql", "11",
                    "--provenance", "Probe=control vs revert", ok=False)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(out + ".html", encoding="utf-8") as f:
                page = f.read()
            with open(out + ".md", encoding="utf-8") as f:
                md = f.read()
            # self-contained: one inline svg figure, no external resources
            self.assertIn("<svg", page)
            self.assertNotRegex(page, r"<script[^>]*src=|<link[^>]*stylesheet|@import|url\(https?:")
            self.assertEqual(run("publish-artifact.py", "--check", out + ".html", ok=False).returncode, 0)
            self.assertIn("prefers-color-scheme: dark", page)
            self.assertIn("dotnet/runtime#137473 (high)", page)
            self.assertIn('<a href="https://github.com/dotnet/runtime/pull/1">link</a>', page)
            self.assertIn('id="tests"', page)
            self.assertIn("KQL 11", page)
            self.assertIn("Probe", page)
            self.assertNotIn(d, page)  # inputs by name and hash, never local paths
            self.assertRegex(page, r"lab-series-83138\.tsv \(sha256 [0-9a-f]{12}\)")
            self.assertTrue(os.path.isfile(out + "-fig1.png") or "![" not in md)
            self.assertIn("## Steps", md)
            self.assertIn("## Provenance", md)
            self.assertIn("dotnet/runtime#137473 (high)", md)
            # the timeline is the lab-steps-plot SVG, embedded without its XML prolog
            self.assertNotIn("<?xml", page)
            self.assertEqual(len(re.findall(r"<table class=\"sortable\"", page)), 2)


class PublishArtifact(unittest.TestCase):
    def write(self, d, name, text):
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def test_checks_block_external_resources_and_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            ok = self.write(d, "ok.html", '<!doctype html><style>a{color:red}</style><svg><rect/></svg>'
                                          '<a href="https://github.com/x">x</a><img src="data:image/png;base64,AA">'
                                          '<script>document.title="x"</script>')
            self.assertEqual(run("publish-artifact.py", "--check", ok, ok=False).returncode, 0)
            for bad, what in (('<script src="https://cdn.example/x.js"></script>', "external <script src>"),
                              ('<link rel="stylesheet" href="https://x/y.css">', "<link>"),
                              ('<style>@import "x.css";</style>', "@import"),
                              ('<img src="https://x/y.png">', "media loaded from the network"),
                              ('<iframe src="x"></iframe>', "nested frame"),
                              ('<script>fetch("/x")</script>', "network or worker API"),
                              ("token ghp_" + "a" * 36, "GitHub token"),
                              ("https://x.blob.core.windows.net/c/f?sv=1&sig=" + "A" * 30, "Azure SAS signature")):
                p = run("publish-artifact.py", "--check", self.write(d, "bad.html", bad), ok=False)
                self.assertEqual(p.returncode, 1, bad)
                self.assertIn(what, p.stderr)
                self.assertNotIn("a" * 36, p.stderr)  # secrets are redacted in the message
            warn = self.write(d, "w.md", "see /Users/someone/src/x and https://dev.azure.com/dnceng/internal/_build")
            p = run("publish-artifact.py", "--check", warn, ok=False)
            self.assertEqual(p.returncode, 0)
            self.assertIn("local path", p.stderr)
            self.assertIn("internal Azure DevOps link", p.stderr)

    def fake_gh(self, d, extension):
        log = os.path.join(d, "gh.log")
        gh = pathlib.Path(d, "gh")
        gh.write_text("#!/bin/sh\necho \"$@\" >> {}\n".format(log) +
                      ("[ \"$1\" = extension ] && echo 'gh pr-artifact\tgithub/gh-pr-artifact\tv0.1.0'\n"
                       if extension else "") +
                      "[ \"$1\" = pr ] && [ \"$2\" = view ] && echo 0123456789abcdef0123456789abcdef01234567\n"
                      "[ \"$1\" = api ] && echo '{\"number\": 3, \"name\": \"n\", \"type\": \"embedded_html\"}'\n"
                      "exit 0\n")
        gh.chmod(0o755)
        return dict(os.environ, PATH=d + os.pathsep + os.environ.get("PATH", "")), log

    @unittest.skipIf(os.name == "nt", "fake gh is a shell script")
    def test_dry_run_prints_and_sends_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            html = self.write(d, "r.html", "<!doctype html><p>ok</p>")
            env, log = self.fake_gh(d, extension=False)
            pr = "https://github.com/dotnet/runtime/pull/139365"
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "publish-artifact.py"), "--pr", pr, "--name",
                                "perf lab", "--html", html, "--dry-run"], capture_output=True, encoding="utf-8", env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("-X PUT repos/dotnet/runtime/pulls/139365/artifacts/perf%20lab", p.stdout)
            self.assertIn('"type": "embedded_html"', p.stdout)
            self.assertIn("dry run: nothing published", p.stdout)
            self.assertIn("gh extension install github/gh-pr-artifact", p.stderr)
            with open(log, encoding="utf-8") as f:
                calls = f.read()
            self.assertNotIn("api", calls)  # only `gh extension list`
            env, log = self.fake_gh(d, extension=True)
            md = self.write(d, "r.md", "![fig](r-fig1.png)\n")
            png = self.write(d, "r-fig1.png", "png")
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "publish-artifact.py"), "--pr", pr, "--name",
                                "perf-lab", "--md", md, "--attach", png, "--dry-run"],
                               capture_output=True, encoding="utf-8", env=env)
            self.assertIn("gh pr-artifact publish " + pr + " --name perf-lab --commit '<PR head commit>' --body-file",
                          p.stdout)
            self.assertIn("--attach", p.stdout)
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "publish-artifact.py"), "--issue",
                                "https://github.com/dotnet/perf-autofiling-issues/issues/83858", "--name", "Lab analysis",
                                "--html", html, "--dry-run"], capture_output=True, encoding="utf-8", env=env)
            self.assertIn("-X POST repos/dotnet/perf-autofiling-issues/issues/83858/artifacts", p.stdout)
            self.assertIn('"name": "Lab analysis"', p.stdout)
            with open(log, encoding="utf-8") as f:
                self.assertNotIn("pr-artifact publish", f.read())

    @unittest.skipIf(os.name == "nt", "fake gh is a shell script")
    def test_publish_routes_call_gh(self):
        with tempfile.TemporaryDirectory() as d:
            html = self.write(d, "r.html", "<!doctype html><p>ok</p>")
            env, log = self.fake_gh(d, extension=False)
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "publish-artifact.py"), "--pr",
                                "https://github.com/o/r/pull/7", "--name", "perf", "--html", html],
                               capture_output=True, encoding="utf-8", env=env)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(log, encoding="utf-8") as f:
                calls = f.read()
            self.assertIn("pr view https://github.com/o/r/pull/7 --json headRefOid", calls)
            self.assertIn("api -X PUT -H X-GitHub-Api-Version: 2026-03-10", calls)
            self.assertIn("repos/o/r/pulls/7/artifacts/perf --input", calls)
            warn = self.write(d, "w.html", "<p>/Users/someone/x</p>")
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "publish-artifact.py"), "--pr",
                                "https://github.com/o/r/pull/7", "--name", "perf", "--html", warn],
                               capture_output=True, encoding="utf-8", env=env)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("--allow-warnings", p.stderr)
            p = run("publish-artifact.py", "--pr", "https://github.com/o/r/pull/7", "--name", "123", "--html", html,
                    "--dry-run", ok=False)
            self.assertNotEqual(p.returncode, 0)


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


class KustoQuery(unittest.TestCase):
    def mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("kq", os.path.join(SCRIPTS, "kusto-query.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_partial_result_is_reported(self):
        m = self.mod()
        # shape of a real v1 response over the 500,000-record limit: one table, an Exceptions row at the end
        d = {"Tables": [{"TableName": "Table_0", "Columns": [{"ColumnName": "x"}],
                         "Rows": [[1], [2], {"Exceptions": [{"error": {"code": "LimitsExceeded", "@message":
                                                                       "E_QUERY_RESULT_SET_TOO_LARGE"}}]}]}]}
        cols, rows, results, problems = m.parse_response(d)
        self.assertEqual((cols, rows), (["x"], [[1], [2]]))
        self.assertEqual(problems, [("partial", "E_QUERY_RESULT_SET_TOO_LARGE")])
        import io
        err = io.StringIO()
        self.assertEqual(m.report_problems(problems, results, len(rows), err), 3)
        self.assertIn("NOT the full answer", err.getvalue())
        self.assertIn("size cap in bytes, not the row limit (2 rows came back)", err.getvalue())
        self.assertIn("--chunk-tests", err.getvalue())

    def test_chunk_tests_splits_the_tests_list(self):
        m = self.mod()
        q = ("let tests = dynamic([@'A(x: 1)', 'B\\'s', \"C, d\", @'E''f', @'Reverse(Int32[])']);  // KQL 11\n"
             "Measurements | where TestName in (tests)")
        parts, n = m.chunk_queries(q, 2)
        self.assertEqual(n, 5)
        self.assertEqual(len(parts), 3)
        self.assertTrue(parts[0].startswith("let tests = dynamic([@'A(x: 1)', 'B\\'s']);  // KQL 11\n"))
        self.assertIn("dynamic([\"C, d\", @'E''f'])", parts[1])
        self.assertIn("dynamic([@'Reverse(Int32[])'])", parts[2])
        self.assertTrue(all(p.endswith("where TestName in (tests)") for p in parts))
        with self.assertRaises(SystemExit):
            m.chunk_queries("Measurements | take 1", 2)

    def test_status_table_and_extra_results(self):
        m = self.mod()
        status_cols = [{"ColumnName": c} for c in ("Timestamp", "Severity", "SeverityName", "StatusCode", "StatusDescription")]
        toc = {"Columns": [{"ColumnName": c} for c in ("Ordinal", "Kind", "Name", "Id", "PrettyName")],
               "Rows": [[0, "QueryResult", "PrimaryResult", "", ""], [1, "QueryResult", "PrimaryResult", "", ""],
                        [2, "QueryProperties", "@ExtendedProperties", "", ""], [3, "QueryStatus", "QueryStatus", "", ""]]}
        d = {"Tables": [{"Columns": [{"ColumnName": "a"}], "Rows": [[1]]}, {"Columns": [{"ColumnName": "b"}], "Rows": [[2]]},
                        {"Columns": [{"ColumnName": "Value"}], "Rows": [["{}"]]},
                        {"Columns": status_cols, "Rows": [["t", 4, "Info", 0, "Query completed successfully"],
                                                          ["t", 2, "Warning", 0, "results may be incomplete"]]}, toc]}
        cols, rows, results, problems = m.parse_response(d)
        self.assertEqual((cols, rows, results), (["a"], [[1]], 2))
        self.assertEqual(problems, [("warning", "results may be incomplete")])
        import io
        self.assertEqual(m.report_problems(problems, results, 1, io.StringIO()), 0)


class LabSteps(unittest.TestCase):
    """#83135: 12 filed composite improvements from several lab steps, some after the compare commit."""

    def result(self, *extra):
        with tempfile.TemporaryDirectory() as d:
            issue = os.path.join(d, "83135.json")
            with open(issue, "w", encoding="utf-8") as f:
                f.write(run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-83135-trimmed.json")))
            out = run("lab-steps.py", os.path.join(FIX, "lab-series-83135.tsv"), "--issue", issue, "--json", *extra)
        return json.loads(out)

    def groups(self, *extra):
        return self.result(*extra)["groups"]

    def test_per_filed_test_verdicts(self):
        v = {t.split(".")[-1]: r for t, r in self.result()["filed_tests"].items()}
        self.assertEqual(v["SetEnvironmentVariable"]["verdict"], "in range")
        self.assertEqual(v["LinkedList(Size: 512)"]["verdict"], "AFTER compare")
        self.assertEqual(v["ImmutableQueue(Size: 512)"]["verdict"], "AFTER compare")
        self.assertTrue(v["ImmutableArray(Size: 512)"]["verdict"].startswith("split"))
        self.assertEqual(v["ImmutableStack(Size: 512)"]["verdict"], "no data")  # trimmed out of the fixture

    def test_multi_step_attribution(self):
        g = {(x["lo"]["build"], x["hi"]["build"]): x for x in self.groups()}
        d = g[("20261116.18", "20261116.30")]  # step D: #137575 + #137144, and the layout revert of step C
        self.assertFalse(d["after_compare"])
        by = {(m["lane_label"], m["test"].split(".")[-1]): m for m in d["members"]}
        self.assertAlmostEqual(by[("R2RType=r2r_composite", 'IndexOfAny(Values: "ßäöüÄÖÜ")')]["pct"], -43.9, delta=0.5)
        self.assertAlmostEqual(by[("R2RType=r2r_composite", "SetEnvironmentVariable")]["pct"], -59.7, delta=0.5)
        self.assertGreater(by[("base", "SetEnvironmentVariable")]["pct"], 100)  # interpreter trade-off
        # ImmutableArray's partition is missing from 20261116.18: wider own bracket, same group
        ia = by[("R2RType=r2r_composite", "ImmutableArray(Size: 512)")]
        self.assertTrue(ia["wider"])
        self.assertEqual((ia["prev_build"], ia["missing_builds"]), ("20261116.5", 1))
        c = g[("20261113.6", "20261113.7")]  # step C: composite layout regression that D reverses
        self.assertEqual({m["lane_label"] for m in c["members"]}, {"R2RType=r2r_composite"})
        self.assertEqual({x["reverses_step"] for x in d["mirrors"]}, {c["id"]})
        # steps E and F happened after the compare commit
        e = g[("20261117.4", "20261117.9")]
        self.assertTrue(e["after_compare"])
        self.assertEqual([m["test"] for m in e["members"]], ["System.Collections.ContainsFalse<Int32>.LinkedList(Size: 512)"])
        self.assertTrue(g[("20261118.2", "20261118.3")]["after_compare"])

    def test_boundary_is_exact_build(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ls", os.path.join(SCRIPTS, "lab-steps.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        # medians can't tell 129|128.8,72,72,72 from 129,128.8|72,72,72; the means can
        vals = [129.2, 129.3, 129.1, 129.1, 128.8, 72.1, 72.1, 72.9, 72.9, 72.9]
        [(i, a, b)] = m.find_steps(vals)
        self.assertEqual(i, 5)
        flat = [100.0, 101.0, 99.0, 100.5, 99.5, 100.2, 99.8, 101.0, 100.1, 99.9]
        self.assertEqual(m.find_steps(flat), [])

    def mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ls2", os.path.join(SCRIPTS, "lab-steps.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_nan_and_nonpositive_rows_are_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.tsv")
            with open(p, "w", encoding="utf-8") as f:
                f.write("Lane\tTestName\tBuildTimeStamp\tBuildName\tCommit\tV\n")
                for i, v in enumerate(["10", "NaN", "10.1", "inf", "0", "9.9", "", "10"] * 3):
                    f.write("x64 ubuntu RunKind=micro\tT\t2026-11-{:02d}T00:00:00Z\tb{}\tc{}\t{}\n".format(i + 1, i, i, v))
            series = self.mod().load(p)
            self.assertEqual(len(series[("x64 ubuntu RunKind=micro", "T")]), 12)
            run("lab-steps.py", p)  # no statistics error on NaN

    def test_drift_reports_sub_threshold_steps(self):
        m = self.mod()
        # #83138 Sort<IntClass>.LinqOrderByExtension on composite (x1e5 ns): about -7% at b4->b5 and -10% at b15->b16,
        # with outliers (3.609, 2.743) next to both steps
        vals = [3.153, 3.159, 3.147, 3.193, 3.609, 3.064, 2.959, 2.95, 2.961, 2.962, 2.885, 3.034, 2.955, 2.743,
                3.001, 2.939, 2.53, 2.669, 2.606, 2.692, 2.773, 2.715, 2.709, 2.704, 2.773, 2.691]
        pts = [{"ts": "2026-11-{:02d}T{:02d}".format(1 + n // 2, n % 2 * 12), "build": "b{}".format(n),
                "commit": "c{}".format(n), "v": v * 1e5} for n, v in enumerate(vals)]
        dr = m.drift(pts, pts[2]["ts"])
        self.assertLess(dr["pct"], -10)
        builds = [x["builds"] for x in dr["soft_steps"]]
        self.assertTrue(any(b in builds for b in ("b4->b5", "b5->b6")), builds)
        self.assertIn("b15->b16", builds)
        self.assertIsNone(m.drift(pts[:6], pts[0]["ts"]))  # too short

    def test_mirror_needs_a_return_to_an_earlier_level(self):
        m = self.mod()

        def step(i, before, after):
            return {"lane": "L", "test": "T", "i": i, "before": before, "after": after}
        up, back = step(5, 100.0, 150.0), step(10, 150.0, 101.0)
        self.assertEqual(m.mirrors([up, back]), [(back, up)])
        # +18% earlier, the level drifted down, then -18% to a new low: equal and opposite moves, not a reversal
        rise, fall = step(3, 100.0, 118.0), step(12, 98.0, 80.4)
        self.assertEqual(m.mirrors([rise, fall]), [])

    def test_table(self):
        out = run("lab-steps.py", os.path.join(FIX, "lab-series-83135.tsv"), "--table", "r2r_composite",
                  "--from", "2026-11-16T15", "--to", "2026-11-17T06")
        self.assertIn("20261116.18", out)
        self.assertIn("20261116.30", out)
        self.assertNotIn("20261117.2 ", out)


class LabStepsPlot(unittest.TestCase):
    def test_svg_timeline_for_83135(self):
        import xml.etree.ElementTree as ET
        with tempfile.TemporaryDirectory() as d:
            issue = os.path.join(d, "83135.json")
            with open(issue, "w", encoding="utf-8") as f:
                f.write(run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-83135-trimmed.json")))
            steps = os.path.join(d, "steps.json")
            series = os.path.join(FIX, "lab-series-83135.tsv")
            with open(steps, "w", encoding="utf-8") as f:
                f.write(run("lab-steps.py", series, "--issue", issue, "--json"))
            ids = [str(g["id"]) for g in json.load(open(steps, encoding="utf-8"))["groups"]
                   if g["lo"]["build"] in ("20261113.6", "20261116.18", "20261117.4", "20261118.2")]
            out = os.path.join(d, "fig")
            md = run("lab-steps-plot.py", series, steps, "--out", out, "--png", "none", "--steps", ",".join(ids),
                     "--label", "{}=D: dotnet/runtime#137575, #137144 (high)".format(ids[1]))
            root = ET.parse(out + ".svg").getroot()  # well-formed
            ns = "{http://www.w3.org/2000/svg}"
            bands = [r for r in root.iter(ns + "rect") if r.get("fill-opacity") == "0.28"]
            self.assertEqual(len(bands), 4)
            self.assertEqual(sum(1 for r in bands if r.get("stroke-dasharray")), 2)  # E and F: after compare
            texts = [t.text or "" for t in root.iter(ns + "text")]
            self.assertIn("issue compare", texts)
            self.assertTrue(any("dotnet/runtime#137575" in t for t in texts))
            self.assertTrue(any("after the issue's compare commit" in t for t in texts))
            self.assertTrue(any(t.startswith("SearchValuesCharTests.IndexOfAny") for t in texts))
            self.assertIn("![Lab steps for #83135](fig.svg)", md)
            self.assertIn("--attach fig.svg", md)
            self.assertTrue(os.path.isfile(out + ".md"))

    def test_cli_parsing(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lsp2", os.path.join(SCRIPTS, "lab-steps-plot.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        self.assertEqual(m.parse_ts("2026-11-10"), m.parse_ts("2026-11-10T00:00:00Z"))
        self.assertEqual(m.parse_ts("2026-11-10T06").hour, 6)
        groups = [{"id": 9, "lo": {"ts": "2026-11-17T16:00:00"}}, {"id": 10, "lo": {"ts": "2026-11-20T01:00:00"}}]
        n = m.letters(groups, ["9=D: #137473 (high)", "10=after compare: ImmutableSortedDictionary"])
        self.assertEqual(n[9], ("D", "#137473 (high)"))
        self.assertEqual(n[10], ("B", "after compare: ImmutableSortedDictionary"))  # not a letter: keeps B

    def test_labels_are_staggered(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lsp", os.path.join(SCRIPTS, "lab-steps-plot.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        rows = {t: r for _, t, _, r in m.stagger([(100, "E*", "middle"), (110, "issue compare", "start"),
                                                  (400, "F*", "middle")])}
        self.assertEqual(rows["E*"], 0)
        self.assertEqual(rows["issue compare"], 1)
        self.assertEqual(rows["F*"], 0)


class LabStepsNative(unittest.TestCase):
    """#83086: macOS arm64 tiered, Mac-only gains inside a 6-day lab outage (141 commits); sibling arm64 lanes share
    the config bag and one of them (Windows StackWalk) has an unrelated 1-hour step inside the outage."""

    def mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ls83086", os.path.join(SCRIPTS, "lab-steps.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def result(self, *extra):
        with tempfile.TemporaryDirectory() as d:
            issue = os.path.join(d, "83086.json")
            with open(issue, "w", encoding="utf-8") as f:
                f.write(run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-83086-trimmed.json")))
            return json.loads(run("lab-steps.py", os.path.join(FIX, "lab-series-83086.tsv"), "--issue", issue,
                                  "--json", *extra))

    def test_issue_lane_matches_arch_and_os(self):
        m = self.mod()
        lanes = {"arm64 ubuntu CompilationMode=tiered,RunKind=micro", "arm64 mac CompilationMode=tiered,RunKind=micro",
                 "x64 windows CompilationMode=tiered,RunKind=micro",
                 "arm64 mac CompilationMode=tiered,ExperimentName=runtimeasync,RunKind=micro"}
        cfg = {"CompilationMode": "tiered", "RunKind": "micro"}
        self.assertEqual(m.issue_lane(lanes, cfg, "ARM64", "mac"), "arm64 mac CompilationMode=tiered,RunKind=micro")
        self.assertEqual(m.issue_lane(lanes, cfg, "x64", "windows"), "x64 windows CompilationMode=tiered,RunKind=micro")
        self.assertIsNone(m.issue_lane(lanes, cfg, "x64", "mac"))
        self.assertEqual(m.issue_lane({"arm64 mac CompilationMode=tiered,RunKind=micro,queue=osx.26.arm64.m4.perf"},
                                      cfg, "arm64", "mac"), "arm64 mac CompilationMode=tiered,RunKind=micro,queue=osx.26.arm64.m4.perf")
        self.assertEqual(self.result()["issue_lane"], "arm64 mac CompilationMode=tiered,RunKind=micro")

    def test_sibling_with_a_different_move_does_not_narrow_the_outage(self):
        g = [g for g in self.result()["groups"] if any(m["lane"].startswith("arm64 mac") for m in g["members"])][0]
        self.assertEqual((g["lo"]["build"], g["hi"]["build"]), ("20261029.5", "20261104.5"))
        self.assertEqual((g["lo"]["commit"], g["hi"]["commit"]), ("39f9ccdead", "38f5cfdad0"))
        self.assertIsNone(g["narrowed_by"])
        self.assertTrue(any("bracket spans 6.2 days (lab outage" in w for w in g["warnings"]))
        win = [m for m in g["members"] if m["lane"].startswith("arm64 windows") and m["test"] == "PerfLabTests.StackWalk.Walk"][0]
        self.assertTrue(win["different_move"])
        # without an issue lane every member narrows (the old behaviour): two sibling lanes' GetNow cut the Mac
        # outage bracket at their own build, dropping the commits between it and the first Mac build
        m = self.mod()
        series = m.load(os.path.join(FIX, "lab-series-83086.tsv"))
        steps = [s for s in m.all_steps(series, 4, 3.0) if s["prev"]["ts"] >= "2026-10-29" and s["next"]["ts"] <= "2026-11-06"]
        old = [g for g in m.group_steps(steps) if any(s["lane"].startswith("arm64 mac") for s in g["members"])][0]
        self.assertEqual(old["hi"]["build"], "20261104.11")

    def test_a_sibling_lane_with_the_same_move_narrows(self):
        m = self.mod()

        def st(lane, test, prev, nxt, before, after):
            return {"lane": lane, "test": test, "prev": {"ts": prev, "build": prev}, "next": {"ts": nxt, "build": nxt},
                    "before": before, "after": after}
        steps = [st("M", "a", "2026-11-01T00", "2026-11-05T00", 10, 8), st("M", "b", "2026-11-01T00", "2026-11-05T00", 20, 15),
                 st("S", "a", "2026-11-03T00", "2026-11-03T06", 30, 25), st("S", "b", "2026-11-02T00", "2026-11-03T06", 40, 31)]
        g = m.group_steps(steps, "M")[0]
        self.assertEqual((g["lo"]["ts"], g["hi"]["ts"]), ("2026-11-03T00", "2026-11-03T06"))
        self.assertEqual(g["narrowed_by"], ["S"])
        steps[2]["after"] = 36  # S moves the other way on 'a': half of M's movers isn't enough any more
        steps[3]["after"] = 38
        g = m.group_steps(steps, "M")[0]
        self.assertEqual((g["lo"]["ts"], g["hi"]["ts"]), ("2026-11-01T00", "2026-11-05T00"))

    def test_outages_and_queue_split(self):
        m = self.mod()
        series = m.load(os.path.join(FIX, "lab-series-83086.tsv"))
        gaps = m.outages(series, "2026-10-22")["arm64 mac CompilationMode=tiered,RunKind=micro"]
        self.assertEqual([(g["from_build"], g["to_build"]) for g in gaps if not g.get("ongoing")],
                         [("20261021.1", "20261028.5"), ("20261029.5", "20261104.5")])
        self.assertTrue(gaps[-1]["ongoing"])  # the Mac queue stopped after Nov 12 while the others ran
        days, counts = m.builds_per_day(series, "2026-10-22")
        self.assertEqual(counts["arm64 mac CompilationMode=tiered,RunKind=micro"][days.index(
            __import__("datetime").date(2026, 11, 1))], 0)
        out = run("lab-steps.py", os.path.join(FIX, "lab-series-83086.tsv"), "--outages")
        self.assertIn("Builds per day per lane", out)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "q.tsv")
            with open(p, "w", encoding="utf-8") as f:
                f.write("Lane\tTestName\tBuildTimeStamp\tBuildName\tCommit\tV\tQueue\n")
                for i in range(4):
                    f.write("x64 ubuntu RunKind=micro\tT\t2026-11-0{}T00:00:00Z\tb{}\tc{}\t10\tQA\n".format(i + 1, i, i))
                    f.write("x64 ubuntu RunKind=micro\tT\t2026-11-0{}T00:00:00Z\tb{}\tc{}\t20\tQB\n".format(i + 1, i, i))
            self.assertEqual(sorted(k[0] for k in m.load(p)),
                             ["x64 ubuntu RunKind=micro,queue=qa", "x64 ubuntu RunKind=micro,queue=qb"])

    def test_outage_step_is_not_drift(self):
        v = self.result()["filed_tests"]
        self.assertEqual(v["System.Collections.CreateAddAndClear<Int32>.ImmutableStack(Size: 512)"]["verdict"], "outage step")
        self.assertEqual(v["System.Reflection.Invoke.Ctor0_ActivatorCreateInstance_NoParams"]["verdict"], "in range")
        m = self.mod()
        # noise around a level, no step: the first and last windows overlap, so it's not drift
        vals = [100, 104, 97, 103, 99, 96, 104, 98, 101, 97, 95, 99, 96, 98, 97, 95]
        pts = [{"ts": "2026-11-{:02d}T00".format(n + 1), "build": "b{}".format(n), "commit": "c", "v": v}
               for n, v in enumerate(vals)]
        self.assertIsNone(m.drift(pts, None))


class LabStepsPlotGaps(unittest.TestCase):
    def mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lsp3", os.path.join(SCRIPTS, "lab-steps-plot.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_helpers(self):
        m = self.mod()
        t = [m.parse_ts(x) for x in ("2026-10-29T10", "2026-10-29T16", "2026-11-04T21", "2026-11-05T01")]
        runs = m.split_at_gaps(list(zip(t, [1, 1, 0.8, 0.8])), 24)
        self.assertEqual([len(r) for r in runs], [2, 2])
        self.assertTrue(all(len(x) <= 40 for x in m.wrap("a " * 60 + "b" * 30, 40)))
        groups = [{"id": 2, "lo": {"ts": "2026-10-29"}}, {"id": 3, "lo": {"ts": "2026-11-04"}}]
        n = m.letters(groups, ["2=B: #136626"])
        self.assertEqual(n[2][0], "B")
        self.assertNotEqual(n[3][0], "B")  # the automatic letter of step 3 was B: re-lettered
        lanes = ["arm64 mac C=t,R=m", "arm64 ubuntu C=t,R=m", "arm64 windows C=t,R=m", "x64 ubuntu C=t,R=m",
                 "arm64 azurelinux C=t,E=runtimeasync,R=m", "arm64 azurelinux C=t,R=m"]
        self.assertEqual(m.pick_siblings(lanes, lanes[0]), ["arm64 azurelinux C=t,R=m", "arm64 ubuntu C=t,R=m",
                                                            "arm64 windows C=t,R=m"])
        self.assertEqual(m.pick_siblings(lanes, lanes[0], "x64"), ["x64 ubuntu C=t,R=m"])

    def test_lane_start_and_stop_inside_the_axis(self):
        m = self.mod()
        t = m.parse_ts
        cfg = "CompilationMode=wasm,{}RunKind=micro,RuntimeType=coreclr"
        viper, interp, wombat = ("x64 ubuntu " + cfg.format("R2RType=r2r_composite,"), "x64 ubuntu " + cfg.format(""),
                                 "x64 azurelinux " + cfg.format("R2RType=r2r_composite,"))
        import datetime
        days = [t("2026-12-08T00") + datetime.timedelta(hours=6 * i) for i in range(40)]  # Dec 08 .. Dec 17
        stop, start = days[26], days[31]  # Dec 14 12:00, Dec 15 18:00
        series = {(viper, "T"): [(x, 1.0) for x in days], (interp, "T"): [(x, 1.0) for x in days[:27]],
                  (wombat, "T"): [(x, 1.0) for x in days[31:]]}
        life = m.lane_lifecycle(series, [viper, interp, wombat], m.lane_gaps(series), days[0], days[-1])
        self.assertEqual(life, {interp: (None, stop), wombat: (start, None)})
        self.assertEqual(m.lifecycle_text(*life[interp]), "until Dec 14")
        self.assertEqual(m.lane_short([viper, interp, wombat])[interp], "ubuntu interp/base")

    def test_long_outage_before_the_first_step_is_cropped(self):
        m = self.mod()
        t = m.parse_ts
        gaps = [(t("2026-11-30T06"), t("2026-12-08T11"))]
        x0, cut = m.crop_outage(t("2026-11-28"), t("2026-12-10"), t("2026-12-08T16"), gaps)
        self.assertEqual(cut, gaps[0])
        self.assertTrue(t("2026-12-08T06") <= x0 < t("2026-12-08T11"))
        # an outage inside or after the step, or a short one, leaves the axis alone
        self.assertIsNone(m.crop_outage(t("2026-11-28"), t("2026-12-10"), t("2026-12-01"), gaps)[1])
        short = [(t("2026-12-05T00"), t("2026-12-06T02"))]
        self.assertIsNone(m.crop_outage(t("2026-11-20"), t("2026-12-10"), t("2026-12-08"), short)[1])

    def test_outage_is_shaded_and_lines_break(self):
        import xml.etree.ElementTree as ET
        with tempfile.TemporaryDirectory() as d:
            issue = os.path.join(d, "83086.json")
            with open(issue, "w", encoding="utf-8") as f:
                f.write(run("perf-issue-parse.py", "--file", os.path.join(FIX, "issue-83086-trimmed.json")))
            steps = os.path.join(d, "steps.json")
            series = os.path.join(FIX, "lab-series-83086.tsv")
            with open(steps, "w", encoding="utf-8") as f:
                f.write(run("lab-steps.py", series, "--issue", issue, "--json"))
            out = os.path.join(d, "fig")
            long = "B: dotnet/runtime#136626 Mac-only allocation helpers (high, local revert A/B); " * 3
            with open(steps, encoding="utf-8") as f:
                gid = json.load(f)["groups"][0]["id"]
            run("lab-steps-plot.py", series, steps, "--out", out, "--png", "none", "--label", "{}={}".format(gid, long))
            root = ET.parse(out + ".svg").getroot()
            ns = "{http://www.w3.org/2000/svg}"
            width = float(root.get("width"))
            texts = [t for t in root.iter(ns + "text")]
            self.assertIn("no builds", [t.text for t in texts])
            # the legend wraps: no text line runs past the card at ~6.1 px per 11-px character
            for t in texts:
                if t.get("font-size") == "11":
                    self.assertLess(float(t.get("x")) + 6.1 * len(t.text or ""), width, t.text)
            # the issue lane's line is split at the 6-day outage: more polylines than (rows x lanes)
            lines = [p for p in root.iter(ns + "polyline") if p.get("stroke") == "#1f2328"]
            for p in lines:
                xs = [float(xy.split(",")[0]) for xy in p.get("points").split()]
                self.assertLess(max(b - a for a, b in zip(xs, xs[1:])) if len(xs) > 1 else 0, 250)


class LabStepsRobustAndHarness(unittest.TestCase):
    """#83089: a harness change (dotnet/performance#5349 at perf commit 262db80399) and single outlier builds next
    to the step."""

    SOR = [542.1, 553.2, 556.0, 553.4, 551.8, 548.8, 557.3, 545.8, 563.2, 553.2, 549.9, 560.2, 559.7, 550.5, 553.6,
           556.1, 548.8, 554.5, 549.5, 557.7, 548.3, 539.2, 558.2, 557.2, 557.6, 562.0, 545.3, 555.2, 545.6, 555.0,
           558.0, 557.1, 555.9, 552.2, 545.8, 563.0, 549.1, 555.0, 547.3, 547.6, 553.0, 557.9, 560.6, 548.1, 552.8,
           554.9, 549.0, 565.2, 548.8, 556.7, 529.0, 548.8, 635.2, 334.1, 635.5, 635.5, 635.6, 635.5, 635.5, 635.5,
           629.2]  # Mac SciMark2 SOR (ms): the step is at index 52; index 53 is a 334 ms outlier
    NDHRY = [171.1, 174.7, 179.1, 176.5, 172.4, 175.1, 171.4, 175.4, 174.0, 179.7, 171.5, 118.5, 170.4, 169.2, 169.2,
             168.5, 171.1, 169.6, 168.5, 170.1, 168.7, 168.2, 169.6, 172.2, 171.4, 167.9, 167.4, 169.9, 174.7, 172.5,
             169.4, 170.8, 168.9, 170.5, 167.8, 169.7, 169.7, 171.0, 170.8, 173.1, 170.7, 168.9, 171.4, 172.8, 171.0,
             169.4, 169.3, 171.8, 118.5, 169.7, 166.7, 170.8, 123.1, 119.3, 120.5, 123.7, 122.1, 122.1, 119.7, 121.9,
             122.2]  # Mac NDhrystone (ms): step at index 52; index 48 is a one-build spike at the new level

    def mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ls89", os.path.join(SCRIPTS, "lab-steps.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def test_single_outliers_next_to_a_step(self):
        m = self.mod()
        self.assertEqual([i for i, _, _ in m.find_steps(self.SOR, 4, 3.0)], [52])  # was 54: "AFTER compare"
        self.assertEqual([i for i, _, _ in m.find_steps(self.SOR[40:60], 4, 3.0)], [12])
        self.assertEqual([i for i, _, _ in m.find_steps(self.NDHRY, 4, 3.0)], [52])  # was none: "drift"

    def test_separation_rules(self):
        m = self.mod()
        sep = m.separated
        self.assertTrue(sep([548, 556, 529, 549], [635, 334, 636, 636], 0.15, True))  # outlier beyond both levels
        self.assertFalse(sep([548, 556, 529, 549], [635, 334, 636, 636], 0.15, False))  # not on a lottery series
        self.assertTrue(sep([118, 170, 167, 171], [123, 119, 121, 124], -0.3, True))  # early pre-step spike
        self.assertFalse(sep([170, 167, 171, 118], [123, 119, 121, 124], -0.3, True))  # spike next to the boundary
        self.assertFalse(sep([170, 171, 169, 170], [121, 170, 120, 122], -0.3, True))  # back at the old level
        self.assertFalse(sep([548, 556, 529, 549], [635, 334, 636, 636], 0.15, True, strong=False))

    def write_series(self, d, mac_only=0):
        """Three lanes on their own build schedules. The perf repo changes at hour 20 on every lane (each lane's
        first build on it has a different runtime commit); T0/T1 move on every lane there, M* only on Mac."""
        lanes = {"arm64 mac CompilationMode=tiered,RunKind=micro": 0.0,
                 "arm64 ubuntu CompilationMode=tiered,RunKind=micro": 1.0,
                 "arm64 windows CompilationMode=tiered,RunKind=micro": 0.5}
        tests = {"T0": (100.0, 50.0, True), "T1": (200.0, 150.0, True)}
        for n in range(mac_only):
            tests["M{}".format(n)] = (80.0, 60.0, False)
        p = os.path.join(d, "s.tsv")
        with open(p, "w", encoding="utf-8") as f:
            f.write("Lane\tTestName\tBuildTimeStamp\tBuildName\tCommit\tV\tPart\tPerfRepo\n")
            for lane, off in lanes.items():
                for k in range(20):
                    h = off + 2 * k
                    ts = "2026-11-{:02d}T{:02d}:{:02d}:00Z".format(10 + int(h) // 24, int(h) % 24, int((h % 1) * 60))
                    perf = "262db803" if h >= 20 else "bbfdcbc9"
                    for t, (before, after, everywhere) in tests.items():
                        moved = h >= 20 and (everywhere or lane.startswith("arm64 mac"))
                        v = (after if moved else before) * (1 + 0.002 * (k % 3))
                        f.write("{}\t{}\t{}\tb{}\tc{:04.1f}\t{}\tarm64.micro.net12.0.Partition1\t{}\n".format(
                            lane, t, ts, k, h, v, perf))
        issue = os.path.join(d, "i.json")
        with open(issue, "w", encoding="utf-8") as f:
            json.dump({"number": 83089, "benchmarks": [{"name": t} for t in tests], "ranges": [],
                       "lane": {"arch": "arm64", "os_family": "mac", "profile": "coreclr",
                                "configs": {"CompilationMode": "tiered", "RunKind": "micro"}}}, f)
        return p, issue

    def test_harness_change_is_flagged_and_not_narrowed(self):
        with tempfile.TemporaryDirectory() as d:
            series, issue = self.write_series(d)
            out = json.loads(run("lab-steps.py", series, "--issue", issue, "--json"))
            g = out["groups"][0]
            h = [x for x in g["harness"] if x["field"] == "perf repo"][0]
            self.assertTrue(h["strong"])
            self.assertEqual((h["from"], h["to"], h["lanes_changed"]), ("bbfdcbc9", "262db803", 3))
            # the Mac bracket (18h..20h), not the 1-hour overlap with the ubuntu lane (19h..20h)
            self.assertEqual((g["lo"]["commit"], g["hi"]["commit"]), ("c18.0", "c20.0"))
            self.assertIsNone(g["narrowed_by"])
            self.assertIn("perf repo bbfdcbc9->262db803", out["filed_tests"]["T0"]["steps"][0]["harness"])
            text = run("lab-steps.py", series, "--issue", issue)
            self.assertIn("HARNESS CHANGE: perf repo bbfdcbc9 -> 262db803", text)
            self.assertIn("dotnet/performance/compare/bbfdcbc9...262db803", text)
            steps = os.path.join(d, "steps.json")
            with open(steps, "w", encoding="utf-8") as f:
                json.dump(out, f)
            run("lab-steps-plot.py", series, steps, "--out", os.path.join(d, "fig"), "--png", "none",
                "--steps", str(g["id"]))
            with open(os.path.join(d, "fig.svg"), encoding="utf-8") as f:
                self.assertIn("HARNESS CHANGE: perf repo bbfdcbc9 → 262db803", f.read())

    def test_harness_in_the_bracket_doesnt_explain_lane_specific_moves(self):
        with tempfile.TemporaryDirectory() as d:
            series, issue = self.write_series(d, mac_only=4)  # 2 cross-lane tests, 4 Mac-only (like #83086)
            g = json.loads(run("lab-steps.py", series, "--issue", issue, "--json"))["groups"][0]
            h = [x for x in g["harness"] if x["field"] == "perf repo"][0]
            self.assertFalse(h["strong"])
            self.assertEqual((h["tests_consistent"], h["tests"]), (2, 6))


class LabStepsCrossQueue(unittest.TestCase):
    VIPER = "x64 ubuntu CompilationMode=wasm,R2RType=r2r,RunKind=micro,RuntimeType=coreclr"
    WOMBAT = "x64 azurelinux CompilationMode=wasm,R2RType=r2r,RunKind=micro,RuntimeType=coreclr"
    QUEUES = {VIPER: "Ubuntu.2204.Amd64.Viper.Perf", WOMBAT: "AzureLinux.3.Amd64.Wombat.Perf"}

    def write(self, d, wombat_moves, wombat_from=0):
        """20 builds 2 h apart, the same BuildNames on both queues; T0-T3 step +20% at build 10 on Viper, and on
        Wombat too when wombat_moves. Wombat runs from build wombat_from on."""
        p = os.path.join(d, "s.tsv")
        with open(p, "w", encoding="utf-8") as f:
            f.write("Lane\tTestName\tBuildTimeStamp\tBuildName\tCommit\tV\tPart\tPerfRepo\tQueue\n")
            for lane in (self.VIPER, self.WOMBAT):
                for k in range(20):
                    if lane == self.WOMBAT and k < wombat_from:
                        continue
                    ts = "2026-12-{:02d}T{:02d}:00:00Z".format(15 + (2 * k) // 24, (2 * k) % 24)
                    for t in ("T0", "T1", "T2", "T3"):
                        moved = k >= 10 and (lane == self.VIPER or wombat_moves)
                        v = 100.0 * (1.2 if moved else 1.0) * (1 + 0.002 * (k % 3))
                        f.write("{}\t{}\t{}\t2026121{}.{}\tc{:02d}\t{}\twasm.x64.micro.net12.0.Partition1\tp1\t{}\n".format(
                            lane, t, ts, 5 + k // 10, k % 10, k, v, self.QUEUES[lane]))
        return p

    def classes(self, series):
        g = json.loads(run("lab-steps.py", series, "--json"))["groups"][0]
        return {x["queue"]: x for x in g["cross_queue"]}, g

    def test_twin_lane_rules(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lsxq", os.path.join(SCRIPTS, "lab-steps.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        interp = "x64 ubuntu CompilationMode=wasm,RunKind=micro,RuntimeType=coreclr"
        mono = "x64 ubuntu CompilationMode=wasm,RunKind=micro,RuntimeType=mono"
        tiered = "x64 ubuntu CompilationMode=tiered,RunKind=micro"
        lanes = {self.VIPER, self.WOMBAT, interp, mono, tiered}
        self.assertEqual(m.twin_lane(self.VIPER, lanes), self.WOMBAT)
        self.assertEqual(m.twin_lane(self.WOMBAT, lanes), self.VIPER)
        self.assertIsNone(m.twin_lane(interp, lanes))  # no Wombat interp lane in the input
        self.assertTrue(m.wants_twin(interp))  # ... but CoreCLR wasm should have one: reported as no data
        self.assertFalse(m.wants_twin(mono))  # Mono wasm runs on one queue only
        self.assertIsNone(m.twin_lane(tiered, lanes))
        q = {self.VIPER + ",queue=a", self.VIPER + ",queue=b"}  # same OS, two queues (KQL 11 queue split)
        self.assertEqual(m.twin_lane(self.VIPER + ",queue=a", q), self.VIPER + ",queue=b")

    def test_both_queues_one_queue_and_no_twin_data(self):
        with tempfile.TemporaryDirectory() as d:
            by_q, _ = self.classes(self.write(d, wombat_moves=True))
            self.assertEqual((by_q["Viper"]["class"], by_q["Wombat"]["class"]), ("both queues", "both queues"))
            self.assertEqual(by_q["Viper"]["moves"], 4)

            series = self.write(d, wombat_moves=False)
            by_q, g = self.classes(series)
            self.assertEqual(list(by_q), ["Viper"])
            x = by_q["Viper"]
            self.assertEqual((x["class"], x["moves"], x["flat"], x["twin_queue"], x["weak"]),
                             ("this queue only", 0, 4, "Wombat", False))
            self.assertAlmostEqual(x["twin_pct"], 0.0, delta=0.5)
            self.assertEqual(g["members"][0]["twin"]["verdict"], "flat")
            text = run("lab-steps.py", series)
            self.assertIn("queues: [ubuntu] Viper only: Wombat moves the same way for 0/4 test(s)", text)
            self.assertIn("likely layout or microarchitecture", text)
            steps = os.path.join(d, "steps.json")
            with open(steps, "w", encoding="utf-8") as f:
                f.write(run("lab-steps.py", series, "--json"))
            run("lab-steps-plot.py", series, steps, "--out", os.path.join(d, "fig"), "--png", "none", "--tests", "T0")
            with open(os.path.join(d, "fig.svg"), encoding="utf-8") as f:
                self.assertIn("Viper only (4/4 flat on Wombat)", f.read())

            by_q, _ = self.classes(self.write(d, wombat_moves=False, wombat_from=11))  # Wombat starts after it
            self.assertEqual((by_q["Viper"]["class"], by_q["Viper"]["no_data"]), ("twin has no data", 4))

    def test_probe_markers_cycle_through_eight_styles(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lspxq", os.path.join(SCRIPTS, "lab-steps-plot.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        styles = [m.probe_style(k) for k in range(9)]
        self.assertEqual(len(set(styles[:8])), 8)
        self.assertEqual(styles[8], styles[0])
        self.assertEqual(len({m.PROBE_GLYPHS[x] for x in styles[:8]}), 8)


class LabStepsFiledValues(unittest.TestCase):
    """#82963: the autofiler's filed baseline/compare values came from other windows than its commits, so each
    filed delta spanned steps outside the range; steps with a one-build level; BDN and probe annotations."""
    LANE = "x64 ubuntu CompilationMode=wasm,R2RType=r2r_composite,RunKind=micro,RuntimeType=coreclr"

    def mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ls63", os.path.join(SCRIPTS, "lab-steps.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def level(self, t, k):
        jitter = 1 + 0.003 * ((k * 7) % 3 - 1)
        if t == "Pre":     # -40% at build 10 (before the baseline), +10% overhead artifact at 20 (in range)
            v = 10.0 if k < 10 else (6.0 if k < 20 else 6.6)
        elif t == "Real":  # -75% at 20
            v = 4.0 if k < 20 else 1.0
        else:              # +59% at 20 for one build, then 6.0 (Span<Byte>.Clear(33): artifact, then #137517)
            v = 4.8 if k < 20 else (7.65 if k == 20 else 6.0)
        return v * jitter

    def write(self, d):
        p = os.path.join(d, "s.tsv")
        with open(p, "w", encoding="utf-8") as f:
            f.write("Lane\tTestName\tBuildTimeStamp\tBuildName\tCommit\tV\n")
            for k in range(40):
                ts = "2026-11-{:02d}T{:02d}:00:00Z".format(1 + k // 4, (k % 4) * 6)
                for t in ("Pre", "Real", "Trans"):
                    f.write("{}\t{}\t{}\tb{}\tc{:03d}\t{}\n".format(self.LANE, t, ts, k, k, self.level(t, k)))
        issue = os.path.join(d, "i.json")
        filed = {"Pre": (10.0, 6.6), "Real": (4.0, 1.0), "Trans": (4.8, 6.0)}
        with open(issue, "w", encoding="utf-8") as f:
            json.dump({"number": 82963, "ranges": [{"baseline": "c015", "compare": "c025"}],
                       "benchmarks": [{"name": t, "baseline_ns": b, "test_ns": c} for t, (b, c) in filed.items()],
                       "lane": {"arch": "x64", "os_family": "ubuntu", "profile": "coreclr-wasm",
                                "configs": {"CompilationMode": "wasm", "R2RType": "r2r_composite", "RunKind": "micro",
                                            "RuntimeType": "coreclr"}}}, f)
        cols = "name\tclass\tworkload_before\tworkload_after\tworkload_pct\toverhead_part\tworkload_part\n"
        bdn, probe = os.path.join(d, "bdn.tsv"), os.path.join(d, "probe.tsv")
        with open(bdn, "w", encoding="utf-8") as f:
            f.write(cols + "Real\tworkload-improvement\t4.0\t1.0\t-75\t0\t-3.0\nPre\toverhead-only\t3.4\t3.4\t0\t0.6\t0\n")
        with open(probe, "w", encoding="utf-8") as f:
            f.write(cols + "Real\tworkload-improvement\t4.1\t1.05\t-74\t0\t-3.05\n")
        return p, issue, bdn, probe

    def test_filed_values_and_verdicts(self):
        with tempfile.TemporaryDirectory() as d:
            series, issue, bdn, probe = self.write(d)
            out = json.loads(run("lab-steps.py", series, "--issue", issue, "--json", "--bdn", bdn, "--bdn-probe", probe))
            v = out["filed_tests"]
            # Pre: the filed -34% is the -40% step before the baseline commit, not the +10% in range
            self.assertEqual(v["Pre"]["verdict"], "BEFORE baseline")
            fc = v["Pre"]["filed_check"]
            self.assertEqual(fc["flag"], "filed delta mostly pre-baseline")
            self.assertFalse(fc["baseline_ok"])
            self.assertEqual((fc["baseline_matches"]["from_build"], fc["baseline_matches"]["to_build"]), ("b0", "b9"))
            self.assertAlmostEqual(fc["pct"]["pre_baseline"], -40, delta=1)
            self.assertEqual([x["builds"] for x in fc["pre_baseline_steps"]], ["b9->b10"])
            self.assertEqual(v["Real"]["verdict"], "in range")
            self.assertTrue(v["Real"]["filed_check"]["baseline_ok"] and v["Real"]["filed_check"]["compare_ok"])
            self.assertEqual(out["filed_summary"]["baseline_ok"], 2)
            # BDN class and probe recovery joined per test
            self.assertEqual(v["Real"]["bdn"]["class"], "workload-improvement")
            self.assertAlmostEqual(v["Real"]["bdn"]["probe_recovery"], 1.02, delta=0.01)
            self.assertEqual(v["Pre"]["bdn"]["class"], "overhead-only")
            # one-build level after the Trans step, then the second move
            g = [g for g in out["groups"] if any(m["test"] == "Trans" for m in g["members"])][0]
            tr = [m for m in g["members"] if m["test"] == "Trans"][0]["transient"]
            self.assertEqual((tr["build"], tr["next_build"]), ("b20", "b21"))
            self.assertAlmostEqual(tr["pct"], -21.6, delta=1)
            text = run("lab-steps.py", series, "--issue", issue, "--bdn", bdn, "--bdn-probe", probe)
            self.assertIn("filed baseline matches lab at the baseline commit for 2/3".replace("lab", "the lab"), text)
            self.assertIn("opposite to the filed change", text)  # Pre's +10% in range, not '-28% of filed'
            self.assertIn("[bdn: workload-improvement -75% workload; probe recovers 102%]", text)
            self.assertIn("one-build level at b20, then -21.", text)
            # the plot draws the pre-baseline step by default and marks Trans's second move
            steps = os.path.join(d, "steps.json")
            with open(steps, "w", encoding="utf-8") as f:
                json.dump(out, f)
            run("lab-steps-plot.py", series, steps, "--out", os.path.join(d, "fig"), "--png", "none",
                "--tests", "^Pre$", "^Trans$")
            with open(os.path.join(d, "fig.svg"), encoding="utf-8") as f:
                svg = f.read()
            self.assertIn("builds b9 → b10", svg)
            self.assertIn(">-22%<", svg)
            self.assertIn("smaller steps of that test outside the colored bands", svg)

    def test_share_text(self):
        m = self.mod()
        self.assertEqual(m.share_text(-2.28), "opposite to the filed change")
        self.assertEqual(m.share_text(0.67), "67% of the filed change")
        self.assertTrue(m.share_text(3.0).startswith(">150%"))
        self.assertEqual(m.share_text(None), "")


class LabStepsPlotProbes(unittest.TestCase):
    """#83138: a lab probe pair (control, and #137473 reverted) for step E, drawn in the probe slot; Helix
    work-item state explains missing probe partitions (fixtures anonymized: probe/control, probe/variant)."""

    def mod(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lspp", os.path.join(SCRIPTS, "lab-steps-plot.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    def render(self, d, *extra):
        series = os.path.join(FIX, "lab-series-83138.tsv")
        steps = os.path.join(d, "steps.json")
        with open(steps, "w", encoding="utf-8") as f:
            f.write(run("lab-steps.py", series, "--issue", os.path.join(FIX, "issue-83138-parsed-trimmed.json"), "--json"))
        out = os.path.join(d, "fig")
        run("lab-steps-plot.py", series, steps, "--out", out, "--png", "none",
            "--probe", "control=probe/control", "--probe", "revert=probe/variant",
            "--probe-series", os.path.join(FIX, "lab-probes-83138.tsv"),
            "--probe-helix", "control=" + os.path.join(FIX, "helix-83138-ctl.json"),
            "--probe-helix", "revert=" + os.path.join(FIX, "helix-83138-rev.json"), *extra)
        with open(out + ".svg", encoding="utf-8") as f:
            return f.read(), steps

    def test_probe_slot_and_missing_partitions(self):
        import xml.etree.ElementTree as ET
        with tempfile.TemporaryDirectory() as d:
            svg, _ = self.render(d, "--tests", "Adams", "StringBuilder", "--recovery")
            root = ET.fromstring(svg)
            ns = "{http://www.w3.org/2000/svg}"
            texts = [t.text or "" for t in root.iter(ns + "text")]
            self.assertTrue(any(t.startswith("probes (step") for t in texts))
            self.assertIn("control", texts)
            self.assertIn("revert", texts)
            # Adams on r2r has no revert value: its partition failed on Helix, said so instead of a blank
            self.assertTrue(any("Partition14 failed (exit 1)" in t and "revert r2r" in t for t in texts), texts[-6:])
            self.assertTrue(any(t.startswith("Recovery of step") for t in texts))
            # dashed pre-step guides in the probe slot, hollow control circles and filled revert diamonds
            self.assertTrue(any(l.get("stroke-dasharray") == "5,3" for l in root.iter(ns + "line")))
            self.assertTrue(any(c.get("fill") == "#ffffff" and c.get("r") == "5.0" for c in root.iter(ns + "circle")))
            self.assertTrue(any((p.get("d") or "").startswith("M") and " l5.0,5.0" in p.get("d", "") and
                                p.get("fill") != "#ffffff" for p in root.iter(ns + "path")))

    def test_step_selectors_labels_and_extras(self):
        m = self.mod()
        groups = [{"id": 7, "lo": {"build": "20261113.6", "ts": "2026-11-14T01"}, "hi": {"build": "20261113.7", "ts": "x"},
                   "members": [{"prev_build": "20261113.6", "next_build": "20261113.7"}]},
                  {"id": 9, "lo": {"build": "20261117.4", "ts": "2026-11-17T16"}, "hi": {"build": "20261117.9", "ts": "y"},
                   "members": [{"prev_build": "20261117.2", "next_build": "20261117.9"}]}]
        self.assertEqual(m.resolve_group("9", groups)[0]["id"], 9)
        self.assertEqual(m.resolve_group("20261117.9", groups)[0]["id"], 9)  # a bare build is the after build
        self.assertEqual(m.resolve_group("20261117.4", groups)[0]["id"], 9)  # only a start: that step
        self.assertEqual(m.resolve_group("E@20261113.6", groups), (groups[0], "E"))
        twin = groups + [{"id": 11, "lo": {"build": "20261117.4", "ts": "z"}, "hi": {"build": "20261117.8", "ts": "z"},
                          "members": [{"prev_build": "20261117.4", "next_build": "20261117.8"}]}]
        with self.assertRaises(SystemExit) as cm:  # two steps start there and none ends there: genuinely ambiguous
            m.resolve_group("20261117.4", twin)
        self.assertIn("ambiguous", str(cm.exception.code))
        self.assertEqual(m.resolve_group("20261113.7", groups)[0]["id"], 7)
        self.assertEqual(m.resolve_group("20261117.4->20261117.9", groups)[0]["id"], 9)
        self.assertEqual(m.resolve_group("20261117.2..20261117.9", groups)[0]["id"], 9)  # a member's own bracket
        self.assertEqual(m.resolve_group("E@20261117.9", groups), (groups[1], "E"))
        chained = groups + [{"id": 10, "lo": {"build": "20261117.9", "ts": "z"}, "hi": {"build": "20261118.1", "ts": "z"},
                             "members": [{"prev_build": "20261117.9", "next_build": "20261118.1"}]}]
        self.assertEqual(m.resolve_group("20261117.9", chained)[0]["id"], 9)  # not the step that starts there
        with self.assertRaises(SystemExit):
            m.resolve_group("20261199.1", groups)
        self.assertEqual(m.parse_label("E@20261117.9: #137473 (high)"), ("20261117.9", "E: #137473 (high)"))
        self.assertEqual(m.parse_label("9=E: #137473"), ("9", "E: #137473"))
        n = m.letters(groups, ["E@20261117.9: #137473"])
        self.assertEqual(n[9], ("E", "#137473"))
        self.assertNotEqual(n[7][0], "E")
        self.assertEqual(m.letters(groups, None, {9: "E"})[9][0], "E")
        # lane keys for per-lane --bdn / --bdn-probe: exact lane name first, so 'r2r' isn't 'r2r_composite'
        lanes = ["x64 ubuntu CompilationMode=wasm,R2RType=r2r,RunKind=micro,RuntimeType=coreclr",
                 "x64 ubuntu CompilationMode=wasm,R2RType=r2r_composite,RunKind=micro,RuntimeType=coreclr"]
        self.assertEqual(m.resolve_lane_key("r2r", lanes, lanes[1]), lanes[0])
        self.assertEqual(m.resolve_lane_key(None, lanes, lanes[1]), lanes[1])

    def test_cli_selectors_rows_and_extra_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            extra = os.path.join(d, "sib.json")
            with open(extra, "w", encoding="utf-8") as f:
                json.dump({"number": 99999, "benchmarks": [{"name": "Benchstone.BenchF.Adams.Test"}],
                           "lane": {"arch": "x64", "os_family": "ubuntu", "configs": {
                               "CompilationMode": "wasm", "R2RType": "r2r", "RunKind": "micro", "RuntimeType": "coreclr"}}}, f)
            series = os.path.join(FIX, "lab-series-83138.tsv")
            steps = os.path.join(d, "steps.json")
            with open(steps, "w", encoding="utf-8") as f:
                f.write(run("lab-steps.py", series, "--issue", os.path.join(FIX, "issue-83138-parsed-trimmed.json"), "--json"))
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "lab-steps-plot.py"), series, steps, "--out",
                                os.path.join(d, "fig"), "--png", "none", "--steps", "E@20261117.9",
                                "--probe-step", "20261117.9", "--label", "E@20261117.9: #137473 (probe)",
                                "--max-rows", "1", "--tests", "Adams", "StringBuilder",
                                "--probe", "control=probe/control", "--probe", "revert=probe/variant",
                                "--probe-series", os.path.join(FIX, "lab-probes-83138.tsv"), "--recovery",
                                "--recovery-issue", extra, "--recovery-tests", "TryGetValueTrue"],
                               capture_output=True, encoding="utf-8")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("drawing all 2 --tests rows", p.stderr)  # not silently cut to --max-rows 1
            with open(os.path.join(d, "fig.svg"), encoding="utf-8") as f:
                svg = f.read()
            self.assertIn("#137473 (probe)", svg)
            self.assertIn(">probes (step E)<", svg)
            self.assertIn("[#99999] Benchstone.BenchF.Adams.Test", svg)
            self.assertIn("[+] ", svg)  # --recovery-tests rows

    def test_recovery_share_and_helpers(self):
        m = self.mod()
        series = m.load_series(os.path.join(FIX, "lab-series-83138.tsv"))
        with tempfile.TemporaryDirectory() as d:
            _, steps = self.render(d)
            with open(steps, encoding="utf-8") as f:
                data = json.load(f)
        lane = data["issue_lane"]
        g = [g for g in data["groups"] if g["lo"]["build"] == "20261117.4"][0]
        probes = m.parse_probes(["control=probe/control", "revert=probe/variant"])
        pv, parts = m.probe_values(m.load_probe_rows(os.path.join(FIX, "lab-probes-83138.tsv")), probes)
        rec = dict(m.recovery_rows(["System.Text.Tests.Perf_StringBuilder.Append_Char_Capacity(length: 100)"],
                                   [lane], series, g, pv, probes))
        share, kind = rec["System.Text.Tests.Perf_StringBuilder.Append_Char_Capacity(length: 100)"][lane]
        self.assertAlmostEqual(share, 0.98, delta=0.05)  # the revert returns to the pre-E level
        self.assertEqual(kind, "lab")
        self.assertEqual(m.helix_lane(lane), "r2r_composite linux x64")
        self.assertEqual(m.helix_lane("x64 ubuntu CompilationMode=wasm,RunKind=micro,RuntimeType=coreclr"), "interp linux x64")
        self.assertEqual(m.helix_lane("arm64 mac CompilationMode=tiered,RunKind=micro"), "coreclr osx arm64")
        self.assertTrue(m.probe_matches({"Branch": "refs/heads/probe/variant-perfpin", "BuildName": "x"}, "probe/variant"))
        self.assertTrue(m.probe_matches({"Branch": "refs/heads/main", "BuildName": "20261124.10"}, "20261124.10"))
        helix = {"jobs": [{"lane": "interp linux x64", "workitems": [
            {"name": "wasm.x64.micro.net12.0.Partition8", "state": "Running", "exit_code": None}]}]}
        self.assertEqual(m.missing_reason(helix, "x64 ubuntu CompilationMode=wasm,RunKind=micro,RuntimeType=coreclr",
                                          "wasm.x64.micro.net12.0.Partition8"), "no data: Partition8 still running")
        # workload shares from bdn-overhead-check TSVs take precedence on the issue lane
        t = "T"
        bdn = {lane: {t: {"workload_before": "4.0", "workload_after": "1.0"}}}  # per lane
        bdn_probe = {lane: {t: {"workload_before": "4.1", "workload_after": "1.05"}}}  # --before variant --after control
        rows = m.recovery_rows([t], [lane], {}, g, {}, probes, bdn, bdn_probe)
        self.assertAlmostEqual(rows[0][1][lane][0], 1.017, delta=0.01)
        self.assertEqual(rows[0][1][lane][1], "workload")


if __name__ == "__main__":
    unittest.main()
