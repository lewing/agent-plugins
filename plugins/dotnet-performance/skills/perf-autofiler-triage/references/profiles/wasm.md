# Lane profile: wasm (CoreCLR and Mono on V8)

Applies when the issue's lane has `CompilationMode:wasm` (`perf-issue-parse.py` prints `profile coreclr-wasm` or `mono-wasm`). Lanes on the Viper queue (`Ubuntu.2204.Amd64.Viper.Perf`, x64):

| Config bag | Lane |
|---|---|
| `wasm, RuntimeType:coreclr, R2RType:r2r` | CoreCLR R2R, one `.wasm` per assembly |
| `wasm, RuntimeType:coreclr, R2RType:r2r_composite` | CoreCLR R2R composite: one image per partition |
| `wasm, RuntimeType:coreclr` | CoreCLR interpreter: the control for R2R codegen effects |
| `wasm` (no RuntimeType), `wasm, AOT:true` | Mono interpreter / Mono AOT ([legacy-mono-wasm.md](../legacy-mono-wasm.md)) |

Work items: `wasm.x64.micro.<tfm>.Partition<N>`. Each partition is its own app (and, for composite, its own composite image) on its own machine.

## Confounders to check first (Step 3)

1. **The engine version.** Read `<linux_V8Version>` from `eng/testing/BrowserVersions.props` at both ends of the step. `commit-range-suspects.py --profile coreclr-wasm` prints it and flags a change. A V8 bump is a prime suspect. `RunConfigurationsJsEngine` in Kusto is usually empty.
2. **What the lab built the app with.** App-build changes (workload manifests, crossgen2 build tasks, wasm SDK targets) only matter if the lab uses them:
   ```bash
   python3 <skill-dir>/scripts/fetch-bdn-reports.py <JOB> --partitions 0 --prefix wasm.x64.micro.net12.0.Partition con/ --console
   grep -hE "installed workloads|PERFLAB_WASM_PACKAGE_VERSION|CROSSGEN2_TASKS|V8 version|READY_TO_RUN" con/*/console*.log | sort -u
   ```
   In #82852 there were no installed workloads, `PERFLAB_WASM_PACKAGE_VERSION=12.0.0-ci` and a crossgen2-tasks override on both sides, so #137527's workload-manifest change couldn't affect the lab.
3. **Lanes (KQL 4).** If R2R and composite move but the interpreter doesn't, look at R2R codegen of the benchmark *or the harness*. If every wasm lane moves, suspect V8, the harness or the machines.

## Wasm-specific shapes

- **Execution-mode cliff** (>10× on a subset): interpreter fallback (R2R code rejected or missing), SIMD off. Check with `wasm-binary-analysis` and R2R→interpreter thunk tracing (`wasm-r2r-local-repro` §4b).
- **Composite layout lottery** (#82852): `r2r_composite` only, all partitions, mixed sign, dispatch-heavy tests, multimodal history. Any CoreLib/JIT change reshuffles the composite image. Checklist:
  1. Lanes (KQL 4): only `r2r_composite` moves; `r2r` and the interpreter stay flat.
  2. Count up **and** down per lane (KQL 3 with `countif(R > 1.1)` / `countif(R < 0.9)`): similar numbers both ways.
  3. History (KQL 10): high CV and many level switches in composite vs `r2r` (#82852: `IterateFor<Int32>.IList` CV 0.27 / 14 switches vs 0.04 / 3).
  4. Mirror test on the recovery (KQL 6): only some tests return.
  5. No suspect touches the affected paths.

  If all hold, report a layout reshuffle and recommend closing; no local A/B.
- **Per-partition plateau** (#82538): engine or machine state on Viper. Local repro fails; go to a lab probe and V8 bisection.

## BDN overhead artifact on wasm

The overhead loop's `[NoInlining] Overhead()` call is compiled by the wasm JIT and then V8, so prolog changes move it. #137465 (one store removed from every prolog) dropped it from 3.30 to 0.17 ns/op (r2r) and 3.33 to 0.077 (composite). Measure per lane.

## Isolation tools (Step 4b)

- **Local A/B:** `wasm-r2r-local-repro`. Snapshot one browser build, build a wasm cross-JIT per suspect revert (~1 min each) or a CoreLib-only variant, generate a BDN-shaped harness for the regressed benchmarks, compile R2R/composite and run `ab-run.py`. Do its §4b sanity checks (R2R really running, steady state, magnitude vs the lab) before trusting timings.
- **Codegen:** `wat-diff.py` (`wasm-binary-analysis`) for the wasm the JIT emitted; `x64-asmdiffs.py` / `v8-dump-wasm-code.py` (`wasm-r2r-local-repro` "Engine machine code") for what V8 makes of it on x64. For a wasm JIT change, `wasm-jit-codegen-diff` (dotnet-runtime plugin) explains what per-method diffs can't show.
- **Lab:** `perf-lab-probe`, including `--v8` probes for engine bisection.
- **Pointless locally:** placement/layout effects (composite lottery, per-partition plateaus). A local non-repro proves nothing there.

## Pitfalls

- Rosetta x64 d8 and laptop timings produce noise that looks like signal.
- Filtered local BDN runs don't reproduce per-partition composites.
- The public PR lane (`/azp run runtime-wasm-perf`) runs one cold iteration on a subset. It doesn't give comparable numbers.
- Whole-job failures (e.g. NETSDK1112 payload flakes) mean missing data, not wrong data.

Case studies: #82841, #82851, #82852, #82538, #81299 in [case-studies.md](../case-studies.md).
