---
name: wasm-binary-analysis
description: Analyze WebAssembly binaries from .NET WASM builds with wasm-objdump, wasm-tools and a normalized function-level diff. USE FOR comparing dotnet.native.wasm across runtime pack versions, verifying SIMD instruction presence, diagnosing execution mode changes, file size forensics, checking whether CoreCLR R2R / R2R-composite wasm codegen changed between two builds (wat-diff), and spotting BenchmarkDotNet harness codegen changes. DO NOT USE FOR building WASM apps from scratch or running benchmarks.
---

# WASM Binary Analysis

Analyze WebAssembly binaries produced by .NET WASM builds to verify SIMD support, compare versions, and diagnose regressions at the binary level.

## Prerequisites

| Requirement | Details |
|---|---|
| `wabt` | WebAssembly Binary Toolkit — install via `npm install -g wabt` or `apt install wabt` |
| `wasm-tools` | Optional, preferred printer for `scripts/wat-diff.py` and `scripts/payload-diff.py` (`cargo install wasm-tools`) |
| .NET SDK | With `wasm-tools` workload installed (`dotnet workload install wasm-tools`) |
| Runtime packs | Downloaded from NuGet or present in SDK `packs/` directory |

## Key Files in a WASM Runtime Pack

The `Microsoft.NETCore.App.Runtime.Mono.browser-wasm` nupkg contains:

```
runtimes/browser-wasm/native/
  dotnet.native.wasm          ← Main native binary (interpreter + runtime + CoreLib AOT)
  dotnet.native.js             ← JS glue code
  dotnet.native.worker.mjs     ← Web worker support
runtimes/browser-wasm/lib/net{X}.0/
  System.Private.CoreLib.dll   ← Managed CoreLib
  System.*.dll                 ← Framework assemblies
```

## Extracting Runtime Packs

### From NuGet (any version)

```bash
# List available versions from the NuGet flat container API
curl -s "https://api.nuget.org/v3-flatcontainer/microsoft.netcore.app.runtime.mono.browser-wasm/index.json" | jq '.versions[-10:]'

# Download a specific version
curl -LO "https://api.nuget.org/v3-flatcontainer/microsoft.netcore.app.runtime.mono.browser-wasm/{VERSION}/microsoft.netcore.app.runtime.mono.browser-wasm.{VERSION}.nupkg"

# Extract native files
unzip -o *.nupkg -d pack-{VERSION}
```

### From dnceng Azure DevOps feed (preview builds)

```bash
# For preview/daily builds not yet on nuget.org
FEED="https://pkgs.dev.azure.com/dnceng/public/_packaging/dotnet10/nuget/v3/flat2"
curl -s "$FEED/microsoft.netcore.app.runtime.mono.browser-wasm/index.json" | jq '.versions[-10:]'
```

### From installed SDK

```bash
# Find installed packs
ls $DOTNET_ROOT/packs/Microsoft.NETCore.App.Runtime.Mono.browser-wasm/
```

### Finding Versions for a Time Window

When bisecting, you need to map a date range to specific SDK or runtime pack versions. The NuGet feed gives you version strings but not dates. To correlate:

- **`eng/Version.Details.xml`** in dotnet/runtime or dotnet/performance — tracks which dependency versions were used at any point in time. Use `git log` with `--after`/`--before` on this file to find what versions were active during the regression window.
- **Daily prerelease SDKs** are published to dotnet NuGet feeds and can be installed with `dotnet-install` by version number. This is much faster than building runtime from source.
- **NuGet package timestamps** — the flat container API doesn't expose dates, but the package metadata endpoint does. Use the catalog API or check Azure DevOps build history to correlate versions to dates.

## Analysis Commands

### SIMD Instruction Count

The single most useful diagnostic. If SIMD count drops to 0, SIMD was disabled (build config regression).

```bash
# Count all SIMD (v128) instructions
wasm-objdump -d dotnet.native.wasm | grep -c 'v128\.'

# Typical healthy count: ~900-1000 v128 instructions
# Zero count = SIMD disabled (critical regression)
```

### Compare Two Versions

