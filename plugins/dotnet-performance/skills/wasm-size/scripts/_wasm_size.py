"""Parsers for wasm-size-report.py: wasm sections and names, the WbIB Webcil bundle, Webcil/ECMA-335 metadata
(IL bytes per namespace), emscripten .symbols files, and the name rules that group native and R2R functions.

Python 3.7+, stdlib only.
"""
import gzip
import hashlib
import os
import re
import shutil
import struct
import subprocess

try:  # optional, faster than the CLI
    import brotli as _brotli  # type: ignore
except ImportError:  # pragma: no cover - depends on the machine
    _brotli = None

SECTION_NAMES = {0: "custom", 1: "type", 2: "import", 3: "function", 4: "table", 5: "memory", 6: "global",
                 7: "export", 8: "start", 9: "element", 10: "code", 11: "data", 12: "datacount", 13: "tag"}


def uleb(b, p):
    r = s = 0
    while True:
        x = b[p]
        p += 1
        r |= (x & 0x7F) << s
        s += 7
        if x < 0x80:
            return r, p


def _name(b, p):
    n, p = uleb(b, p)
    return b[p:p + n].decode("utf-8", "replace"), p + n


def skip_const_expr(b, q):
    """Index after a constant expression's end opcode (i32/i64/f32/f64.const, global.get, ref.func, ref.null,
    and the extended-const arithmetic ops)."""
    while True:
        op = b[q]
        q += 1
        if op == 0x0B:
            return q
        if op in (0x41, 0x42, 0x23, 0xD2):  # LEB immediate
            while b[q] & 0x80:
                q += 1
            q += 1
        elif op == 0x43:
            q += 4
        elif op == 0x44:
            q += 8
        elif op == 0xD0:
            q += 1


class Module(object):
    """A parsed wasm module: sections [(label, start, end)], function bodies [(start, end)] in code-section order,
    imported function count, function names {index: name} from the name section, and data segments [(start, end)]."""

    def __init__(self, data):
        if data[:4] != b"\0asm":
            raise ValueError("not a wasm module")
        self.data = data
        self.sections, self.bodies, self.names, self.segments = [], [], {}, []
        self.func_imports = 0
        p = 8
        while p < len(data):
            sid = data[p]
            sz, q = uleb(data, p + 1)
            end = q + sz
            label = SECTION_NAMES.get(sid, "id{}".format(sid))
            if sid == 0:
                cname, c = _name(data, q)
                label = "custom:" + cname
                if cname == "name":
                    self._names(c, end)
            elif sid == 2:
                self._imports(q)
            elif sid == 10:
                cnt, c = uleb(data, q)
                for _ in range(cnt):
                    bs, c2 = uleb(data, c)
                    self.bodies.append((c, c2 + bs))  # includes the size prefix, as the code section does
                    c = c2 + bs
            elif sid == 11:
                self._data(q)
            self.sections.append((label, p, end))
            p = end

    def _imports(self, q):
        cnt, q = uleb(self.data, q)
        for _ in range(cnt):
            _, q = _name(self.data, q)
            _, q = _name(self.data, q)
            kind = self.data[q]
            q += 1
            if kind == 0:
                self.func_imports += 1
                _, q = uleb(self.data, q)
            elif kind in (1, 2):  # table (reftype + limits) or memory (limits)
                if kind == 1:
                    q += 1
                flags, q = uleb(self.data, q)
                _, q = uleb(self.data, q)
                if flags & 1:
                    _, q = uleb(self.data, q)
            elif kind == 3:  # global
                q += 2
            elif kind == 4:  # tag
                q += 1
                _, q = uleb(self.data, q)

    def _names(self, q, end):
        while q < end:
            k = self.data[q]
            ssz, q2 = uleb(self.data, q + 1)
            if k == 1:
                c, r = uleb(self.data, q2)
                for _ in range(c):
                    i, r = uleb(self.data, r)
                    s, r = _name(self.data, r)
                    self.names[i] = s
            q = q2 + ssz

    def _data(self, q):
        b = self.data
        cnt, q = uleb(b, q)
        for _ in range(cnt):
            flag, q = uleb(b, q)
            if flag == 2:
                _, q = uleb(b, q)
            if flag in (0, 2):
                q = skip_const_expr(b, q)
            n, q = uleb(b, q)
            self.segments.append((q, q + n))
            q += n

    def section_sizes(self):
        out = {}
        for label, s, e in self.sections:
            out[label] = out.get(label, 0) + (e - s)
        return out

    def functions(self, names=None):
        """[(index, name, size, start, end)] of the defined functions; names {index: name} default to the name
        section's. Indices count imported functions first, as in the name section and .symbols files."""
        names = self.names if names is None else names
        out = []
        for k, (s, e) in enumerate(self.bodies):
            i = self.func_imports + k
            out.append((i, names.get(i, ""), e - s, s, e))
        return out


