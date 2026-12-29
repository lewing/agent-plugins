#!/usr/bin/env python3
"""Size report for published browser-wasm .NET apps: per-asset raw / gzip / Brotli sizes by category, attribution
inside the native runtime, R2R and IL, a diff of two publishes, and an apps x variants matrix.

Usage:
  wasm-size-report.py [LABEL=]PATH --out OUT                     one publish
  wasm-size-report.py base=PATH new=PATH --out OUT               diff (the first input is the base)
  wasm-size-report.py APP/VARIANT=PATH ... --out OUT [--base-variant V]    matrix (3+ inputs, or --mode matrix)

PATH is a `_framework` directory, a publish directory (its `**/_framework` is found), a file inside one (e.g. the
boot JSON), or a JSON this script wrote earlier, which re-renders or re-diffs without re-reading the publish.
Writes OUT.json, OUT.md and OUT.html (self-contained; publish-artifact.py in perf-autofiler-triage can attach it).

Per asset: raw, gzip -9 and Brotli -q 11 sizes. Brotli uses the `brotli` Python module if installed, else the
`brotli` CLI, else it is reported as n/a. A shipped `.br` next to the asset is recorded too, and used as the
Brotli size with --br shipped (the default is computed, so every asset and every build is compressed the same
way). Categories: native (dotnet.native.wasm), icu (icudt*.dat and time zone data), r2r (*.r2r.wasm / *.r2r.dll),
il (the <App>.components.wasm Webcil bundle, per-assembly Webcil .wasm / .dll, satellite resources), js (.js,
.mjs, boot JSON), other (source maps, .pdb, the rest). "Loaded" totals leave out source maps, .pdb/.symbols and
the ICU shards a default (en) culture doesn't fetch, when a sharded set is present (icudt_EFIGS loads; CJK and
no_CJK don't).

Attribution (raw bytes; Brotli of a part of a file isn't meaningful except standalone, see --attr-br):
  - native: functions of dotnet.native.wasm named from dotnet.native.js.symbols. The symbols file is looked up
    next to the wasm, then given with --symbols, then in the NuGet cache's browser-wasm runtime packs, matched by
    the hash of the pack's dotnet.native.wasm (a relinked native needs its own build's .symbols). Functions are
    grouped by name rules (--rules adds REGEX<TAB>GROUP lines in front); the groups are approximate (about 78%
    agreement by bytes with link-map attribution on the .NET 12 runtime), the per-function sizes are exact.
  - r2r: functions of each R2R image by owning assembly and kind (method, exact / shared generic, funclet,
    thunk/stub) when the image has a name section: publish with
    -p:PublishReadyToRunCrossgen2ExtraArgs=--wasm-debug-info=name for that. Without one, only the sections.
  - il: per assembly (image, method-body IL, metadata, resources) from the Webcil bundle or the per-assembly
    files, and IL bytes per namespace and per top-level type from a stdlib ECMA-335 metadata walk.

Python 3.7+, stdlib only.
"""
import argparse
import glob
import gzip as _gzip
import html
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _wasm_size as ws  # noqa: E402

VERSION = 1
CATS = ["native", "r2r", "il", "icu", "js", "other"]
CAT_COLOR = {"native": "#8250df", "r2r": "#0969da", "il": "#1a7f37", "icu": "#bf8700", "js": "#cf222e",
             "other": "#6e7781"}


# --- inputs ----------------------------------------------------------------------------------------------------

def find_framework(path):
    if os.path.isfile(path):
        path = os.path.dirname(os.path.abspath(path))
    if os.path.basename(os.path.normpath(path)) == "_framework":
        return path
    cands = [d for d in glob.glob(os.path.join(path, "**", "_framework"), recursive=True)
             if os.path.isdir(d) and _has_runtime(d)]
    if not cands:
        if glob.glob(os.path.join(path, "dotnet.native*.wasm")):
            return path  # a flat output directory (e.g. a runtime test or WASI app)
        sys.exit("{}: no _framework directory with dotnet.* files under it".format(path))
    cands.sort(key=lambda d: (d.count(os.sep), d))
    if len(cands) > 1:
        print("{}: {} _framework dirs, using {}".format(path, len(cands), cands[0]), file=sys.stderr)
    return cands[0]


def _has_runtime(d):
    try:
        return any(n.startswith("dotnet.") for n in os.listdir(d))
    except OSError:
        return False


def category(rel):
    n = os.path.basename(rel).lower()
    if n.endswith((".map", ".pdb", ".symbols")):
        return "other"
    if re.match(r"dotnet\.native(\.[a-z0-9]+)?\.wasm$", n):
        return "native"
    if n.startswith("icudt") or n.endswith((".dat", ".blat")) or "timezone" in n:
        return "icu"
    if re.search(r"\.r2r(\.[a-z0-9]+)?\.(wasm|dll)$", n):
        return "r2r"
    if n.endswith((".wasm", ".dll", ".webcil")):
        return "il"
    if n.endswith((".js", ".mjs", ".json")):
        return "js"
    return "other"


def loads(rel, names):
    """Whether a default-culture page load fetches this asset (see the module docstring)."""
    n = os.path.basename(rel)
    if n.endswith((".map", ".pdb", ".symbols")):
        return False
    if n.startswith("icudt") and any(os.path.basename(x).startswith("icudt_EFIGS") for x in names):
        return n.startswith("icudt_EFIGS")
    return True


# --- one publish -----------------------------------------------------------------------------------------------

