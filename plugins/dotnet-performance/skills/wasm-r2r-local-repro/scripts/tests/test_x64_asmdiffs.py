"""Fixture tests for the wasm-level -> x64 asmdiff scripts (wasm-stub-module.py, dasm-changed-methods.py,
x64-asmdiffs.py). Run: python3 -m unittest discover -s scripts/tests

Fixtures: jitdisasm-{base,diff}.dasm are crossgen2 JitStdOutFile dumps of EightQueens .ctor/.cctor from
the 0670977a wasm JIT; the base .ctor is from the #137465-reverted JIT (it still has the virtual-IP
store), the .cctor is identical on both sides apart from symbol handles and relocs.
"""
import importlib.util
import os
import sys
import unittest

SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(SCRIPTS, "tests", "fixtures")


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


stub = load("wasm_stub_module", "wasm-stub-module.py")
dasm = load("dasm_changed_methods", "dasm-changed-methods.py")
x64 = load("x64_asmdiffs", "x64-asmdiffs.py")

# Shape of `wasm-tools print` output for an R2R module.
WAT = """(module
  (type (;0;) (func (param i32 i32)))
  (type (;1;) (func (param i32 i32 i32) (result i32)))
  (import "webcil" "__stack_pointer" (global (;0;) (mut i32)))
  (func $l_Ns_C___ctor (;0;) (type 0) (param i32 i32)
    local.get 0
    i32.const 1
    i32.store offset=4 align=1
  )
  (func $"l_Ns_C__Get<Char>" (;1;) (type 1) (param i32 i32 i32) (result i32)
    (local i32 i32)
    local.get 1
    i32.const 4325504
    call_indirect (type 1)
  )
  (func $l_Ns_C__Empty (;2;) (type 0) (param i32 i32))
  (export "table" (table 0))
)
"""


class StubModule(unittest.TestCase):
    def test_keeps_selected_bodies_and_signatures(self):
        text, kept = stub.stub_wat(WAT, lambda n: n.endswith("<Char>"))
        self.assertEqual(list(kept), ["l_Ns_C__Get<Char>"])
        self.assertEqual(kept["l_Ns_C__Get<Char>"], ["local.get 1", "i32.const 4325504", "call_indirect (type 1)"])
        # unselected body replaced, signature line kept, other sections untouched
        self.assertIn("  (func $l_Ns_C___ctor (;0;) (type 0) (param i32 i32)\n    unreachable\n  )", text)
        self.assertNotIn("i32.store offset=4", text)
        self.assertIn('(export "table" (table 0))', text)
        self.assertIn("(func $l_Ns_C__Empty (;2;) (type 0) (param i32 i32))", text)

    def test_wasm_changes_ignore_indices_and_relocated_constants(self):
        base = x64.wasm_funcs(WAT)
        diff = x64.wasm_funcs(WAT.replace("i32.const 1\n", "").replace("4325504", "4325999")
                              .replace("(type 1)\n  )", "(type 7)\n  )"))
        self.assertEqual(x64.changed_funcs(base, diff), ["l_Ns_C___ctor"])