def load_symbols(path):
    """{function index: name} from an emscripten .symbols file ("index:name" lines)."""
    names = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            idx, sep, name = line.rstrip("\n").partition(":")
            if sep and idx.strip().isdigit():
                names[int(idx)] = name.strip()
    return names


# --- compression -----------------------------------------------------------------------------------------------

def gzip_size(data):
    return len(gzip.compress(data, 9))


def brotli_backend():
    if _brotli is not None:
        return "brotli module"
    return "brotli CLI" if shutil.which("brotli") else None


def brotli_lgwin(size):
    """The window `brotli FILE` picks for an input of this size (the CLI shrinks it to fit a known size; from
    stdin it would use 24, which comes out a byte or so different)."""
    w = 10
    while (1 << w) - 16 < size and w < 24:
        w += 1
    return w


def brotli_size(data):
    """`brotli -q 11 FILE` size, or None when neither the brotli module nor the brotli CLI is available."""
    w = brotli_lgwin(len(data))
    if _brotli is not None:
        return len(_brotli.compress(data, quality=11, lgwin=w))
    exe = shutil.which("brotli")
    if not exe:
        return None
    p = subprocess.run([exe, "-q", "11", "-w", str(w), "-c"], input=data, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE)
    return len(p.stdout) if p.returncode == 0 else None


def sha256(data):
    return hashlib.sha256(data).hexdigest()


# --- WbIB Webcil bundle ----------------------------------------------------------------------------------------

def webcil_bundle(data):
    """The Webcil images in a <App>.components.wasm bundle: a WbIB blob in a data segment (magic, version, count,
    header size, names length, then count x (name offset, name length, image offset, image size), the names, and
    the images). Returns (base, [(name, offset, size)]) with offsets relative to base, or (None, [])."""
    i = data.find(b"WbIB")
    if i < 0 or i + 20 > len(data):
        return None, []
    _, ver, count, hsize, _ = struct.unpack_from("<5I", data, i)
    if ver != 1 or count > 100000 or hsize != 20 + 16 * count:
        return None, []
    out = []
    for k in range(count):
        no, nl, off, size = struct.unpack_from("<4I", data, i + 20 + 16 * k)
        name = data[i + hsize + no:i + hsize + no + nl].decode("utf-8", "replace")
        out.append((name, off, size))
    return i, out


# --- Webcil / PE + ECMA-335 metadata: IL body bytes per type ---------------------------------------------------