class Ctx(object):
    def __init__(self, a):
        self.br_mode = a.br
        self.attr_br = a.attr_br
        self.top = a.top
        self.symbols = a.symbols or []
        self.nuget = a.nuget or []
        self.rules = ws.compile_rules((ws.load_rules(a.rules) if a.rules else []) + ws.NATIVE_GROUPS)
        self.backend = None if a.no_brotli else ws.brotli_backend()
        self._pack_index = None
        self.notes = []

    def br(self, data):
        return ws.brotli_size(data) if self.backend else None

    def pack_symbols(self):
        """{sha256 of dotnet.native.wasm: .symbols path} over the browser-wasm runtime packs in the NuGet caches."""
        if self._pack_index is not None:
            return self._pack_index
        roots = list(self.nuget)
        if os.environ.get("NUGET_PACKAGES"):
            roots.append(os.environ["NUGET_PACKAGES"])
        roots.append(os.path.join(os.path.expanduser("~"), ".nuget", "packages"))
        idx = {}
        for r in roots:
            for sym in glob.glob(os.path.join(r, "microsoft.netcore.app.runtime*browser-wasm", "*", "runtimes",
                                              "browser-wasm", "native", "dotnet.native.js.symbols")):
                ver = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(sym))))
                for cand in (os.path.join(os.path.dirname(sym), "dotnet.native.wasm"),
                             os.path.join(ver, "precompressed", "runtimes", "browser-wasm", "native",
                                          "dotnet.native.wasm.gz")):
                    if os.path.isfile(cand):
                        with open(cand, "rb") as f:
                            data = f.read()
                        if cand.endswith(".gz"):
                            data = _gzip.decompress(data)
                        idx.setdefault(ws.sha256(data), sym)
                        break
        self._pack_index = idx
        return idx


def analyze(label, path, ctx):
    fw = find_framework(path)
    t0 = time.time()
    rels = []
    for root, _, files in os.walk(fw):
        for f in files:
            if f.endswith((".br", ".gz")):
                continue
            rels.append(os.path.relpath(os.path.join(root, f), fw).replace(os.sep, "/"))
    rels.sort()
    assets, blobs = [], {}
    for rel in rels:
        p = os.path.join(fw, rel)
        with open(p, "rb") as f:
            data = f.read()
        shipped = os.path.getsize(p + ".br") if os.path.isfile(p + ".br") else None
        computed = ctx.br(data) if (ctx.br_mode == "computed" or shipped is None) else None
        br = shipped if (ctx.br_mode == "shipped" and shipped is not None) else computed
        cat = category(rel)
        assets.append({"file": rel, "name": ws.logical_name(rel), "category": cat, "raw": len(data),
                       "gzip": ws.gzip_size(data), "br": br, "br_shipped": shipped,
                       "loads": loads(rel, rels)})
        if cat in ("native", "r2r", "il") and rel.endswith((".wasm", ".dll")):
            blobs[rel] = data
    rep = {"label": label, "path": os.path.abspath(fw), "assets": assets, "native": None, "r2r": [], "il": None}
    for rel, data in blobs.items():
        cat = category(rel)
        try:
            if cat == "native":
                rep["native"] = native_attr(rel, data, fw, ctx)
            elif cat == "r2r" and data[:4] == b"\0asm":
                rep["r2r"].append(r2r_attr(rel, data, ctx))
        except (ValueError, IndexError) as e:
            ctx.notes.append("{}: {}: can't parse ({})".format(label, rel, e))
    rep["il"] = il_attr({k: v for k, v in blobs.items() if category(k) == "il"}, ctx, label)
    if rep["r2r"] and rep["il"]:
        names = [a["assembly"] for a in rep["il"]["assemblies"]]
        for r in rep["r2r"]:
            if r.get("functions") is not None:
                r2r_assign(r, names, ctx.top)
    rep["seconds"] = round(time.time() - t0, 1)
    return rep


def native_attr(rel, data, fw, ctx):
    m = ws.Module(data)
    out = {"file": rel, "sections": m.section_sizes(), "functions": len(m.bodies), "names": None}
    names = m.names or None
    src = "name section" if names else None
    if not names:
        digest = ws.sha256(data)
        cands = sorted(glob.glob(os.path.join(fw, "dotnet.native*.js.symbols")) +
                       glob.glob(os.path.join(fw, "..", "dotnet.native*.js.symbols")))
        for c in cands + list(ctx.symbols):
            if os.path.isfile(c) and _symbols_fit(ws.load_symbols(c), m):
                names, src = ws.load_symbols(c), c
                break
        if not names:
            sym = ctx.pack_symbols().get(digest)
            if sym:
                names, src = ws.load_symbols(sym), sym + " (runtime pack, matched by dotnet.native.wasm hash)"
    if not names:
        out["names"] = ("none: no name section, no matching dotnet.native.js.symbols (pass --symbols, or "
                        "publish with WasmEmitSymbolMap=true; a relinked native needs its own build's .symbols)")
        return out
    out["names"] = src
    funcs = m.functions(names)
    groups = {}
    for _, name, size, _, _ in funcs:
        g = ws.classify(name, ctx.rules)
        e = groups.setdefault(g, [0, 0])
        e[0] += 1
        e[1] += size
    out["groups"] = sorted(([g, c, b] for g, (c, b) in groups.items()), key=lambda x: -x[2])
    out["code"] = sum(f[2] for f in funcs)
    out["top"] = [[name, size] for _, name, size, _, _ in sorted(funcs, key=lambda f: -f[2])[:ctx.top]]
    out["by_name"] = _sum_by_name(funcs)
    return out


