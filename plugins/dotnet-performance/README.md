# dotnet-performance

Performance benchmarking and micro-benchmark skills for .NET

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

Triage performance regression issues auto-filed in dotnet/perf-autofiling-issues on any lab lane - native CoreCLR (x64/arm64/x86, Windows/Linux/macOS, tiered, runtimeasync, r2r_interpreter), wasm CoreCLR R2R/composite/interpreter and Mono. USE FOR "investigate perf-autofiling issue", "is this regression real", finding the exact lab step and commit, classifying a regression's shape (constant shift vs proportional vs per-partition plateau vs layout flip), pulling lab data from the dotnetperf Kusto cluster for the issue's exact lane, comparing sibling lanes (arch, OS, config), checking confounders (perf-repo hash, machines, PGO data, V8 for wasm), separating BenchmarkDotNet overhead artifacts from real workload regressions per benchmark, ranking suspect commits, and drafting the analysis comment. DO NOT USE FOR running benchmarks locally (use runtime-performance or wasm-r2r-local-repro), wasm binary diffs (use wasm-binary-analysis), or CI test failures (use ci-analysis).

**References:**
- [case-studies.md](skills/perf-autofiler-triage/references/case-studies.md)
- [kql-templates.md](skills/perf-autofiler-triage/references/kql-templates.md)
- [legacy-mono-wasm.md](skills/perf-autofiler-triage/references/legacy-mono-wasm.md)

### [wasm-binary-analysis](skills/wasm-binary-analysis/SKILL.md)

Analyze WebAssembly binaries from .NET WASM builds with wasm-objdump, wasm-tools and a normalized function-level diff. USE FOR comparing dotnet.native.wasm across runtime pack versions, verifying SIMD instruction presence, diagnosing execution mode changes, file size forensics, checking whether CoreCLR R2R / R2R-composite wasm codegen changed between two builds (wat-diff), and spotting BenchmarkDotNet harness codegen changes. DO NOT USE FOR building WASM apps from scratch or running benchmarks.

## Agents

### [WasmPerfInvestigator](./agents/WasmPerfInvestigator.agent.md)

Investigate WASM microbenchmark performance regressions reported by the dotnet/performance auto-filer, for both CoreCLR R2R / R2R-composite and Mono wasm lanes. USE FOR: triaging perf-autofiling-issues, correlating regressions to runtime, engine or infrastructure changes, A/B-testing JIT/crossgen2 suspects, bisecting runtime pack versions, differentiating real regressions from measurement artifacts (BenchmarkDotNet overhead, harness, lab state). DO NOT USE FOR: general .NET performance work (use runtime-performance skill), autofiled regressions on native CoreCLR/Mono lanes (use the perf-autofiler-triage skill directly; it is lane-neutral), writing benchmarks from scratch.