# table id -> columns: ints are fixed widths; 's'/'g'/'b' are heap indexes; ('i', table) a simple index;
# ('c', name) a coded index (ECMA-335 II.22)
_TABLES = {
    0x00: [2, "s", "g", "g", "g"], 0x01: [("c", "ResolutionScope"), "s", "s"],
    0x02: [4, "s", "s", ("c", "TypeDefOrRef"), ("i", 0x04), ("i", 0x06)], 0x03: [("i", 0x04)], 0x04: [2, "s", "b"],
    0x05: [("i", 0x06)], 0x06: [4, 2, 2, "s", "b", ("i", 0x08)], 0x07: [("i", 0x08)], 0x08: [2, 2, "s"],
    0x09: [("i", 0x02), ("c", "TypeDefOrRef")], 0x0A: [("c", "MemberRefParent"), "s", "b"],
    0x0B: [2, ("c", "HasConstant"), "b"], 0x0C: [("c", "HasCustomAttribute"), ("c", "CustomAttributeType"), "b"],
    0x0D: [("c", "HasFieldMarshal"), "b"], 0x0E: [2, ("c", "HasDeclSecurity"), "b"], 0x0F: [2, 4, ("i", 0x02)],
    0x10: [4, ("i", 0x04)], 0x11: ["b"], 0x12: [("i", 0x02), ("i", 0x14)], 0x13: [("i", 0x14)],
    0x14: [2, "s", ("c", "TypeDefOrRef")], 0x15: [("i", 0x02), ("i", 0x17)], 0x16: [("i", 0x17)], 0x17: [2, "s", "b"],
    0x18: [2, ("i", 0x06), ("c", "HasSemantics")], 0x19: [("i", 0x02), ("c", "MethodDefOrRef"), ("c", "MethodDefOrRef")],
    0x1A: ["s"], 0x1B: ["b"], 0x1C: [2, ("c", "MemberForwarded"), "s", ("i", 0x1A)], 0x1D: [4, ("i", 0x04)],
    0x1E: [4, 4], 0x1F: [4], 0x20: [4, 2, 2, 2, 2, 4, "b", "s", "s"], 0x21: [4], 0x22: [4, 4, 4],
    0x23: [2, 2, 2, 2, 4, "b", "s", "s", "b"], 0x24: [4, ("i", 0x23)], 0x25: [4, 4, 4, ("i", 0x23)], 0x26: [4, "s", "b"],
    0x27: [4, 4, "s", "s", ("c", "Implementation")], 0x28: [4, 4, "s", ("c", "Implementation")],
    0x29: [("i", 0x02), ("i", 0x02)], 0x2A: [2, 2, ("c", "TypeOrMethodDef"), "s"], 0x2B: [("c", "MethodDefOrRef"), "b"],
    0x2C: [("i", 0x2A), ("c", "TypeDefOrRef")],
}
_CODED = {
    "TypeDefOrRef": (2, [0x02, 0x01, 0x1B]), "HasConstant": (2, [0x04, 0x08, 0x17]),
    "HasCustomAttribute": (5, [0x06, 0x04, 0x01, 0x02, 0x08, 0x09, 0x0A, 0x00, 0x0E, 0x17, 0x14, 0x11, 0x1A, 0x1B,
                               0x20, 0x23, 0x26, 0x27, 0x28, 0x2A, 0x2C, 0x2B]),
    "HasFieldMarshal": (1, [0x04, 0x08]), "HasDeclSecurity": (2, [0x02, 0x06, 0x20]),
    "MemberRefParent": (3, [0x02, 0x01, 0x1A, 0x06, 0x1B]), "HasSemantics": (1, [0x14, 0x17]),
    "MethodDefOrRef": (1, [0x06, 0x0A]), "MemberForwarded": (1, [0x04, 0x06]), "Implementation": (2, [0x26, 0x23, 0x27]),
    "CustomAttributeType": (3, [0x06, 0x0A]), "ResolutionScope": (2, [0x00, 0x1A, 0x23, 0x01]),
    "TypeOrMethodDef": (1, [0x02, 0x06]),
}