```bash
# Side-by-side comparison
echo "=== Version A ==="
wasm-objdump -d pack-A/runtimes/browser-wasm/native/dotnet.native.wasm | grep -c 'v128\.'
ls -la pack-A/runtimes/browser-wasm/native/dotnet.native.wasm

echo "=== Version B ==="
wasm-objdump -d pack-B/runtimes/browser-wasm/native/dotnet.native.wasm | grep -c 'v128\.'
ls -la pack-B/runtimes/browser-wasm/native/dotnet.native.wasm
```

### SIMD Instruction Breakdown

```bash
# Breakdown by SIMD instruction type
wasm-objdump -d dotnet.native.wasm | grep 'v128\.' | sed 's/.*: //' | awk '{print $1}' | sort | uniq -c | sort -rn | head -20
```

### Full Disassembly Search

```bash
# Find specific function implementations
wasm-objdump -d dotnet.native.wasm | grep -A 5 'PackedSimd'

# Export function list
wasm-objdump -x dotnet.native.wasm | grep '<.*>' | head -50

# Convert to text format for detailed inspection
wasm2wat dotnet.native.wasm -o dotnet.native.wat
grep -c 'v128' dotnet.native.wat
```

### File Size Comparison

```bash
# Quick size comparison across versions
for d in pack-*/; do
  ver=$(basename "$d" | sed 's/pack-//')
  size=$(stat -f%z "$d/runtimes/browser-wasm/native/dotnet.native.wasm" 2>/dev/null || stat -c%s "$d/runtimes/browser-wasm/native/dotnet.native.wasm")
  echo "$ver: $size bytes ($(echo "scale=1; $size/1048576" | bc)MB)"
done
```

## Interpreting Results

### SIMD Verification Matrix

| v128 count | File size | Diagnosis |
|---|---|---|
| ~900-1000 | ~35-40MB | Healthy — SIMD enabled, normal build |
| 0 | ~30-35MB | **SIMD disabled** — check `WasmEnableSIMD`, `-msimd128` flag |
| ~900-1000 | Significantly larger | Extra code linked — check trimming config |
| Same across versions | Same across versions | No runtime change — regression is infrastructure/methodology |

### Common Build Flags

These flags control WASM binary output in dotnet/runtime:

| Flag | Default | Effect |
|---|---|---|
| `WasmEnableSIMD` | `true` | Enables SIMD intrinsic transform in interpreter |
| `-msimd128` | Set when SIMD enabled | Emscripten flag enabling WASM SIMD |
| `PublishTrimmed` | Varies | Affects binary size and linked code |
| Emscripten version | `3.1.56` (as of .NET 10) | Codegen differences between versions |

### dotnet/runtime Source Locations

| Path | Purpose |
|---|---|
| `src/mono/mono/mini/interp/transform-simd.c` | SIMD intrinsic transform (MINT_SIMD opcodes) |
| `src/mono/mono/mini/interp/interp-simd.c` | SIMD execution |
| `src/mono/mono/mini/interp/interp.h` | `INTERP_OPT_SIMD` flag in `INTERP_OPT_DEFAULT` |
| `src/mono/mono/mini/interp/transform.c` | Main interpreter transform |
| `src/mono/browser/runtime/` | JS interop and browser host |

## Swapping Runtime Packs for Bisection

To test a specific runtime pack version with your current SDK:

```bash
SDK_VERSION=$(dotnet --version)
PACK_DIR="$DOTNET_ROOT/packs/Microsoft.NETCore.App.Runtime.Mono.browser-wasm/$SDK_VERSION"

# Backup original
cp -r "$PACK_DIR" "${PACK_DIR}.bak"

# Swap in files from downloaded nupkg
cp pack-{VERSION}/runtimes/browser-wasm/native/* "$PACK_DIR/runtimes/browser-wasm/native/"

# Rebuild your app
dotnet publish -c Release

# Restore original when done
rm -rf "$PACK_DIR"
mv "${PACK_DIR}.bak" "$PACK_DIR"
```

## Codespace-Based Bisection

Shared machines introduce variance that can mask or fabricate small regressions. For definitive bisection, use a dedicated GitHub Codespace.

