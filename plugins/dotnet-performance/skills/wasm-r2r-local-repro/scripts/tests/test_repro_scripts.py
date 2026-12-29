"""Tests for wasm-r2r-local-repro scripts that need no runtime build. Run: python3 -m unittest discover -s scripts/tests"""
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(script, *args):
    p = subprocess.run([sys.executable, os.path.join(SCRIPTS, script), *args], capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise AssertionError(f"{script} failed: {p.stderr}")
    return p.stdout, p.stderr


class GenBdnHarness(unittest.TestCase):
    def test_emits_bdn_shaped_runnables(self):
        with tempfile.TemporaryDirectory() as out:
            run("gen-bdn-harness.py", "--lib", "/x/MicroBenchmarks.dll", "--out", out, "--unroll", "4",
                "--bench", "System.Threading.Tests.Perf_Interlocked::Increment_int",
                "--bench", "System.Runtime.Intrinsics.Tests.Perf_Vector128Of<uint>::Zero",
                "--setup", "System.Threading.Tests.Perf_Interlocked::Setup")
            prog = pathlib.Path(os.path.join(out, "Program.cs")).read_text()
            proj = pathlib.Path(os.path.join(out, "bench.csproj")).read_text()
        self.assertIn("public sealed class Runnable_0 : System.Threading.Tests.Perf_Interlocked, IRunnable", prog)
        self.assertIn("public sealed class Runnable_1 : System.Runtime.Intrinsics.Tests.Perf_Vector128Of<uint>, IRunnable", prog)
        self.assertIn('Name => "Perf_Vector128Of<uint>.Zero"', prog)
        self.assertIn("[MethodImpl(MethodImplOptions.NoInlining)] private void Overhead() { }", prog)
        self.assertEqual(prog.count("this.Overhead();"), 2 * 4)
        self.assertEqual(prog.count("base.Increment_int();"), 4)
        self.assertIn("public void Setup() { base.Setup(); }", prog)
        self.assertIn("while (--invokeCount >= 0)", prog)
        self.assertIn("static long Calibrate(", prog)
        self.assertIn('iter.EndsWith("ms")', prog)
        self.assertIn("<HintPath>{}</HintPath>".format(os.path.abspath("/x/MicroBenchmarks.dll")), proj)

    def test_accepts_bdn_full_names(self):
        with tempfile.TemporaryDirectory() as out:
            run("gen-bdn-harness.py", "--lib", "/x/MicroBenchmarks.dll", "--out", out,
                "--bench", "Benchstone.BenchI.Ackermann.Test",
                "--bench", "System.Numerics.Tests.Perf_VectorOf<Int16>.MultiplyBenchmark",
                "--bench", "Benchstone.BenchI.Ackermann::Test")  # duplicate is dropped
            prog = pathlib.Path(os.path.join(out, "Program.cs")).read_text()
        self.assertIn("class Runnable_0 : Benchstone.BenchI.Ackermann, IRunnable", prog)
        self.assertIn("class Runnable_1 : System.Numerics.Tests.Perf_VectorOf<Int16>, IRunnable", prog)
        self.assertNotIn("Runnable_2", prog)
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "gen-bdn-harness.py"), "--lib", "a.dll",
                            "--out", tempfile.gettempdir(), "--bench", "X.Y.Z(size: 512)"], capture_output=True, encoding="utf-8", errors="replace")
        self.assertIn("parameterized", p.stderr)

    def test_rejects_bad_spec(self):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "gen-bdn-harness.py"), "--lib", "a.dll",
                            "--out", tempfile.gettempdir(), "--bench", "NoMethodHere"], capture_output=True, encoding="utf-8", errors="replace")
        self.assertNotEqual(p.returncode, 0)