def _symbols_fit(names, m):
    if not names:
        return False
    hi = max(names)
    return m.func_imports <= hi < m.func_imports + len(m.bodies) + 64 and len(names) >= len(m.bodies) // 2


def _sum_by_name(funcs):
    d = {}
    for _, name, size, _, _ in funcs:
        if name:
            d[name] = d.get(name, 0) + size
    return d


def r2r_attr(rel, data, ctx):
    m = ws.Module(data)
    secs = m.section_sizes()
    out = {"file": rel, "sections": secs, "code": secs.get("code", 0), "data": secs.get("data", 0),
           "functions": None, "named": 0, "count": len(m.bodies)}
    funcs = m.functions()
    out["named"] = sum(1 for f in funcs if f[1])
    if out["named"]:
        out["functions"] = funcs  # resolved to assemblies in r2r_assign, then dropped
        out["_data"] = data if ctx.attr_br else None
    return out


def r2r_assign(r, assemblies, top):
    pre = ws.r2r_prefixes(assemblies)
    by_asm, by_kind, gen = {}, {}, {}
    data = r.pop("_data", None)
    parts = {}
    for _, name, size, s, e in r["functions"]:
        kind, asm = ws.r2r_classify(name, pre)
        for d, k in ((by_asm, asm), (by_kind, kind)):
            x = d.setdefault(k, [0, 0])
            x[0] += 1
            x[1] += size
        if kind.startswith("generic"):
            i = name.find("<")
            g = gen.setdefault(name[:i], [0, 0])
            g[0] += 1
            g[1] += size
        if data is not None:
            parts.setdefault(asm, []).append(data[s:e])
    fn = r.pop("functions")
    br = {}
    if data is not None:
        for k, chunks in parts.items():
            br[k] = ws.brotli_size(b"".join(chunks))
    r["by_assembly"] = sorted(([k, c, b, br.get(k)] for k, (c, b) in by_asm.items()), key=lambda x: -x[2])
    r["by_kind"] = sorted(([k, c, b] for k, (c, b) in by_kind.items()), key=lambda x: -x[2])
    r["generic_defs"] = sorted(([k, c, b] for k, (c, b) in gen.items()), key=lambda x: -x[2])[:top]
    r["top"] = [[name, size] for _, name, size, _, _ in sorted(fn, key=lambda f: -f[2])[:top]]
    r["by_name"] = _sum_by_name(fn)


def il_attr(blobs, ctx, label):
    images = []
    for rel, data in sorted(blobs.items()):
        if data[:4] == b"\0asm":
            try:
                m = ws.Module(data)
            except ValueError:
                continue
            seg = max(m.segments, key=lambda x: x[1] - x[0]) if m.segments else None
            if seg:
                blob = data[seg[0]:seg[1]]
                base, ents = ws.webcil_bundle(blob)
                if ents:
                    for name, off, size in ents:
                        images.append((rel, name, blob[base + off:base + off + size]))
                    continue
                if b"WbIL" in blob[:64]:
                    images.append((rel, os.path.basename(rel), blob[blob.index(b"WbIL"):]))
        elif data[:2] == b"MZ" or data[:4] == b"WbIL":
            images.append((rel, os.path.basename(rel), data))
    if not images:
        return None
    asms, ns = [], {}
    types = []
    for rel, name, img in images:
        try:
            r = ws.il_types(img)
        except (ValueError, IndexError, KeyError) as e:
            ctx.notes.append("{}: {} in {}: metadata walk failed ({})".format(label, name, rel, e))
            asms.append({"assembly": re.sub(r"\.(dll|wasm)$", "", name), "file": rel, "image": len(img),
                         "il": None, "metadata": None, "resources": None, "br": ctx.br(img) if ctx.attr_br else None})
            continue
        a = r["assembly"] or re.sub(r"\.(dll|wasm)$", "", name)
        il = sum(t[3] for t in r["types"])
        asms.append({"assembly": a, "file": rel, "image": r["image"], "il": il, "metadata": r["metadata"],
                     "resources": r["resources"], "br": ctx.br(img) if ctx.attr_br else None,
                     "satellite": "/" in rel or ".resources." in name})
        for nsp, tname, nm, tb in r["types"]:
            k = (a, nsp or "(global)")
            x = ns.setdefault(k, [0, 0])
            x[0] += nm
            x[1] += tb
            if tb:
                types.append([a, (nsp + "." if nsp else "") + tname, nm, tb])
    asms.sort(key=lambda x: -x["image"])
    types.sort(key=lambda x: -x[3])
    return {"assemblies": asms,
            "namespaces": sorted(([a, n, c, b] for (a, n), (c, b) in ns.items()), key=lambda x: -x[3])[:ctx.top * 3],
            "types": types[:ctx.top * 3]}


# --- totals, diff, matrix --------------------------------------------------------------------------------------

def totals(rep, loaded_only=False):
    t = {c: {"raw": 0, "gzip": 0, "br": 0, "files": 0} for c in CATS}
    na = False
    for a in rep["assets"]:
        if loaded_only and not a["loads"]:
            continue
        x = t[a["category"]]
        x["files"] += 1
        for k in ("raw", "gzip", "br"):
            if a[k] is None:
                na = True
            else:
                x[k] += a[k]
    t["total"] = {k: sum(t[c][k] for c in CATS) for k in ("raw", "gzip", "br", "files")}
    if na:
        for c in CATS + ["total"]:
            t[c]["br_partial"] = True
    return t