### Creating the Codespace

```bash
# 16-core gives consistent results; 4-core is too noisy for <1.5x regressions
gh codespace create --repo dotnet/runtime --machine largePremiumLinux \
  --devcontainer-path .devcontainer/devcontainer.json

# IMPORTANT: Use the default devcontainer, NOT .devcontainer/wasm/
# The wasm devcontainer lacks SSHD needed for SSH-based workflows
```

### Environment Setup

The default devcontainer is missing tools needed for WASM work:

```bash
# Node.js (required for WASM benchmark execution)
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt-get install -y nodejs

# Chrome shared libraries (required for browser-wasm tests)
sudo apt-get install -y libglib2.0-0 libnss3 libnspr4 libdbus-1-3 \
  libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libxkbcommon0 \
  libxcomposite1 libxdamage1 libxrandr2 libgbm1 libpango-1.0-0 \
  libcairo2 libasound2

# wabt for binary analysis
npm install -g wabt
```

### Installing Multiple SDK Versions Side-by-Side

```bash
# Install specific SDK versions for comparison
# Use dotnet-install.sh (already in dotnet/runtime repo)
export DOTNET_ROOT=$HOME/.dotnet

# Install baseline SDK
./eng/common/dotnet-install.sh --version 10.0.100-preview.3.25201.16
dotnet workload install wasm-tools

# Install comparison SDK  
./eng/common/dotnet-install.sh --version 10.0.100-preview.4.25258.1
dotnet workload install wasm-tools
```

### Interleaved A/B Testing

Run baseline and comparison alternately to eliminate thermal throttling and background process drift:

```bash
#!/bin/bash
# interleaved-bisect.sh — eliminates systematic drift
BASELINE_PACK="pack-baseline"
COMPARE_PACK="pack-compare"
ROUNDS=5
WARMUP=5
ITERATIONS=10000000

for round in $(seq 1 $ROUNDS); do
  echo "=== Round $round ==="
  
  # Swap in baseline pack
  cp "$BASELINE_PACK/runtimes/browser-wasm/native/"* "$PACK_DIR/runtimes/browser-wasm/native/"
  dotnet publish -c Release -o out-baseline 2>/dev/null
  echo -n "Baseline: "
  node --experimental-vm-modules run-benchmark.mjs out-baseline $WARMUP $ITERATIONS
  
  # Swap in comparison pack  
  cp "$COMPARE_PACK/runtimes/browser-wasm/native/"* "$PACK_DIR/runtimes/browser-wasm/native/"
  dotnet publish -c Release -o out-compare 2>/dev/null
  echo -n "Compare:  "
  node --experimental-vm-modules run-benchmark.mjs out-compare $WARMUP $ITERATIONS
done

# Use median of all rounds, not mean (outlier-resistant)
```

### Interpreting Codespace Results

| Variance (CoV) | Verdict |
|---|---|
| <3% | High confidence — results are reliable |
| 3-7% | Moderate — differences <10% may be noise |
| >7% | Unreliable — check for background processes, try larger machine |

If baseline and comparison results overlap across 5 interleaved rounds → **no runtime regression** (the auto-filed issue is an infrastructure artifact).

## CoreCLR R2R wasm: is the generated code actually different?

For CoreCLR browser-wasm, crossgen2 emits wasm for R2R code: one image per assembly (`R2RType=r2r`) or one composite for the whole app (`r2r_composite`). When a perf step lines up with a JIT/crossgen2 change, answer "did the hot code change?" before theorizing.

### Size and function counts

```bash
wasm-objdump -h A.wasm | grep -E ' (Code|Function|Data) '    # section sizes and counts
wasm-objdump -h B.wasm | grep -E ' (Code|Function|Data) '
```

A large jump in Code size or function count (more dependencies rooted, bigger composite) can change engine behavior even when the hot functions are identical. #82538 was a V8 bug triggered by a larger composite.

### Normalized function-level diff

`scripts/wat-diff.py` (under `<skill-dir>`, the directory containing this SKILL.md) prints both modules (`wasm-tools print`, falling back to `wasm2wat`), normalizes index and offset noise (function/type/global indices, `offset=`, and `i32/i64.const` unless `--keep-consts` is passed), and compares function bodies by name:

```bash
python3 <skill-dir>/scripts/wat-diff.py A.wasm B.wasm --list 20          # counts + names that differ / were added / removed
python3 <skill-dir>/scripts/wat-diff.py A.wasm B.wasm --filter 'ILogB|Perf_Reader'
python3 <skill-dir>/scripts/wat-diff.py A.wasm B.wasm --show 'Runnable_0__Overhead$'   # unified diff
python3 <skill-dir>/scripts/wat-diff.py A.wasm B.wasm --all > full.txt   # every differing/renamed/added/removed name
```

Added and removed functions that are really renames are reported as `renamed` pairs, with a flag when the body differs. A pair has the same name once numbers are ignored, or a unique identical body. When a new PInvoke stub appears, the generated stubs after it are renumbered (`..._PInvoke_96_0` → `_97_0`); without pairing they look like dozens of unmatched functions (#83354). `--no-renames` turns pairing off. `--list`/`--top` lists say how many entries they hide; `--all` prints everything, untruncated.

How to read the result:
- **Hot benchmark functions identical** → codegen didn't change them. Look at the engine, harness, size thresholds or lab machines instead.
- **Only BenchmarkDotNet harness functions differ** (`Runnable_N__Overhead`, `OverheadActionUnroll`, `WorkloadActionUnroll`) → suspect a BDN overhead artifact. Confirm with `perf-autofiler-triage`'s `bdn-overhead-check.py`. In #82841, `Runnable_0__Overhead` lost its virtual-IP prolog store (`i32.store offset=4`) and the overhead loop got about 3 ns/op cheaper.
- **Many functions differ by one repeated pattern** (a prolog/epilog store, a helper call) → a cross-cutting JIT change. Its cost is per call, so it shows up as a constant shift on tiny benchmarks.
- **No name section, no name matching.** Unnamed functions are matched by index (`#N`), which is only meaningful for near-identical modules. Lab-style R2R composites (`--wasm-debug-info=none`) have no names; wat-diff warns when most functions are unnamed and stops if you asked for `--filter`/`--show`. Rebuild with `wasm-r2r-local-repro`'s `r2r-compile.py --names`, or diff the JIT's per-method listings instead (JitDisasm + `dasm-changed-methods.py --ops`, same skill).

### The runtime (dotnet.native.wasm): diff by symbol

`dotnet.native.wasm` has no name section, and functions come and go between builds, so index matching is meaningless. The runtime pack ships `dotnet.native.js.symbols` (`index:name`). With it, wat-diff names functions and call targets, and strips emscripten's unstable duplicate-name suffixes (`~CLRException()_14988`):

```bash
python3 <skill-dir>/scripts/wat-diff.py pre/native/dotnet.native.wasm post/native/dotnet.native.wasm \
    --symbols pre/native/dotnet.native.js.symbols post/native/dotnet.native.js.symbols --top 20
python3 <skill-dir>/scripts/wat-diff.py ... --symbols ... --show '^InvokeManagedMethod\('
```

`--top N` lists the functions with the largest instruction-count change and marks two costly patterns:
- **`+shadow-stack frame in prologue`:** B sets up a `__stack_pointer` frame on entry that A didn't. Every call pays it.
- **`inlined (callee gone from B): X`:** the function called X in A, and X no longer exists in B.

Both together is the #83228 signature. `GetCookieForManagedMethod` was inlined into `InvokeManagedMethod` (67 → 122 instructions), and its `MetaSig` local put a frame on every interp→R2R call.

### Whole payloads: did the code under test change?

`scripts/payload-diff.py` compares two extracted runtime payloads component by component. Use the lab's own builds (`perf-lab-probe`'s `lab-payload.py`, internal) or two local runtime packs (`.../runtimes/browser-wasm`):

```bash
python3 <skill-dir>/scripts/payload-diff.py pre/ post/ [--runtime-top 20] [--r2r-top 3] [--json] [--quick]
```