class AbRun(unittest.TestCase):
    def test_interleaves_and_compares(self):
        fake = textwrap.dedent("""
            import os, sys
            d = os.getcwd()
            with open(os.path.join(os.path.dirname(d), "order.log"), "a", encoding="utf-8") as f:
                f.write(os.path.basename(d) + "\\n")
            ov = float(open("overhead.txt", encoding="utf-8").read())
            print(f"Bench.A overhead {ov:.3f} workload 6.000 result {6 - ov:.3f} ns/op")
        """)
        with tempfile.TemporaryDirectory() as root:
            for name, ov in (("base", "3.300"), ("fix", "0.170")):
                os.makedirs(os.path.join(root, name))
                with open(os.path.join(root, name, "overhead.txt"), "w", encoding="utf-8") as f:
                    f.write(ov)
            script = os.path.join(root, "fake.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write(fake)
            out, _ = run("ab-run.py", "--variant", f"base={root}/base", "--variant", f"fix={root}/fix",
                         "--rounds", "3", "--cmd", subprocess.list2cmdline([sys.executable, script]) if os.name == "nt"
                         else " ".join(shlex.quote(x) for x in (sys.executable, script)))
            order = pathlib.Path(os.path.join(root, "order.log")).read_text().split()
        self.assertEqual(order, ["base", "fix", "fix", "base", "base", "fix"])
        self.assertIn("== overhead", out)
        self.assertIn("fix: -3.130 / 0.052", out)
        self.assertIn("fix: +3.130 / 2.159", out)


def load(name, file):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, file))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


rc = load("_repro_common", "_repro_common.py")


def fake_build(repo, sh_body, cmd_body):
    """build.sh and build.cmd stand-ins; the scripts pick the one for this OS (rc.build_script)."""
    pathlib.Path(repo, "build.sh").write_text("#!/bin/sh\n" + sh_body + "\n")
    os.chmod(os.path.join(repo, "build.sh"), 0o755)
    pathlib.Path(repo, "build.cmd").write_text("@echo off\r\n" + cmd_body + "\r\n")


def init_repo(repo, autocrlf=False):
    subprocess.run(["git", "init", "-q", repo], check=True)
    subprocess.run(["git", "-C", repo, "config", "core.autocrlf", "true" if autocrlf else "false"], check=True)


def git_in(repo):
    def git(*a):
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                       check=True, capture_output=True)
    return git


def to_crlf_checkout(repo, rel_dir):
    """Re-materialize tracked files so core.autocrlf=true writes CRLF, as on a Windows clone."""
    for f in pathlib.Path(repo, rel_dir).glob("*"):
        f.unlink()
    subprocess.run(["git", "-C", repo, "checkout", "--", rel_dir], check=True)


class BuildJitVariant(unittest.TestCase):
    def check(self, autocrlf):
        bindir, lib = rc.wasm_jit_lib()
        with tempfile.TemporaryDirectory() as root:
            repo, out = os.path.join(root, "rt"), os.path.join(root, "jits")
            jit = os.path.join(repo, "src", "coreclr", "jit")
            os.makedirs(jit)
            git = git_in(repo)
            pathlib.Path(jit, "a.cpp").write_bytes(b"base\n")
            pathlib.Path(jit, "gone.cpp").write_bytes(b"deleted by suspect\n")
            # fake build: "compiles" the JIT by concatenating the sources into the output library
            fake_build(repo,
                       "mkdir -p artifacts/bin/coreclr/{0} && cat src/coreclr/jit/*.cpp > artifacts/bin/coreclr/{0}/{1}"
                       .format(bindir, lib),
                       "mkdir artifacts\\bin\\coreclr\\{0} 2>nul\r\n"
                       "type src\\coreclr\\jit\\*.cpp > artifacts\\bin\\coreclr\\{0}\\{1} 2>nul".format(bindir, lib))
            pathlib.Path(repo, ".gitignore").write_text("artifacts/\n")
            init_repo(repo, autocrlf)
            git("add", "-A"); git("commit", "-qm", "base")
            pathlib.Path(jit, "a.cpp").write_bytes(b"base\nsuspect\n")
            pathlib.Path(jit, "added.cpp").write_bytes(b"added by suspect\n")
            os.remove(os.path.join(jit, "gone.cpp"))
            git("add", "-A"); git("commit", "-qm", "suspect")
            if autocrlf:
                to_crlf_checkout(repo, "src/coreclr/jit")
                self.assertIn(b"\r\n", pathlib.Path(jit, "a.cpp").read_bytes())
            sha = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, encoding="utf-8", errors="replace").stdout.strip()

            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "build-jit-variant.py"), repo, "nosus", out, sha],
                               capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
            built = pathlib.Path(out, "jit-nosus" + os.path.splitext(lib)[1]).read_text()
            self.assertNotIn("suspect\n", built.replace("deleted by suspect", "").replace("added by suspect", ""))
            self.assertIn("deleted by suspect", built)   # re-created
            self.assertNotIn("added by suspect", built)  # removed for the build
            status = subprocess.run(["git", "-C", repo, "status", "--porcelain", "--", "src/coreclr/jit"],
                                    capture_output=True, encoding="utf-8", errors="replace").stdout
            self.assertEqual(status, "")  # restored, including removal of the re-created file
            self.assertTrue(pathlib.Path(jit, "added.cpp").exists())

            pathlib.Path(jit, "stray.cpp").write_text("x")
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "build-jit-variant.py"), repo, "x", out],
                               capture_output=True, encoding="utf-8", errors="replace")
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("untracked", p.stderr)

    def test_reverts_builds_and_restores(self):
        self.check(autocrlf=False)

    def test_crlf_working_tree(self):
        # Windows clones (core.autocrlf=true) have CRLF working-tree files
        self.check(autocrlf=True)