def _image_sections(img):
    """(rva -> file offset function, CLI header RVA) for a Webcil (WbIL) or PE image."""
    if img[:4] == b"WbIL":
        major, _, nsec, _, cli_rva = struct.unpack_from("<HHHHI", img, 4)
        first = 28 if major == 0 else 32  # Webcil v1 adds a 4-byte table base
        secs = []
        for k in range(nsec):
            vs, va, raw, ptr = struct.unpack_from("<4I", img, first + 16 * k)
            secs.append((va, vs, ptr, raw))
    elif img[:2] == b"MZ":
        pe = struct.unpack_from("<I", img, 0x3C)[0]
        nsec, = struct.unpack_from("<H", img, pe + 6)
        opt = struct.unpack_from("<H", img, pe + 20)[0]
        o = pe + 24
        magic = struct.unpack_from("<H", img, o)[0]
        cli_rva = struct.unpack_from("<I", img, o + (96 if magic == 0x10B else 112) + 14 * 8)[0]
        secs = []
        for k in range(nsec):
            vs, va, raw, ptr = struct.unpack_from("<4I", img, o + opt + 40 * k + 8)
            secs.append((va, vs, ptr, raw))
    else:
        raise ValueError("neither Webcil nor PE")

    def off(rva):
        for va, vs, ptr, raw in secs:
            if va <= rva < va + max(vs, raw):
                return rva - va + ptr
        raise ValueError("rva {:#x} outside the sections".format(rva))
    return off, cli_rva


def _method_body_size(img, p):
    h = img[p]
    if h & 3 == 2:
        return 1 + (h >> 2)
    flags, = struct.unpack_from("<H", img, p)
    size = (flags >> 12) * 4 + struct.unpack_from("<I", img, p + 4)[0]
    if flags & 0x8:  # more sections: EH clause tables
        while True:
            q = p + ((size + 3) & ~3)
            kind = img[q]
            n = (img[q + 1] | img[q + 2] << 8 | img[q + 3] << 16) if kind & 0x40 else img[q + 1]
            size = (q - p) + n
            if not kind & 0x80:
                break
    return size


def il_types(img):
    """Metadata walk of one assembly image (Webcil or PE). Returns {assembly, image, metadata, resources, types}:
    types is [(namespace, top-level type, methods, il_body_bytes)] with nested types folded into their top-level
    type. il_body_bytes counts method bodies (headers, IL, EH tables); metadata and resources are whole streams."""
    off, cli_rva = _image_sections(img)
    cli = off(cli_rva)
    md_rva, md_size = struct.unpack_from("<II", img, cli + 8)
    res_rva, res_size = struct.unpack_from("<II", img, cli + 24)
    md = off(md_rva)
    if img[md:md + 4] != b"BSJB":
        raise ValueError("no metadata root")
    vlen, = struct.unpack_from("<I", img, md + 12)
    p = md + 16 + vlen + 2
    nstreams, = struct.unpack_from("<H", img, p)
    p += 2
    streams = {}
    for _ in range(nstreams):
        so, ss = struct.unpack_from("<II", img, p)
        e = img.index(b"\0", p + 8)
        streams[img[p + 8:e].decode("ascii", "replace")] = (md + so, ss)
        p = (e + 4) & ~3
    tab = streams.get("#~") or streams.get("#-")
    strings = streams["#Strings"][0]
    t = tab[0]
    heaps = img[t + 6]
    valid, = struct.unpack_from("<Q", img, t + 8)
    p = t + 24
    rows = {}
    for k in range(64):
        if valid >> k & 1:
            rows[k] = struct.unpack_from("<I", img, p)[0]
            p += 4
    if heaps & 0x40:  # extra data after the row counts
        p += 4
    hs = {"s": 4 if heaps & 1 else 2, "g": 4 if heaps & 2 else 2, "b": 4 if heaps & 4 else 2}

    def col_size(c):
        if isinstance(c, int):
            return c
        if isinstance(c, str):
            return hs[c]
        if c[0] == "i":
            return 2 if rows.get(c[1], 0) < 0x10000 else 4
        bits, tabs = _CODED[c[1]]
        return 2 if max(rows.get(x, 0) for x in tabs) < (1 << (16 - bits)) else 4

    layout = {}
    for k in sorted(rows):
        if k not in _TABLES:
            raise ValueError("unknown metadata table {:#x}".format(k))
        cols = [col_size(c) for c in _TABLES[k]]
        layout[k] = (p, cols, sum(cols))
        p += sum(cols) * rows[k]

    def cell(table, row, col):  # 1-based row
        start, cols, rsz = layout[table]
        q = start + (row - 1) * rsz + sum(cols[:col])
        return struct.unpack_from("<H" if cols[col] == 2 else "<I", img, q)[0]

    def string(i):
        q = strings + i
        return img[q:img.index(b"\0", q)].decode("utf-8", "replace")

    asm = string(cell(0x20, 1, 7)) if rows.get(0x20) else None
    ntypes, nmethods = rows.get(0x02, 0), rows.get(0x06, 0)
    enclosing = dict((cell(0x29, r, 0), cell(0x29, r, 1)) for r in range(1, rows.get(0x29, 0) + 1))
    starts = [cell(0x02, r, 5) for r in range(1, ntypes + 1)] + [nmethods + 1]
    agg = {}
    for r in range(1, ntypes + 1):
        top, guard = r, 0
        while top in enclosing and guard < 64:
            top, guard = enclosing[top], guard + 1
        a = agg.setdefault((string(cell(0x02, top, 2)), string(cell(0x02, top, 1))), [0, 0])
        for m in range(starts[r - 1], min(starts[r], nmethods + 1)):
            mrow = cell(0x05, m, 0) if rows.get(0x05) else m
            rva = cell(0x06, mrow, 0)
            a[0] += 1
            if rva:
                try:
                    a[1] += _method_body_size(img, off(rva))
                except (ValueError, struct.error, IndexError):
                    pass
    types = [(ns, name, nm, il) for (ns, name), (nm, il) in agg.items()]
    return {"assembly": asm, "image": len(img), "metadata": md_size, "resources": res_size if res_rva else 0,
            "types": types}


