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

## #82963: filed values from outside the range (wasm composite improvements)

- **Lane:** `r2r_composite`, Viper; 63 filed improvements, range `8ac60f59..d68a109c`. It's the improvement side of #82851's step (dotnet/runtime#137465 at `20261113.4 → .5`).
- **Filed values:** the filed baselines match the lab's **Nov 7–11** level (56/63 within 5%), not the baseline commit; the compares match **Nov 17–20** (57/63). So each filed delta spans four steps:
  - **A:** `20261111.2 → .8`, includes the V8 15.7 bump (#137146).
  - **B:** `.8 → .14`, suspect #135553.
  - **C:** #137465, the only step in range.
  - **D:** `20261117.4 → .9`, after compare, suspect #137473.
- **Real, from #137465 (high, Viper probe):** 31 tests: all `Span<T>.GetPinnableReference`, all 16 `Slice<T>`, `Single.Hypot`, `Single.ILogB`, `SafeHandle AddRef_GetHandle_Release`. Their workloads drop 23–77% at C, and the probe recovers 0.88–1.16 of it.
- **Not from this range:**
  - 19 tests are the #82851 overhead artifact: the reported result went *up* at C while the workload stayed flat, so their filed "improvement" is A/B. lab-steps' old output showed "−228% of filed".
  - 8 more (`MathBenchmarks.Single` …) only moved at A/B.
- **One-build level:** `Span<Byte>.Clear(33)` +3.25 ns at `.4 → .5` (artifact), then −22% at `.5 → .6` (likely dotnet/runtime#137517); the old plot didn't show it.
- **Tooling lessons** (fixed): no filed-value check; pre-baseline causes reported as `in range`/`drift`; unreadable negative shares; the BDN/probe join was done by hand.

## #83228: r2r-only regressions from a runtime transition change (wasm)

- **Lane:** `r2r` (per-assembly), Viper. Step `20261123.2 → .6`. About 24 of the 29 filed tests are workload regressions on `r2r` only; composite and the interpreter are flat, and the BDN overhead didn't move.
- **Not the V8 15.8.62 bump:** that was a separate, earlier step. dotnet/runtime#138061 was the triage bot's lead, and a local per-assembly compile with and without it shows no change to benchmark-shaped code.
- **Shape:** the per-assembly `r2r` lane runs many benchmarks mixed-mode, with interpreted code calling R2R methods, so interp→R2R transition costs show up only there.
- **The lab's own binaries** (`lab-payload.py` + `payload-diff.py`, about 1 min, no build):
  - The runtime pack's prebuilt library R2R images were unchanged for System.Linq, Collections.Concurrent and Collections' hot paths (identical after normalization). But the lab doesn't run those images: it publishes with `PublishReadyToRun` + `PublishTrimmed`. So the session also did a publish-shaped 2×2 compile (crossgen2 pre/post × framework IL pre/post, `JitDisasm=*`, `wasm-r2r-local-repro` §6b) to check the code the lab actually ran.
  - In `dotnet.native.wasm`, `GetCookieForManagedMethod` was gone: inlined into `InvokeManagedMethod` (67 → 122 instructions, now with a prologue shadow-stack frame) and into `InterpExecMethod`'s cookie-miss branch (no frame there).
- **Cause (medium-high):** dotnet/runtime#138035. Every `INTOP_CALL` to compiled code goes through `InvokeManagedMethod`, which now pays a `__stack_pointer` frame. On x64 TurboFan the function grew from 912 to 1408 bytes, with the frame on the fast path. Suggested fix: keep the helper `NOINLINE`.
- **Lessons:**
  - "`r2r` only" → suspect the native runtime's transitions.
  - Diff the shipped payload before building variants.
  - A cold helper inlined into a hot function carries its frame (profile pitfall).

## #83089: harness change, not a runtime improvement (macOS arm64)

- **Lane:** `arm64 Mac OS X 10.21` tiered. There are 34 filed improvements of long-running benchmarks (`Burgers`, `Benchstone`, `BenchmarksGame`, `LinqBenchmarks`, `SeekUnroll`; 100 ms to 1.9 s per invocation), −12% to −91%.
- **Step:** `20261110.19 → 20261111.1` (`6ff88f961f..b44a866c6e`) on Mac. The perf repo changed `bbfdcbc974 → 262db80399` there: dotnet/performance#5349, forced JIT tiering and no warmup. Every 64-bit native lane steps at its *own* first build on `262db80399` (Linux and Windows arm64 have a build at `719ca2546b` and step only at the next one). x86 Windows and wasm are flat.
- **Runtime range:** 2 commits on Mac (#137231, macOS `pthread_cpu_number_np`; #137323, loongarch64 EH). Neither is the cause. Sibling-lane narrowing used to cut the range to `719ca2546b..b44a866c6e` (the loongarch commit), correct by the data but misleading.
- **Suite-wide (KQL 3 by size band):** no change below 100 ms. In the ≥100 ms band, 34 tests are down >10% and 1 is up.
- **Local A/B:** only the perf-repo commit changed. `Burgers.Test1` 666 → 66 ms; the BDN log shows `JitTieringMode=Force, WarmupCount=0`.
- **Trade-off:** #83044 / #82750, `SciMark2.kernel.benchSOR` +14% on Mac only. It's the same harness change; SOR is bimodal under the new config (334 vs 635 ms builds).
- **Verdict:** a measurement change (high confidence); close as a new baseline, along with its duplicate #82784.
- **Tooling lessons** (fixed):
  - `lab-steps.py` ignored `PerfRepo`.
  - A single outlier right after the step made SOR's step one build late ("AFTER compare").
  - A spike before the step made NDhrystone "drift".

## #83086: native improvements inside a lab outage (macOS arm64)

- **Lane:** `arm64 Mac OS X 10.21 {CompilationMode:tiered, RunKind:micro}` (`osx.26.arm64.m4.perf`, M4). There are 104 filed *improvements*, range `96d80f5bff..7496f5e385`.
- **Outage:** every native lane has no builds from `39f9ccdead` (Oct 29 16:30) to `38f5cfdad0` (Nov 4 21:08), so nearly every filed test's step is bracketed by **141 commits**. The lab's net11 → net12 work-item switch, BenchmarkDotNet nightly662 and perf-repo bumps (`8588cdaa → 30b305fe → 387a666f`) all land in the same gap. The Mac queue stopped again after Nov 12.
- **Groups:**
  - ~89 **Mac-only** allocation and helper gains (`ImmutableStack/Queue`, `ConcurrentDictionary` ctor, `CastingPerf`, `NewDelegate*`, `Guid.ToString`): dotnet/runtime#136626 (`a6b54984f5`, inline TLS for the Apple allocation and P/Invoke helpers). **High**: a local revert A/B on Apple silicon reproduces the ratios. Suite-wide, the Mac gain scales with allocation rate (KQL 12: median 1.000 for non-allocating tests, 0.983 at ≥1 B/ns; AzureLinux arm64 flat).
  - 5 **cross-platform** tests (`DateTimeOffset.GetNow`, path and directory APIs, `StackWalk.Walk`): unattributed inside the 141 commits.
  - 6 **Utf8Encoding** tests: a rebound to their pre-Oct-8 level, not a new improvement.
- **Trade-off twin:** #83039 (= #82745, #82362), Mac-only `Fib.Test` +19%, `IterateForEach<String>.Dictionary` +40%, `OrderedDictionary` +83% from the same gap. They reverse with dotnet/runtime#136941 (align arm64 callee-save register pairs) reverted locally (**high**), but the hot methods' Tier-1 code is identical under both JITs, so the mechanism isn't known. Found by searching for issues with the same compare sha.
- **Tooling lessons** (all fixed in the scripts):
  - `MacOSX1021` isn't an `OsName` prefix (`Mac OS X 10.21`): the lane filter returned 0 rows.
  - Matching the issue lane on the config bag alone picked `arm64 ubuntu`.
  - A summarize keyed only on the config bag merged every native tiered lane.
  - A Windows arm64 step with a different move narrowed the outage to one hour.
  - Comparing noisy windows on both sides of the gap produced false `drift` verdicts.
- **Lessons:** check builds per day first; an outage is the range, not a step to narrow with an unrelated lane. Separate per-OS from cross-platform moves before attributing. For a Mac-only change, look at Apple-only code paths (TLS, `TARGET_APPLE` assembly helpers). Fetch reports early: the issue was filed 19 days after the step, so the BDN reports were gone.

## #83135: one improvement issue, several lab steps (wasm composite)

- **Lane:** `r2r_composite`, Viper. There are 12 filed *improvements*, and the issue's range is `0e2deed25f..00236714c2`.
- **Per-test steps** (KQL 11 + `lab-steps.py`): the tests moved at different builds, not one.
  - **Step D** (`20261116.18 → .30`, `f19a95b836..df51a9fe18`, 11 commits) holds the real improvements:
    - the three `SearchValuesCharTests` cases with the non-ASCII set `ßäöüÄÖÜ` (`IndexOfAny`/`LastIndexOfAny`/`ContainsAny`), −38 to −48% on both R2R lanes, from dotnet/runtime#137575 (vectorized `ProbabilisticMap` on PackedSimd). The ASCII sets don't move.
    - `SetEnvironmentVariable` −60% on both R2R lanes, from dotnet/runtime#137144 (environment APIs as minipal UTF-8 QCalls).
  - **Also at step D, not real:** five more filed tests (`FirstSpanTenSegments`, `ImmutableList`, `ImmutableArray<String>`, `SequenceEqual(ICollection)`, `String.Remove`) are a composite layout reversal of step C (`20261113.6 → .7`). That move was composite-only, mixed-sign suite-wide, and the mirror test shows exact reversals, so the net is ~0 and it's not actionable.
  - **Step E** (`20261117.4 → .9`, **after** the compare commit): `LinkedList` −6.5%, from #137473 (enregister wasm GC locals). A local JitDisasm diff with and without it (`dasm-changed-methods.py --ops`) shows the mechanism: `LinkedList<int>.Find` stops reloading the node from the shadow-stack frame (`i32.load` 15→7) and the composite code section shrinks 5.2%.
  - **Step F** (`20261118.2 → .3`, **after** the compare commit): `ImmutableQueue`/`ImmutableStack` −7 to −11% on composite. It's a real codegen change, not just layout (#83137 showed `CreateAddAndClear` `ImmutableQueue<String>` −6% on both composite and `r2r`), but it isn't pinned to one commit. The `<Int32>` instantiations aren't precompiled on `r2r` (~57 µs vs ~17 µs composite), so `r2r` can't serve as their control.
- **Partial build:** `20261116.18` lacked the `ImmutableArray` partition, so that test's own bracket is `.5 → .30`. It's the same step, not a different one.
- **Trade-off siblings filed separately:**
  - #83100: `IndexOfAnyExcept`/`LastIndexOfAnyExcept` on the same set +26–35% (the other side of #137575).
  - #83045/#82898: `SetEnvironmentVariable` +148% on the interpreter lane (the other side of #137144).
- **Confounders:** no overhead shift at D, E or F (KQL 3 flat). The BDN reports had already expired from Helix (5–7 days), so the classification relied on the lab series and KQL 3.
- **Lessons:**
  - Check each filed test's step.
  - The autofiler grouped later steps under one compare commit.
  - For improvements, report the trade-off regressions too.
  - Fetch reports on day one, and know the autofiler can file a week after the step (#83137's reports were gone when it was filed).
  - Compare absolute times before using `r2r` as a control.
  - Without wasm names (lab-style composite), diff the JIT's per-method listings instead (JitDisasm route).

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

## #83858: one page-split store in the interpreter, switched on by data size (wasm)

- **Lane:** the CoreCLR wasm interpreter on Viper. 1,678 filed regressions; 1,664 are real workload regressions over 3 runs per side, with 0 overhead-only.
- **Step:** one step at `20261213.1 → .2` (`a925119f9b..5ebb945ffb`), interpreter-only and proportional: ×1.29 on the filed tests, ×1.17 suite-wide. `r2r` and composite stayed flat. The lane had no builds between `20261214.3` and `20261221.1`, and was back at its old level when it resumed.
- **Not V8:** 15.8.62 → 15.9 is in the same build, but a lab probe with V8 reverted stayed slow. A two-build excursion on Dec 8, under 15.8.62, had the same per-test signature (r = 0.64 against a 0.65 ceiling).
- **Layout correlation:** the exact initial `__stack_pointer` was 3277104 in all 6 slow builds and in none of 12 normal ones. dotnet/runtime#132361's +16 bytes of data put `.2` on that value.
- **Padding probes** (the same runtime plus an unused static array): pads of 32 to 2,048 bytes undo the step and +4,096 stays slow. So the period is exactly 4,096 bytes, and the lane is slow only at 304 mod 4096.
- **Cause (high):** one 8-byte shadow-stack store in `InterpExecMethod`, only 4-byte aligned. At exactly that offset it crosses a 4 KB page, and the load after it can't be forwarded from it (dotnet/runtime#139746). It isn't 4K aliasing, which an earlier comment on the issue called likely.
- **What found it:** the lab's own BDN app, run locally on Linux x64 with `dotnet.native.wasm` swapped for a `wasm-opt --instrument-memory` copy that records every shadow-stack access. In the two benchmarks traced, 304 is the only one of the 256 possible offsets that page-splits a hot access. An earlier hand-written harness ran at a different stack depth and pointed at the wrong address.
- **Not collected:** hardware counters on Zen 4. The cost per store (about 6–7 ns) is inferred from the lab deltas.
- **Fix:** dotnet/runtime#139751 aligned the slot. dotnet/runtime#139551 had already taken the store off the interpreted-return path. The lane had recovered before either, through an unrelated layout change.
- **Lesson:** "layout, not actionable" was the wrong verdict. When one exact offset separates slow from fast, padding probes and then a memory trace can turn it into a fixable bug.
- **Friction fixed afterwards:**
  - a bare build in `--steps` is now the after build;
  - `bdn-overhead-check --before d1 d2 d3` is three runs;
  - `kusto-query.py --chunk-tests` handles the byte cap;
  - added `wasm-layout --correlate` and `mode-split --compare/--ceiling`.

## #83957: an improvements issue, one real JIT win plus composite layout (wasm)

- **Lanes:** `r2r_composite` (filed), with `r2r` checked as the sibling. Four filed improvements: `Perf_TimeSpan.FromSeconds` and three Linq `Where*_LastElementMatches`.
- **Step:** `20261214.6 → .8` (`c795b9b8e4..ad330ea09f`). The perf-repo hash is unchanged and BDN overhead is flat.
- **`FromSeconds` is real (high):** dotnet/runtime#138710 (JIT: native 64-bit widths on Wasm) stopped spilling single-`long` structs on return. BDN workload went 4.31 → 0.07 ns on composite and 5.64 → 2.99 ns on `r2r`. There was no local after build, so two wasm JITs were built on the GUID-compatible before build, without and with #138710 applied. With it, the benchmark drops a shadow-stack adjust and an `i64.store`/`i64.load` round trip.
- **The Linq tests are layout (medium-high):** their code is identical in the 2×2, they moved on composite only, and they have CV 0.10–0.11 with 7–9 level switches. Two of the three moved before the baseline (0 of 3 filed baselines match the lab). The runtime's `__stack_pointer` and data segment were unchanged: a composite reshuffle needs no runtime layout shift.
- **Not #136259:** the exception-handling tests are flat at this step.
- **Friction fixed afterwards:**
  - `bdn-overhead-check --names` kept regressions only, so an improvements issue gave "no common benchmarks";
  - `fetch-bdn-reports --jobs-tsv` replaces the shell loop;
  - `mode-split` handles the interpreter lane that stopped running;
  - `find-local-builds` checks the JIT-EE GUID (#139014 changed it) and suggests the JIT-only route;
  - the plot marks lanes that start or stop.

## #83701: R2R runtime-function lookup regression (wasm, real)

- **Lanes:** `r2r_composite` (#83701, 37 tests) and `r2r` (#83674, the same exception-handling tests), +8–35%. The interpreter lane is flat. 35 `Exceptions.Handling` tests, `StackWalk.Walk` +25%, `Perf_Type.GetType_InvalidName` +35%.
- **Step:** `20261208.2 → .4` (`f2af56e2b3..a8353f322c`, 19 commits), right after an 8-day lab outage. The perf-repo hash is unchanged.
- **Not overhead, not layout:** the BDN reports show 37/37 workload regressions on composite and 36/37 on `r2r`. Overhead/op is flat. The tests were stable before (mean CV 0.06), and the move is one family, the same size on both R2R lanes.
- **Code identity:** the 2×2 compile used local `main` builds on each side (the ones `find-local-builds.py` now picks first) and the lab payloads' IL. All 168 regressed benchmark methods were identical, and so was CoreLib's managed EH code.
- **Runtime diff:** 25 `dotnet.native.wasm` functions differ. The growth is on the virtual-IP → runtime-function path (`GetWasmFunctionTableIndexFromVirtualIP` 111 → 188 instructions, `JitCodeToMethodInfo` 173 → 249, `VirtualUnwindCallFrame` 290 → 341). Exception dispatch and stack walks call it for every R2R frame; interpreter frames don't.
- **Verdict:** dotnet/runtime#136259 (compressed R2R runtime-function tables on Wasm; high). The cost per lookup wasn't measured.
- **Lessons:**
  - The same step's composite improvements (#83703) were #83354's layout tests returning to earlier levels, so don't infer a lottery from that.
  - The interpreter lane had an unrelated two-build excursion inside the window; check with `mode-split.py --pairs`.
  - The default plot axis now crops the outage.

## #83354: composite layout reshuffle plus one glibc flip, code shown identical (wasm)

- **Lane:** `r2r_composite`, Viper x64. 8 filed tests (CopyTo Span +901%, ContainsFalse\<String\>.Array, InterfaceInterfaceMethodLongHierarchy, ImmutableSortedDictionary, SortedSet, SequenceEqual, Perf_Frozen).
- **Step:** `20261127.10 → 20261128.1` (`e0cb620797..198cfafdec`). It has two commits: dotnet/runtime#131431 (CoreLib `GetCommandLineArgsNative` plus a browser PInvoke) and #138149 (debug-only). Perf-repo hash and V8 are unchanged, and there's no outage.
- **Shape:** composite moved both ways (110 up / 122 down; the control pair was 3/6). The filed tests have high CV and many level switches on composite only. CopyTo had toggled to the same level before. Siblings at the same step moved the other way (`r2r`: CopyTo −79%). The KQL band test shows no overhead artifact.
- **Code identity:** the session ran the IL-only publish-shaped compile with one existing main snapshot (the step has no JIT or crossgen2 change) and the framework and CoreLib IL of both lab payloads. 136,592 of 136,593 common composite functions were identical. What remained was `GetCommandLineArgs` (−3 instructions), 3 new functions and 28 PInvoke stubs renumbered with the same sizes. The runtime diff found 9,233 of 9,235 functions identical; its data segment grew 16 bytes.
- **CopyTo has its own cause (likely):** its two levels here, 231 and 2,298 ns, are the two levels of the glibc `rep movsb` problem in #84319 / #84174. The `r2r` −79% is the same flip in the other direction. The match is strong, but nobody probed this build.
- **Verdict:** not a product regression (high); recommend closing. The other 7 tests are a layout reshuffle; the placement that decides their level wasn't established.
- **Friction fixed afterwards:**
  - `lab-payload` now keeps CoreLib IL (`native/`);
  - `wat-diff` pairs renamed stubs and says when lists are truncated;
  - `lab-steps-plot --tests` accepts pasted names with `<>()`;
  - `fetch-bdn-reports` fails fast in a Helix outage instead of hanging.

## #84319 / #84174: CopyTo flips from glibc's `rep movsb` path (wasm, Viper)

- **Lanes:** `r2r` (#84319, `CopyTo<Int32>.ReadOnlySpan` 550 → 2,618 ns) and `r2r_composite` (#84174, an *improvement*, `Span` 2,316 → 243 ns). Both closed as not planned.
- **Shape:** each test sits at one of two fixed levels and flips between builds, on Viper only. In the two R2R lanes in December, 562 of 1,097 `CopyTo<Int32>` results on Viper were over 800 ns, against 0 of 560 on Wombat (Intel).
- **Cause (high for composite):** [glibc bug 30994](https://sourceware.org/bugzilla/show_bug.cgi?id=30994). `rep movsb` is very slow on AMD Zen 3 and Zen 4 when the two buffers line up a certain way within a page. Viper is an EPYC 9124 (Zen 4). glibc takes that path from 2,112 bytes there, and these tests copy 8 KB. It's fixed in glibc 2.40; the lab's Ubuntu 22.04 has 2.35.
- **Proof:** a two-job composite probe on one runtime build, control vs `GLIBC_TUNABLES=glibc.cpu.x86_rep_movsb_threshold=1000000` (recipe in `perf-lab-probe`):
  - slow level: `Span` 2,311 → 109 ns, `ReadOnlySpan` 2,298 → 109, `ReadOnlyMemory` 2,306 → 111;
  - even the "fast" level halved: `Array` 226 → 106.
- **Little else moves:** of 1,003 paired tests over 20 ns in four partitions, 8 were at least 20% faster than both comparison runs (6 of them `CopyTo<Int32>`) and 4 were at least 25% slower. That's one run per side.
- **Wrong suspect:** the triage bot named dotnet/runtime#138986 (`09091c65dd8`) on #84319. The first slow build was `74f7a815084`, which doesn't contain it.
- **Not shown:** array addresses weren't logged, so buffer placement as the reason it flips comes from the glibc bug, not from lab data. The `r2r` lane wasn't probed.
- **Lesson:** check that the first slow build contains the suspect before anything else.

## #84218: likely a runtime cache collision, costly only when interpreted (wasm, open)

- **Lane:** the CoreCLR wasm interpreter. One filed test, `MemoryCacheTests.TryGetValueHit`, +15% (2.13 → 2.46 µs).
- **Step:** `20261222.1 → .3` (`0b981f3d0cc..f5cd3f9ec49`, 7 commits), and bigger than filed: 1,658 → 2,739 ns on Viper and 833 → 1,401 on Wombat. `TryGetValueMiss` moves with it. `GetHit`, `GetMiss` and both R2R lanes are flat.
- **Not #83858 again:** the initial `__stack_pointer` is the same on both sides (240 mod 4096), and the step is the same size on AMD and Intel.
- **Likely cause (medium):** a hash collision in the runtime's C# virtual-dispatch cache, which is keyed on type and method addresses. `TryGetValue` and `Get` use different entries.
  - **Shown locally:** moving only the `TryGetValue` entry cost about 240 ns per extra probe when interpreted (1,851 → 3,509 ns at 7 probes), and `GetHit` stayed flat. The cast cache behaves the same way.
  - **Not shown:** the local app never reached the slow state unless the collision was forced, and nobody read the cache in the lab's app. At the local rate, the lab step would need about 4–5 extra probes.
- **Trigger (low, inferred):** probably dotnet/runtime#139701. Of the range's commits, only its files changed a cache's contents in the local app. It isn't a defect there: any change in which types load can do this.
- **Benchmark bug:** `TryGetValueHit` and `GetHit` never hit. Setup stores `int` keys and the tests look up the string `"256"`.
- **Lesson:** interpreter-only steps on dispatch-heavy tests can come from cache collisions that depend on addresses. The stack-pointer offset won't show them; compare tests that use different cache entries, then displace the entry. Such a step can appear on both queues with no slower code on the test's path.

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
| Tests that copy a few KB flip between two fixed levels from build to build, on Viper only | glibc `rep movsb` on AMD Zen 4, not .NET | Wombat for the same builds (flat), then a `GLIBC_TUNABLES` probe (`perf-lab-probe` recipes; #84319) |
| Flat ratio, some partitions only / toggling | Machine or engine state on the lab | KQL 5 (per partition), KQL 6 (mirror), lab probe |
| Filed tests step at different builds, or after the compare commit | Several causes under one issue | KQL 11 + `lab-steps.py`: per-test steps, grouped; attribute each group separately; mirror test between them (#83135) |
| One test, one clean persistent step | A commit between those two builds | KQL 1 + `TestName` for the exact step, KQL 4 by commit for the lane pattern, suspects for that narrow range (#78368) |
| Same commit: one arch/OS regresses, siblings flat or improve | Arch-specific codegen, memory ordering, or alignment | Codegen diff on the regressed arch, alignment A/B ([profiles/coreclr-native.md](profiles/coreclr-native.md)) |
| >10× on a few tests | Execution-mode change (interpreter fallback, R2R rejected, tier-0/OSR, SIMD off) | Profile: `wasm-binary-analysis` + thunk tracing (wasm); tiering/PGO A/B and JIT disasm (native) |
| Everything ×N after a long data gap | Harness/methodology change | `RunPerfRepoHash`, dotnet/performance PRs ([legacy-mono-wasm.md](legacy-mono-wasm.md)) |