class BuildCorelibVariant(unittest.TestCase):
    def test_reverts_src_only_builds_and_restores(self):
        with tempfile.TemporaryDirectory() as root:
            repo, out = os.path.join(root, "rt"), os.path.join(root, "corelibs")
            spc = os.path.join(repo, "src/libraries/System.Private.CoreLib/src/Pool.cs")
            test = os.path.join(repo, "src/libraries/System.Runtime/tests/PoolTests.cs")
            il_dir = os.path.join(repo, "artifacts/bin/coreclr/browser.wasm.Release/IL")
            for d in (os.path.dirname(spc), os.path.dirname(test), il_dir):
                os.makedirs(d)
            pathlib.Path(il_dir, "System.Private.CoreLib.dll").write_text("prebuilt")
            git = git_in(repo)
            pathlib.Path(spc).write_bytes(b"base\n")
            pathlib.Path(test).write_bytes(b"t0\n")
            # fake build: "compiles" CoreLib by copying the source into the IL output
            fake_build(repo,
                       "cat src/libraries/System.Private.CoreLib/src/Pool.cs > "
                       "artifacts/bin/coreclr/browser.wasm.Release/IL/System.Private.CoreLib.dll",
                       "type src\\libraries\\System.Private.CoreLib\\src\\Pool.cs > "
                       "artifacts\\bin\\coreclr\\browser.wasm.Release\\IL\\System.Private.CoreLib.dll")
            pathlib.Path(repo, ".gitignore").write_text("artifacts/\n")
            init_repo(repo)
            git("add", "-A"); git("commit", "-qm", "base")
            pathlib.Path(spc).write_bytes(b"base\nsuspect\n")
            pathlib.Path(test).write_bytes(b"t1\n")
            git("add", "-A"); git("commit", "-qm", "suspect")
            sha = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, encoding="utf-8", errors="replace").stdout.strip()

            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "build-corelib-variant.py"), repo, "nosus", out, sha],
                               capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
            self.assertEqual(pathlib.Path(out, "corelib-nosus.dll").read_text(), "base\n")
            self.assertIn("(1 file(s))", p.stdout)  # the test file was not reverted
            status = subprocess.run(["git", "-C", repo, "status", "--porcelain"], capture_output=True, encoding="utf-8", errors="replace").stdout
            self.assertEqual(status, "")


PERF_CACHE = os.path.join(SCRIPTS, "..", "..", "perf-lab-probe", "scripts", "perf-cache.py")