def diff(a, b, top):
    """Category, asset and attribution movers from report a (base) to b."""
    out = {"base": a["label"], "new": b["label"], "categories": {}, "assets": [], "il": [], "r2r": [], "native": [],
           "native_groups": [], "r2r_kinds": []}
    for loaded in (False, True):
        ta, tb = totals(a, loaded), totals(b, loaded)
        out["categories"]["loaded" if loaded else "published"] = {
            c: {k: [ta[c][k], tb[c][k]] for k in ("raw", "gzip", "br")} for c in CATS + ["total"]}
    am = {x["name"]: x for x in a["assets"]}
    bm = {x["name"]: x for x in b["assets"]}
    for n in sorted(set(am) | set(bm)):
        x, y = am.get(n), bm.get(n)
        row = {"name": n, "category": (y or x)["category"]}
        for k in ("raw", "gzip", "br"):
            row[k] = [x[k] if x else None, y[k] if y else None]
        if row["raw"][0] != row["raw"][1] or row["br"][0] != row["br"][1]:
            out["assets"].append(row)
    out["assets"].sort(key=lambda r: -abs((r["raw"][1] or 0) - (r["raw"][0] or 0)))

    def movers(da, db, n=top):
        rows = [[k, da.get(k, 0), db.get(k, 0)] for k in set(da) | set(db) if da.get(k, 0) != db.get(k, 0)]
        rows.sort(key=lambda r: (-abs(r[2] - r[1]), r[0]))
        return rows[:n]
    ila = {x["assembly"]: x["image"] for x in (a["il"] or {}).get("assemblies", [])}
    ilb = {x["assembly"]: x["image"] for x in (b["il"] or {}).get("assemblies", [])}
    out["il"] = movers(ila, ilb)

    def r2r_map(rep, key):
        d = {}
        for r in rep["r2r"]:
            for row in r.get(key) or []:
                d[row[0]] = d.get(row[0], 0) + row[2]
        return d
    out["r2r"] = movers(r2r_map(a, "by_assembly"), r2r_map(b, "by_assembly"))
    out["r2r_kinds"] = movers(r2r_map(a, "by_kind"), r2r_map(b, "by_kind"))

    def by_name(rep, part):
        d = {}
        rs = rep["r2r"] if part == "r2r" else [rep["native"]] if rep["native"] else []
        for r in rs:
            for k, v in (r.get("by_name") or {}).items():
                d[k] = d.get(k, 0) + v
        return d
    out["r2r_functions"] = movers(by_name(a, "r2r"), by_name(b, "r2r"))
    out["native"] = movers(by_name(a, "native"), by_name(b, "native"))
    ga = {g: by for g, _, by in ((a["native"] or {}).get("groups") or [])}
    gb = {g: by for g, _, by in ((b["native"] or {}).get("groups") or [])}
    out["native_groups"] = movers(ga, gb, 100)
    return out


def split_label(label):
    app, sep, var = label.partition("/")
    return (app, var) if sep else (label, "")


# --- rendering -------------------------------------------------------------------------------------------------

def fmt(v):
    return "n/a" if v is None else "{:,}".format(v)


def fmt_d(a, b):
    if a is None or b is None:
        return "n/a"
    d = b - a
    pct = "" if not a else " ({:+.1f}%)".format(100.0 * d / a)
    return "{:+,}{}".format(d, pct)


def esc(x):
    return html.escape(str(x), quote=True)


def td(v, cls="num", sort=None):
    sv = v if sort is None else sort
    return '<td class="{}" data-v="{}">{}</td>'.format(cls, esc("" if sv is None else sv), esc(fmt(v) if
                                                                                            isinstance(v, int) or v is None else v))


def tdd(a, b):
    d = None if a is None or b is None else b - a
    cls = "num" + ("" if not d else " up" if d > 0 else " down")
    return '<td class="{}" data-v="{}">{}</td>'.format(cls, "" if d is None else d, esc(fmt_d(a, b)))


def table(head, rows, sortable=True, cls=""):
    num = ["num" in (m or "").split() for m in re.findall(r'<td(?: class="([^"]*)")?', rows[0])] if rows else []
    ths = "".join('<th class="num">{}</th>'.format(esc(h)) if k < len(num) and num[k] else "<th>{}</th>".format(esc(h))
                  for k, h in enumerate(head))
    out = ['<div class="scroll {}"><table{}><thead><tr>{}</tr></thead><tbody>'.format(
        cls, ' class="sortable"' if sortable else "", ths)]
    out += ["<tr>{}</tr>".format(r) for r in rows]
    out.append("</tbody></table></div>")
    return "".join(out)


def md_table(head, rows):
    out = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(x).replace("|", "&#124;") for x in r) + " |")
    return out


def stacked_bars(rows, key="br", width=760):
    """Inline SVG: one horizontal stacked bar per (label, totals) row, by category, on a shared scale."""
    if not rows:
        return ""
    lh, lw, pad = 22, 220, 4
    scale = max((t["total"][key] or 0) for _, t in rows) or 1
    bw = width - lw - 90
    h = lh * len(rows) + 30
    parts = ['<svg class="bars" role="img" viewBox="0 0 {0} {1}" width="{0}" height="{1}" '
             'xmlns="http://www.w3.org/2000/svg">'.format(width, h)]
    for i, (label, t) in enumerate(rows):
        y = i * lh + pad
        parts.append('<text x="{}" y="{}" text-anchor="end" class="lbl">{}</text>'.format(lw - 6, y + 13, esc(label)))
        x = lw
        for c in CATS:
            v = t[c][key] or 0
            w = bw * v / scale
            if w > 0:
                parts.append('<rect x="{:.1f}" y="{}" width="{:.1f}" height="{}" fill="{}"><title>{}: {} {} bytes'
                             '</title></rect>'.format(x, y, w, lh - 6, CAT_COLOR[c], esc(label), c, fmt(v)))
            x += w
        parts.append('<text x="{:.1f}" y="{}" class="val">{}</text>'.format(x + 4, y + 13, human(t["total"][key])))
    ly = len(rows) * lh + 18
    x = lw
    for c in CATS:
        parts.append('<rect x="{}" y="{}" width="10" height="10" fill="{}"/><text x="{}" y="{}" class="lbl">{}</text>'
                     .format(x, ly - 9, CAT_COLOR[c], x + 14, ly, c))
        x += 80
    parts.append("</svg>")
    return "".join(parts)