# --- function name rules ---------------------------------------------------------------------------------------

# Ordered (regex, group) rules for dotnet.native.wasm functions, matched against .symbols / name-section names.
# Groups are coarse on purpose: a name doesn't say which object file the function came from.
NATIVE_GROUPS = [
    (r"^GlobalizationNative_|^GlobalizationResolveLibraryFunction", "System.Globalization.Native (ICU shim)"),
    (r"^icu(_\d+)?::|^u[a-z0-9]+_[A-Za-z0-9]+(_\d+)?$|^res_[a-zA-Z]|^U[A-Z][A-Za-z]+_|^_?U[A-Z][a-z]+[A-Z]\w*_|"
     r"^(init|get|set|create)[A-Z]\w*Skeleton|^_[A-Z0-9]+(From|To)Unicode|^dec[A-Z][a-z]+|^decNumber|^ucnv|"
     r"^U(Converter|Text|Locale|Char|Break|Collat|Normaliz|Set|String|Resource|Trie)", "ICU"),
    (r"^SystemNative_|^SystemJS_|^mono_wasm_|^BrowserHost", "System.Native / browser host"),
    (r"^sgen_|^major_|^minor_|^(WKS|SVR)::|GCHeap|gc_heap|^GCToEEInterface|^GCHandle|^GCScan|^Ref_|^Hnd[A-Z]|^GCConfig|^GCStatistics",
     "gc"),
    (r"Gc(Info|Slot)|GcInfo|^TGcInfo|^GcStress|^Alloc(ate)?[A-Z]\w*(Ex)?$|^AllocateObject|^AllocateSzArray|"
     r"^AllocateArray", "gc"),
    (r"[Ii]nterp", "interpreter"),
    (r"^(RegMeta|Disp|CMiniMd|MDInternal|MDTOKENMAP|CLiteWeightStgdb|Stg[A-Z]|CMDSemReadWrite|CeeSection|CCeeGen|"
     r"CeeGen|RecordPool|HotHeap|TokenRemap|MetaData|CMetaDataHashTable|CMDTokenPool|CCustAttrHash|CMiniColDef|"
     r"CMiniTableDef|MDTOKEN|CMiniMdBase|CMiniMdTemplate|CLiteWeight)", "metadata reader/emitter"),
    (r"^(ep_|ds_|ep_rt_|EventPipe|Debugger|Profiler|ProfToEE|ETW::|FireEtw|EventReporter|DiagnosticServer|DacDbi|"
     r"EEToProfInterface|ProfilingAPIUtility|XplatEventLogger|Dbg)", "diagnostics/eventpipe/debugger/profiler"),
    (r"^(EEJitManager|ReadyToRunJitManager|ExecutionManager|CodeHeader|HostCodeHeap|LoaderCodeHeap|CodeFragmentHeap|"
     r"EECodeInfo|EECodeManager|StackFrameIterator|CrawlFrame|ExceptionTracker|ExInfo|ExceptionObject|"
     r"EHRangeTree|CEEInfo|CEEJitInfo|JIT_|IL_Throw|IL_Rethrow|DispatchManagedException|RaiseTheException|"
     r"EECodeGenManager|UnwindAndContinue|COMPlusThrow|Exception::|EEException|EETypeLoadException|EEMessageException|"
     r"EEArgumentException|EEFileLoadException|EEResourceException|EECOMException|CLRException|SEHException|"
     r"Frame::|InlinedCallFrame|SoftwareExceptionFrame|FaultingExceptionFrame|ExceptionHelpers|SfiNext|SfiInit|"
     r"LoadDynamicInfoEntry|ExternalMethodFixup|DynamicHelperFixup|PgoManager|GetExceptionFrom|CallCountingStub|"
     r"DelayLoad_|ReadyToRunInfo::GetEntryPoint|EEJitManager|CodeVersion|UnsafeJitFunction|DefaultCatchHandler|"
     r"InvalidCast|^Throw[A-Z]|^COMPlus|^EX_|ExceptionNative|ThreadExceptionState|^PrepareCodeConfig|JitCompile)",
     "codeman/jit-iface/EH/stackwalk"),
    (r"^(ILStub|NDirect|PInvoke|StubLinker|Stub::|StubManager|StubHelpers|MarshalNative|ILMarshaler|ILCode|"
     r"DelegateMarshal|COMDelegate|InteropLib|ManagedObjectWrapper|ComWrappers|VirtualCallStub|Precode|FixupPrecode|"
     r"StubPrecode|ArgIterator|CallDescrWorker|MethodDescCallSite|EEMarshalingData|MarshalInfo|CallCount|"
     r"PortableEntryPoint|ILCopyMarshaler|ILBlittable|ILWSTR|ILCSTR|ILValueClass|ILArray|ILNative|ILHSTRING|"
     r"ILSafeHandle|ILCriticalHandle|ILDelegate|ILBool|ILObject|ILInterface|ILLayout|ILReflection|ILBSTR|ILVBByVal|"
     r"ILAnsi|ILUTF8|ILCUTF8|ILDate|ILCurrency|ILHandleRef|ILOptimized|ILMngdMarshaler|CreateInteropILStub|"
     r"CreateILMarshaler|InjectStringThunks|TrySetTargetMethod|PInvokeStub|PInvoke|UnmanagedCallersOnly|"
     r"GenerateUnsafeAccessor|EmitTaskReturningThunk|AsyncThunk|CovariantForwardingThunk)",
     "stubs/marshalling/interop"),
    (r"^(PEImage|PEFile|PEAssembly|PEDecoder|ReadyToRun|NativeImage|AssemblyBinder|BINDER_SPACE::|Assembly::|"
     r"AssemblySpec|AssemblyLoadContext|DomainAssembly|FileLoadLock|Bundle|CustomAssemblyBinder|DefaultAssemblyBinder|"
     r"AssemblyNative|PEImageLayout|FlatImageLayout|LoadedImageLayout|ConvertedImageLayout|Webcil)",
     "loader/binder/PE/R2R"),
    (r"^(MethodTable|ClassLoader|TypeHandle|MethodDesc|FieldDesc|TypeDesc|EEClass|SigPointer|MetaSig|TypeString|"
     r"Generics|SigTypeContext|SigBuilder|SigParser|ArrayMethodDesc|ArrayClass|ParamTypeDesc|TypeVarTypeDesc|"
     r"FnPtrTypeDesc|InstantiatedMethodDesc|DynamicMethodDesc|PendingTypeLoad|TypeKey|EETypeHashTable|"
     r"InstMethodHashTable|Module::|ModuleBase|LoaderAllocator|LoaderHeap|UnlockedLoaderHeap|FieldMarshaler|"
     r"MethodImpl|TypeName|CoreLibBinder|ZapSig|MemberLoader|ILCodeVersion|NativeCodeVersion|CodeVersionManager|"
     r"MethodDataCache|bmt[A-Z]|EEClassLayoutInfo|ClassLayout|EnCFieldDesc|Dictionary::|DictionaryLayout|"
     r"PrettyPrint|DumpMarshaling|MethodDescBackpatch|SHash<CrossLoaderAllocatorHash|GenericDictionary|"
     r"JIT_GenericHandle|ClassLoadLevel|TypeIdentifier|InstantiationContext|MethodTableBuilder|CrossLoaderAllocatorHash|"
     r"SigFormat|TypeLayoutCheck|AccessibilityCheck|AccessCheck|CopyTypeSig|ClassConstraint|SatisfiesConstraint)",
     "type system/loader"),
    (r"^mono_|^mini_|^monoeg_|^g_[a-z]|^mono[A-Z]|^ves_icall|^ICALL_|^llvm_|^jit_|^emit_|^aot_",
     "mono runtime"),
    (r"^(PAL_|PAL[A-Z]|CorUnix::|_wcs|_snwprintf|_vsnwprintf|sprintf_s|swprintf_s|vsprintf_s|wcscpy_s|wcsncpy_s|"
     r"strcpy_s|strncpy_s|memcpy_s|wcscat_s|strcat_s|_itow|_i64tow|_ui64tow|u16_)", "PAL"),
    (r"^minipal|^dn_(simdhash|list|vector|umap|queue|fwd_list|allocator)", "minipal"),
    (r"^CallFunc_|^CallHelpers?_|^Call_", "generated call helpers"),
    (r"^(std::|__cxa_|__cxxabiv1::|__gxx|__dynamic_cast|operator new|operator delete|_Unwind_|"
     r"typeinfo|vtable for|non-virtual thunk|virtual thunk)", "emscripten libc++/abi"),
    (r"^(__syscall|emscripten_|__wasi|_emscripten|__emscripten|__wasm_|__stdio|__lock|__unlock|__towrite|__toread|"
     r"__fwritex|__ofl|__errno|__strerror|__libc|__get_tp|__pthread|pthread_|_pthread|__timedwait|__wait|sem_|"
     r"dl(malloc|free|realloc|calloc|memalign)|(malloc|free|calloc|realloc|memalign|posix_memalign|aligned_alloc|"
     r"sbrk)$|mem(cpy|move|set|cmp|chr|rchr)$|str[a-z]{1,8}$|wcs[a-z]{1,8}$|wmem[a-z]+$|[a-z]*printf$|printf_core|"
     r"getenv|setenv|unsetenv|atexit|abort$|qsort|bsearch|gettimeofday|localtime|gmtime|mktime|strftime|__tz|__secs|"
     r"__year|__month|__tm_|__ctype|__loc|__lctrans|newlocale|freelocale|uselocale|nl_langinfo|scalbn|frexp|ldexp|"
     r"fmod|__fpclassify|__rem_pio2|__sin|__cos|__tan|dlopen|dlsym|dlclose|dlerror|sysconf|clock_gettime|"
     r"nanosleep|sched_yield|stackSave|stackRestore|stackAlloc|__funcs_on_exit|fopen|fclose|fread|fwrite|fseek|"
     r"fflush|fputs|fputc|fgetc|fgets|fstat|__fseeko|__ftello|__overflow|__uflow|__shlim|__shgetc|__intscan|"
     r"__floatscan|__stdout_|__stdio_|decfloat|hexfloat|fmt_fp|fmt_[a-z]|__(add|sub|mul|div|extend|trunc|fix|"
     r"float|eq|ne|lt|le|gt|ge|unord|cmp)[a-z]*[tsd]f\d|__multi3|__divti3|__udivti3|__modti3|__umodti3|__ashlti3|"
     r"__lshrti3|__ashrti3|__mulodi4|__popcount|__clz|__ctz)", "emscripten libc"),
]