@unittest.skipUnless(os.path.isfile(PERF_CACHE), "perf-cache.py (perf-lab-probe) is not next to this skill")
class ArtifactCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("DOTNET_PERF_CACHE")}
        self.env.update(DOTNET_PERF_CACHE="local:" + os.path.join(self.tmp.name, "cache"),
                        D8_CACHE=os.path.join(self.tmp.name, "v8"))

    def run_script(self, script, *args, ok=(0,)):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, script), *args], capture_output=True,
                           encoding="utf-8", errors="replace", env=self.env)
        self.assertIn(p.returncode, ok, p.stderr + p.stdout)
        return p

    def test_get_d8_seeds_and_hits(self):
        # an existing install seeds the cache with --cache-put; a machine without it then gets it from the cache
        inst = pathlib.Path(self.tmp.name, "v8", "linux64-rel-15.6.75")
        inst.mkdir(parents=True)
        (inst / "d8").write_text("#!/bin/sh\n")
        (inst / "snapshot_blob.bin").write_text("x")
        self.run_script("get-d8.py", "--os", "linux64", "--cache-put", "15.6.75")
        self.assertTrue(pathlib.Path(self.tmp.name, "cache", "d8", "15.6.75-linux64-rel", "d8").is_file())
        self.env["D8_CACHE"] = os.path.join(self.tmp.name, "v8-fresh")
        p = self.run_script("get-d8.py", "--os", "linux64", "15.6.75")
        self.assertEqual(p.stdout.strip(), os.path.join(self.tmp.name, "v8-fresh", "linux64-rel-15.6.75", "d8"))
        self.assertIn("cache hit", p.stderr)
        self.assertNotIn("downloading", p.stderr)
        self.assertTrue(pathlib.Path(self.tmp.name, "v8-fresh", "linux64-rel-15.6.75", "snapshot_blob.bin").is_file())

    def test_build_jit_variant_puts_then_reuses(self):
        bindir, lib = rc.wasm_jit_lib()
        repo, out = os.path.join(self.tmp.name, "rt"), os.path.join(self.tmp.name, "jits")
        os.makedirs(os.path.join(repo, "src", "coreclr", "jit"))
        pathlib.Path(repo, "src", "coreclr", "jit", "a.cpp").write_text("jit\n")
        pathlib.Path(repo, ".gitignore").write_text("artifacts/\n")
        fake_build(repo, "mkdir -p artifacts/bin/coreclr/{0} && echo built > artifacts/bin/coreclr/{0}/{1}".format(bindir, lib),
                   "mkdir artifacts\\bin\\coreclr\\{0} 2>nul\r\necho built> artifacts\\bin\\coreclr\\{0}\\{1}".format(bindir, lib))
        init_repo(repo)
        git = git_in(repo)
        git("add", "-A"); git("commit", "-qm", "base")
        self.run_script("build-jit-variant.py", repo, "base", out, "--cache-put")
        sha = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, encoding="utf-8").stdout.strip()
        entry = pathlib.Path(self.tmp.name, "cache", "wasmjit", "{}-{}-base".format(sha, "-".join(rc.host())))
        self.assertTrue((entry / lib).is_file())
        self.assertEqual((entry / "jit.txt").read_text(), "base {}\n".format(sha))
        # second label for the same commit: a broken build proves the JIT came from the cache
        fake_build(repo, "exit 1", "exit /b 1")
        p = self.run_script("build-jit-variant.py", repo, "again", out)
        self.assertIn("cache hit", p.stderr)
        self.assertIn("built", pathlib.Path(out, "jit-again" + os.path.splitext(lib)[1]).read_text())
        self.assertEqual(pathlib.Path(out, "jit-again.txt").read_text(), "base {}\n".format(sha))

    def test_snapshot_from_cache(self):
        repo = os.path.join(self.tmp.name, "rt")
        os.makedirs(repo)
        pathlib.Path(repo, "f").write_text("x")
        init_repo(repo)
        git = git_in(repo)
        git("add", "-A"); git("commit", "-qm", "base")
        out = os.path.join(self.tmp.name, "snap")
        p = self.run_script("snapshot-browser-build.py", repo, out, "--from-cache", "HEAD", ok=(3,))
        self.assertIn("is not cached", p.stderr)
        sha = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, encoding="utf-8").stdout.strip()
        snap = pathlib.Path(self.tmp.name, "made")
        (snap / "fx").mkdir(parents=True)
        (snap / "fx" / "System.Private.CoreLib.dll").write_text("il")
        (snap / "commit").write_text(sha + "\n")
        subprocess.run([sys.executable, PERF_CACHE, "put", "runtime-snapshot/{}-browser-wasm-{}".format(sha, "-".join(rc.host())),
                        str(snap)], check=True, capture_output=True, env=self.env)
        p = self.run_script("snapshot-browser-build.py", repo, out, "--from-cache", "HEAD")
        self.assertIn("(from cache)", p.stdout)
        self.assertTrue(pathlib.Path(out, "fx", "System.Private.CoreLib.dll").is_file())
        self.assertFalse(pathlib.Path(out, ".perf-cache.json").exists())
