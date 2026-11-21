---
name: perf-autofiler-triage
description: Triage performance regression issues auto-filed in dotnet/perf-autofiling-issues on any lab lane - native CoreCLR (x64/arm64/x86, Windows/Linux/macOS, tiered, runtimeasync, r2r_interpreter), wasm CoreCLR R2R/composite/interpreter and Mono. USE FOR "investigate perf-autofiling issue", "is this regression real", finding the exact lab step and commit, classifying a regression's shape (constant shift vs proportional vs per-partition plateau vs layout flip), pulling lab data from the dotnetperf Kusto cluster for the issue's exact lane, comparing sibling lanes (arch, OS, config), checking confounders (perf-repo hash, machines, PGO data, V8 for wasm), separating BenchmarkDotNet overhead artifacts from real workload regressions per benchmark, ranking suspect commits, and drafting the analysis comment. DO NOT USE FOR running benchmarks locally (use runtime-performance or wasm-r2r-local-repro), wasm binary diffs (use wasm-binary-analysis), or CI test failures (use ci-analysis).
---

# Performance Auto-Filer Triage

Entry point for regressions auto-filed in `dotnet/perf-autofiling-issues`, on any lane. Before anyone builds anything, the goal is to answer three questions:
1. **Shape:** what kind of change is it?
2. **Measurement or product:** did the harness, engine or lab change instead of the code?
3. **Range and next step:** which commits are candidates, and what evidence would settle it?

The method below is lane-neutral. Lane-specific confounders, shapes and isolation tools are in a **profile**; read the one for the issue's lane after Step 1:
- [references/profiles/coreclr-native.md](references/profiles/coreclr-native.md): CoreCLR on x64/arm64/x86 (profile `coreclr`)
- [references/profiles/wasm.md](references/profiles/wasm.md): CoreCLR and Mono on wasm/V8 (profiles `coreclr-wasm`, `mono-wasm`)
- Mono native (profile `mono`): use the general method; [references/legacy-mono-wasm.md](references/legacy-mono-wasm.md) covers Mono harness history.

`<skill-dir>` below means the directory containing this SKILL.md. The scripts need only Python 3 (stdlib), `git`, `gh` and, for lab artifacts, `hlx`. **`scripts/tests/fixtures/` holds trimmed test data. Never use it as issue or lab data.** If you can't fetch an issue live, say so and stop.

## Step 1: Parse every issue, including the comments

The autofiler appends more regressions as comments, and related issues (same lab step, different baseline) are often filed separately. Parse all of them together.

```bash
python3 <skill-dir>/scripts/perf-issue-parse.py 82840 82841 --summary   # human summary
python3 <skill-dir>/scripts/perf-issue-parse.py 82841 > 82841.json       # full JSON (add --adx for each test's KQL)
python3 <skill-dir>/scripts/perf-issue-parse.py 82841 --lane-kql > lane.kql  # <LANE FILTER> for every KQL template
```

The summary prints the **lane**: profile, arch, OS family and the exact config set from the issue's DATA block. Every Kusto query must use that lane's filter (`--lane-kql`); the same test runs on many lanes, and the exact config set matters (a `runtimeasync` or `r2r_interpreter` lane shares queue and arch with plain tiered). Native issues are small (one to a few tests) and split by lane, so look for sibling issues from the same step (`gh search issues --repo dotnet/perf-autofiling-issues <compare sha>`) before calling it isolated.