def compile_rules(rules):
    return [(re.compile(rx), g) for rx, g in rules]


def qualified_name(name):
    """The qualified function name of a demangled signature, without a leading return type or anonymous namespace:
    'double icu::Foo<char, int>::Bar(int)' -> 'icu::Foo<char, int>::Bar'."""
    name = name.replace("(anonymous namespace)::", "")
    head = name.split("(", 1)[0] if not name.startswith("(") else name
    depth, last = 0, 0
    for k, ch in enumerate(head):
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth = max(0, depth - 1)
        elif ch == " " and depth == 0 and not head.startswith("operator", k + 1) and k + 1 < len(head):
            last = k + 1
    return head[last:] if last and "(" in name else head


def classify(name, rules, default="runtime: other"):
    if not name:
        return "unnamed"
    q = qualified_name(name)
    for rx, g in rules:
        if rx.search(q):
            return g
    return default


def load_rules(path):
    """A rules file: one 'REGEX<TAB>GROUP' per line (# comments), applied before the built-in rules."""
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            rx, sep, g = line.partition("\t")
            if not sep:
                raise ValueError("{}: expected REGEX<TAB>GROUP: {!r}".format(path, line))
            out.append((rx, g.strip()))
    return out


def r2r_prefixes(assemblies):
    """[(mangled prefix, assembly)] longest first, for crossgen2's wasm function names (System_Text_Json_...,
    S_P_CoreLib_... for System.Private.*)."""
    pre = [("S_P_CoreLib_", "System.Private.CoreLib")]
    for a in assemblies:
        pre.append((a.replace(".", "_") + "_", a))
        if a.startswith("System.Private."):
            pre.append(("S_P_" + a[len("System.Private."):].replace(".", "_") + "_", a))
    return sorted(set(pre), key=lambda x: -len(x[0]))