class LocalBuilds(unittest.TestCase):
    """find-local-builds.py and snapshot-browser-build.py --codegen-only on a toy repo with worktrees."""

    @staticmethod
    def fake_build(wt, corerun=False):
        cg = pathlib.Path(wt, "artifacts", "bin", "crossgen2_inbuild", "wasm", "Release")
        cg.mkdir(parents=True)
        (cg / "crossgen2.dll").write_text("cg2")
        (cg / "libclrjit_universal_wasm_x64.so").write_text("jit")
        if corerun:
            clr = pathlib.Path(wt, "artifacts", "bin", "coreclr", "browser.wasm.Release")
            clr.mkdir(parents=True)
            (clr / "corerun.wasm").write_text("")

    def test_sides_drift_moved_head_and_codegen_only_snapshot(self):
        import json
        import time
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "runtime")
            os.makedirs(repo)
            init_repo(repo)
            git = git_in(repo)
            sha = {}

            def commit(name, path):
                f = pathlib.Path(repo, path)
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(name + "\n")
                git("add", "-A")
                git("commit", "-qm", name)
                sha[name] = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True,
                                           encoding="utf-8").stdout.strip()
            pathlib.Path(repo, ".gitignore").write_text("artifacts/\n")
            commit("base", "README")
            commit("jitfix", "src/coreclr/jit/x.cpp")
            commit("lo", "src/native/a.c")
            commit("step", "src/coreclr/vm/b.cpp")  # the step has no codegen commit
            commit("hi", "src/native/c.c")
            for name, at in (("old", "base"), ("pre", "lo"), ("post", "hi"), ("moved", "lo")):
                git("worktree", "add", "-q", "--detach", os.path.join(d, name), sha[at])
                self.fake_build(os.path.join(d, name), corerun=name == "pre")
            moved = os.path.join(d, "moved")
            later = "@{} +0000".format(int(time.time()) + 120)  # HEAD moves after the build
            subprocess.run(["git", "-C", moved, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                            "--allow-empty", "-m", "later"], check=True, capture_output=True,
                           env=dict(os.environ, GIT_COMMITTER_DATE=later, GIT_AUTHOR_DATE=later))
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "find-local-builds.py"), sha["lo"], sha["hi"],
                                "--repo", repo, "--main", "HEAD", "--json"], capture_output=True, encoding="utf-8")
            self.assertEqual(p.returncode, 0, p.stderr)
            j = json.loads(p.stdout)
            self.assertEqual((j["step_commits"], j["step_codegen_commits"]), (2, 0))
            by = {os.path.basename(b["path"]): b for b in j["builds"]}
            self.assertEqual((by["pre"]["side"], by["pre"]["codegen_drift"]), ("before", 0))
            self.assertEqual((by["post"]["side"], by["post"]["codegen_drift"]), ("after", 0))
            self.assertEqual((by["old"]["side"], by["old"]["codegen_drift"]), ("before", 1))  # lacks jitfix
            self.assertEqual(by["moved"]["built"], sha["lo"])  # not the later HEAD
            self.assertIn("HEAD moved after the build", by["moved"]["note"])
            self.assertEqual(by["pre"]["has"], ["corerun"])
            txt = subprocess.run([sys.executable, os.path.join(SCRIPTS, "find-local-builds.py"), sha["lo"], sha["hi"],
                                  "--repo", repo, "--main", "HEAD"], capture_output=True, encoding="utf-8").stdout
            self.assertIn("one build with 0 drift serves both", txt)

            snap = os.path.join(d, "snap")
            snapshot = [sys.executable, os.path.join(SCRIPTS, "snapshot-browser-build.py"), moved, snap]
            p = subprocess.run(snapshot, capture_output=True, encoding="utf-8")
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("--codegen-only", p.stderr)
            p = subprocess.run(snapshot + ["--codegen-only"], capture_output=True, encoding="utf-8")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(pathlib.Path(snap, "commit").read_text().strip(), sha["lo"])
            self.assertTrue(os.path.isfile(os.path.join(snap, "codegen-only")))
            self.assertTrue(os.path.isfile(os.path.join(snap, "crossgen2_inbuild", "wasm", "Release", "crossgen2.dll")))
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "find-local-builds.py"), sha["lo"], sha["hi"],
                                "--repo", repo, "--snapshots", snap, "--json"], capture_output=True, encoding="utf-8")
            snaps = [b for b in json.loads(p.stdout)["builds"] if b["kind"] == "snapshot"]
            self.assertEqual([(b["side"], b["codegen_drift"], b["has"]) for b in snaps], [("before", 0, [])])


