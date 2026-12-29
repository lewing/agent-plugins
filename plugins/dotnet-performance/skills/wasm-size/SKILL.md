---
name: wasm-size
description: Size reports for published browser-wasm .NET apps. Covers per-asset raw/gzip/Brotli by category (native runtime, R2R, Webcil/IL, ICU, JS/boot), attribution inside dotnet.native.wasm (functions via .symbols), R2R images (by assembly and kind via the crossgen2 name section) and IL (per assembly, namespace and type via a metadata walk), diffs of two publishes, and apps x variants matrices, as JSON, Markdown and self-contained HTML. USE FOR "how big is this app", "what grew between these builds", "compare CoreCLR vs Mono / R2R vs no-R2R size", "which assemblies or functions dominate the download", size levers across macro-benchmark apps, a size report for a PR artifact. DO NOT USE FOR runtime performance (use runtime-performance or perf-autofiler-triage), codegen correctness diffs (use wasm-binary-analysis wat-diff), or why ILLink keeps a member (dependency graphs; see Related).
---

# wasm size reports

`scripts/wasm-size-report.py` reads one or more published browser-wasm outputs and writes `OUT.json`, `OUT.md` and `OUT.html`. It is stdlib-only Python 3.7+ and works on Windows. The HTML is self-contained (inline CSS/SVG and a little sort JS), so `perf-autofiler-triage`'s `publish-artifact.py` can attach it to a PR.

```bash
S=<skill-dir>/scripts
python3 $S/wasm-size-report.py app=path/to/publish --out rep/app                         # one publish
python3 $S/wasm-size-report.py base=pub/a new=pub/b --out rep/a-vs-b                     # diff (first is the base)
python3 $S/wasm-size-report.py pizza/def=pub/p-def pizza/nw=pub/p-nw empty/def=... \
        --base-variant def --br shipped --out rep/matrix                                 # apps x variants
python3 $S/wasm-size-report.py rep/a-vs-b.json --out rep/a-vs-b                          # re-render saved JSON
```

On Windows, use `py -3` or `python` where these say `python3`.

## Inputs

- **PATH** can be any of these:
  - a `_framework` directory;
  - a publish directory: the script finds `**/_framework`, ignoring the publish root's own `dotnet.js`;
  - a file inside one;
  - a JSON this script wrote. JSON inputs re-render or re-diff without the publish on disk; keep them as the archived numbers.
- **LABEL** is `app/variant` for matrix mode. Mode `auto` picks: 1 input means single, 2 means diff, 3+ means matrix.

## What it measures

| Category | Assets |
|---|---|
| native | `dotnet.native.wasm` |
| r2r | `*.r2r.wasm` composite (CoreCLR) or per-assembly R2R |
| il | `<App>.components.wasm` (all Webcil in one WbIB bundle, .NET 12 CoreCLR), per-assembly Webcil `.wasm` (Mono) or `.dll`, satellite resources |
| icu | `icudt*.dat`, time zone data |
| js | `.js` / `.mjs` / boot JSON |
| other | source maps, `.pdb`, `.symbols`, anything else |

- **Sizes per asset:**
  - raw;
  - gzip -9;
  - Brotli: the same as `brotli -q 11 FILE` (the window is fitted to the input). It uses the `brotli` Python module if installed, else the `brotli` CLI, else it's reported as n/a and the report says so.
- **Brotli modes:**
  - `--br computed` (the default) compresses every asset the same way.
  - `--br shipped` uses the SDK's `.br` where there is one. That's faster for big matrices, and it's what the server sends.
  - They can differ by a few bytes. For example, pizza's `dotnet.native.wasm` is 1,309,173 computed vs 1,309,164 shipped.
- **Loaded totals** leave out source maps, `.pdb`/`.symbols`, and the ICU shards an `en` page doesn't fetch: with a sharded set, only `icudt_EFIGS` loads. Lead with loaded Brotli; it's closest to what users download.

## Attribution

Attributed sizes are raw bytes of code or images. Brotli of part of a file is only meaningful standalone; `--attr-br` adds it per IL assembly image and per assembly's R2R code.

