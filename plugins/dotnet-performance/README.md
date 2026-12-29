# dotnet-performance

Performance benchmarking and micro-benchmark skills for .NET, with an agent-driven ADX visualization canvas

## Installation

### Copilot CLI / Claude Code

Via marketplace:
```
/plugin marketplace add lewing/agent-plugins
/plugin install dotnet-performance@lewing-public
/plugin update dotnet-performance@lewing-public
```

Or install directly from GitHub (Copilot CLI only):
```
/plugin install lewing/agent-plugins:plugins/dotnet-performance
```

### VS Code (Preview)

Add the marketplace to your VS Code settings:

```jsonc
// settings.json
{
  "chat.plugins.enabled": true,
  "chat.plugins.marketplaces": ["lewing/agent-plugins"]
}
```

Then use `/plugins` in Copilot Chat to browse and install.

## Uninstall

```
# Copilot CLI / Claude Code
/plugin uninstall dotnet-performance@lewing-public

# VS Code: remove the marketplace entry from chat.plugins.marketplaces in settings.json
```

## Skills

### [perf-autofiler-triage](skills/perf-autofiler-triage/SKILL.md)

Triage performance regression issues auto-filed in dotnet/perf-autofiling-issues on any lab lane - native CoreCLR (x64/arm64/x86; tiered, runtimeasync, r2r_interpreter), wasm CoreCLR R2R/composite/interpreter and Mono. USE FOR "investigate perf-autofiling issue", "is this regression real", finding the exact lab step and commit, classifying a regression's shape (constant shift, proportional, per-partition plateau, layout flip), pulling dotnetperf Kusto data for the issue's lane, comparing sibling lanes, checking confounders (perf repo, machines, PGO data, V8), separating BenchmarkDotNet overhead artifacts from real workload changes, issues whose tests moved at several lab steps, improvement issues and their trade-off regressions, ranking suspect commits, and drafting the analysis comment. DO NOT USE FOR running benchmarks locally (use runtime-performance or wasm-r2r-local-repro), wasm binary diffs (use wasm-binary-analysis), or CI test failures (use ci-analysis).

**References:**
- [artifacts.md](skills/perf-autofiler-triage/references/artifacts.md)
- [case-studies.md](skills/perf-autofiler-triage/references/case-studies.md)
- [kql-templates.md](skills/perf-autofiler-triage/references/kql-templates.md)
- [legacy-mono-wasm.md](skills/perf-autofiler-triage/references/legacy-mono-wasm.md)

### [perf-lab-probe](skills/perf-lab-probe/SKILL.md)

Get real perf-lab numbers for a modified dotnet/runtime commit by queuing internal dotnet-runtime-perf probe runs, on any lane the lab runs (CoreCLR x64/arm64/x86 on Windows/Linux/macOS, wasm CoreCLR R2R/composite/interpreter, Mono). USE FOR A/B-testing a suspect commit or fix on the lab machines, confirming a regression that does not reproduce locally, bisecting V8 versions for a wasm regression, pinning or trimming the dotnet/performance side of a probe, waiting for probe results, finding a probe's Helix job ids, reading probe results from Kusto, cleaning up probe branches, and caching investigation artifacts (BDN reports, JIT variants, snapshots, d8, lab payloads) with perf-cache.py. Requires dnceng internal access (az login). DO NOT USE FOR first-pass triage of an autofiled issue (use perf-autofiler-triage), local A/B (use runtime-performance or wasm-r2r-local-repro), or public PR perf lanes (they give no comparable numbers).

**References:**
- [probe-recipes.md](skills/perf-lab-probe/references/probe-recipes.md)

### [performance-benchmark](skills/performance-benchmark/SKILL.md)

Generate and run ad hoc performance benchmarks to validate code changes. Use this when asked to benchmark, profile, or validate the performance impact of a code change in dotnet/runtime.

### [runtime-performance](skills/runtime-performance/SKILL.md)

Set up and run .NET micro-benchmarks locally using the same CI scripts that the dotnet/performance pipeline uses. Supports both CoreCLR and WASM (Mono) runtimes. Use when investigating performance regressions, running micro-benchmarks, building the runtime for benchmarking, patching BenchmarkDotNet for new .NET versions, or reproducing CI benchmark results locally.

### [wasm-binary-analysis](skills/wasm-binary-analysis/SKILL.md)

Analyze WebAssembly binaries from .NET WASM builds with wasm-objdump, wasm-tools and a normalized function-level diff. USE FOR comparing dotnet.native.wasm across runtime pack versions, verifying SIMD instruction presence, diagnosing execution mode changes, file size forensics, checking whether CoreCLR R2R / R2R-composite wasm codegen changed between two builds (wat-diff), and spotting BenchmarkDotNet harness codegen changes. DO NOT USE FOR building WASM apps from scratch or running benchmarks.

### [wasm-r2r-local-repro](skills/wasm-r2r-local-repro/SKILL.md)

Reproduce and A/B CoreCLR browser-wasm ReadyToRun (R2R / R2R composite) performance locally from dotnet/runtime builds. USE FOR isolating a suspect JIT or crossgen2 commit behind a wasm perf regression, building wasm cross-JIT variants with a commit reverted, compiling per-assembly or composite R2R wasm with crossgen2, running a BenchmarkDotNet-shaped harness (overhead vs workload) under corerun/Node, interleaved A/B timing, and getting the lab's exact d8 version. DO NOT USE FOR triaging an autofiled issue from scratch (use perf-autofiler-triage first), Mono wasm (use runtime-performance), or getting numbers from the real perf lab (use perf-lab-probe).

**References:**
- [lab-faithful-setups.md](skills/wasm-r2r-local-repro/references/lab-faithful-setups.md)

### [wasm-size](skills/wasm-size/SKILL.md)

Size reports for published browser-wasm .NET apps. Covers per-asset raw/gzip/Brotli by category (native runtime, R2R, Webcil/IL, ICU, JS/boot), attribution inside dotnet.native.wasm (functions via .symbols), R2R images (by assembly and kind via the crossgen2 name section) and IL (per assembly, namespace and type via a metadata walk), diffs of two publishes, and apps x variants matrices, as JSON, Markdown and self-contained HTML. USE FOR "how big is this app", "what grew between these builds", "compare CoreCLR vs Mono / R2R vs no-R2R size", "which assemblies or functions dominate the download", size levers across macro-benchmark apps, a size report for a PR artifact. DO NOT USE FOR runtime performance (use runtime-performance or perf-autofiler-triage), codegen correctness diffs (use wasm-binary-analysis wat-diff), or why ILLink keeps a member (dependency graphs; see Related).

## Agents

### [WasmPerfInvestigator](./agents/WasmPerfInvestigator.agent.md)

Investigate WASM microbenchmark performance regressions reported by the dotnet/performance auto-filer, for both CoreCLR R2R / R2R-composite and Mono wasm lanes. USE FOR: triaging perf-autofiling-issues, correlating regressions to runtime, engine or infrastructure changes, A/B-testing JIT/crossgen2 suspects, bisecting runtime pack versions, differentiating real regressions from measurement artifacts (BenchmarkDotNet overhead, harness, lab state). DO NOT USE FOR: general .NET performance work (use runtime-performance skill), autofiled regressions on native CoreCLR/Mono lanes (use the perf-autofiler-triage skill directly; it is lane-neutral), writing benchmarks from scratch.