class JitOnlyRoute(unittest.TestCase):
    def test_no_after_build_suggests_apply_and_guid_mismatch_is_flagged(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            repo = os.path.join(d, "runtime")
            os.makedirs(repo)
            init_repo(repo)
            git = git_in(repo)
            sha = {}

            def commit(name, path, text=None):
                f = pathlib.Path(repo, path)
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text((text or name) + "\n")
                git("add", "-A")
                git("commit", "-qm", name)
                sha[name] = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True,
                                           encoding="utf-8").stdout.strip()
            pathlib.Path(repo, ".gitignore").write_text("artifacts/\n")
            commit("base", "src/coreclr/inc/jiteeversionguid.h", "guid-1")
            commit("guidbump", "src/coreclr/inc/jiteeversionguid.h", "guid-2")
            commit("lo", "src/native/a.c")
            commit("suspect", "src/coreclr/jit/morph.cpp")
            commit("hi", "src/native/b.c")
            for name, at in (("pre", "lo"), ("oldguid", "base")):
                git("worktree", "add", "-q", "--detach", os.path.join(d, name), sha[at])
                LocalBuilds.fake_build(os.path.join(d, name))
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "find-local-builds.py"), sha["lo"], sha["hi"],
                                "--repo", repo, "--main", "HEAD"], capture_output=True, encoding="utf-8")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("JIT-EE GUID differs from " + sha["lo"][:10], p.stdout)  # the old build
            self.assertIn("JIT-only route", p.stdout)
            self.assertIn("with-step jits/ --apply " + sha["suspect"][:10], p.stdout)
            self.assertIn(os.path.join(d, "pre"), p.stdout.split("JIT-only route")[1])  # the GUID-compatible build
            commit("guidstep", "src/coreclr/inc/jiteeversionguid.h", "guid-3")  # now the step changes the GUID
            j = json.loads(subprocess.run([sys.executable, os.path.join(SCRIPTS, "find-local-builds.py"), sha["lo"],
                                           sha["guidstep"], "--repo", repo, "--json"],
                                          capture_output=True, encoding="utf-8").stdout)
            self.assertIn("JIT-only route unavailable", j["jit_only_route"][0])

    def test_apply_paths_adds_only_the_jit_change(self):
        with tempfile.TemporaryDirectory() as d:
            init_repo(d)
            git = git_in(d)
            for p_, t in (("src/coreclr/jit/a.cpp", "old"), ("src/vm/b.cpp", "old")):
                pathlib.Path(d, p_).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(d, p_).write_text(t + "\n")
            git("add", "-A"); git("commit", "-qm", "base")
            base = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], capture_output=True, encoding="utf-8").stdout.strip()
            pathlib.Path(d, "src/coreclr/jit/a.cpp").write_text("new\n")
            pathlib.Path(d, "src/vm/b.cpp").write_text("new\n")
            git("add", "-A"); git("commit", "-qm", "suspect")
            sus = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], capture_output=True, encoding="utf-8").stdout.strip()
            git("checkout", "-q", base)
            rc.apply_paths(d, sus, ["src/coreclr/jit"])
            self.assertEqual(pathlib.Path(d, "src/coreclr/jit/a.cpp").read_text(), "new\n")
            self.assertEqual(pathlib.Path(d, "src/vm/b.cpp").read_text(), "old\n")
            rc.restore_paths(d, ["src/coreclr/jit"])
            self.assertEqual(pathlib.Path(d, "src/coreclr/jit/a.cpp").read_text(), "old\n")


class Usage(unittest.TestCase):
    def test_usage_without_args(self):
        for s in ("snapshot-browser-build.py", "build-jit-variant.py", "build-corelib-variant.py", "r2r-compile.py",
                  "find-local-builds.py",
                  "get-d8.py", "v8-dump-wasm-code.py", "wasmtime-dump.py"):
            p = subprocess.run([sys.executable, os.path.join(SCRIPTS, s)], capture_output=True, encoding="utf-8", errors="replace")
            self.assertEqual(p.returncode, 2, s)
            self.assertIn("usage:", p.stderr, s)