def human(v):
    if v is None:
        return "n/a"
    for unit, div in (("MB", 1e6), ("KB", 1e3)):
        if abs(v) >= div:
            return "{:.2f} {}".format(v / div, unit)
    return "{} B".format(v)


def cat_rows(t):
    return [(c, t[c]["files"], t[c]["raw"], t[c]["gzip"], t[c]["br"]) for c in CATS + ["total"]]


def render_single(rep, ctx, h, md):
    pub, ld = totals(rep), totals(rep, True)
    h.append("<h2>{}</h2><p class=\"muted\"><code>{}</code></p>".format(esc(rep["label"]), esc(rep["path"])))
    h.append(stacked_bars([("published", pub), ("loaded (default culture)", ld)]))
    md += ["## " + rep["label"], "", "`{}`".format(rep["path"]), ""]
    for name, t in (("Published", pub), ("Loaded (default culture)", ld)):
        h.append("<h3>{}</h3>".format(name))
        rows = cat_rows(t)
        h.append(table(["Category", "Files", "Raw", "gzip", "Brotli"],
                       ["<td>{}</td>{}{}{}{}".format(esc(c), td(f), td(r), td(g), td(b)) for c, f, r, g, b in rows]))
        md += ["### " + name, ""] + md_table(["Category", "Files", "Raw", "gzip", "Brotli"],
                                             [[c, f, fmt(r), fmt(g), fmt(b)] for c, f, r, g, b in rows]) + [""]
    h.append("<h3>Assets</h3>")
    arows = sorted(rep["assets"], key=lambda a: -a["raw"])
    h.append(table(["Asset", "Category", "Loads", "Raw", "gzip", "Brotli", "Shipped .br"],
                   ["<td class=\"m\">{}</td><td>{}</td><td>{}</td>{}{}{}{}".format(
                       esc(a["file"]), a["category"], "yes" if a["loads"] else "no", td(a["raw"]), td(a["gzip"]),
                       td(a["br"]), td(a["br_shipped"])) for a in arows]))
    md += ["### Assets", ""] + md_table(["Asset", "Category", "Loads", "Raw", "gzip", "Brotli"],
                                        [[a["file"], a["category"], "yes" if a["loads"] else "no", fmt(a["raw"]),
                                          fmt(a["gzip"]), fmt(a["br"])] for a in arows]) + [""]
    nat = rep["native"]
    if nat:
        h.append("<h3>Native runtime: {}</h3>".format(esc(nat["file"])))
        md += ["### Native runtime: " + nat["file"], ""]
        secs = sorted(nat["sections"].items(), key=lambda x: -x[1])
        h.append("<p>Sections: {}</p>".format(", ".join("{} {}".format(esc(k), fmt(v)) for k, v in secs)))
        md += ["Sections: " + ", ".join("{} {}".format(k, fmt(v)) for k, v in secs), ""]
        h.append("<p class=\"muted\">Names: {}</p>".format(esc(nat["names"])))
        md += ["Names: " + nat["names"], ""]
        if nat.get("groups"):
            code = nat["code"] or 1
            h.append("<p class=\"muted\">Groups come from name rules and are approximate; function sizes are "
                     "exact.</p>")
            h.append(table(["Group", "Functions", "Code bytes", "Share"],
                           ["<td>{}</td>{}{}{}".format(esc(g), td(c), td(b), td("{:.1f}%".format(100.0 * b / code),
                                                                                  sort=b)) for g, c, b in nat["groups"]]))
            md += md_table(["Group (approximate)", "Functions", "Code bytes", "Share"],
                           [[g, c, fmt(b), "{:.1f}%".format(100.0 * b / code)] for g, c, b in nat["groups"]]) + [""]
            h.append("<h4>Largest functions</h4>" + table(["Function", "Bytes"], [
                "<td class=\"m\">{}</td>{}".format(esc(n), td(b)) for n, b in nat["top"]]))
            md += ["Largest functions:", ""] + md_table(["Function", "Bytes"], [[n, fmt(b)] for n, b in
                                                                               nat["top"][:15]]) + [""]
    for r in rep["r2r"]:
        h.append("<h3>R2R image: {}</h3>".format(esc(r["file"])))
        md += ["### R2R image: " + r["file"], ""]
        line = "code {} ({} functions, {} named), data {}".format(fmt(r["code"]), fmt(r["count"]), fmt(r["named"]),
                                                                   fmt(r["data"]))
        h.append("<p>{}</p>".format(esc(line)))
        md += [line, ""]
        if not r.get("by_assembly"):
            msg = ("No name section, so no per-assembly attribution. Publish with "
                   "-p:PublishReadyToRunCrossgen2ExtraArgs=--wasm-debug-info=name to get one.")
            h.append("<p class=\"warn\">{}</p>".format(esc(msg)))
            md += [msg, ""]
            continue
        showbr = any(x[3] is not None for x in r["by_assembly"])
        head = ["Assembly", "Functions", "Code bytes"] + (["Brotli (standalone)"] if showbr else [])
        h.append(table(head, ["<td>{}</td>{}{}{}".format(esc(a), td(c), td(b), td(br) if showbr else "")
                              for a, c, b, br in r["by_assembly"]]))
        md += md_table(head, [[a, c, fmt(b)] + ([fmt(br)] if showbr else []) for a, c, b, br in
                              r["by_assembly"][:ctx.top]]) + [""]
        h.append("<h4>By kind</h4>" + table(["Kind", "Functions", "Code bytes"], [
            "<td>{}</td>{}{}".format(esc(k), td(c), td(b)) for k, c, b in r["by_kind"]]))
        md += md_table(["Kind", "Functions", "Code bytes"], [[k, c, fmt(b)] for k, c, b in r["by_kind"]]) + [""]
        h.append("<h4>Generic definitions</h4>" + table(["Generic prefix", "Instantiations", "Code bytes"], [
            "<td class=\"m\">{}</td>{}{}".format(esc(k), td(c), td(b)) for k, c, b in r["generic_defs"]]))
        h.append("<h4>Largest functions</h4>" + table(["Function", "Bytes"], [
            "<td class=\"m\">{}</td>{}".format(esc(n), td(b)) for n, b in r["top"]]))
    il = rep["il"]
    if il:
        h.append("<h3>IL assemblies</h3>")
        md += ["### IL assemblies", ""]
        showbr = any(a["br"] is not None for a in il["assemblies"])
        head = ["Assembly", "File", "Image", "Method bodies", "Metadata", "Resources"] + (["Brotli"] if showbr else [])
        h.append(table(head, ["<td>{}</td><td class=\"m\">{}</td>{}{}{}{}{}".format(
            esc(a["assembly"]), esc(a["file"]), td(a["image"]), td(a["il"]), td(a["metadata"]), td(a["resources"]),
            td(a["br"]) if showbr else "") for a in il["assemblies"]]))
        md += md_table(head[:1] + head[2:], [[a["assembly"], fmt(a["image"]), fmt(a["il"]), fmt(a["metadata"]),
                                              fmt(a["resources"])] + ([fmt(a["br"])] if showbr else [])
                                             for a in il["assemblies"][:ctx.top]]) + [""]
        h.append("<h4>Namespaces by method-body bytes</h4>" + table(["Assembly", "Namespace", "Methods", "IL bytes"], [
            "<td>{}</td><td>{}</td>{}{}".format(esc(a), esc(n), td(c), td(b)) for a, n, c, b in il["namespaces"]]))
        h.append("<h4>Types by method-body bytes</h4>" + table(["Assembly", "Type", "Methods", "IL bytes"], [
            "<td>{}</td><td class=\"m\">{}</td>{}{}".format(esc(a), esc(n), td(c), td(b)) for a, n, c, b in il["types"]]))
        md += ["Namespaces by method-body bytes:", ""] + md_table(["Assembly", "Namespace", "IL bytes"], [
            [a, n, fmt(b)] for a, n, c, b in il["namespaces"][:15]]) + [""]


