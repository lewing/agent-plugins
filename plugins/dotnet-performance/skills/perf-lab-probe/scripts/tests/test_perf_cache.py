"""Network-free tests for perf-cache.py: key schema, the local backend, and the azblob/oras backends with a fake
`az`/`oras` on PATH. Run: python3 -m unittest discover -s scripts/tests"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(SCRIPTS, "perf-cache.py")
SHA = "1f6f3c0681e5aaaabbbbccccddddeeeeffff0000"

_spec = importlib.util.spec_from_file_location("perf_cache", TOOL)
pc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pc)

# Fake `az storage blob` over a directory: list/download/upload with the flags perf-cache passes.
FAKE_AZ = textwrap.dedent("""
    import json, os, shutil, sys
    store, log = os.environ["FAKE_STORE"], os.environ["FAKE_LOG"]
    argv = sys.argv[1:]
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": argv, "secrets": [k for k in os.environ if k.startswith("AZURE_STORAGE_")]}) + "\\n")
    def opt(name):
        return argv[argv.index(name) + 1] if name in argv else None
    assert argv[:2] == ["storage", "blob"], argv
    c = os.path.join(store, opt("--container-name"))
    if argv[2] == "list":
        pre = opt("--prefix") or ""
        for d, _, fs in os.walk(c):
            for n in fs:
                rel = os.path.relpath(os.path.join(d, n), c).replace(os.sep, "/")
                if rel.startswith(pre) and not rel.endswith(".meta"):
                    print(rel)
    elif argv[2] == "download":
        shutil.copyfile(os.path.join(c, opt("--name")), opt("--file"))
    elif argv[2] == "upload":
        dest = os.path.join(c, opt("--name"))
        if os.path.exists(dest) and opt("--overwrite") != "true":
            sys.exit("ERROR: BlobAlreadyExists")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(opt("--file"), dest)
        i = argv.index("--metadata")
        with open(dest + ".meta", "w", encoding="utf-8") as f:
            json.dump([a for a in argv[i + 1:] if "=" in a and not a.startswith("-")], f)
    else:
        sys.exit("unexpected " + argv[2])
""")

# Fake `oras` over a directory: manifest fetch / push / pull / repo tags.
FAKE_ORAS = textwrap.dedent("""
    import json, os, shutil, sys
    store, log = os.environ["FAKE_STORE"], os.environ["FAKE_LOG"]
    argv = sys.argv[1:]
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\\n")
    def path(ref):
        repo, tag = ref.rsplit(":", 1)
        return os.path.join(store, *repo.split("/")), tag
    if argv[:2] == ["manifest", "fetch"]:
        repo, tag = path(argv[-1])
        sys.exit(0 if os.path.isdir(os.path.join(repo, tag)) else 1)
    if argv[0] == "push":
        repo, tag = path(argv[1])
        os.makedirs(os.path.join(repo, tag))
        name = argv[2].split(":", 1)[0]
        shutil.copyfile(name, os.path.join(repo, tag, name))
    elif argv[0] == "pull":
        repo, tag = path(argv[1])
        shutil.copytree(os.path.join(repo, tag), argv[argv.index("-o") + 1])
    elif argv[:2] == ["repo", "tags"]:
        repo = os.path.join(store, *argv[2].split("/"))
        for t in sorted(os.listdir(repo)) if os.path.isdir(repo) else []:
            print(t)
    else:
        sys.exit("unexpected " + " ".join(argv))