- **Native:** functions of `dotnet.native.wasm`, named from `dotnet.native.js.symbols`.
  - **Where the symbols come from,** tried in order:
    1. next to the wasm;
    2. `--symbols FILE`;
    3. the NuGet cache's `microsoft.netcore.app.runtime*.browser-wasm` packs, matched by the hash of the pack's `dotnet.native.wasm`. Set `NUGET_PACKAGES` or pass `--nuget DIR` for other caches.
  - **Relinked natives** (`WasmBuildNative`, wasm-tools workload) need their own build's symbols: publish with `-p:WasmEmitSymbolMap=true`.
  - **Groups** (ICU, gc, interpreter, type loader, metadata, codeman/EH, stubs/interop, diagnostics, libc, mono runtime, ...) come from name rules. They are approximate: on the .NET 12 runtime they agree with link-map (object file) attribution on 79% of code bytes, and the rest falls into `runtime: other` or a neighbor. Per-function sizes and the top-function lists are exact.
  - `--rules FILE` adds `REGEX<TAB>GROUP` lines in front of the built-in rules.
- **R2R:** functions of each R2R image by owning assembly (from crossgen2's mangled prefixes, such as `S_P_CoreLib_` and `System_Text_Json_`) and by kind: method, exact generic, `__Canon`-shared generic, funclet, thunk/stub.
  - It also reports generic-definition totals and the largest functions.
  - This needs the image's name section. Shipped images have none, so publish once with `-p:PublishReadyToRunCrossgen2ExtraArgs=--wasm-debug-info=name` to attribute. The name section itself adds about 4 MB to pizza's image, so measure the download from the normal publish.
  - The data section (fixups, entry-point tables, GC/EH info; 2.08 MB in pizza) is reported as one number.
- **IL:** per assembly, from the WbIB bundle or the per-assembly files:
  - image, method-body bytes (headers, IL, EH clauses), the metadata stream and resources;
  - method-body bytes per namespace and per top-level type (nested types folded in), from a stdlib ECMA-335 table walk.
  - Webcil images are 432 bytes smaller than the PE `.dll` ILLink writes (header format), so compare like with like.

## Diff and matrix

- **Diff output:**
  - category deltas, loaded and published, Brotli first;
  - changed assets, matched by name without the publish fingerprint;
  - top movers: IL assembly images, R2R code by assembly and kind, R2R functions, native groups and native functions (by name).
  - Use `--top N` for longer lists.
  - Diffing a JSON against a fresh publish is the cheap way to check a change against an archived baseline.
- **Matrix output:**
  - loaded Brotli per app and variant, plus the change against `--base-variant`;
  - an inline-SVG stacked bar per build by category;
  - category tables, Brotli and raw.

## Validation (Dec 2026, .NET 12 alpha 26617)

Checked against the numbers from the earlier size investigations, on the same publishes:

- 32 macro-benchmark builds (8 apps × CoreCLR default / no-workload / invariant-globalization / Mono 11):
  - every category's raw and Brotli total, plus the loaded totals, matches the cross-app inventory: 416 of 416 values;
  - the earlier off-by-one cells were the CLI's stdin window, which is now fitted to the input.
- pizza R2R with names: code by kind and by all 45 assemblies matches the R2R codegen investigation exactly.
  - Its standalone Brotli per assembly is within 0.5%, because that investigation compressed its own crossgen2 replay, a slightly different image.
- Native computed Brotli (1,309,173) matches the native-retention investigation. The name-rule groups agree with its link-map components on 79% of bytes, as noted above.

## Lab tracking

As of Dec 2026, the performance lab doesn't track browser-wasm download size: no Kusto series records it. The size-on-disk series that exist are the iOS/Android HelloWorld SOD measurements. So:

- size checks are local, from publishes like the macro-benchmark apps';
- keep the JSON next to a report so later builds can be diffed against it;
- when publishing a report to a PR, follow `perf-autofiler-triage`'s `references/artifacts.md`. It covers when to use an artifact vs a comment, and data sensitivity: these reports contain local paths and asset names, so check `publish-artifact.py --dry-run` warnings.

## Related

- `wasm-binary-analysis`: `wat-diff.py` (did a function's code change, normalized) and `payload-diff.py`/`wasm-layout.py` (lab payload and data-segment layout).
- **Why ILLink keeps a member:** that needs `-p:_TrimmerDumpDependencies=true` and a dominator walk over the dependency graph, which this skill doesn't do.
- **Why native code is retained:** that needs a relink with `--emit-relocs` and a call/reloc graph. This skill only shows what's there and how big it is.