def render_diff(d, h, md, top):
    h.append("<h2>{} → {}</h2>".format(esc(d["base"]), esc(d["new"])))
    md += ["## {} → {}".format(d["base"], d["new"]), ""]
    for key in ("loaded", "published"):
        c = d["categories"][key]
        title = "Loaded (default culture)" if key == "loaded" else "Published"
        h.append("<h3>{}</h3>".format(title))
        rows = []
        for cat in CATS + ["total"]:
            rows.append("<td>{}</td>{}{}{}{}{}{}".format(
                esc(cat), td(c[cat]["br"][0]), td(c[cat]["br"][1]), tdd(*c[cat]["br"]), td(c[cat]["raw"][0]),
                td(c[cat]["raw"][1]), tdd(*c[cat]["raw"])))
        h.append(table(["Category", "Brotli base", "Brotli new", "Δ Brotli", "Raw base", "Raw new", "Δ raw"], rows))
        md += ["### " + title, ""] + md_table(
            ["Category", "Brotli base", "Brotli new", "Δ Brotli", "Raw base", "Raw new", "Δ raw"],
            [[cat, fmt(c[cat]["br"][0]), fmt(c[cat]["br"][1]), fmt_d(*c[cat]["br"]), fmt(c[cat]["raw"][0]),
              fmt(c[cat]["raw"][1]), fmt_d(*c[cat]["raw"])] for cat in CATS + ["total"]]) + [""]
    if d["assets"]:
        h.append("<h3>Changed assets</h3>" + table(
            ["Asset", "Category", "Raw base", "Raw new", "Δ raw", "Brotli base", "Brotli new", "Δ Brotli"],
            ["<td class=\"m\">{}</td><td>{}</td>{}{}{}{}{}{}".format(
                esc(a["name"]), a["category"], td(a["raw"][0]), td(a["raw"][1]), tdd(*a["raw"]), td(a["br"][0]),
                td(a["br"][1]), tdd(*a["br"])) for a in d["assets"]]))
        md += ["### Changed assets", ""] + md_table(["Asset", "Δ raw", "Δ Brotli"], [
            [a["name"], fmt_d(*a["raw"]), fmt_d(*a["br"])] for a in d["assets"][:top]]) + [""]
    for key, title, unit in (("il", "IL assembly images", "image bytes"), ("r2r", "R2R code by assembly", "code bytes"),
                             ("r2r_kinds", "R2R code by kind", "code bytes"),
                             ("r2r_functions", "R2R functions", "bytes"), ("native_groups", "Native groups", "bytes"),
                             ("native", "Native functions", "bytes")):
        rows = d.get(key) or []
        if not rows:
            continue
        h.append("<h3>{} ({})</h3>".format(title, unit) + table(["Name", "Base", "New", "Δ"], [
            "<td class=\"m\">{}</td>{}{}{}".format(esc(n), td(a), td(b), tdd(a, b)) for n, a, b in rows]))
        md += ["### {} ({})".format(title, unit), ""] + md_table(["Name", "Base", "New", "Δ"], [
            [n, fmt(a), fmt(b), fmt_d(a, b)] for n, a, b in rows[:top]]) + [""]