""")


def make_tool(bindir, name, source):
    """A fake executable on PATH: a shebang script on Unix, NAME.cmd + NAME.py on Windows."""
    os.makedirs(bindir, exist_ok=True)
    if os.name == "nt":
        with open(os.path.join(bindir, name + ".py"), "w", encoding="utf-8") as f:
            f.write(source)
        with open(os.path.join(bindir, name + ".cmd"), "w", encoding="utf-8") as f:
            f.write('@"{}" "%~dp0{}.py" %*\r\n'.format(sys.executable, name))
    else:
        p = os.path.join(bindir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write("#!" + sys.executable + "\n" + source)
        os.chmod(p, 0o755)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "cache")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("DOTNET_PERF_CACHE")}
        self.env.update(DOTNET_PERF_CACHE_DIR=self.root, FAKE_STORE=os.path.join(self.tmp, "store"),
                        FAKE_LOG=os.path.join(self.tmp, "log.jsonl"))
        src = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(src, "sub"))
        for rel, text in (("a-report-full.json", "{}"), ("sub/b.txt", "bee"), ("console.log", "log")):
            with open(os.path.join(src, *rel.split("/")), "w", encoding="utf-8") as f:
                f.write(text)
        self.src = src

    def cli(self, *args, ok=(0,)):
        p = subprocess.run([sys.executable, TOOL] + list(args), capture_output=True, encoding="utf-8",
                           errors="replace", env=self.env)
        self.assertIn(p.returncode, ok, p.stderr + p.stdout)
        return p

    def log(self):
        with open(self.env["FAKE_LOG"], encoding="utf-8") as f:
            return [json.loads(l) for l in f]

    def assert_entry(self, d):
        with open(os.path.join(d, "sub", "b.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "bee")
        self.assertTrue(os.path.isfile(os.path.join(d, "a-report-full.json")))


class Keys(unittest.TestCase):
    def test_schema(self):
        self.assertEqual(pc.wasmjit_key(SHA, "osx-arm64"), "wasmjit/{}-osx-arm64-base".format(SHA))
        self.assertEqual(pc.wasmjit_key(SHA.upper(), "osx-arm64", ["ABCDEF1234567"]),
                         "wasmjit/{}-osx-arm64-noabcdef1234".format(SHA))
        many = pc.wasmjit_key(SHA, "linux-x64", ["{:040x}".format(i) for i in range(1, 9)])
        self.assertLessEqual(len(many.split("/")[1]), 128)
        self.assertIn("-rv", many)
        self.assertEqual(pc.runtime_snapshot_key(SHA, "osx-arm64"), "runtime-snapshot/{}-browser-wasm-osx-arm64".format(SHA))
        self.assertEqual(pc.d8_key("15.6.75", "linux64", "rel"), "d8/15.6.75-linux64-rel")
        self.assertEqual(pc.labpayload_key("20261113.5", "BrowserWasmCoreCLR"), "labpayload/20261113.5-browserwasmcoreclr")
        self.assertEqual(pc.bdn_key("wasm linux CompilationMode=wasm,RunKind=micro", "20261113.5", "wasm.x64.micro.net12.0.Partition12"),
                         "bdn/wasm-linux-compilationmode-wasm-runkind-micro/20261113.5/wasm.x64.micro.net12.0.Partition12")
        self.assertEqual(pc.bdn_job_key("ABC-123"), "bdn-job/abc-123")
        self.assertEqual(pc.kusto_key(83228, "Series wasm"), "kusto/83228/series-wasm")
        self.assertLessEqual(len(pc.slug("x" * 300)), 100)

    def test_normalize(self):
        self.assertEqual(pc.normalize_key("wasmjit:abc-osx-arm64-base"), "wasmjit/abc-osx-arm64-base")
        self.assertEqual(pc.normalize_key("/bdn/l/b/w/"), "bdn/l/b/w")
        for bad in ("wasmjit", "Wasmjit/x", "bdn/../x", "bdn/a b", "d8/.hidden", "bdn/a/" + "x" * 129):
            with self.assertRaises(pc.CacheError, msg=bad):
                pc.normalize_key(bad)
        with self.assertRaises(pc.CacheError):
            pc.wasmjit_key("not-a-sha", "osx-arm64")

    def test_key_cli(self):
        p = subprocess.run([sys.executable, TOOL, "key", "d8", "--version", "15.6.75", "--os", "mac-arm64"],
                           capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(p.stdout.strip(), "d8/15.6.75-mac-arm64-rel")


class LocalBackend(Base):
    def test_put_get_has_ls(self):
        self.cli("has", "d8/1-linux64-rel", ok=(3,))
        p = self.cli("get", "d8:1-linux64-rel", ok=(3,))
        self.assertIn("not cached", p.stderr)
        d = self.cli("put", "d8/1-linux64-rel", self.src, "--meta", "source=test").stdout.strip()
        self.assertTrue(d.startswith(os.path.abspath(self.root)))
        self.assert_entry(d)
        with open(os.path.join(d, ".perf-cache.json"), encoding="utf-8") as f:
            man = json.load(f)
        self.assertEqual(man["meta"], {"source": "test"})
        self.assertEqual(man["files"]["sub/b.txt"]["size"], 3)
        self.cli("has", "d8:1-linux64-rel")
        self.assertEqual(self.cli("get", "d8/1-linux64-rel").stdout.strip(), d)
        dest = os.path.join(self.tmp, "dest")
        self.assertEqual(self.cli("get", "d8/1-linux64-rel", "--dest", dest).stdout.strip(), os.path.abspath(dest))
        self.assert_entry(dest)
        self.assertFalse(os.path.exists(os.path.join(dest, ".perf-cache.json")))
        # files by name; an existing key is skipped unless --force
        f = os.path.join(self.src, "console.log")
        self.cli("put", "wasmjit/{}-osx-arm64-base".format(SHA), f)
        self.assertIn("already cached", self.cli("put", "d8/1-linux64-rel", f).stderr)
        self.assert_entry(d)
        self.cli("put", "d8/1-linux64-rel", f, "--force")
        self.assertEqual(sorted(os.listdir(d)), [".perf-cache.json", "console.log"])
        self.assertEqual(self.cli("ls").stdout.split(), ["d8/1-linux64-rel", "wasmjit/{}-osx-arm64-base".format(SHA)])
        self.assertEqual(self.cli("ls", "wasmjit/").stdout.split(), ["wasmjit/{}-osx-arm64-base".format(SHA)])
        self.assertEqual(os.listdir(os.path.join(self.root, ".tmp")), [])

    def test_backend_spec_and_errors(self):
        other = os.path.join(self.tmp, "other")
        self.cli("--backend", "local:" + other, "put", "kusto/1/x", self.src)
        self.assertTrue(os.path.isdir(os.path.join(other, "kusto", "1", "x")))
        self.env["DOTNET_PERF_CACHE"] = "local:" + other
        self.cli("has", "kusto/1/x")
        self.assertIn("unknown backend", self.cli("--backend", "s3:x", "has", "a/b", ok=(1,)).stderr)
        self.assertIn("no such file", self.cli("put", "a/b", os.path.join(self.tmp, "nope"), ok=(1,)).stderr)


class AzBlobBackend(Base):
    def setUp(self):
        Base.setUp(self)
        make_tool(os.path.join(self.tmp, "bin"), "az", FAKE_AZ)
        self.env["PATH"] = os.path.join(self.tmp, "bin") + os.pathsep + self.env.get("PATH", "")
        self.env["DOTNET_PERF_CACHE"] = "azblob:perfacct"
        self.env["AZURE_STORAGE_KEY"] = "must-not-reach-az"

    def roundtrip(self, ext):
        key = "wasmjit/{}-osx-arm64-base".format(SHA)
        self.cli("has", key, ok=(3,))
        self.cli("put", key, self.src)
        blob = os.path.join(self.env["FAKE_STORE"], "artifacts", "cache", "wasmjit", "{}-osx-arm64-base{}".format(SHA, ext))
        self.assertTrue(os.path.isfile(blob), os.listdir(os.path.dirname(blob)))
        with open(blob + ".meta", encoding="utf-8") as f:
            self.assertTrue(any(m.startswith("sha256=") for m in json.load(f)))
        self.cli("has", key)
        self.assertIn("already cached", self.cli("put", key, self.src).stderr)
        # a fresh machine: no local copy, so get downloads and unpacks into the local cache
        shutil.rmtree(self.root)
        d = self.cli("get", key).stdout.strip()
        self.assertTrue(d.startswith(os.path.abspath(self.root)))
        self.assert_entry(d)
        n = len(self.log())
        self.assertEqual(self.cli("get", key).stdout.strip(), d)
        self.assertEqual(len(self.log()), n)  # served locally
        for call in self.log():
            self.assertEqual(call["argv"][-5:], ["--auth-mode", "login", "--account-name", "perfacct", "--only-show-errors"])
            self.assertEqual(call["secrets"], [])
        # BDN keys go to their own container, without the cache/ prefix
        self.cli("put", "bdn/lane/20261113.5/wasm.x64.micro.net12.0.Partition0", self.src)
        self.assertTrue(os.path.isfile(os.path.join(self.env["FAKE_STORE"], "bdn-reports", "bdn", "lane", "20261113.5",
                                                    "wasm.x64.micro.net12.0.Partition0" + ext)))
        self.assertEqual(self.cli("ls", "bdn/").stdout.split(), ["bdn/lane/20261113.5/wasm.x64.micro.net12.0.Partition0"])
        # keep: copied to keep/, which then wins
        self.assertEqual(self.cli("keep", key).stdout.strip(), "keep/" + key + ext)
        self.assertEqual(self.cli("ls", "wasmjit").stdout.split(), [key])
        shutil.rmtree(self.root)
        self.assert_entry(self.cli("get", key).stdout.strip())
        self.assertIn("keep/", [c for c in self.log() if c["argv"][2] == "download"][-1]["argv"][6])

    def test_gzip(self):
        self.env["DOTNET_PERF_CACHE_COMPRESS"] = "gzip"
        self.roundtrip(".tar.gz")

    @unittest.skipUnless(shutil.which("zstd"), "zstd not installed")
    def test_zstd(self):
        self.env["DOTNET_PERF_CACHE_COMPRESS"] = "zstd"
        self.roundtrip(".tar.zst")

    def test_unsafe_archive_is_refused(self):
        import tarfile
        bad = os.path.join(self.tmp, "entry.tar.gz")
        with tarfile.open(bad, "w:gz") as t:
            t.add(os.path.join(self.src, "console.log"), arcname="../escape.log")
        with self.assertRaises(pc.CacheError):
            pc.unpack(bad, os.path.join(self.tmp, "out"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "escape.log")))


class OrasBackend(Base):
    def setUp(self):
        Base.setUp(self)
        self.env["DOTNET_PERF_CACHE"] = "oras:ghcr.example/org/dotnet-perf"
        self.env["DOTNET_PERF_CACHE_COMPRESS"] = "gzip"

    def test_roundtrip(self):
        make_tool(os.path.join(self.tmp, "bin"), "oras", FAKE_ORAS)
        self.env["PATH"] = os.path.join(self.tmp, "bin") + os.pathsep + self.env.get("PATH", "")
        key = "d8/15.6.75-linux64-rel"
        self.cli("has", key, ok=(3,))
        self.cli("put", key, self.src)
        push = [c for c in self.log() if c["argv"][0] == "push"][0]["argv"]
        self.assertEqual(push[1], "ghcr.example/org/dotnet-perf/d8:15.6.75-linux64-rel")
        self.assertTrue(push[2].startswith("entry.tar.gz:application/vnd.dotnet.perf-cache.entry.v1+gzip"))
        self.cli("has", key)
        shutil.rmtree(self.root)
        self.assert_entry(self.cli("get", key).stdout.strip())
        self.assertEqual(self.cli("ls", "d8/15.").stdout.split(), [key])
        self.assertIn("lowercase", self.cli("put", "bdn/Lane/b/w", self.src, ok=(1,)).stderr)

    def test_missing_oras_is_explained(self):
        empty = os.path.join(self.tmp, "empty")
        os.makedirs(empty)
        self.env["PATH"] = empty
        p = self.cli("has", "d8/1-linux64-rel", ok=(1,))
        self.assertIn("oras not found on PATH", p.stderr)
        self.assertIn("optional", p.stderr)


if __name__ == "__main__":
    unittest.main()
