# Solved cases (ground truth for the triage workflow)

Use these to calibrate: each one has a different lane, shape and kind of root cause.

## #78368: native single-test step, arch-specific trade-off (Windows x64)

- **Lane:** `x64 Windows {CompilationMode:Tiered, RunKind:micro}` (queue `Windows.11.Amd64.Viper.Perf`). One filed test: `System.Reflection.Invoke.Field_Set_class` 16.65 → 17.98 ns (+8%). The issue's range was `76c60b960a..58a829968e` (22 commits).
- **Step (KQL 1 + `TestName`):** flat at ~16.5 ns for weeks, then `129ada6e62` (16.75) → `f9b6d584af` (17.97), staying at ~17.8–18. Perf repo `7f0bad3b` on both sides. The `f9b6d584af` build was partial (14/15 partitions) but had the test. The real range is 5 commits; the step commit is #132630 "Use acquire reads for cast cache entries".
- **Sibling lanes (KQL 4, joined on commit):** Windows x64 tiered +7.2%, Windows x64 runtimeasync +6.3%; Linux x64 flat; arm64 (Windows, AzureLinux) **improved** ~7%; x86 noisy. Suite-wide (KQL 3) flat.
- **Verdict:** real, small, Windows-x64-specific regression from #132630, the flip side of an arm64 win (the read barrier `dmb ishld` became acquire loads). On x64 both forms are plain loads, so the cost is code shape or alignment: next steps are an x64 SPMI asmdiff of `CastCache.TryGet`'s callers and a Windows x64 A/B with `DOTNET_JitAlignLoops=0`.
- **Sibling issues** (same compare sha): #78550 / #78554, arm64 AzureLinux Reflection.Invoke *improvements* of 10–18% from the same step.
- **On the issue:** a reviewer suggested #132630; its author doubted an x64 effect; the bot's later lab bisection found `f9b6d58` (#132630).
- **Lessons:** native lanes give the same commit different `BuildName`s; filter on the exact config set (the runtimeasync lane shares queue and arch); an arch split in opposite directions points at memory-ordering or arch-specific codegen.

## #82840 / #82841: BDN overhead artifact (constant shift)

- **Lane:** `CompilationMode:wasm, R2RType:r2r, RuntimeType:coreclr`, Viper. #82841 had 188 regressions, #82840 had 42 with a wider baseline (same step).
- **Shape:** about +2.5 to +3 ns in *every* size band below 1 µs. The ratio fell from about 5× (<2 ns tests) to about 1.0 (>100 ns). Mostly Numerics/Vector/Interlocked tests, because only tiny benchmarks cross the autofiler's thresholds. Benchmarks with `OperationsPerInvoke > 1` didn't move.
- **Where:** all 15 partitions; both R2R lanes (`r2r` and `r2r_composite`). The CoreCLR interpreter lane didn't move.
- **Confounders:** perf-repo hash and V8 (15.7.112) were constant across the step.
- **Range:** 4 commits, `a6f96e58..0670977a`. Cause: dotnet/runtime#137465 ("[Wasm] Elide singleton virtual IP stores"). It removed a store from every non-EH method prolog, including BDN's empty `[NoInlining] Overhead()`.
- **Proof:** the Viper `*-report-full.json`. `OverheadActual` went from about 3.3 to 0.17 ns/op while `WorkloadActual` stayed flat, and BDN reports workload − overhead. (`bdn-overhead-check.py` → `overhead-artifact`.)
- **Verdict:** the bulk is a measurement artifact, not a product regression. But the same step also moved some workloads for real, which the first posted analysis missed. A later replay found them with the workload-movers list, and they were confirmed in the lab series:
  - Faster: GDV `*ClassVirtual`.
  - Slower: `Benchstone.BenchI.Ackermann.Test` went from 15.4 to 17.0 µs in both R2R lanes (interpreter flat), `PerfLabTests.DelegatePerf.DelegateInvoke` went up about 11% in r2r (and down about 8% in composite), and `Perf_FixedTimeEquals.*` went up about 25% in Partition12's raw workloads.

  The verified ground truth came from KQL 9: workload = reported + overhead, 3 builds per side, non-overlapping, >5% and >1 ns. It found 113 real workload regressions vs 386 improvements in r2r, and 294 vs 547 in composite. 27 regress in both lanes, the interpreter lane is flat, and there's no partition pattern.
  - Further confirmed: `ObjectStringIsString` +32%, `Count00LinqMethodX` +30%, `IfStatements.*` +24–26%, `Char_IsLower` +23%, `GenericGenericMethod` +17%, `Random.Next` +14%, and about 15 tiny tests +1–2 ns (`Enum.HasFlag` 4.0→6.2 ns).
  - **Attribution: #137465, not #136612.** Crossgen with each change reverted showed the regressed methods' code is identical with or without #136612; it differs only by #137465's removed virtual-IP store. The likely mechanism is V8 x64 compiling those functions differently, which fits the lane dependence. That's established at the codegen level only; a lab probe (#137465 reverted) would confirm it on Viper.
  - Lesson: one change can be *both* the artifact and real regressions. Isolate per benchmark (SKILL.md Steps 4 and 4b), not per issue.