_PRIMS = re.compile(r"^(String|Int\d+|UInt\d+|Double|Single|Char|Bool|Object|IntPtr|UIntPtr)__")


def r2r_classify(name, prefixes):
    """(kind, assembly) for one R2R composite function name: the rules of the R2R codegen-size investigation's
    attr.py (thunks/stubs, funclets, shared and exact generic instantiations, ordinary methods)."""
    if not name:
        return "unnamed", "(unnamed)"
    if name.startswith("Wasm") and ("Thunk" in name or "Stub" in name or "DelayLoad" in name):
        return "thunk/stub", "(runtime stubs)"
    asm = next((v for k, v in prefixes if name.startswith(k)), None)
    if asm is None:
        asm = "System.Private.CoreLib" if _PRIMS.match(name) else "(other)"
    if "_funclet_" in name:
        kind = "funclet"
    elif "<" in name:
        kind = "generic:shared(__Canon)" if "__Canon" in name else "generic:exact"
    else:
        kind = "method"
    return kind, asm


FINGERPRINT = re.compile(r"\.[a-z0-9]{10}(?=\.[A-Za-z0-9]+$)")


def logical_name(rel):
    """Asset path without the publish fingerprint: dotnet.native.54xz8f4tm4.wasm -> dotnet.native.wasm."""
    rel = rel.replace(os.sep, "/")
    d, _, base = rel.rpartition("/")
    base = FINGERPRINT.sub("", base)
    return (d + "/" + base) if d else base
