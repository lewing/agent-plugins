"""Fixture tests for wasm-size-report.py and _wasm_size.py. Run: python3 -m unittest discover -s scripts/tests

The wasm modules are built here byte by byte. System.ComponentModel.TypeConverter.webcil is a real 4,032-byte
trimmed Webcil image (MIT, .NET 12 browser-wasm runtime pack) taken from a published app's components bundle.
"""
import importlib.util
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
SCRIPT = os.path.join(SCRIPTS, "wasm-size-report.py")
WEBCIL = os.path.join(HERE, "fixtures", "System.ComponentModel.TypeConverter.webcil")
sys.path.insert(0, SCRIPTS)
import _wasm_size as ws  # noqa: E402


def leb(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def vec(items):
    return leb(len(items)) + b"".join(items)


def name(s):
    s = s.encode()
    return leb(len(s)) + s


def sec(sid, payload):
    return bytes([sid]) + leb(len(payload)) + payload


def module(bodies, names=None, imports=1, data=None):
    """bodies: instruction byte counts; one imported function shifts the defined indices by one."""
    out = b"\0asm\x01\0\0\0" + sec(1, vec([b"\x60\x00\x00"]))
    if imports:
        out += sec(2, vec([name("env") + name("f{}".format(k)) + b"\x00\x00" for k in range(imports)]))
    out += sec(3, vec([b"\x00"] * len(bodies)))
    code = []
    for n in bodies:
        body = b"\x00" + b"\x01" * n + b"\x0b"
        code.append(leb(len(body)) + body)
    out += sec(10, vec(code))
    if data is not None:
        # i32.const 11: the offset's LEB byte is 0x0b, the end opcode, which a naive scan stops at
        out += sec(11, vec([b"\x00\x41\x0b\x0b" + leb(len(data)) + data]))
    if names:
        sub = vec([leb(i) + name(n) for i, n in sorted(names.items())])
        out += sec(0, name("name") + b"\x01" + leb(len(sub)) + sub)
    return out


def bundle(images):
    """A WbIB blob: header, entries, names, images."""
    count = len(images)
    hsize = 20 + 16 * count
    names = b"".join(n.encode() for n, _ in images)
    entries, noff, ioff, blobs = [], 0, hsize + len(names), b""
    for n, img in images:
        entries.append(struct.pack("<4I", noff, len(n.encode()), ioff + len(blobs), len(img)))
        noff += len(n.encode())
        blobs += img
    return struct.pack("<5I", 0x42496257, 1, count, hsize, len(names)) + b"".join(entries) + names + blobs


def write(d, rel, data):
    p = os.path.join(d, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)


def publish(root, extra_native_fn=0, il_dup=1, r2r_names=None):
    fw = os.path.join(root, "wwwroot", "_framework")
    with open(WEBCIL, "rb") as f:
        img = f.read()
    native = module([40, 10, 200 + extra_native_fn, 5])
    write(fw, "dotnet.native.abcdefghij.wasm", native)
    write(fw, "dotnet.native.js.symbols",
          b"0:env_import\n1:icu_74::Collator::compare(int)\n2:GlobalizationNative_GetLocales\n"
          b"3:MethodTable::GetParent()\n4:mystery_function\n")
    write(fw, "App.components.abcdefghij.wasm",
          module([1], imports=0, data=bundle([("System.ComponentModel.TypeConverter.dll", img)] * il_dup)))
    names = r2r_names or {0: "S_P_CoreLib_System_String__Concat", 1: "System_Text_Json_Foo<int>__Bar",
                          2: "S_P_CoreLib_System_Collections_Generic_List<__Canon>__Add",
                          3: "WasmImportThunk_ii", 4: "System_Text_Json_Foo__Baz_funclet_0"}
    write(fw, "App.r2r.abcdefghij.wasm", module([30, 20, 10, 5, 3], names=names, imports=0))
    write(fw, "icudt_EFIGS.abcdefghij.dat", b"E" * 300)
    write(fw, "icudt_CJK.abcdefghij.dat", b"C" * 500)
    write(fw, "dotnet.js", b"console.log('x');" * 10)
    write(fw, "dotnet.js.br", b"x" * 7)
    write(fw, "blazor.webassembly.js.map", b"{}" * 50)
    write(root, "web.config", b"<configuration/>")
    write(root, "dotnet.js", b"// a WASI-style top-level file that isn't the browser runtime")
    return fw


def run(*args):
    return subprocess.run([sys.executable, SCRIPT] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, encoding="utf-8")


class Parsers(unittest.TestCase):
    def test_module_names_imports_and_const_expr_with_end_byte(self):
        m = ws.Module(module([3, 4], names={1: "a", 2: "b"}, data=b"hello"))
        self.assertEqual(m.func_imports, 1)
        self.assertEqual([(i, n) for i, n, _, _, _ in m.functions()], [(1, "a"), (2, "b")])
        self.assertEqual([s for _, _, s, _, _ in m.functions()], [1 + 1 + 3 + 1, 1 + 1 + 4 + 1])  # size LEB, locals, body, end
        s, e = m.segments[0]
        self.assertEqual(m.data[s:e], b"hello")
        self.assertEqual(sum(m.section_sizes().values()) + 8, len(m.data))

    def test_webcil_bundle_and_metadata_walk(self):
        with open(WEBCIL, "rb") as f:
            img = f.read()
        base, ents = ws.webcil_bundle(b"pad" + bundle([("A.dll", img), ("B.dll", img)]))
        self.assertEqual(base, 3)
        self.assertEqual([(n, s) for n, _, s in ents], [("A.dll", 4032), ("B.dll", 4032)])
        r = ws.il_types(img)
        self.assertEqual((r["assembly"], r["image"], r["metadata"], r["resources"]),
                         ("System.ComponentModel.TypeConverter", 4032, 2380, 0))
        self.assertEqual(sorted(r["types"]), [("", "<Module>", 0, 0), ("System.ComponentModel", "TypeConverter", 1, 8),
                                              ("System.Drawing", "ColorConverter", 1, 8)])
        self.assertEqual(ws.webcil_bundle(b"no bundle here"), (None, []))

    def test_r2r_and_native_rules(self):
        pre = ws.r2r_prefixes(["System.Text.Json", "System.Private.Uri", "App"])
        self.assertEqual(ws.r2r_classify("S_P_Uri_System_Uri__ctor", pre), ("method", "System.Private.Uri"))
        self.assertEqual(ws.r2r_classify("System_Text_Json_X<int>__Y", pre), ("generic:exact", "System.Text.Json"))
        self.assertEqual(ws.r2r_classify("S_P_CoreLib_L<__Canon>__Add", pre),
                         ("generic:shared(__Canon)", "System.Private.CoreLib"))
        self.assertEqual(ws.r2r_classify("WasmDelayLoadHelper_x", pre), ("thunk/stub", "(runtime stubs)"))
        self.assertEqual(ws.r2r_classify("Int32__Parse", pre), ("method", "System.Private.CoreLib"))
        rules = ws.compile_rules(ws.NATIVE_GROUPS)
        self.assertEqual(ws.classify("double icu::number::Foo<char>::bar(int)", rules), "ICU")
        self.assertEqual(ws.classify("(anonymous namespace)::CreateInteropILStub(ILStubState*)", rules),
                         "stubs/marshalling/interop")
        self.assertEqual(ws.classify("mono_class_init", rules), "mono runtime")
        self.assertEqual(ws.classify("whatever", rules), "runtime: other")
        self.assertEqual(ws.logical_name("sub/dotnet.native.54xz8f4tm4.wasm"), "sub/dotnet.native.wasm")

    def test_brotli_window_matches_the_cli_with_a_file(self):
        self.assertEqual([ws.brotli_lgwin(n) for n in (0, 1008, 1009, 2000, 1 << 30)], [10, 10, 11, 11, 24])


class Report(unittest.TestCase):
    def test_single_publish_categories_attribution_and_html(self):
        with tempfile.TemporaryDirectory() as d:
            publish(os.path.join(d, "pub"))
            p = run("app/a=" + os.path.join(d, "pub"), "--out", os.path.join(d, "r"), "--no-brotli")
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(os.path.join(d, "r.json"), encoding="utf-8") as f:
                rep = json.load(f)["reports"][0]
            self.assertTrue(rep["path"].endswith("_framework"))  # not the publish root's own dotnet.js
            cats = {a["file"]: (a["category"], a["loads"]) for a in rep["assets"]}
            self.assertEqual(cats["icudt_CJK.abcdefghij.dat"], ("icu", False))
            self.assertEqual(cats["icudt_EFIGS.abcdefghij.dat"], ("icu", True))
            self.assertEqual(cats["blazor.webassembly.js.map"], ("other", False))
            self.assertEqual(cats["App.components.abcdefghij.wasm"], ("il", True))
            self.assertEqual(cats["App.r2r.abcdefghij.wasm"], ("r2r", True))
            js = [a for a in rep["assets"] if a["file"] == "dotnet.js"][0]
            self.assertEqual((js["br"], js["br_shipped"]), (None, 7))  # computed skipped; shipped recorded
            groups = {g: (c, b) for g, c, b in rep["native"]["groups"]}
            self.assertEqual(set(groups), {"ICU", "System.Globalization.Native (ICU shim)", "type system/loader",
                                           "runtime: other"})
            self.assertTrue(rep["native"]["names"].endswith("dotnet.native.js.symbols"))
            r2r = rep["r2r"][0]
            self.assertEqual({k: c for k, c, _ in r2r["by_kind"]},
                             {"method": 1, "generic:exact": 1, "generic:shared(__Canon)": 1, "thunk/stub": 1,
                              "funclet": 1})
            self.assertEqual({a for a, _, _, _ in r2r["by_assembly"]},
                             {"System.Private.CoreLib", "(other)", "(runtime stubs)"})  # no System.Text.Json IL
            self.assertEqual(rep["il"]["assemblies"][0]["assembly"], "System.ComponentModel.TypeConverter")
            with open(os.path.join(d, "r.html"), encoding="utf-8") as f:
                page = f.read()
            self.assertNotRegex(page, r"<script[^>]*src=|<link[^>]*stylesheet|@import|url\(https?:")
            self.assertIn("<svg", page)
            self.assertIn("prefers-color-scheme: dark", page)
            with open(os.path.join(d, "r.md"), encoding="utf-8") as f:
                md = f.read()
            self.assertIn("| ICU |", md)
            self.assertIn("Brotli: computed -q 11 (n/a)", md)

    def test_diff_from_json_and_matrix(self):
        with tempfile.TemporaryDirectory() as d:
            publish(os.path.join(d, "a"))
            publish(os.path.join(d, "b"), extra_native_fn=50, il_dup=2)
            self.assertEqual(run("app/v1=" + os.path.join(d, "a"), "--out", os.path.join(d, "a"),
                                 "--no-brotli").returncode, 0)
            p = run("v1=" + os.path.join(d, "a.json"), "v2=" + os.path.join(d, "b"), "--out", os.path.join(d, "d"),
                    "--no-brotli")
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(os.path.join(d, "d.json"), encoding="utf-8") as f:
                dj = json.load(f)
            diff = dj["diffs"][0]
            self.assertEqual((diff["base"], diff["new"]), ("v1", "v2"))
            self.assertEqual(diff["categories"]["loaded"]["native"]["raw"][1] -
                             diff["categories"]["loaded"]["native"]["raw"][0], 50)
            self.assertEqual(diff["native"], [["MethodTable::GetParent()", 204, 254]])
            self.assertEqual(diff["native_groups"], [["type system/loader", 204, 254]])
            self.assertEqual(diff["il"], [])  # same assembly name twice: the larger image wins either way
            self.assertEqual([a["name"] for a in diff["assets"]][:2],
                             ["App.components.wasm", "dotnet.native.wasm"])
            p = run("x/v1=" + os.path.join(d, "a"), "x/v2=" + os.path.join(d, "b"), "y/v1=" + os.path.join(d, "a"),
                    "--out", os.path.join(d, "m"), "--no-brotli", "--base-variant", "v1")
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(os.path.join(d, "m.md"), encoding="utf-8") as f:
                md = f.read()
            self.assertIn("| App | v1 | v2 |", md)
            self.assertIn("| y | 0 |  |", md)
            self.assertNotEqual(run("x/v1=" + os.path.join(d, "a"), "x/v2=" + os.path.join(d, "b"), "y/v=" +
                                    os.path.join(d, "a"), "--out", os.path.join(d, "m"), "--no-brotli",
                                    "--base-variant", "nope").returncode, 0)

    @unittest.skipUnless(ws.brotli_backend(), "no brotli module or CLI")
    def test_brotli_computed(self):
        with tempfile.TemporaryDirectory() as d:
            publish(os.path.join(d, "pub"))
            self.assertEqual(run(os.path.join(d, "pub"), "--out", os.path.join(d, "r")).returncode, 0)
            with open(os.path.join(d, "r.json"), encoding="utf-8") as f:
                assets = json.load(f)["reports"][0]["assets"]
            self.assertTrue(all(isinstance(a["br"], int) and a["br"] > 0 for a in assets))


if __name__ == "__main__":
    unittest.main()