- Posted analysis: dotnet/perf-autofiling-issues#82841 (comment 6954510747).

## #82851: same step as #82841, composite lane, mixed at scale

- **Lane:** `r2r_composite`, Viper, 1,275 filed tests. Same step as #82840/#82841: `20261113.4 → .5` (a6f96e58 → 0670977a). Perf repo and V8 unchanged. Neighbouring steps are flat.
- **Overhead:** 3.33 → 0.077 ns/op in composite (r2r is 3.30 → 0.17). Use per-lane values.
- **Filed tests:** about 1,132 overhead-only, about 92–95 real workload regressions, about 46–49 that are actually workload improvements.
- **Whole suite** (per-benchmark overhead, 3 runs vs 3): 200 regressions and 466 improvements in composite. The interpreter-lane noise floor is 51/44.
- **Viper probe** (control vs `0670977a` with #137465's fgwasm change reverted): it recovers ≥50% of the lab delta for 166 of 200 regressions (median 96%) and 402 of 466 improvements. **#137465 caused both the artifact and most real changes**: Vector2/3/4, `Enum.HasFlag`, `Random.Next`, Regex `Uri_IsMatch`, `BinaryReader`, `SortedSet.Min`, Ackermann, `CastingPerf2`.
- **Exceptions:** `EightQueens` isn't #137465 (likely #136612). About 12 Json reader regressions look like lab state: they don't reproduce on the probe control.
- **Mechanism:** the change only removes the virtual-IP store, so the composite-only swings in both directions come from V8 x64 compiling the shorter code differently. Not established at the engine level.
- **Traps found:**
  - The `1.5×|Δoverhead|` workload gate hid real <5 ns regressions; classification now uses the workload change itself.
  - KQL 9 with r2r's overhead values on composite: 307 regressions vs 212.
  - KQL 9's lane-wide constant faked 182 improvements for the 366 benchmarks with ~0 overhead/op.
  - Local composite timings were 10–70× off Viper: a fixed invokeCount wasn't in steady state, and fallback wasn't checked.

## #82852: composite layout lottery (not a code regression)

- **Lane:** `r2r_composite`, Viper. 5 filed tests (`IterateFor<Int32>.IList`, `ReadOnlySequenceTests<Byte>.FirstSpanTenSegments` / `IterateTryGetTenSegments`, `Sort<IntClass>.Array_ComparerClass`, `ImmutableArrayExtensions.SequenceEqual(ICollection)`), +16% to +67%.
- **Step:** `20261113.6 → .7` (d68a109cf9..ca14deab2f). It stayed for 13 builds, then "recovered" at `20261116.30` through unrelated commits.
- **Confounders clean:** same perf-repo hash and V8 (15.7.112). BDN overhead was flat (0.087 → 0.086 ns/op), so this isn't the #82841 artifact. `bdn-overhead-check.py` classifies all 5 as `workload-regression`: the time really is spent in the benchmarks' loops.
- **Signature:**
  - Composite only: `r2r` and the interpreter are flat for the same tests.
  - Mixed sign: 83 up vs 94 down in composite, vs 23/30 in r2r.
  - All 15 partitions.
  - Dispatch-heavy code.
  - Partial recovery: only 15 of 57 big regressions mirrored back.
  - Multimodal history: `IList` CV 0.27 with discrete levels 5.8k/8.3k/10.3k/12.1k in composite, vs CV 0.04 in r2r. KQL 10 was the decisive query.
- **Suspects:** #137490 (CoreLib ArrayPool) and #137332 (AssemblyNameFormatter, compiled into CoreLib). Neither touches the affected paths, but any CoreLib change reshuffles the composite. #137527 (workload manifest) is irrelevant: the console shows no installed workloads and a crossgen2-tasks override.
- **Verdict:** composite layout reshuffle; recommend closing as not actionable. Confidence: medium-high that it isn't a code regression, low on the engine mechanism. No local A/B: a placement effect won't reproduce on another host or engine.
- **Trap hit:** KQL 9's before window included the #82841 step and inflated the movers 83 → 245. Check that both windows are flat first.

## #82538: engine bug on the lab machines (proportional, per-partition plateau)

- **Lane:** `r2r_composite`, Viper. 294 regressions.
- **Shape:** proportional, about 1.25× flat across size bands.
- **Where:** the slow state was *per partition*. It came and went between runs and didn't follow a code change cleanly.
- **What failed:** local A/B builds, Node/d8 runs, Rosetta x64 d8 and a codespace payload replay never reproduced it. "V8 version ruled out" was declared from those local runs, and V8 turned out to be the cause.
- **What worked:** probe runs on the real lab machines (internal) to A/B builds, test a fix, then bisect V8 versions.
- **Root cause:** a V8 15.6.75 bug (memory.grow external-size accounting → full GCs, fixed upstream by V8 `8ee73dd96b`), triggered by #136769's larger composite. About 2.5 days with many dead ends.
- **Lessons:** check per-partition breakdown and engine version early. A non-reproducing environment rules nothing out.

## #81299: attributed by elimination, mechanism likely wrong

- **Lane:** `r2r_composite`, Viper. 1652 regressions, about 1.15× proportional.
- An analysis attributed it to #135440 by elimination, with a V8 inlining-budget mechanism that was inferred but never reproduced. It was published.
- #82538's investigation later showed the same Viper/V8 slow plateau, so the inlining theory was probably wrong.
- **Lesson:** elimination over commits isn't a mechanism. Say what was and wasn't established, and give a confidence level.

## Shape → hypothesis cheat sheet

| Shape (from `perf-issue-parse.py --summary` or KQL 3) | First hypothesis | Check next |
|---|---|---|
| Constant Δns across bands, ratio shrinks with size | Per-invocation constant: BDN overhead loop, call/prolog cost, harness | `bdn-overhead-check.py` on the step's reports |
| Flat ratio across bands, all partitions | Product codegen/runtime change, or engine version (wasm) | KQL 4 (lanes), suspects list, the profile's confounders |
| Thousands of tiny tests +3 ns **and** hundreds of real moves both ways at one JIT change | Overhead artifact plus real codegen effects from the same change | Per-benchmark split (Step 4), then a lab probe with the suspect reverted to attribute both groups (#82851) |
| One lane only (wasm composite, or one native OS/arch), mixed sign, multimodal history | Layout lottery | KQL 4 (lanes), up/down counts, KQL 10 (CV/levels), KQL 6 on the recovery; close as not actionable |
| Flat ratio, some partitions only / toggling | Machine or engine state on the lab | KQL 5 (per partition), KQL 6 (mirror), lab probe |
| One test, one clean persistent step | A commit between those two builds | KQL 1 + `TestName` for the exact step, KQL 4 by commit for the lane pattern, suspects for that narrow range (#78368) |
| Same commit: one arch/OS regresses, siblings flat or improve | Arch-specific codegen, memory ordering, or alignment | Codegen diff on the regressed arch, alignment A/B ([profiles/coreclr-native.md](profiles/coreclr-native.md)) |
| >10× on a few tests | Execution-mode change (interpreter fallback, R2R rejected, tier-0/OSR, SIMD off) | Profile: `wasm-binary-analysis` + thunk tracing (wasm); tiering/PGO A/B and JIT disasm (native) |
| Everything ×N after a long data gap | Harness/methodology change | `RunPerfRepoHash`, dotnet/performance PRs ([legacy-mono-wasm.md](legacy-mono-wasm.md)) |