If the issue already has an analysis comment (from a bot or a person), treat it as a hypothesis: verify its step, confounders and attribution yourself before repeating it. Some have been right (#82852, #78368's bisection), and some were incomplete (#82841 missed real regressions) or wrong (#81299).

The summary gives configs (lane), queue, baseline..compare range(s), tier counts and the **shape table**: median Δns and median ratio per baseline-size band. Note: the issue's `RegressionDate` is the compare build's commit time. It isn't the culprit.

## Step 2: Classify the shape

| Shape | Looks like | First hypothesis |
|---|---|---|
| **Constant shift** | Same Δns (e.g. +3 ns) in every band; ratio huge on <2 ns tests and ~1.0 on >100 ns | Per-invocation constant: BenchmarkDotNet overhead loop, call/prolog cost, harness → **Step 4** |
| **Proportional** | Flat ratio (e.g. 1.2×) across bands | Product codegen/runtime change, or the JS engine |
| **Single-test step** | One test (typical for native issues), one clean step that persists | Find the exact step (KQL 1 + `TestName`), then the commits between those two builds; compare sibling lanes (KQL 4) |
| **Arch- or OS-specific** | The same commit moves one arch/OS and not its siblings, or in opposite directions | Arch-specific codegen, memory ordering, or alignment (profile) |
| **Per-partition plateau** | Proportional, but only some partitions/machines, or it toggles between runs | Lab machine/engine state. Local repro will likely fail. |
| **Execution-mode cliff** | >10× on a subset | Different code running: interpreter fallback, R2R rejected, tier-0/OSR stuck, SIMD/ISA off (profile) |
| **Layout lottery** | One lane only, **mixed sign** (about as many improvements as regressions), the tests' history in that lane jumps between discrete levels while sibling lanes are quiet | Code placement/alignment decides the level, and any change reshuffles it (wasm composite #82852; native alignment). Not a code regression: see the profile's checklist |
| **Everything after a data gap** | Large uniform jump after weeks without data | Harness/methodology change → [references/legacy-mono-wasm.md](references/legacy-mono-wasm.md) |

For a layout lottery: confirm the lane split (KQL 4), count up **and** down (KQL 3 with `countif(R > 1.1)` / `countif(R < 0.9)`), compare history CV and level switches against the sibling lanes (KQL 10, the decisive query in #82852), and run the mirror test on any recovery (KQL 6). If it holds, report a layout reshuffle and recommend closing it as not actionable; local A/B is pointless (Step 6).

Confirm the shape across the *whole suite* with lab data, not just the filed tests. KQL template 3 in [references/kql-templates.md](references/kql-templates.md) runs the same band analysis over every test in the lane, plus a control pair of earlier builds.

## Step 3: Pull lab data and rule out confounders first

Use the dotnetperf Kusto cluster (`https://dotnetperf.westus.kusto.windows.net`, db `PerformanceData`) through a Kusto tool if one is available. Otherwise use `python3 <skill-dir>/scripts/kusto-query.py '<KQL>'` (or `-f file.kql`), which authenticates with `az login`. Use `--format tsv` when piping results or test names into later steps. All templates are in [references/kql-templates.md](references/kql-templates.md); replace `<LANE FILTER>` with `lane.kql` from Step 1.

1. **Run inventory (KQL 1):** find the last-good and first-bad `BuildName`, their commits, Helix job ids (`RunCorrelationId`) and partitions. Skip partial runs (fewer tests or partitions). For one or a few tests, add a `TestName` filter and read the series: the step is the first build where it moves and stays, and the commits between those two builds are the real range (often far narrower than the issue's).
2. **Perf-repo hash:** if `RunPerfRepoHash` changes across the step, check the dotnet/performance commits in between before anything else.
3. **The profile's confounders:** e.g. the V8 version and app-build settings for wasm; machines, OS image and PGO-data bumps natively.
4. **Sibling lanes (KQL 4):** compare the same two commits on every lane (other archs, OSes and configs). **Join on `BuildGitHash`**: native lanes give the same commit different `BuildName`s. Which lanes moved, and in which direction, is usually the strongest clue (profile).
5. **Partitions (KQL 5):** for many-test issues, check whether every partition moved or only some. Some-only or toggling points at lab state (see #82538 in [references/case-studies.md](references/case-studies.md)).

## Step 4: Split overhead artifact from real regressions (per benchmark)

BDN reports **workload − overhead**. The overhead loop calls an empty `[NoInlining]` method. If a JIT, R2R, runtime or engine change makes that call cheaper (prolog, call sequence, stack probe), every result on that lane goes *up* by a constant even though no benchmark got slower. This applies to every arch; skip this step for a single test whose shape isn't a constant shift. One lab step can mix that artifact with real regressions (#82841 did), so decide **per benchmark**, not with one verdict:

```bash
# Helix job = RunCorrelationId (KQL 1/5). Needs hlx auth. --names fetches only the filed tests' report files
# from whichever partitions hold them (seconds); drop it to fetch whole partitions for the suite-wide view.
python3 <skill-dir>/scripts/perf-issue-parse.py <N> [<M>...] > issues.json
# --prefix = RunWorkItemName without its number: x64.micro.net11.0.Partition, wasm.x64.micro.net12.0.Partition, ...
python3 <skill-dir>/scripts/fetch-bdn-reports.py <JOB_BEFORE> --partitions 0-14 --prefix <P> before/ --names issues.json
python3 <skill-dir>/scripts/fetch-bdn-reports.py <JOB_AFTER>  --partitions 0-14 --prefix <P> after/  --names issues.json
python3 <skill-dir>/scripts/bdn-overhead-check.py --before before --after after --names issues.json   # the filed tests
python3 <skill-dir>/scripts/bdn-overhead-check.py --before before --after after --tsv > all.tsv       # whole suite
# Confirmed list: 2-3 clean runs per side (fetch each build's job), one --before/--after per run
python3 <skill-dir>/scripts/bdn-overhead-check.py --before b1 --before b2 --after a1 --after a2 --names issues.json
```

For each benchmark it splits Δresult into the **overhead part** (−Δoverhead, the harness artifact) and the **workload part** (Δworkload, the real change), and assigns a class:

| Class | Meaning | Action |
|---|---|---|
| `overhead-only` | Only the overhead loop moved | Artifact. Explain it once (what made the overhead call cheaper) and rebaseline. |
| `workload-regression` | The benchmark's own loop got slower | Real. It goes on the isolation list (Step 4b). |
| `both` | A real regression *and* a material overhead shift | Real. Report the workload part, not the reported delta. |
| `workload-improvement` | The benchmark's own loop got faster | Note it; it often points at the same culprit. |
| `unchanged` | Below the thresholds (`--pct` default 5%, `--min-ns` default 1 ns, noise check) | — |

The class is decided on the **workload change itself** (relative and absolute thresholds plus a noise check), never relative to the overhead change. Otherwise a real +4 ns regression on a 6 ns benchmark hides behind a −3.25 ns overhead drop (#82851). With one run per side, the noise check only covers within-run jitter, and the script labels the list unconfirmed. With 2–3 runs per side it requires non-overlapping runs, like KQL 9. On #82851's filed tests that gave 117 real regressions, vs 104 from KQL 9 on the same builds.

The summary tells you how many of the *reported* regressions are overhead-only vs real. Report both groups. Never call the whole issue an artifact while a `workload-regression` or `both` list exists. Confirm the real regressions across builds before attributing them: multi-run `bdn-overhead-check.py` for the filed tests, KQL template 9 for the whole lane, or KQL 2 for a single test. KQL 9 needs **this lane's** overhead values (r2r and composite differ). It must also exclude the benchmarks whose own overhead/op is ~0 (`OperationsPerInvoke`; `--emit-low-overhead-kql`); otherwise it reports a cluster of fake improvements at exactly −Δoverhead. Use `bdn-overhead-check.py` for improvement counts.

> **Baseline contamination:** KQL 9's "before" builds must not straddle an earlier step. In #82852 the before set included the #82841 overhead step one build earlier, which inflated the movers from 83 to 245. Before running KQL 9, run KQL 3 between the first and last "before" builds (and between the "after" builds) and confirm they're flat. If they aren't, move the window.

### Step 4b: Isolate the real regressions

For the confirmed `workload-regression` / `both` list:

For the confirmed `workload-regression` / `both` list (or a single filed test):

1. **Group the list** by lane (which sibling lanes move too? KQL 4) and by area (namespace, kind of code). Different groups can have different culprits.
2. **Rank the suspects** with Step 5. For each group, ask which suspect touches that kind of code.
3. **Local A/B** with each suspect reverted, using the profile's tools: two `corerun` builds and the dotnet/performance microbenchmarks natively (`runtime-performance` / `performance-benchmark`), or `wasm-r2r-local-repro` for wasm (one cross-JIT variant per revert, BDN-shaped harness, `ab-run.py`). Compare the **workload**: the variant whose revert removes the slowdown is the culprit for that group.
4. **Codegen evidence** for the regressed methods and their callees: SuperPMI asmdiffs or `DOTNET_JitDisasm` natively; `wat-diff.py` and the engine machine-code scripts for wasm (profile).
5. **Lab probe if local doesn't reproduce** (`perf-lab-probe`, if installed; internal; needs approval). Use a control plus one variant per suspect revert on the issue's lane, and compare the regressed benchmarks' *workload* in the probes' reports with this same script.

## Step 5: Rank the commits in the range

Run inside a dotnet/runtime clone, against the narrowest range from KQL 1 (not the issue's possibly wider baseline):

```bash
python3 <skill-dir>/scripts/commit-range-suspects.py <last-good-sha> <first-bad-sha> --issue 82841.json   # profile + arch from the lane
python3 <skill-dir>/scripts/commit-range-suspects.py <last-good-sha> <first-bad-sha> --profile coreclr --arch arm64
```

It lists first-parent commits scored for the lane's profile by what they touch (JIT, arch-specific JIT files for the lane's arch, VM, GC, CoreLib, crossgen2/R2R, wasm JIT/host, Mono; tests and docs score 0), and flags dependency/SDK bumps, app-build/harness changes and, for wasm, the V8 pin. App-build changes matter only if the lab uses them; the profile shows how to check the Helix console (`fetch-bdn-reports.py --console`).

The ranking is a triage aid. Read the top diffs and ask how each one could produce the observed shape and lane pattern. A commit that changes *every method's prolog* explains a constant shift; a memory-ordering change explains an arch split; a commit that grows an image can trip an engine threshold.

## Step 6: Choose the next step

| Situation | Next step |
|---|---|
| All reported regressions `overhead-only` | Write it up (Step 7). Optionally show the harness method's codegen before and after. |
| Real `workload-regression` / `both` list | Isolate them (Step 4b). Report the artifact and the real regressions as separate groups. |
| Single suspect at a single-build step | Name it, with the lane pattern as evidence; propose a codegen diff and a local A/B with only that change toggled (profile tools) |
| Arch/OS split with a trade-off (one lane better, another worse) | Report both sides with numbers; the owner decides. Suggest the codegen diff for the regressed arch and an alignment check |
| Layout lottery (Step 2) | Report it and recommend closing it as not actionable. **No local A/B:** a placement effect won't reproduce on a different host or engine, and a non-repro proves nothing. Only if the mechanism is wanted: a lab probe with a control plus one variant per suspect reverted. |
| Engine bump in range (wasm), machine/image change, or per-partition plateau | Lab probe runs (`perf-lab-probe`, if installed; internal access). Don't trust local non-repro. |
| Harness/perf-repo change in range | Diff dotnet/performance between the two `RunPerfRepoHash` values |

When the answer is a lab probe, say so in those words and make it concrete. Load `perf-lab-probe` if it's installed, and propose the **probe set**: a control (the bad commit as-is) plus one variant per hypothesis (suspect reverted; for wasm, V8 version changed), naming the lane and partitions to compare. Never queue probes without the user's approval.

## Step 7: Report

Draft the comment and **show it to the user before posting**. Post it as a comment on the autofiled issue (or one comment covering related issues). Structure:

```markdown
## Analysis: <one-line verdict, naming the PR if known>

**Summary:** <cause, whether it is a product regression, confidence>

### Range
<lane; lab builds around the step with 1–2 representative tests; perf-repo hash (and V8 for wasm) constant or not; commits in range>

### Shape of the regression
<size-band table with a control column (many-test issues); sibling lanes by commit; partitions>

### Overhead artifact vs real regressions
<class counts for the filed tests; the real-regression list with workload before→after; what is still unattributed>

### Why <PR>
<mechanism with evidence: codegen, BDN overhead numbers, A/B>

### Not established / next steps
<what was NOT shown; how to confirm: the concrete next experiment, e.g. "lab probe run: control vs <suspect> reverted">

> [!NOTE]
> This analysis was generated with AI assistance.
```

## Pitfalls (each one has cost days)

1. **Treating `RegressionDate` as the culprit.** It's the compare build's commit time.
2. **Querying the wrong lane.** A filter on `CompilationMode` alone mixes in `runtimeasync`/`r2r_interpreter` or other archs. Use `--lane-kql`. Across lanes, join on commit, not `BuildName`.
3. **"Couldn't reproduce locally, so X is ruled out."** A non-reproducing environment rules nothing out (#82538: V8 was "ruled out", and V8 was the cause).
4. **Filtered or different-hardware local runs** don't reproduce per-partition, per-machine or alignment effects.
5. **Skipping the perf-repo hash, the profile's confounders and the BDN overhead check** before blaming runtime code.
6. **Near-zero "improvements"** (ratio 0.0–0.8 on tiny tests) are often BDN overhead artifacts. They move with the regression.
7. **Public PR perf lanes** are sanity checks (few iterations, subsets). They don't give comparable numbers.
8. **Whole-job failures** mean missing data, not wrong data.
9. **Elimination isn't mechanism.** State what was and wasn't established, and how confident you are (#81299).
10. **Emulated or shared-machine timings** (Rosetta, busy laptops) produce noise that looks like signal. Alternate A/B runs and repeat.

## References

- [references/kql-templates.md](references/kql-templates.md): validated KQL for inventory, series, size bands, sibling lanes, partitions, mirror test, raw samples, workload reconstruction, history CV
- [references/profiles/](references/profiles/): lane profiles (coreclr-native, wasm)
- [references/case-studies.md](references/case-studies.md): #78368 (native), #82840/#82841, #82851, #82852, #82538, #81299 with a shape→hypothesis cheat sheet
- [references/legacy-mono-wasm.md](references/legacy-mono-wasm.md): data gaps, dotnet/performance methodology changes, Mono SIMD patterns
