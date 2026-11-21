# Lane profile: native CoreCLR (x64, arm64, x86)

Applies when the issue's lane is native CoreCLR (`perf-issue-parse.py` prints `profile coreclr`). Lab lanes for `RunKind:micro` (Nov 2026):

| Queue (`RunQueue`) | Arch | OS (`OsName`) | Config bags |
|---|---|---|---|
| `Windows.11.Amd64.Viper.Perf` | x64, x86 | `Windows 10.0.22631` | tiered; tiered + `ExperimentName:runtimeasync` |
| `Ubuntu.2204.Amd64.Viper.Perf` | x64 | `ubuntu 22.04` | tiered; tiered + runtimeasync |
| `Windows.Server.Arm64.Perf` | arm64 | `Windows 10.0.22621` | tiered |
| `Ubuntu.2204.Arm64.Perf` | arm64 | `ubuntu 22.04` | tiered |
| `AzureLinux.3.Cobalt.Arm64.Perf` | arm64 | `azurelinux 3.0` | tiered; + runtimeasync; + `R2RType:r2r_interpreter` |
| `osx.26.arm64.m4.perf` | arm64 | `Mac OS X` | tiered |

Run KQL 4 (or the inventory in [kql-templates.md](../kql-templates.md) §Facts) for the current list. Notes:
- **Native lanes number builds independently.** The same commit has different `BuildName`s per lane, so join lanes on `BuildGitHash`.
- **Native issues are small (one to a few tests) and split by lane.** Related tests from the same step are in sibling issues: `gh search issues --repo dotnet/perf-autofiling-issues <full compare sha>` lists them (#78368's step had arm64 improvement issues #78550/#78554 for the same Reflection path). Use KQL 3 for the suite-wide view.
- Work items: `<arch>.micro.<tfm>.Partition<N>` (e.g. `x64.micro.net11.0.Partition5`). A test lives in one partition, so one machine per run; check whether the step coincides with a machine change (KQL 1's `OsMachineName`).

## Confounders to check first (Step 3)

1. **Perf-repo hash** (all lanes): a dotnet/performance change across the step.
2. **Partial builds:** a build with fewer partitions than its neighbours (KQL 1) may lack the test or be an outlier run.
3. **Machine / OS image:** a step shared by every test on one queue at one date, with no matching commit, is lab state (image update, firmware, a machine pool change).
4. **Static PGO data and other dependency bumps:** `eng/Version.Details.xml` updates (e.g. the optimization/PGO data packages) change tier-1 code for many methods at once, in both directions. `commit-range-suspects.py` lists dependency commits.
5. **Sibling lanes (KQL 4, join on commit):** the strongest native signal.
   - **One arch only** (x64 regresses, arm64 doesn't, or arm64 improves): arch-specific JIT/codegen or a memory-ordering change (barriers, acquire/release). #78368: #132630 replaced a read barrier with acquire loads; arm64 improved 7%, Windows x64 regressed 7%.
   - **One OS only on the same arch** (Windows x64 moves, Linux x64 doesn't): OS-specific runtime code (PAL, calling convention, exception handling), or **code alignment/placement**, which differs per OS because the binaries and loaders differ.
   - **runtimeasync / r2r_interpreter lanes:** experiments. If only they move, the change is in that feature's path.
   - **Every lane, every arch:** CoreLib/library code, GC, or the harness.

## Native-specific shapes

- **Alignment / layout flip:** a small step (often ±5–15%) on one OS/arch, with no plausible commit, or a commit that only changes code size near the hot loop; the test's history is bimodal (KQL 10: high CV, many level switches on that lane, quiet siblings). Usually not actionable; JIT loop alignment (`DOTNET_JitAlignLoops`) and method placement decide it.
- **Tiering / PGO:** a benchmark that is suddenly slow by a large factor may be stuck in tier-0 or OSR code, or have lost a PGO-driven devirtualization. Check with `DOTNET_TieredPGO=0` / `DOTNET_TieredCompilation=0` A/B runs and the JIT disasm of the hot method at tier-1.
- **Proportional across many tests on all archs:** library or runtime change (allocation, GC, a hot CoreLib helper).

## BDN overhead artifact natively

The same harness artifact exists: BDN subtracts the cost of an empty `[NoInlining]` call loop. A change to native prologs/epilogs, call sequences or stack probes can move it for every benchmark on that arch. The constant-shift shape and `bdn-overhead-check.py` apply unchanged (fetch reports with `--prefix <arch>.micro.<tfm>.Partition`). Native overhead values are much smaller and differ per machine type, so measure them per lane.

## Isolation tools (Step 4b)

- **Codegen diff:** SuperPMI asmdiffs with the base and diff JIT (`src/coreclr/scripts/superpmi.py asmdiffs -base_jit_path ... -diff_jit_path ... -target_arch <x64|arm64> -target_os <windows|linux>`), which works cross-OS and cross-arch from one machine. For a CoreLib-only change, compare `DOTNET_JitDisasm=<method>` output from runs of the benchmark with each runtime build (`DOTNET_JitStdOutFile`).
- **Local A/B:** the dotnet/performance microbenchmarks against two `corerun` builds (the `runtime-performance` or `performance-benchmark` skill: `--coreRun base/corerun diff/corerun --filter '<test>'`). Run on the lane's arch and OS; a different CPU can hide an alignment effect.
- **Alignment check:** run the A/B with `DOTNET_JitAlignLoops=0` (and/or a different `DOTNET_JitAlignPaddingLimit`). If the delta disappears or flips, report it as an alignment effect.
- **Lab:** `perf-lab-probe` (internal), trimmed to the lane, when local hardware differs or the effect is placement-dependent.
- Wasm-only tools (`wasm-r2r-local-repro`, `wasm-binary-analysis`, `wasm-jit-codegen-diff`) don't apply.

## Worked example: #78368 (Windows x64, one test)

- `System.Reflection.Invoke.Field_Set_class` 16.65 → 17.98 ns (+8%), lane `x64 Windows {CompilationMode:Tiered, RunKind:micro}`.
- KQL 1 with the lane filter + `TestName`: flat at ~16.5 ns for weeks, a single-build step `129ada6e62` (16.75) → `f9b6d584af` (17.97), staying at ~17.8–18. Perf repo `7f0bad3b` on both sides. The `f9b6d584af` build was partial (14 of 15 partitions) but had the test.
- Range: 5 commits; the step commit is #132630 "Use acquire reads for cast cache entries" (CastCache.TryGet: explicit read barrier → acquire loads).
- KQL 4 by commit: Windows x64 tiered +7.2% and runtimeasync +6.3%; Linux x64 flat (11.84 → 12.0); arm64 Windows/AzureLinux improved ~7% (24.2 → 22.5 on AzureLinux); x86 noisy. KQL 3: no suite-wide shift on the lane.
- Verdict: real, small, Windows-x64-specific regression from #132630, traded for an arm64 improvement (the removed `dmb ishld`). On x64 both the old read barrier and the new acquire loads are plain `mov`s at the machine level, so the cost must come from code shape (how the JIT orders and allocates the volatile loads) or alignment; confirm with an x64 SPMI asmdiff of `CastHelpers`/`CastCache.TryGet` and a local Windows x64 A/B with `DOTNET_JitAlignLoops=0`. The lab's own bisection (bot comment) and the PR author's discussion agree on #132630.