class CrossPlatform(unittest.TestCase):
    """Host/OS-dependent pieces, checked for every OS from any OS."""

    def test_jit_lib_names_and_build_script(self):
        self.assertEqual(rc.wasm_jit_lib("windows", "x64"), ("windows.x64.Release", "clrjit_universal_wasm_x64.dll"))
        self.assertEqual(rc.wasm_jit_lib("osx", "arm64"), ("osx.arm64.Release", "libclrjit_universal_wasm_arm64.dylib"))
        self.assertEqual(rc.wasm_jit_lib("linux", "x64"), ("linux.x64.Release", "libclrjit_universal_wasm_x64.so"))
        self.assertTrue(rc.build_script("rt").endswith("build.cmd" if os.name == "nt" else "build.sh"))

    def test_binary_archs_from_headers(self):
        with tempfile.TemporaryDirectory() as d:
            def write(name, data):
                p = os.path.join(d, name)
                with open(p, "wb") as f:
                    f.write(data.ljust(256, b"\0"))
                return p
            import struct
            macho_x64 = write("m64", struct.pack("<II", 0xFEEDFACF, 0x01000007))
            fat = write("fat", struct.pack(">II", 0xCAFEBABE, 2) + struct.pack(">IIIII", 0x01000007, 3, 0, 0, 0)
                        + struct.pack(">IIIII", 0x0100000C, 0, 0, 0, 0))
            elf = write("elf", b"\x7fELF" + b"\0" * 14 + struct.pack("<H", 0xB7))
            pe = bytearray(b"MZ".ljust(0x80, b"\0"))
            pe[0x3C:0x40] = struct.pack("<I", 0x80)
            pe += b"PE\0\0" + struct.pack("<H", 0x8664)
            pe = write("d8.exe", bytes(pe))
            self.assertEqual(rc.binary_archs(macho_x64), {"x86_64"})
            self.assertEqual(rc.binary_archs(fat), {"x86_64", "arm64"})
            self.assertEqual(rc.binary_archs(elf), {"arm64"})
            self.assertEqual(rc.binary_archs(pe), {"x86_64"})
            self.assertEqual(rc.binary_archs(os.path.join(d, "missing")), set())

    def test_wasm_code_stats(self):
        # header + type section (id 1, 4 bytes) + code section (id 10): 2 bodies
        code = bytes([2, 2, 0, 0x0B, 2, 0, 0x0B])
        mod = b"\0asm\x01\0\0\0" + bytes([1, 4, 1, 0x60, 0, 0]) + bytes([10, len(code)]) + code
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.wasm")
            pathlib.Path(p).write_bytes(mod)
            self.assertEqual(rc.wasm_code_stats(p), (len(code), 2))

    def test_compile_js_escapes_windows_paths(self):
        v8 = load("v8dump", "v8-dump-wasm-code.py")
        js = v8.compile_js(r"C:\Users\dev\runs\after\X.wasm")
        self.assertIn(r'"C:\\Users\\dev', js)
        self.assertEqual(v8.v8_flags("compile", "turbofan"), ["--no-debug-code", "--print-wasm-code", "--no-liftoff"])
        self.assertEqual(v8.v8_flags("run", "turbofan"), ["--no-debug-code", "--print-wasm-code"])
        self.assertIn("--liftoff-only", v8.v8_flags("run", "liftoff", 3))

    def test_get_d8_version_option(self):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "get-d8.py"), "15.7.112", "--version", "15.8.62"],
                           capture_output=True, encoding="utf-8")
        self.assertEqual(p.returncode, 2)
        self.assertIn("two different versions", p.stderr)
        h = subprocess.run([sys.executable, os.path.join(SCRIPTS, "get-d8.py"), "--help"], capture_output=True,
                           encoding="utf-8").stdout
        self.assertIn("--version VERSION", h)

    def test_get_d8_names_and_zip_permissions(self):
        g = load("getd8", "get-d8.py")
        self.assertEqual(g.d8_name("win64"), "d8.exe")
        self.assertEqual(g.d8_name("mac64"), "d8")
        self.assertEqual(g.URL.format(os="win64", flavor="dbg", version="15.7.112"),
                         "https://storage.googleapis.com/chromium-v8/official/canary/v8-win64-dbg-15.7.112.zip")
        import zipfile
        with tempfile.TemporaryDirectory() as d:
            z = os.path.join(d, "v8.zip")
            with zipfile.ZipFile(z, "w") as zf:
                info = zipfile.ZipInfo("d8")
                info.external_attr = 0o100755 << 16
                zf.writestr(info, "#!/bin/sh\n")
                zf.writestr("snapshot_blob.bin", "x")
            g.extract(z, os.path.join(d, "out"))
            if os.name != "nt":
                self.assertTrue(os.access(os.path.join(d, "out", "d8"), os.X_OK))
            self.assertTrue(os.path.isfile(os.path.join(d, "out", "snapshot_blob.bin")))

    def test_r2r_compile_command_shapes(self):
        r = load("r2rc", "r2r-compile.py")
        rsp = r.composite_rsp(os.path.join("out"), "bench.dll",
                              [os.path.join("out", "il", "bench.dll"), os.path.join("out", "il", "System.Runtime.dll")], ["-x"])
        self.assertIn("--composite", rsp)
        self.assertIn("--out:" + os.path.join("out", "bench.r2r.wasm"), rsp)
        self.assertEqual([l for l in rsp if l.startswith("-u:")], ["-u:" + os.path.join("out", "il", "System.Runtime.dll")])
        self.assertEqual(rsp[-1], "-x")
        with tempfile.TemporaryDirectory() as cg:
            pathlib.Path(cg, "crossgen2.dll").write_text("")
            pathlib.Path(cg, "clrjit_universal_wasm_x64.dll").write_text("")
            pathlib.Path(cg, "libclrjit_universal_wasm_arm64.dylib.dwarf").write_text("")
            self.assertEqual(r.jit_target(cg), os.path.join(cg, "clrjit_universal_wasm_x64.dll"))

    @unittest.skipIf(os.name == "nt", "fake crossgen2 is a shell script")
    def test_r2r_compile_fx_swaps_framework_il(self):
        with tempfile.TemporaryDirectory() as d:
            snap, app, out = (os.path.join(d, x) for x in ("snap", "app", "out"))
            fx = os.path.join(d, "payload", "lib", "net12.0")  # lab-payload layout: CoreLib IL is in native/
            native = os.path.join(d, "payload", "native")
            cg = os.path.join(snap, "crossgen2_inbuild", "wasm", "Release")
            for x in (cg, os.path.join(snap, "fx"), app, fx, native):
                os.makedirs(x)
            exe = pathlib.Path(cg, "crossgen2")
            exe.write_text("#!/bin/sh\nexit 0\n")
            exe.chmod(0o755)
            for f in ("corerun.js", "corerun.wasm"):
                pathlib.Path(snap, f).write_text("")
            pathlib.Path(snap, "fx", "System.Linq.dll").write_text("snapshot IL")
            pathlib.Path(fx, "System.Linq.dll").write_text("lab payload IL")
            pathlib.Path(native, "System.Private.CoreLib.dll").write_text("lab CoreLib IL")
            pathlib.Path(snap, "fx", "System.Private.CoreLib.dll").write_text("snapshot CoreLib IL")
            pathlib.Path(app, "bench.dll").write_text("app")
            base = [sys.executable, os.path.join(SCRIPTS, "r2r-compile.py"), "--snapshot", snap, "--app", app,
                    "--compile", "bench.dll"]
            p = subprocess.run(base + ["--out", out, "--fx", fx], capture_output=True, encoding="utf-8")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(pathlib.Path(out, "System.Linq.dll").read_text(), "lab payload IL")
            self.assertEqual(pathlib.Path(out, "System.Private.CoreLib.dll").read_text(), "lab CoreLib IL")
            p = subprocess.run(base + ["--out", out + "2"], capture_output=True, encoding="utf-8")
            self.assertEqual(pathlib.Path(out + "2", "System.Linq.dll").read_text(), "snapshot IL")
            p = subprocess.run(base + ["--out", out + "3", "--fx", os.path.join(d, "nope")], capture_output=True,
                               encoding="utf-8")
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("no framework IL", p.stderr)
            os.remove(os.path.join(native, "System.Private.CoreLib.dll"))
            p = subprocess.run(base + ["--out", out + "4", "--fx", fx], capture_output=True, encoding="utf-8")
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("no System.Private.CoreLib.dll", p.stderr)
            self.assertIn("--corelib", p.stderr)
            pathlib.Path(native, "System.Private.CoreLib.dll").write_text("lab CoreLib IL")
            for f in ("corerun.js", "corerun.wasm"):  # a codegen-only snapshot
                os.remove(os.path.join(snap, f))
            p = subprocess.run(base + ["--out", out + "5", "--fx", fx], capture_output=True, encoding="utf-8")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("codegen-only snapshot", p.stderr)

    def test_run_corerun_command(self):
        cr = load("runcr", "run-corerun.py")
        cmd = cr.build_cmd("node", "runs", "bench.dll", ["3", "50ms"], "--no-liftoff")
        self.assertEqual(cmd[:4], ["node", "--experimental-wasm-exnref", "--stack-size=8192", "--no-liftoff"])
        self.assertEqual(cmd[-2:], ["3", "50ms"])
        self.assertEqual(cmd[-3], os.path.join(os.path.abspath("runs"), "bench.dll"))


if __name__ == "__main__":
    unittest.main()
