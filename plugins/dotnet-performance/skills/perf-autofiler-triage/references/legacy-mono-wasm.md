# Legacy: Mono wasm lanes and harness/data-gap artifacts

This material is from 2026 investigations of the Mono wasm lanes (`CompilationMode=wasm`, no `RuntimeType`).
It still applies when a regression follows a data gap or a dotnet/performance change.

## Data gaps

**Data gaps are a common cause of false positives.** Perf runs break for a while (new TFM unsupported by BDN, workload unavailable for a new SDK preview, pool change). When they resume with different tooling, the autofiler compares new-methodology numbers to an old baseline.

1. Compare baseline run date vs compare run date. A gap over 2 weeks needs an explanation.
2. Look for dotnet/performance changes in the gap:

```bash
gh pr list --repo dotnet/performance --state merged \
  --search "merged:2025-12-01..2026-03-01" --limit 50 --json number,title,mergedAt
gh search prs --repo dotnet/performance "net11 OR net12 OR TFM OR framework" --merged --sort updated --limit 20
gh search prs --repo dotnet/performance "BenchmarkDotNet OR BDN OR benchmark-main" --merged --sort updated --limit 20
```

## dotnet/performance changes that cause false regressions

| Change | Impact | How to detect |
|---|---|---|
| BDN version upgrade | Measurement methodology shift | PR touching the BDN version in `Directory.Build.props` |
| Entry point change | Different runtime initialization | `test-main.js` → `benchmark-main.mjs` (early 2026) |
| SDK type change | Different build pipeline | `Microsoft.NET.Sdk` → `Microsoft.NET.Sdk.WebAssembly` |
| Trimming config | Different code linked | `PublishTrimmed` changes |
| Machine pool change | Different hardware baseline | Helix queue changes in YAML |
| Runtime args removed | Different execution mode | `--interpreter-pgo`, `--disable-on-demand-gc` |
| Overhead evaluation | Every result shifts by a constant | `PERFLAB_EVALUATE_OVERHEAD`, `EvaluateOverhead` in BDN DisplayInfo |

Key paths in dotnet/performance: `src/benchmarks/micro/Serializers/WasmOverridePacks.targets` (runtime pack selection), `src/benchmarks/micro/wasm/` (entry points), `eng/performance/` (CI scripts, Helix job definitions), `Directory.Build.props` and `global.json` (BDN and SDK versions).

**Definitive test:** the baseline ran the old methodology, the compare ran the new one, and the runtime commits in between have no relevant change. Then it's an infrastructure artifact. Re-baseline.

## Mono-specific patterns

- **"Only SIMD benchmarks regressed"**: check `PackedSimd.IsSupported` and the v128 instruction count in `dotnet.native.wasm`. If the count drops to 0, SIMD was disabled by a build-config regression (see `wasm-binary-analysis`).
- **"Everything regressed 100×+"**: almost always a methodology change (entry point or SDK type).
- **"Only `CompilationMode=wasm` regressed, `jit` stable"**: wasm-specific. Check the Mono interpreter, jiterpreter and emscripten changes.
- **Small regressions everywhere**: machine pool change, GC config, an emscripten bump, or a hot-path runtime change. Needs bisection, preferably interleaved A/B on a quiet machine.

## Classification tree (data-gap era)

```
Data gap > 2 weeks?
├── yes → dotnet/performance changes in the gap?
│   ├── methodology change → INFRASTRUCTURE ARTIFACT (re-baseline)
│   └── none → investigate why runs were missing, then runtime changes
└── no → dotnet/performance changes in the window?
    ├── methodology change → INFRASTRUCTURE ARTIFACT
    └── none → investigate runtime changes
```
