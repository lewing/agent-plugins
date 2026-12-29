# Lab-faithful local setups

Use these when the corerun/Node harness in SKILL.md isn't faithful enough: different host (dotnet.js vs corerun), engine (d8 vs Node), trimming, or real BDN.

## What the lab runs

- BDN `CoreWasm` toolchain with `--wasmEngine <d8>` and `--wasmProcessTimeout 20`. The official lane is steady state (13–15 samples); the PR lane is ColdStart with one iteration.
- The app is built with dotnet/performance `MicroBenchmarks.Wasm.targets` plus `PERFLAB_WASM_READY_TO_RUN_COMPOSITE` for the composite lane. The payload comes from `build_wasm_coreclr_payload`, which needs `RestoreAdditionalProjectSources=$PAYLOAD/built-nugets`.
- 15 partitions, each its own BDN-generated app and composite, each on its own `PERFVIPERnnn` machine.
- The engine is d8 at `eng/testing/BrowserVersions.props` `<linux_V8Version>`, on linux-x64.
- `PERFLAB_EVALUATE_OVERHEAD=1`: BDN measures and subtracts the overhead loop.

## SDK publish via the in-tree sample (real dotnet.js host, d8)

From a dotnet/runtime worktree with a browser Release build:

```bash
P=$PWD/artifacts/bin
cd src/mono/sample/wasm/r2rbench   # Windows: use ..\..\..\..\..\dotnet.cmd below
../../../../../dotnet.sh publish -c Release -p:TargetArchitecture=wasm -p:TargetOS=browser \
  -p:RuntimeFlavor=CoreCLR -p:Nested_RuntimeFlavor=CoreCLR -p:WasmBuildOnlyAfterPublish=true \
  -p:PublishReadyToRun=true -p:PublishReadyToRunComposite=true \
  -p:Crossgen2SdkOverridePropsPath=$P/Crossgen2Tasks/Release/Microsoft.NET.CrossGen.props \
  -p:Crossgen2SdkOverrideTargetsPath=$P/Crossgen2Tasks/Release/Microsoft.NET.CrossGen.targets \
  -p:Crossgen2InBuildDir=$P/crossgen2_inbuild/wasm/Release Wasm.R2RBench.csproj
# run bin/publish/wwwroot with d8: $(python3 $S/get-d8.py <ver>) --module main.mjs (write a small d8 entry that imports dotnet.js)
```

A trimmed publish has hit an ILLink.Tasks restore cycle. Publish untrimmed, or pre-restore ILLink.Tasks.

## dotnet/performance harness (real BDN)

```bash
python3 scripts/benchmarks_ci.py --csproj src/benchmarks/micro/MicroBenchmarks.csproj -f net11.0 \
  --dotnet-path $SDK --wasm --wasm-runtime-flavor CoreCLR --wasm-ready-to-run[-composite] \
  --wasm-workload-source <feed> --run-isolated --bdn-artifacts out \
  --bdn-arguments="--category-exclusion-filter NoWASM --filter <pattern>"
```

See dotnet/performance `docs/benchmarking-workflow-dotnet-runtime.md` ("Run CoreCLR WASM ReadyToRun with a nightly or VMR SDK"). Use `--build-only` to inspect the generated app.

## Replay the lab payload (Linux x64, e.g. a 16-core codespace)

Download the lab's `BrowserWasmCoreCLR` payload artifact for a build, then run dotnet/performance's `build_wasm_coreclr_payload` and the exact `benchmarks_ci.py` command line from the Helix work item's console log. This answers "real code or lab hardware?". For #82538 it ran mechanically but didn't reproduce the Viper-specific slowdown.

## V8 flags for elimination

(These rule hypotheses out. To explain a difference, dump the machine code; see SKILL.md "Engine machine code".)

`--trace-wasm-inlining`, `--no-wasm-inlining`, `--no-wasm-inlining-call-indirect`, `--no-liftoff`, `--liftoff-only`, `--no-wasm-dynamic-tiering`, `--no-wasm-deopt`, `--prof --logfile=v8.log`. With Node pass them via `NODE_FLAGS=... run-corerun.py`. They help you eliminate hypotheses; they don't reproduce the lab's magnitude.

## Getting d8

`get-d8.py <version>` or `get-d8.py --from-runtime <runtime-repo> <sha>` downloads the official zip (`https://storage.googleapis.com/chromium-v8/official/canary/v8-{linux64,mac64,mac-arm64,win64}-{rel,dbg}-<ver>.zip`) into `~/.cache/v8/<os>-<flavor>-<ver>/` (`D8_CACHE` overrides) and prints the `d8`/`d8.exe` path. No Node or jsvu needed. `corerun.js` needs Node; d8 is for dotnet.js-hosted apps.