- **Runtime:** `dotnet.native.wasm`, compared function by function by symbol.
- **R2R images:** `native/r2r/*.wasm`, one per framework assembly, compared function by function after wat-diff's normalization. Raw code bytes differ between builds even when nothing changed: in #83228, 20 images were identical only after normalization.
  - **The perf lab's wasm R2R lanes don't run these images.** dotnet/performance publishes the benchmark app with `PublishReadyToRun` + `PublishTrimmed`, so crossgen2 recompiles the trimmed framework at publish time. The R2R rows say whether the framework's codegen changed in general. For the code the lab ran, use the publish-shaped 2×2 compile in `wasm-r2r-local-repro` (§6b).
- **IL:** `lib/**/*.dll`, compared with the build stamps (timestamp, MVID, debug ids) zeroed. Layout shifts still make many differ, so only size changes are listed.
- **Runtime layout:** one line with `dotnet.native.wasm`'s initial `__stack_pointer` (and mod 64), data size/end and table size.
- Composite images aren't in the payload; build them with `wasm-r2r-local-repro`.
- About a minute for a full pack with `wasm-tools`; `--quick` skips the normalized compare.

Reading it:
- **Runtime changed:** the runtime (transitions, helpers, interpreter) is a candidate on every lane. Confirm the libraries' side with the publish-shaped compile, not the prebuilt R2R rows.
- **R2R code changed, runtime identical:** the JIT or the library source probably changed what the lab compiled too. Confirm with the publish-shaped compile.
- **Nothing but stamps and index noise:** the engine, the harness or the lab.

### Static layout across many builds

`scripts/wasm-layout.py` prints one row per module: the initial `__stack_pointer` with its residue mod 16 and mod 64, data bytes, data end, segment count, globals and table size, plus the deltas to the previous row. It answers "did the runtime's statics or stack alignment move at this step?" For lab builds, fetch only the runtime with `perf-lab-probe`'s `lab-payload.py --include 'native/dotnet\.native\.wasm$'`.

```bash
python3 <skill-dir>/scripts/wasm-layout.py sp/b1 sp/b2 sp/b3        # payload dirs or .wasm files, in build order
python3 <skill-dir>/scripts/wasm-layout.py sp/b1 --segments          # every data segment's offset and size
```

`__stack_pointer` is the global named so in the name section, or else the first defined mutable i32 global, which is where emscripten puts it. The stack grows down from it, so its residue is the starting alignment of every shadow-stack frame. Across #83228's and #83390's steps it went 3277552 → 3277264 → 3277296 (mod 64: 48 → 16 → 48). The `r2r` lane regressed at both steps, so stack alignment alone doesn't explain them.

`--correlate SERIES.tsv --lane interp|r2r|r2r_composite|REGEX` sets those values against a lane's level per build. The input is a KQL 11 series, and the module directories must be named by lab build, as lab-payload names them. It marks builds more than `--slow-pct` (default 5%) above the median level as slow. It then lists, for the exact SP, mod 16 and mod 64, how many slow and normal builds share each value, and names the value that holds exactly the slow builds. On #83858's interpreter lane that was exact SP 3277104: 6/6 slow builds and 0/12 normal, while mod 64 = 48 also held 9 normal builds. Lab probes later showed that what matters there is 304 mod 4096, a residue the script doesn't print.

```bash
python3 <skill-dir>/scripts/wasm-layout.py sp/* --correlate series.tsv --lane interp
```

### R2R code that silently falls back to the interpreter

A >10× cliff on a subset of tests in an R2R lane often means R2R code was rejected or the call went through `WasmR2RToInterpreterThunk` (wrong generic instantiation, missing dependency). Check the R2R image for the method (`--filter` with its mangled name). If it's missing or never called, trace the calls live with a CDP-capable wasm debugger by breaking on the thunk functions.

## Quick Reference

```bash
# One-liner: "Is SIMD working in this wasm?"
wasm-objdump -d dotnet.native.wasm | grep -c 'v128\.' | xargs -I{} echo "SIMD instructions: {}"

# One-liner: compare two packs
diff <(wasm-objdump -x packA/dotnet.native.wasm) <(wasm-objdump -x packB/dotnet.native.wasm) | head -40
```
