"""Network-free tests for the lab probe scripts (queue dry run, pure helpers). Run: python3 -m unittest discover -s scripts/tests"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def git(repo, *a):
    return subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          check=True, capture_output=True, encoding="utf-8", errors="replace").stdout.strip()


class ProbeQueueDryRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = os.path.join(self.tmp.name, "runtime")
        os.makedirs(os.path.join(self.repo, "eng/testing"))
        os.makedirs(os.path.join(self.repo, "src/coreclr/jit"))
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self._write("eng/testing/BrowserVersions.props", "<p><linux_V8Version>15.6.75</linux_V8Version></p>\n")
        self._write("src/coreclr/jit/fgwasm.cpp", "base\n")
        git(self.repo, "add", "-A"); git(self.repo, "commit", "-qm", "base")
        self._write("src/coreclr/jit/fgwasm.cpp", "base\nsuspect\n")
        self._write("README", "unrelated\n")
        git(self.repo, "add", "-A"); git(self.repo, "commit", "-qm", "suspect (#2)")
        self.suspect = git(self.repo, "rev-parse", "HEAD")

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, rel, text):
        with open(os.path.join(self.repo, rel), "w", encoding="utf-8") as f:
            f.write(text)

    def run_queue(self, *args, cwd=None):
        env = dict(os.environ, PROBE_PREFIX="tester/perf-probe")
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "lab-probe-queue.py"), "--runtime-repo", self.repo,
                            "--base", self.suspect, "--name", "t1", "--dry-run", *args],
                           capture_output=True, encoding="utf-8", errors="replace", env=env, cwd=cwd)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_revert_path_and_v8(self):
        out = self.run_queue("--revert-path", f"{self.suspect}:src/coreclr/jit", "--v8", "15.7.112")
        self.assertIn("DO NOT MERGE: perf lab probe t1", out)
        self.assertIn("V8 15.7.112", out)
        self.assertIn("fgwasm.cpp", out)
        self.assertIn("BrowserVersions.props", out)
        self.assertIn("would push", out)
        self.assertIn("to tester/perf-probe-t1 and queue pipeline 702", out)
        self.assertNotIn("README", out)  # only the jit path was reverted
        worktrees = git(self.repo, "worktree", "list")
        self.assertEqual(len(worktrees.splitlines()), 1, worktrees)

    def test_relative_patch_path(self):
        with open(os.path.join(self.tmp.name, "fix.patch"), "w", encoding="utf-8", newline="\n") as f:
            f.write(git(self.repo, "diff", f"{self.suspect}^", self.suspect, "--", "README") + "\n")
        out = self.run_queue("--revert", self.suspect, cwd=self.tmp.name)
        self.assertIn("revert", out)
        out = self.run_queue("--patch", "fix.patch", "--base", f"{self.suspect}^", cwd=self.tmp.name)
        self.assertIn("patch fix.patch", out)
        self.assertIn("README", out)

    def test_control_run_has_no_commit(self):
        out = self.run_queue()
        self.assertIn("[control]", out)
        self.assertIn(f"would push {self.suspect}", out)

    def test_rejects_bad_name(self):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "lab-probe-queue.py"), "--runtime-repo", self.repo,
                            "--base", "HEAD", "--name", "bad name", "--dry-run"], capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(p.returncode, 2)


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, file))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class WaitAndCleanup(unittest.TestCase):
    def test_wait_status(self):
        w = load("lpw", "lab-probe-wait.py")
        job = lambda n, state="completed", result="succeeded": {"type": "Job", "name": n, "state": state, "result": result}
        self.assertEqual(w.status({"records": []}), "pending")
        self.assertEqual(w.status({"records": [job("Build", "inProgress", None)]}), "running")
        self.assertEqual(w.status({"records": [job("Build"), job("Monitor Helix Jobs", "inProgress", None)]}), "running")
        self.assertEqual(w.status({"records": [job("Build"), job("Monitor Helix Jobs")]}), "done:succeeded")
        self.assertEqual(w.status({"records": [job("Build wasm", result="failed")]}), "failed:Build wasm")
        self.assertEqual(w.status({"records": [job("Build x86", result="failed"), job("Monitor Helix Jobs")]}),
                         "done:succeeded (other failed jobs: Build x86)")

    def test_done_needs_helix_finished(self):
        w = load("lpw2", "lab-probe-wait.py")
        jobs = [{"id": "c", "lane": "r2r_composite linux x64"}, {"id": "r", "lane": "r2r linux x64"}]
        fin = {"waiting": 0, "running": 0, "finished": 16, "failed": 0}
        busy = {"waiting": 0, "running": 10, "finished": 6, "failed": 0}
        h = w.helix_state(jobs, {"c": busy, "r": fin}, ["r2r", "r2r_composite"])
        self.assertEqual(h[0], "running")
        overall, warn = w.combine("done:succeeded", h)
        self.assertEqual(overall, "running")  # #83946's probe: AzDO done, composite still 10/16 running
        self.assertIn("still running", warn)
        h = w.helix_state(jobs, {"c": fin, "r": fin}, ["r2r", "r2r_composite"])
        self.assertEqual(w.combine("done:succeeded", h), ("done:succeeded", None))
        self.assertEqual(w.helix_state(jobs[1:], {"r": fin}, ["r2r", "r2r_composite"])[0], "running")  # lane not sent
        h = w.helix_state(jobs, {"c": "Helix unreachable (outage?)", "r": fin}, None)
        self.assertEqual(h[0], "unknown")
        overall, warn = w.combine("done:succeeded", h)
        self.assertEqual(overall, "done:succeeded")
        self.assertIn("trusting AzDO", warn)
        self.assertEqual(w.combine("failed:Build", ("running", "x"))[0], "failed:Build")
        self.assertEqual(w.combine("running", ("finished", "x"))[0], "running")
        self.assertEqual(w.combine("done:succeeded", None), ("done:succeeded", None))  # --no-helix

    def test_cleanup_other_prefixes(self):
        c = load("lpc3", "lab-probe-cleanup.py")
        out = ("a\trefs/heads/t/viper-ctl-1\nb\trefs/heads/t/viper-pad-1\nc\trefs/heads/t/perf-probe-x\n"
               "d\trefs/heads/t/feature/a-b\ne\trefs/heads/u/viper-ctl\nf\trefs/heads/main\n")
        self.assertEqual(c.other_prefixes(out, "t/perf-probe"), {"t/viper": 2})
        self.assertEqual(c.other_prefixes(out, "t/viper"), {"t/perf": 1})

    def test_cleanup_selection(self):
        c = load("lpc2", "lab-probe-cleanup.py")
        refs = ["refs/heads/t/p-i83946-ctl", "refs/heads/t/p-i83946-rev", "refs/heads/t/p-i83701-ctl"]
        self.assertEqual(c.select_refs(refs, "t/p"), refs)
        self.assertEqual(c.select_refs(refs, "t/p", match="83946"), refs[:2])
        self.assertEqual(c.select_refs(refs, "t/p", match="-ctl$"), [refs[0], refs[2]])
        self.assertEqual(c.select_refs(refs, "t/p", branches=["i83701-ctl", "t/p-i83946-rev"]), refs[1:])
        self.assertEqual(c.select_refs(refs, "t/p", match="83701", branches=["i83946-rev"]), refs[1:])
        self.assertEqual(c.select_refs(refs, "t/p", branches=["ctl"]), [])  # names are exact, not substrings
        script = os.path.join(SCRIPTS, "lab-probe-cleanup.py")
        p = subprocess.run([sys.executable, script, "--delete"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn("--all", p.stderr)
        p = subprocess.run([sys.executable, script, "--delete", "--all", "--match", "x"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)

    def test_cleanup_ref_filter(self):
        c = load("lpc", "lab-probe-cleanup.py")
        out = ("abc\trefs/heads/tester/perf-probe-ctl\n"
               "def\trefs/heads/tester/perf-probe-novip\n"
               "123\trefs/heads/tester/perf-probes-other\n"
               "456\trefs/heads/main\n")
        self.assertEqual(c.probe_refs(out, "tester/perf-probe"),
                         ["refs/heads/tester/perf-probe-ctl", "refs/heads/tester/perf-probe-novip"])


class LabHelixJobs(unittest.TestCase):
    def test_parse_monitor_log_and_lanes(self):
        import importlib.util
        import re
        spec = importlib.util.spec_from_file_location("lhj", os.path.join(SCRIPTS, "lab-helix-jobs.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        with open(os.path.join(SCRIPTS, "tests", "monitor-log-excerpt.txt"), encoding="utf-8") as f:
            jobs = m.parse_jobs(f.read())
        self.assertEqual(jobs["4bd2b16b-6160-46ba-9b79-9859913a4330"]["status"], "succeeded")
        self.assertEqual(jobs["5b117f3a-0233-431a-8851-2e313cc75ecb"]["status"], "failed")
        self.assertEqual(jobs["c7ae173b-2153-426b-b67a-73bd588d8edc"]["status"], "completed")
        self.assertEqual(jobs["11111111-2222-3333-4444-555555555555"]["status"], "running")

        def lane(name):
            return sorted(k for k, v in jobs.items() if re.search(m.LANES[name], v["name"]))
        self.assertEqual(lane("r2r"), ["4bd2b16b-6160-46ba-9b79-9859913a4330"])
        self.assertEqual(lane("r2r_composite"), ["3351ef2f-8101-405a-8a59-ab7415e0b32d"])
        self.assertEqual(lane("interp"), ["5b117f3a-0233-431a-8851-2e313cc75ecb"])
        self.assertEqual(lane("mono"), ["11111111-2222-3333-4444-555555555555"])
        self.assertEqual(lane("coreclr"), ["c7ae173b-2153-426b-b67a-73bd588d8edc"])  # not the RuntimeAsync job
        self.assertEqual(lane("coreclr-runtimeasync"), ["6615684e-96ed-4fce-97a9-bf041a01fcd0"])
        native = re.compile(m.LANES["coreclr"])
        self.assertEqual(list(m.select(jobs, native, "linux", "x64")), ["c7ae173b-2153-426b-b67a-73bd588d8edc"])
        self.assertEqual(m.select(jobs, native, "windows", "x64"), {})
        self.assertEqual(m.select(jobs, native, "linux", "arm64"), {})


class HelixProgressAndToken(unittest.TestCase):
    def common(self):
        sys.path.insert(0, SCRIPTS)
        import importlib
        import _lab_common
        return importlib.reload(_lab_common)

    def test_helix_outage_fails_fast_and_says_so(self):
        import urllib.error
        lab = self.common()
        calls = []

        def down(jid, tok):
            calls.append(jid)
            raise urllib.error.URLError(TimeoutError("timed out"))

        out = lab.helix_map(["a", "b", "c"], down)
        self.assertEqual(calls, ["a"])  # one timeout per poll, not one per job
        self.assertTrue(out["a"].startswith("Helix unreachable (outage?)"))
        self.assertTrue(out["c"].endswith("(skipped)"))
        e403 = urllib.error.HTTPError("u", 403, "Forbidden", {}, None)
        e503 = urllib.error.HTTPError("u", 503, "Service Unavailable", {}, None)
        self.assertIn("token", lab.helix_error_text(e403))
        self.assertIn("expired", lab.helix_error_text(urllib.error.HTTPError("u", 404, "NF", {}, None)))
        self.assertTrue(lab.helix_error_text(e503).startswith("Helix unreachable"))
        out = lab.helix_map(["a", "b"], lambda j, t: (_ for _ in ()).throw(e403) if j == "a" else {"running": 1})
        self.assertIn("token", out["a"])
        self.assertEqual(out["b"], {"running": 1})  # an answer from Helix doesn't trip the breaker

    def test_send_log_lanes_and_counts(self):
        lab = self.common()
        log = ("2026-11-17T20:15:27Z   Sending Job to AzureLinux.3.Cobalt.Arm64.Perf...\n"
               "2026-11-17T20:16:05Z   Sent Helix Job; see work items at https://helix.dot.net/api/jobs/"
               "1880b535-e234-428e-b75b-7d74943aadd3/workitems?api-version=2019-06-17&access_token={Get this from helix.dot.net}\n")
        self.assertEqual(lab.parse_send_log(log), ("1880b535-e234-428e-b75b-7d74943aadd3", "AzureLinux.3.Cobalt.Arm64.Perf"))
        self.assertEqual(lab.parse_send_log("Sending Job to X..."), (None, "X"))
        self.assertEqual(lab.lane_of("Performance micro wasm_coreclr wasm coreclr_r2r_v8 linux  x64 perfviper"), "r2r linux x64")
        self.assertEqual(lab.lane_of("Performance micro coreclr JIT RuntimeAsync windows  x64 perfviper"),
                         "coreclr-runtimeasync windows x64")
        self.assertEqual(lab.lane_of("Performance micro coreclr_r2r_interpreter JIT R2RInterpreter linux  arm64 perfcobalt"),
                         "r2r_interpreter linux arm64")
        items = [{"State": "Running"}] * 8 + [{"State": "Waiting"}] * 6 + [{"State": "Unscheduled"}] + \
                [{"State": "Finished", "ExitCode": 1}]
        c = lab.summarize_workitems(items)
        self.assertEqual(c, {"waiting": 7, "running": 8, "finished": 1, "failed": 1})
        self.assertEqual(lab.progress_text(c), "8 running / 7 waiting / 1 finished (1 failed)")

    def test_sent_jobs_from_timeline(self):
        lab = self.common()
        tl = {"records": [
            {"id": "J1", "type": "Job", "name": "Performance micro wasm_coreclr wasm coreclr_r2r_v8 linux  x64 perfviper"},
            {"id": "T1", "parentId": "J1", "type": "Task", "name": "Send job to Helix (Unix)", "state": "completed",
             "result": "succeeded", "log": {"id": 591}},
            {"id": "J2", "type": "Job", "name": "Performance android_scenarios AndroidCoreCLR R2R windows  x64 perfpixel4a"},
            {"id": "T2", "parentId": "J2", "type": "Task", "name": "Send job to Helix (Windows)", "state": "completed",
             "result": "succeeded", "log": {"id": 625}},
            {"id": "T3", "parentId": "J1", "type": "Task", "name": "Send job to Helix (Unix)", "state": "inProgress",
             "log": {"id": 700}}]}
        calls = []

        def fake(url, method="GET", body=None, as_json=True):
            calls.append(url)
            return "Sent Helix Job; see work items at https://helix.dot.net/api/jobs/0901c59f-cf10-495c-8141-f6c1ee95dd64/workitems"
        from unittest import mock
        with mock.patch.object(lab, "ado_request", fake):
            jobs = lab.sent_jobs(1, tl)
            self.assertEqual([(j["lane"], j["id"]) for j in jobs], [("r2r linux x64", "0901c59f-cf10-495c-8141-f6c1ee95dd64")])
            lab.sent_jobs(1, tl)
        self.assertEqual(len(calls), 1)  # logs fetched once per build/log

    def test_token_refreshes_on_401_and_with_age(self):
        from unittest import mock
        import io
        import urllib.error
        lab = self.common()
        tokens = iter(["t1", "t2", "t3"])

        def run(*a, **k):
            return mock.Mock(returncode=0, stdout=next(tokens))
        seen = []

        def urlopen(req, timeout=None):
            seen.append(req.get_header("Authorization"))
            if len(seen) == 1:
                raise urllib.error.HTTPError(req.full_url, 401, "expired", {}, None)
            r = mock.MagicMock()
            r.__enter__.return_value = io.BytesIO(b'{"ok": 1}')
            return r
        with mock.patch.object(lab.subprocess, "run", run), mock.patch.object(lab, "tool", lambda n: n), \
                mock.patch.object(lab.urllib.request, "urlopen", urlopen):
            self.assertEqual(lab.ado_request("https://x"), {"ok": 1})
            self.assertEqual(seen, ["Bearer t1", "Bearer t2"])
            lab._token_at -= lab.TOKEN_MAX_AGE + 1  # an old token is replaced before the next request
            self.assertEqual(lab.ado_token(), "t3")

    def test_wait_helpers(self):
        spec = importlib.util.spec_from_file_location("wait2", os.path.join(SCRIPTS, "lab-probe-wait.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        self.assertEqual(m.parse_builds(["control=3145255", "3145256"]), [("control", "3145255"), ("3145256", "3145256")])
        jobs = [{"lane": "r2r linux x64", "id": "a"}, {"lane": "r2r_composite linux x64", "id": "b"}]
        lines = m.helix_lines("control", jobs, {"a": {"running": 8, "waiting": 7, "finished": 0, "failed": 0}}, ["r2r"])
        self.assertEqual(lines, ["  control r2r linux x64: 8 running / 7 waiting"])


class LabPayload(unittest.TestCase):
    def test_build_specs_and_member_filter(self):
        import re
        spec = importlib.util.spec_from_file_location("lp", os.path.join(SCRIPTS, "lab-payload.py"))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        self.assertEqual(m.parse_build("pre=20261123.2"), ("pre", "20261123.2"))
        self.assertEqual(m.parse_build("3143866"), ("3143866", "3143866"))
        self.assertEqual(m.resolve("3143866"), 3143866)  # an AzDO id needs no lookup
        with self.assertRaises(SystemExit):
            m.resolve("not-a-build")
        inc = re.compile(m.DEFAULT_INCLUDE["BrowserWasmCoreCLR"])
        strip = re.compile(m.DEFAULT_STRIP["BrowserWasmCoreCLR"])
        pack = "staging/microsoft.netcore.app.runtime.browser-wasm/Release/runtimes/browser-wasm/"
        self.assertEqual(m.target(pack + "native/dotnet.native.wasm", inc, strip), "native/dotnet.native.wasm")
        self.assertEqual(m.target(pack + "native/r2r/System.Linq.wasm", inc, strip), "native/r2r/System.Linq.wasm")
        self.assertEqual(m.target(pack + "lib/net12.0/System.Linq.dll", inc, strip), "lib/net12.0/System.Linq.dll")
        self.assertIsNone(m.target(pack + "native/libcoreclr_static.a", inc, strip))
        root = pack.replace("runtimes/browser-wasm/", "")
        self.assertEqual(m.target(root + "data/RuntimeList.xml", inc, strip), "data/RuntimeList.xml")
        self.assertIsNone(m.target(root + "data/PlatformManifest.txt", inc, strip))
        self.assertIsNone(m.target("staging/dotnet-none/shared/Microsoft.NETCore.App/x/System.Linq.dll", inc, strip))
        self.assertIsNone(m.target("../evil", re.compile("."), None))


if __name__ == "__main__":
    unittest.main()