def render_matrix(reps, base_variant, h, md):
    apps, variants, cell = [], [], {}
    for r in reps:
        app, var = split_label(r["label"])
        if app not in apps:
            apps.append(app)
        if var not in variants:
            variants.append(var)
        cell[(app, var)] = totals(r, True)
    if base_variant and base_variant not in variants:
        sys.exit("--base-variant {!r} isn't one of the variants: {}".format(base_variant, ", ".join(variants)))
    h.append("<h2>Loaded Brotli by app and variant</h2>")
    md += ["## Loaded Brotli by app and variant", ""]
    head = ["App"] + variants
    rows, mrows = [], []
    for app in apps:
        cells, mcells = [], []
        for var in variants:
            t = cell.get((app, var))
            if not t:
                cells.append("<td></td>")
                mcells.append("")
                continue
            v = t["total"]["br"]
            b = cell.get((app, base_variant)) if base_variant else None
            extra = "" if not b or var == base_variant else " ({})".format(fmt_d(b["total"]["br"], v).replace(" (", ", ")
                                                                          .rstrip(")"))
            cells.append(td("{}{}".format(fmt(v), extra), sort=v))
            mcells.append(fmt(v) + extra)
        rows.append("<td>{}</td>{}".format(esc(app), "".join(cells)))
        mrows.append([app] + mcells)
    h.append(table(head, rows))
    md += md_table(head, mrows) + [""]
    h.append("<h3>Category breakdown (loaded, Brotli)</h3>")
    h.append(stacked_bars([("{}/{}".format(a, v) if v else a, cell[(a, v)]) for a in apps for v in variants
                           if (a, v) in cell]))
    head = ["App", "Variant"] + CATS + ["total"]
    h.append(table(head, ["<td>{}</td><td>{}</td>{}".format(esc(a), esc(v), "".join(td(cell[(a, v)][c]["br"]) for c in
                                                                                    CATS + ["total"]))
                          for a in apps for v in variants if (a, v) in cell]))
    md += ["### Category breakdown (loaded, Brotli)", ""] + md_table(head, [
        [a, v] + [fmt(cell[(a, v)][c]["br"]) for c in CATS + ["total"]] for a in apps for v in variants
        if (a, v) in cell]) + [""]
    head = ["App", "Variant"] + CATS + ["total"]
    h.append("<h3>Category breakdown (loaded, raw)</h3>" + table(head, [
        "<td>{}</td><td>{}</td>{}".format(esc(a), esc(v), "".join(td(cell[(a, v)][c]["raw"]) for c in CATS + ["total"]))
        for a in apps for v in variants if (a, v) in cell]))


CSS = """
:root{color-scheme:light dark;--bg:#ffffff;--fg:#1f2328;--muted:#59636e;--line:#d1d9e0;--head:#f6f8fa;
--up:#cf222e;--down:#1a7f37;--warn:#9a6700;--link:#0969da}
@media (prefers-color-scheme: dark){:root{--bg:#0d1117;--fg:#e6edf3;--muted:#9198a1;--line:#3d444d;--head:#151b23;
--up:#ff7b72;--down:#56d364;--warn:#d29922;--link:#4493f8}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.5 -apple-system,"Segoe UI",Helvetica,Arial,sans-serif}main{max-width:1280px;margin:0 auto;padding:24px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:18px;margin:28px 0 8px;padding-bottom:4px;border-bottom:1px solid var(--line)}
h3{font-size:15px;margin:18px 0 6px}h4{font-size:13px;margin:12px 0 4px}a{color:var(--link)}
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}.muted{color:var(--muted)}
.warn{color:var(--warn)}table{border-collapse:collapse;width:100%;font-size:12.5px}
th,td{border-bottom:1px solid var(--line);padding:3px 6px;text-align:left;vertical-align:top}
th{background:var(--head);position:sticky;top:0;cursor:pointer;white-space:nowrap}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.up{color:var(--up)}.down{color:var(--down)}
.m{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;overflow-wrap:anywhere}
.scroll{max-height:520px;overflow:auto;border:1px solid var(--line);border-radius:6px;margin:4px 0 10px}
svg.bars{max-width:100%;height:auto}svg.bars text{font-size:11px;fill:var(--fg)}svg.bars .val{fill:var(--muted)}ul.notes li{color:var(--warn)}
"""
JS = """
(function(){
function num(v){var x=parseFloat(v);return isNaN(x)?null:x;}
document.querySelectorAll('table.sortable').forEach(function(t){
  t.querySelectorAll('th').forEach(function(th,i){th.title='Sort';th.addEventListener('click',function(){
    var tb=t.tBodies[0],rows=Array.prototype.slice.call(tb.rows),asc=th.dataset.dir!=='asc';
    t.querySelectorAll('th').forEach(function(h){delete h.dataset.dir;});th.dataset.dir=asc?'asc':'desc';
    rows.sort(function(a,b){var x=a.cells[i].dataset.v||a.cells[i].textContent,y=b.cells[i].dataset.v||b.cells[i].textContent;
      var nx=num(x),ny=num(y);var c=(nx!==null&&ny!==null)?nx-ny:x.localeCompare(y,undefined,{numeric:true});return asc?c:-c;});
    rows.forEach(function(r){tb.appendChild(r);});});});});
})();
"""


