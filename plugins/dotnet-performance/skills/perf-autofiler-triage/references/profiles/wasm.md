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

   **Does the publish consume MIBC?** Run `python3 <skill-dir>/scripts/wasm-pgo-check.py --perf-commit <RunPerfRepoHash> [--payload p/pre p/post]`. It greps dotnet/performance's wasm targets for PgoFiles/MIBC and the runtime pack's `RuntimeList.xml` for `pgodata` assets. As of Dec 2026 neither has any, so MIBC refreshes (dotnet/runtime#138580) can't change the wasm lanes' R2R code.

3. **Lanes (KQL 4).** If R2R and composite move but the interpreter doesn't, look at R2R codegen of the benchmark *or the harness*. If every wasm lane moves, suspect V8, the harness or the machines.
4. **Which lanes existed?** The lab's wasm lanes change. The Viper interpreter lane had no builds between `20261214.3` and `20261221.1`, and has reported since. New AzureLinux.3.Amd64.Wombat.Perf `r2r` and `r2r_composite` lanes started at `20261215.10`, and a Wombat interpreter lane at `20261221.1` (dotnet/performance#5383). They're also x64, so filter on `RunQueue` (KQL 14/15) or their rows merge with Viper's. `lab-steps.py` compares each wasm step with the twin lane on the other queue (SKILL.md, "Cross-queue check"). A step on one queue only, for the same builds, is the layout/microarchitecture signature (#84319). KQL 1 per lane shows when a lane starts or stops. `lab-steps-plot.py` marks it in the lane key, and `mode-split.py` names a lane without after-step data.
5. **Is the control lane running precompiled code?** Per-assembly `r2r` doesn't precompile many generic instantiations over value types and cross-assembly vector helpers (version bubble), so it runs them through the interpreter or slower fallbacks. Check absolute times first: a test 10–50× slower on `r2r` than on composite, and close to the interpreter lane, isn't precompiled there (#83137: `Span<char>.IndexOfValue` 350–700 ns on `r2r` vs 7–195 ns composite; `CreateAddAndClear<Int32>.ImmutableStack` ~57 µs vs ~17 µs). For such tests `r2r` is no control for composite codegen, and a regression seen only on `r2r` may be a slow-path change (#135896's packed path). KQL 4 with the `V < 100` cap removed and `MedianRatio` per lane shows it; for single tests compare KQL 1 series across lanes.

## Wasm-specific shapes

- **Execution-mode cliff** (>10× on a subset): interpreter fallback (R2R code rejected or missing), SIMD off. Check with `wasm-binary-analysis` and R2R→interpreter thunk tracing (`wasm-r2r-local-repro` §4b).
- **Composite layout lottery** (#82852): `r2r_composite` only, all partitions, mixed sign, dispatch-heavy tests, multimodal history. Any CoreLib/JIT change reshuffles the composite image. Checklist:
  1. Lanes (KQL 4): only `r2r_composite` moves; `r2r` and the interpreter stay flat.
  2. Count up **and** down per lane (KQL 3 with `countif(R > 1.1)` / `countif(R < 0.9)`): similar numbers both ways.
  3. History (KQL 10): high CV and many level switches in composite vs `r2r` (#82852: `IterateFor<Int32>.IList` CV 0.27 / 14 switches vs 0.04 / 3).
  4. Mirror test on the recovery (KQL 6): only some tests return.
  5. No suspect touches the affected paths.
  6. Optional and strongest: show the code is identical. Use the IL-only corner of the publish-shaped compile (`wasm-r2r-local-repro` §6b) with both lab payloads (`perf-lab-probe`'s `lab-payload.py`) and any existing crossgen2 snapshot, then `wat-diff.py`. On #83354, 136,592 of 136,593 composite functions were identical; the rest were the new function and renumbered PInvoke stubs, which wat-diff pairs as `renamed`. The run takes minutes and needs no runtime build.

  If 1–5 hold, report a layout reshuffle and recommend closing; no local A/B. Item 6 raises confidence to high.

  **Counterexample (#83701): composite and `r2r` regress the same tests by similar amounts, with the interpreter flat.** That isn't a lottery. The tests were stable before (mean CV 0.06), and the step moved one family (exception handling, stack walks). The code under test was identical in the 2×2, but the runtime diff showed the R2R runtime-function lookup growing (dotnet/runtime#136259). A real runtime regression can also reshuffle the composite: the same step's improvements (#83703) were #83354's layout tests returning to their earlier levels. Judge each issue from that step by its own shape.
- **`r2r`-only, composite and interpreter flat → a runtime transition change** (#83228). On the per-assembly `r2r` lane, many benchmarks run mixed-mode: interpreted code calling R2R methods, at roughly interpreter speed. For example, `IterateFor<Int32>.List` takes 30 µs on `r2r`, 0.27 µs on composite and 31 µs on the interpreter. So the cost of interp↔R2R transitions (`InvokeManagedMethod`, call thunks, calli cookies) shows up only on `r2r`. When a step moves `r2r` alone, suspect the native runtime before the JIT or the libraries: diff the lab's shipped `dotnet.native.wasm` (see "Did the code under test change?" below).
  - **Execution-mode split (`mode-split.py`, KQL 14).** Per-lane up/down counts hide this shape, because precompiled tests dilute it. Classify each test by where its `r2r` time falls between composite (precompiled) and the interpreter, then count per class and lane at the step. #83390 (`20261127.10 → 20261128.1`): the mostly-interpreted tests went 46 up / 4 down on `r2r`, vs 15/14 on the interpreter and 35/32 on composite. The precompiled ones were 56/37. That skew points at transition costs, not codegen; #83228 had the same shape.

    ```bash
    python3 <skill-dir>/scripts/kusto-query.py -f k14.kql --format tsv --max-rows 100000 > perlane.tsv   # KQL 14, ~5 s
    python3 <skill-dir>/scripts/mode-split.py perlane.tsv --issue issues.json --namespaces 10
    python3 <skill-dir>/scripts/kusto-query.py -f k15.kql --format tsv > pairs.tsv                       # KQL 15, ~2 s
    python3 <skill-dir>/scripts/mode-split.py perlane.tsv --pairs pairs.tsv --before <KQL 14 builds> --after <...>
    ```

    **Check the window first (`--pairs`, KQL 15).** A lane can shift suite-wide for a couple of builds and come back, which is a lab excursion, not the step. On #83701 the interpreter lane went ×1.17 at `20261208.2 → .4` and ×0.86 back at `.5 → 20261209.1`. KQL 14's after side included `.4` and `.5`, so the interpreter column read 400 up / 5 down for the mostly-interpreted class. mode-split names the excursion builds and marks the verdict; rerun KQL 14 without them.

    **Then compare the step with that excursion (`--compare`).** Run KQL 14 for the excursion's pair and for its revert pair. Then `mode-split.py perlane.tsv --compare excursion.tsv --ceiling revert.tsv` correlates per-test log ratios, lane by lane. The ceiling is the excursion against its own revert, a known-identical move. A correlation near the ceiling, with a median ratio of ratios near 1.0, means the two moves share a mechanism. Anything present only at the current step, like a V8 bump, can't be the whole cause. That's what exposed #83858: interpreter r = 0.77 against a 0.86 ceiling (ratio 1.000); a quiet control pair gave 0.05.
- **Per-GC cost change: R2R image, GC-info and stack-walk changes show up as cost that scales with GC rate, lane-specific by image shape** (#83946). Each gen0 GC walks the stack and looks up the R2R code and GC info of every managed frame. So a change to how R2R images encode or find that data costs a fixed amount per GC, and it differs between one composite image and per-assembly images. Tests that never collect stay flat. `gc-cost.py` on KQL 16 bands the tests by Gen0 per 1000 ops. At #83946's step (`20261208.2 → .4`, dotnet/runtime#136259):
  - composite: +2, +26, +276 and +2,915 ns in the <1, 1–10, 10–100 and ≥100 bands, about +7 µs per gen0 GC;
  - `r2r`: about −4 µs per GC;
  - Gen0 counts: identical (median ratio 1.000).

  It looked like a composite-only allocation regression; the allocation code was unchanged.
- **Per-partition plateau** (#82538): engine or machine state on Viper. Local repro fails; go to a lab probe and V8 bisection.

## BDN overhead artifact on wasm

The overhead loop's `[NoInlining] Overhead()` call is compiled by the wasm JIT and then V8, so prolog changes move it. #137465 (one store removed from every prolog) dropped it from 3.30 to 0.17 ns/op (r2r) and 3.33 to 0.077 (composite). Measure per lane.

## Isolation tools (Step 4b)

- **Local A/B:** `wasm-r2r-local-repro`. Snapshot one browser build, build a wasm cross-JIT per suspect revert (~1 min each) or a CoreLib-only variant, generate a BDN-shaped harness for the regressed benchmarks, compile R2R/composite and run `ab-run.py`. Do its §4b sanity checks (R2R really running, steady state, magnitude vs the lab) before trusting timings.
- **Codegen:** `wat-diff.py` (`wasm-binary-analysis`) for the wasm the JIT emitted; `x64-asmdiffs.py` / `v8-dump-wasm-code.py` (`wasm-r2r-local-repro` "Engine machine code") for what V8 makes of it on x64. For a wasm JIT change, `wasm-jit-codegen-diff` (dotnet-runtime plugin) explains what per-method diffs can't show.
- **Did the code under test change?** Before building anything, download the lab's own `BrowserWasmCoreCLR` payload for the builds around the step (`perf-lab-probe`'s `lab-payload.py pre=<build> post=<build> --out p/`, internal) and diff it (`wasm-binary-analysis`'s `payload-diff.py p/pre p/post --runtime-top 20`).
  - **The runtime** (`dotnet.native.wasm`) is what every wasm lane runs; it's compared function by function, by symbol. Trust its verdict.
  - **The payload's R2R images are NOT what the r2r and r2r_composite lanes run.** dotnet/performance's `MicroBenchmarks.Wasm.targets` publishes the benchmark app with `PublishReadyToRun` + `PublishTrimmed`, so crossgen2 recompiles the trimmed framework at publish time. The prebuilt `native/r2r/*.wasm` verdict tells you whether the framework's codegen changed in general, not what the lab ran.
  - For the lab's actual code, do a publish-shaped compile: crossgen2 before/after × framework IL before/after, with `JitDisasm=*` and `dasm-changed-methods.py --ops` (`wasm-r2r-local-repro` §6b).
  - A runtime change with no library codegen change points at the runtime. Codegen changes in the 2×2 compile point at the JIT or the libraries, depending on the corner. Nothing changed points at the engine, the harness or the lab.
- **Lab:** `perf-lab-probe`, including `--v8` probes for engine bisection.
- **Pointless locally:** timing placement/layout effects (composite lottery, per-partition plateaus). A local non-repro proves nothing there. A local memory trace can still find the access: run the lab's own BDN app with `dotnet.native.wasm` swapped for a `wasm-opt --instrument-memory` copy. A hand-written harness runs at a different stack depth and points at the wrong address (#83858).

## Pitfalls

- Rosetta x64 d8 and laptop timings produce noise that looks like signal.
- Filtered local BDN runs don't reproduce per-partition composites.
- The public PR lane (`/azp run runtime-wasm-perf`) runs one cold iteration on a subset. It doesn't give comparable numbers.
- Whole-job failures (e.g. NETSDK1112 payload flakes) mean missing data, not wrong data.
- **A data-segment / static-layout shift (confirmed for #83858 only).** A native change that resizes `dotnet.native.wasm`'s data segment moves every global after it, and moves the initial `__stack_pointer`. On #83858 that pushed one hot store across a 4 KB page. For any other case it's a hypothesis: #83228's range had #137944, which shrank the data segment by 32 bytes, but nothing ties the step to it. Test it before citing it: check that the regressed lanes share the runtime, and that `wasm-layout.py` (wasm-binary-analysis) shows the shift. Then use a lab probe that reverts only the data-size change, or a padded build.
  - **Evidence against stack alignment alone:** the initial `__stack_pointer` across the lab builds went 3277552 (mod 64 = 48, `20261123.2`) → 3277264 (16, `20261123.6`, #83228's step) → 3277296 (48, `20261128.x`, #83390's step). The data went 990695 → 990418 → 990434 bytes. `r2r` regressed at **both** steps, while the alignment moved away from 48 and then back to it. So the stack's starting alignment can't explain both on its own, and none of the three is at #83858's 304 mod 4096. Data/static placement is still open.
  - **A composite reshuffle needs no runtime layout shift (#83957).** At `20261214.6 → .8` the composite lane moved both ways (187 up / 129 down, vs 125/101 at the previous pair). Three Linq `Where*` tests hopped levels with their code identical, yet `__stack_pointer` (3278176) and the data segment were unchanged. The composite image's own placement is enough.
  - **Compare the exact value and mod 4096, not just mod 64 (#83858).** On the interpreter lane, one exact initial `__stack_pointer`, 3277104, separated slow builds from normal ones:
    - **Slow:** all 6 slow builds had it (`20261208.4`, `.5`, `20261213.2`, `.3`, `.5`, `20261214.3`).
    - **Normal:** none of the 12 normal builds did.
    - **mod 64:** 48 for the slow builds and for 9 of the normal ones, so that residue separated nothing.
    - **Data shift:** dotnet/runtime#132361's +16 bytes of data moved `20261213.1`'s 3277088 onto 3277104.
    - **Not V8:** 15.8.62 → 15.9 was in the same build, but a probe with V8 reverted stayed slow.

    `wasm-layout.py sp/* --correlate series.tsv --lane interp` runs this check: each build's lane level against its exact SP, mod 16 and mod 64. It doesn't print mod 4096, so work that out from the exact value.

    **From correlation to cause:**
    1. **Padding probes** give the period: the after commit plus an unused, retained static array of 32, 128, … 4,096 bytes. Only +4,096 stayed slow, so the offset within a 4 KB page decides (304 mod 4096).
    2. **A memory trace** of the lab's BDN app gives the access: an 8-byte store in `InterpExecMethod`, only 4-byte aligned, that crosses the page at exactly that offset, followed by a load that can't be forwarded from it. It isn't 4K aliasing.
    3. **The fix** was to align the slot (dotnet/runtime#139751). clang merges adjacent 4-byte stores into an `i64.store align=4`, so other hot frames can have the same problem.
  - **Across many builds:** `lab-payload.py b1=<build> b2=<build> ... --include 'native/dotnet\.native\.wasm$' --out sp/` (perf-lab-probe, internal) keeps only the 4.5 MB runtime per build, then run `wasm-layout.py sp/*`. `payload-diff.py` prints the same layout as a single line.
- **A cold helper inlined into a hot function brings its stack frame along.** On wasm, LLVM allocates a function's shadow-stack frame in the prologue, not just on the path that needs it.
  - If a refactor shrinks a cold helper enough for clang to inline it into a hot function, and the helper has address-taken locals (a `MetaSig` object, an out parameter), every call to the hot function pays a `__stack_pointer` adjust and restore, even when the cold path never runs.
  - #83228: dotnet/runtime#138035 made `GetCookieForManagedMethod` small, and it was inlined into `InvokeManagedMethod`: 69 → 124 wasm instructions, 912 → 1408 bytes of x64 TurboFan code. Every interp→R2R call regressed.
  - Detection: `wat-diff.py --symbols ... --top N` marks a function `[+shadow-stack frame in prologue; inlined (callee gone from B): ...]`.
  - Fix pattern: `NOINLINE` the cold helper, as `interpexec.cpp` already does for `InvokeManagedMethodHelper`.

Case studies: #82841, #82851, #82852, #82538, #81299, #83228, #83354, #83858, #84319, #84218 in [case-studies.md](../case-studies.md).