class DasmChangedMethods(unittest.TestCase):
    def test_finds_changed_methods_after_normalization(self):
        b = dasm.load(os.path.join(FIX, "jitdisasm-base.dasm"))
        d = dasm.load(os.path.join(FIX, "jitdisasm-diff.dasm"))
        ctor, cctor = "Benchstone.BenchI.EightQueens:.ctor():this", "Benchstone.BenchI.EightQueens:.cctor()"
        self.assertEqual(sorted(b), sorted([ctor, cctor]))
        self.assertEqual((b[ctor][0], d[ctor][0]), (21, 14))
        self.assertNotEqual(b[ctor][1], d[ctor][1])
        self.assertEqual(b[cctor][1], d[cctor][1])  # handles/relocs normalized away
        self.assertIn("i32.store 0 4", b[ctor][1])
        self.assertFalse(any(";;" in l or l.startswith("IN") for l in b[cctor][1]))

    def test_ops_report_shows_load_delta(self):
        # dotnet/runtime#137473 (enregister wasm GC locals): LinkedList<int>.Find stops reloading from the frame
        b = dasm.load(os.path.join(FIX, "linkedlist-find-no137473.dasm"))
        d = dasm.load(os.path.join(FIX, "linkedlist-find-base.dasm"))
        [m] = b
        lines = dasm.ops_report([(m, b[m][0], d[m][0])], b, d)
        self.assertIn("LinkedList`1[int]:Find", lines[0])
        self.assertIn("bytes 197->173", lines[0])
        self.assertIn("i32.load 15->7", lines[0])

    def test_method_regex_matches_r2r_names(self):
        import re
        cases = [
            ("Benchstone.BenchI.EightQueens:.ctor():this", "l", "l_Benchstone_BenchI_EightQueens___ctor"),
            ("System.Buffers.SearchValues:TryGetSingleRange[ushort](System.ReadOnlySpan`1[ushort],byref,byref):bool",
             "S_P_CoreLib", "S_P_CoreLib_System_Buffers_SearchValues__TryGetSingleRange<Char>"),
            ("System.Buffers.Text.Base64:DecodeFromChars(System.ReadOnlySpan`1[ushort]):ubyte[]", None,
             "S_P_CoreLib_System_Buffers_Text_Base64__DecodeFromChars_1"),
        ]
        for method, prefix, name in cases:
            self.assertRegex(name, re.compile(dasm.method_regex(method, prefix)), method)
        self.assertNotRegex("l_Benchstone_BenchI_EightQueens__TryMe",
                            dasm.method_regex("Benchstone.BenchI.EightQueens:Try()", "l"))


class Summary(unittest.TestCase):
    @staticmethod
    def fn(insns, stack, body, loops=1):
        return {"code_bytes": insns * 4, "insns": insns, "mem_ops": 0, "stack_slots": stack, "push_pop": 0,
                "calls": 0, "branches": 0, "loops": loops, "body": body}

    def test_flags_wasm_saving_that_costs_a_spill(self):
        # EightQueens.TryMe under #136612: one wasm op fewer, TurboFan gains a spill-slot load
        wb = {"TryMe": ["a"] * 281, "Ctor": ["x", "y"]}
        wd = {"TryMe": ["a"] * 280, "Ctor": ["x"]}
        tf = ({("TryMe", "turbofan"): self.fn(332, 45, ["p", "q"]), ("Ctor", "turbofan"): self.fn(9, 0, ["s"])},
              {("TryMe", "turbofan"): self.fn(330, 46, ["p", "r"]), ("Ctor", "turbofan"): self.fn(9, 0, ["s"])})
        rows = {r["name"]: r for r in x64.summarize(["TryMe", "Ctor"], wb, wd, {"turbofan": tf})}
        self.assertEqual(rows["TryMe"]["wasm_delta"], -1)
        self.assertEqual(rows["TryMe"]["flags"], ["wasm-smaller-x64-not", "more-stack-traffic"])
        self.assertEqual(rows["Ctor"]["flags"], ["x64-identical"])
        md = x64.render_md({}, list(rows.values()), ["turbofan"], wb, wd, {"turbofan": tf}, top=5)
        self.assertIn("wasm-only (x64 identical in TurboFan): 1", md)
        self.assertIn("| TryMe | 281→280 (-1) |", md)
        self.assertIn("+r", md)
        self.assertNotIn("## Ctor", md)

    def test_loop_count_change_from_padding_is_alignment_not_shape(self):
        # HashAlgorithm.ComputeHash under #137465: the store goes, the loop header lands aligned, no nops
        base = ["movl [rdi+rax*1+0x4],0x1", "nop", "; ---- loop header", "addl rax,1", "jnz ADDR <+L>"]
        diff = ["addl rax,1", "jnz ADDR <+L>"]
        moved = ["movl [rdi+rax*1+0x4],0x1", "nop", "; ---- loop header", "addl rax,1", "jz ADDR <+L>"]
        for after, flag in ((diff, "loop-alignment"), (moved[2:], "loop-shape")):
            tf = ({("F", "turbofan"): self.fn(5, 0, base, loops=1)},
                  {("F", "turbofan"): self.fn(len(after), 0, after, loops=0 if flag == "loop-alignment" else 2)})
            [r] = x64.summarize(["F"], {"F": ["a"] * 3}, {"F": ["a"] * 2}, {"turbofan": tf})
            self.assertIn(flag, r["flags"])


if __name__ == "__main__":
    unittest.main()