def page(title, body):
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width, initial-scale=1"><title>{0}</title><style>{1}</style></head><body><main>'
            '<h1>{0}</h1>{2}</main><script>{3}</script></body></html>').format(esc(title), CSS, "\n".join(body), JS)


# --- main ------------------------------------------------------------------------------------------------------

def load_input(spec, ctx):
    label, eq, path = spec.partition("=")
    if not eq or not os.path.exists(path):
        label, path = None, spec
    if path.endswith(".json") and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get("wasm_size_report"):
            reps = d["reports"]
            if label and len(reps) == 1:
                reps[0]["label"] = label
            return reps
    if label is None:
        label = os.path.basename(os.path.normpath(path))
    return [analyze(label, path, ctx)]


def strip_for_json(reps):
    out = []
    for r in reps:
        r = dict(r)
        for part in ([r["native"]] if r.get("native") else []) + list(r.get("r2r") or []):
            part.pop("_data", None)
        out.append(r)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", metavar="[LABEL=]PATH")
    ap.add_argument("--out", required=True, help="output prefix: OUT.json, OUT.md, OUT.html")
    ap.add_argument("--mode", choices=["auto", "single", "diff", "matrix"], default="auto",
                    help="auto: 1 input single, 2 diff, 3+ matrix")
    ap.add_argument("--title", default=None)
    ap.add_argument("--top", type=int, default=40, help="rows per top-N table (default 40)")
    ap.add_argument("--br", choices=["computed", "shipped"], default="computed",
                    help="Brotli size: computed -q 11 (default) or the shipped .br when there is one")
    ap.add_argument("--no-brotli", action="store_true", help="skip computing Brotli (shipped .br still read)")
    ap.add_argument("--attr-br", action="store_true",
                    help="also Brotli each IL assembly image and each assembly's R2R code standalone (slower)")
    ap.add_argument("--symbols", action="append", help="dotnet.native.js.symbols to try (repeatable)")
    ap.add_argument("--nuget", action="append", help="extra NuGet package roots to search for runtime-pack symbols")
    ap.add_argument("--rules", help="native grouping rules: REGEX<TAB>GROUP per line, before the built-in ones")
    ap.add_argument("--base-variant", help="matrix: show each cell's change against this variant")
    a = ap.parse_args(argv)
    ctx = Ctx(a)
    if not ctx.backend and not a.no_brotli:
        ctx.notes.append("Brotli n/a: no brotli Python module and no brotli CLI on PATH (pip install brotli, or "
                         "install the brotli CLI); gzip and raw sizes are still exact")
    reps = []
    for spec in a.inputs:
        reps += load_input(spec, ctx)
    mode = a.mode
    if mode == "auto":
        mode = "single" if len(reps) == 1 else "diff" if len(reps) == 2 else "matrix"
    if mode == "diff" and len(reps) < 2:
        sys.exit("diff needs two inputs")
    title = a.title or {"single": "wasm size: {}".format(reps[0]["label"]),
                        "diff": "wasm size: {} → {}".format(reps[0]["label"], reps[-1]["label"]),
                        "matrix": "wasm size matrix ({} builds)".format(len(reps))}[mode]
    h, md = [], ["# " + title, ""]
    diffs = []
    if mode == "single":
        render_single(reps[0], ctx, h, md)
    elif mode == "diff":
        for r in reps[1:]:
            d = diff(reps[0], r, a.top)
            diffs.append(d)
            render_diff(d, h, md, a.top)
        for r in reps:
            render_single(r, ctx, h, [])
    else:
        render_matrix(reps, a.base_variant, h, md)
    notes = list(ctx.notes)
    notes.append("Brotli: {} ({}); gzip -9 (Python gzip)".format(
        "shipped .br where present, computed -q 11 otherwise" if a.br == "shipped" else "computed -q 11",
        ctx.backend or "n/a"))
    h.append("<h2>Notes</h2><ul class=\"notes\">{}</ul>".format("".join("<li>{}</li>".format(esc(n)) for n in notes)))
    h.append("<p class=\"muted\">wasm-size-report.py v{}, {} input(s), mode {}.</p>".format(VERSION, len(reps), mode))
    md += ["## Notes", ""] + ["- " + n for n in notes] + [""]
    out = os.path.abspath(re.sub(r"\.(html|md|json)$", "", a.out))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out + ".json", "w", encoding="utf-8", newline="\n") as f:
        json.dump({"wasm_size_report": VERSION, "mode": mode, "reports": strip_for_json(reps), "diffs": diffs,
                   "notes": notes}, f, indent=1)
    with open(out + ".md", "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(md) + "\n")
    text = page(title, h)
    with open(out + ".html", "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    for r in reps:
        t = totals(r, True)["total"]
        print("{}: loaded {} raw, {} Brotli ({}s)".format(r["label"], fmt(t["raw"]), fmt(t["br"]), r.get("seconds")),
              file=sys.stderr)
    print("wrote {0}.json, {0}.md, {0}.html ({1:.0f} KB)".format(out, len(text.encode("utf-8")) / 1024), file=sys.stderr)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
