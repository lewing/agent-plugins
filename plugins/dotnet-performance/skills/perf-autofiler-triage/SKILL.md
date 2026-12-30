---
name: perf-autofiler-triage
description: Triage performance regression issues auto-filed in dotnet/perf-autofiling-issues on any lab lane - native CoreCLR (x64/arm64/x86; tiered, runtimeasync, r2r_interpreter), wasm CoreCLR R2R/composite/interpreter and Mono. USE FOR "investigate perf-autofiling issue", "is this regression real", finding the exact lab step and commit, classifying a regression's shape (constant shift, proportional, per-partition plateau, layout flip), pulling dotnetperf Kusto data for the issue's lane, comparing sibling lanes, checking confounders (perf repo, machines, PGO data, V8), separating BenchmarkDotNet overhead artifacts from real workload changes, issues whose tests moved at several lab steps, improvement issues and their trade-off regressions, ranking suspect commits, and drafting the analysis comment. DO NOT USE FOR running benchmarks locally (use runtime-performance or wasm-r2r-local-repro), wasm binary diffs (use wasm-binary-analysis), or CI test failures (use ci-analysis).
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

> **Fetch BDN reports the day the issue appears.** Helix keeps the lab's result files only about 5–7 days *from the lab run* (5 days worked, 6 gave 404, 7 gave 403), and the autofiler can file an issue a week after the step (#83137: step Nov 17, filed Nov 24, reports already gone). `perf-issue-parse.py` prints the step's age and a `!!` warning. As soon as KQL 1 gives you the Helix jobs around the step, run `fetch-bdn-reports.py` (Step 4) for both sides, even before you know you'll need the overhead split. Kusto keeps the numbers much longer.

## Step 1: Parse every issue, including the comments

The autofiler appends more regressions as comments, and related issues (same lab step, different baseline) are often filed separately. Parse all of them together. **If the summary prints a `!!` report-age warning, go fetch the BDN reports now** (KQL 1 for the Helix jobs, then Step 4's `fetch-bdn-reports.py`), before anything else.

```bash
python3 <skill-dir>/scripts/perf-issue-parse.py 82840 82841 --summary   # human summary
python3 <skill-dir>/scripts/perf-issue-parse.py 82841 > 82841.json       # full JSON (add --adx for each test's KQL)
python3 <skill-dir>/scripts/perf-issue-parse.py 82841 --lane-kql > lane.kql  # <LANE FILTER> for every KQL template
```

The summary prints the **lane**: build repo and branch, profile, arch, OS family, the queue from Run Information, and the exact config set from the issue's DATA block. Use `--lane-kql` for single-lane queries: it matches the full lab queue when available, compares config keys and values without case, and checks the exact key count (a `runtimeasync` or `r2r_interpreter` lane shares queue and arch with plain tiered). When comparing sibling lanes, keep the issue's build repo and branch but vary the lane filters. Native issues are small (one to a few tests) and split by lane, so look for sibling issues from the same step (`gh search issues --repo dotnet/perf-autofiling-issues <compare sha>`) before calling it isolated.

If the issue already has an analysis comment (from a bot or a person), treat it as a hypothesis: verify its step, confounders and attribution yourself before repeating it. Some have been right (#82852, #78368's bisection), and some were incomplete (#82841 missed real regressions) or wrong (#81299).

The summary gives configs (lane), queue, baseline..compare range(s), tier counts and the **shape table** (median Δns and median ratio per timing band), separately for regressions and improvements. Size counters count as filed changes but stay out of timing bands. Their JSON `baseline_bytes` and `test_bytes` are derived from rounded issue-table sizes, not exact lab values. Note: the issue's `RegressionDate` is the compare build's commit time. It isn't the culprit.

**Don't assume one step.** The autofiler can file tests that moved at different lab builds under one baseline..compare range, including steps one or two days *after* the compare commit (#83135: LinkedList and ImmutableQueue/Stack moved after it). Find each filed test's step independently (Step 3b) before attributing anything.

**Improvement issues have a trade-off side.** For an issue that files improvements, search for regression issues filed from the same step (same compare sha, or the step's commit) on this and sibling lanes: `gh search issues --repo dotnet/perf-autofiling-issues <compare sha>`. In #83135, #137575's SearchValues improvement came with `IndexOfAnyExcept`/`LastIndexOfAnyExcept` +26–35% (#83100), and #137144's `SetEnvironmentVariable` −60% on the R2R lanes was +148% on the interpreter lane (#83045/#82898). Report both sides.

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
| **Per-GC cost change** | Tests that never GC are flat; the others slow (or speed up) in proportion to their gen0 GC rate, by a roughly fixed amount per GC, while the GC counts stay the same | What every GC walks changed: R2R image shape, GC info, stack-walk/code lookups (wasm #83946: composite +7 µs per GC, `r2r` −4 µs). `gc-cost.py` on KQL 16 |
| **Everything after a data gap** | Large uniform jump after weeks without data | Harness/methodology change → [references/legacy-mono-wasm.md](references/legacy-mono-wasm.md) |

When `mode-split.py --pairs` (KQL 15) finds an earlier lane-wide excursion on the same lane, compare the current step with it: `--compare <excursion KQL 14> --ceiling <its revert>`. A per-test correlation near the noise ceiling means a shared mechanism, so a cause present only now (a V8 bump, a commit in this range) isn't the explanation (#83858; wasm profile).

For a wasm step that moves `r2r` (per-assembly) more than its siblings, split by execution mode: `mode-split.py` on KQL 14. It shows whether the moves concentrate in tests that `r2r` runs mostly interpreted, which signals interp↔R2R transition costs in the runtime (wasm profile).

For a change that clusters in allocating tests, run KQL 16 and `gc-cost.py` before blaming allocation code. They show per lane whether the change scales with gen0 GCs per op (per-GC cost), with bytes allocated (KQL 12, allocation path), or with neither. They also check that the GC counts didn't change: changed counts mean GC policy or heap sizing instead.

For a layout lottery: confirm the lane split (KQL 4), count up **and** down (KQL 3 with `countif(R > 1.1)` / `countif(R < 0.9)`), compare history CV and level switches against the sibling lanes (KQL 10, the decisive query in #82852), and run the mirror test on any recovery (KQL 6). If it holds, report a layout reshuffle and recommend closing it as not actionable; local A/B is pointless (Step 6).

Confirm the shape across the *whole suite* with lab data, not just the filed tests. KQL template 3 in [references/kql-templates.md](references/kql-templates.md) runs the same band analysis over every test in the lane, plus a control pair of earlier builds.

## Step 3: Pull lab data and rule out confounders first

Use the dotnetperf Kusto cluster (`https://dotnetperf.westus.kusto.windows.net`, db `PerformanceData`) through a Kusto tool if one is available. Otherwise use `python3 <skill-dir>/scripts/kusto-query.py '<KQL>'` (or `-f file.kql`), which authenticates with `az login`. Use `--format tsv` when piping results or test names into later steps. Exit code 3 means a **partial result**: the query hit a Kusto limit (500,000 rows) or reported an error, and the rows printed are incomplete; aggregate more or narrow the window. In the [KQL templates](references/kql-templates.md), replace `<LANE FILTER>` with `lane.kql` from Step 1. Where a template needs separate repo/branch values, use `lane.repo` and `lane.branch` (for example, `dotnet/sdk` and `11.0`), not runtime main defaults.

### Optional conversational canvas

When `adx-benchmark-viz` is available, use it for interactive time series,
paired comparisons, ratio distributions, and ranked tables. The whole
`dotnet-performance` plugin supplies the extension; skill-only installs and
the public skill mirror do not. Without the canvas, continue with the existing
TSV analysis and Step 3b's static plot.

The **foreground agent** executes authenticated, read-only queries using the
exact issue-lane filter above; neither the extension nor its iframe queries
ADX. Discover the canvas's input/action schemas before opening it. Normalize
exact results into the documented **version-1** contract under the session
workspace, not the plugin/skill directory. The contract and mapping examples
are in the installed plugin's `extensions/adx-benchmark-canvas/README.md`
([repository copy](../../extensions/adx-benchmark-canvas/README.md)).
Retain exact numeric values and UTC timestamps, distinguish run/configuration
identities, convert timing units to nanoseconds, and omit unavailable optional
statistics rather than inventing them. Bound or aggregate the query to fit
5,000 rows and the documented sample limits; do not present partial ADX
results as a complete analysis.

Open with a stable `analysisId` and optional session-relative
`dataArtifactPath`. Reuse the panel's `instanceId` for `set_analysis`,
`append_rows`, `set_view`, and `select_benchmark`. Reopening a populated
analysis preserves edits; use `set_analysis` to explicitly replace its data.
Never put credentials, tokens, or arbitrary KQL in artifacts or canvas state;
`metadata.querySummary` is a short human-readable description, not query text.
The canvas is exploratory evidence, not per-step attribution: retain Step 3b
and its static plot for multi-step write-ups (no v2 timeline or matrix).

### Lab data checklist

1. **Run inventory (KQL 1):** find the last-good and first-bad `BuildName`, their commits, Helix job ids (`RunCorrelationId`) and partitions. Skip partial runs (fewer tests or partitions). For one or a few tests, add a `TestName` filter and read the series: the step is the first build where it moves and stays, and the commits between those two builds are the real range (often far narrower than the issue's).
2. **Perf-repo hash:** if `RunPerfRepoHash` changes across the step, check the dotnet/performance commits in between before anything else. `lab-steps.py` (Step 3b) flags it automatically. #83089 was entirely dotnet/performance#5349 (forced JIT tiering, no warmup): every 64-bit lane stepped at its own first build on the new perf commit, and only tests ≥100 ms moved.
3. **The profile's confounders:** e.g. the V8 version and app-build settings for wasm; machines, OS image and PGO-data bumps natively.
4. **Sibling lanes (KQL 4):** compare the same two commits on every lane (other archs, OSes and configs). **Join on `BuildGitHash`**: native lanes give the same commit different `BuildName`s. Which lanes moved, and in which direction, is usually the strongest clue (profile).

   **Before using a lane as a control, compare absolute times, not just ratios.** A lane can run a test in a different execution mode. On wasm, the per-assembly `r2r` lane often runs generic `Int32` instantiations and vector helpers *not* precompiled, 10–50× slower than composite (`Span<char>.IndexOfValue` 350–700 ns on `r2r` vs 7–195 ns on composite; `CreateAddAndClear<Int32>.ImmutableStack` 57 µs vs 17 µs). "Flat on `r2r`" then says nothing about the precompiled code. If the control lane is within a few × of the interpreter rather than of the issue's lane, it isn't a control for that test (profile).
5. **Partitions (KQL 5):** for many-test issues, check whether every partition moved or only some. Some-only or toggling points at lab state (see #82538 in [references/case-studies.md](references/case-studies.md)).

### Step 3b: Multi-step attribution

When the filed tests don't all move at one build (different step builds in their series, a mix of improvements and regressions, or tests moving after the compare commit), attribute **per step**, not per issue:

```bash
python3 <skill-dir>/scripts/kusto-query.py -f series.kql --format tsv --max-rows 500000 > series.tsv   # KQL 11
python3 <skill-dir>/scripts/lab-steps.py series.tsv --issue issues.json [--repo ~/src/runtime] [--outages] [--perf-repo gh] \
   [--bdn bdn.tsv --bdn-probe probe.tsv]
python3 <skill-dir>/scripts/lab-steps.py series.tsv --table r2r_composite --from 2026-11-16 --to 2026-11-18   # eyeball
```

`lab-steps.py` finds each test's steps on every lane in the series (rolling-window medians, non-overlapping windows, a threshold of 3% or 4× the series' noise), then groups steps whose build brackets overlap. For each step group it prints:
- the narrowest lab-build commit range all members agree on;
- the tests and sibling lanes that moved, and each move's share of the filed change;
- whether the new level holds, and which earlier step it reverses (the mirror test);
- whether it's after the issue's compare commit;
- with `--repo`, the top ranked suspects for that range (`commit-range-suspects.py`).

It starts with one line per **filed test**: its steps on the issue's lane and a verdict (`in range`, `AFTER compare` for a later step the autofiler grouped in, `split` across several steps, `drift` for a cumulative move through smaller or noisier steps, which are listed, `outage step` when most of that move is one sub-threshold step across a lab outage, `no step` within noise, `no data` missing from the series). A step counts as a **mirror** of an earlier one only if it returns the test to the level it had before that step; a move to a new low or high isn't a reversal. A test missing from a build (a partial lab run, e.g. 14 of 15 partitions) gets a wider bracket, marked `own bracket`; don't mistake its boundary for a different step. Then treat each step group separately: confounders (Step 3), shape and overhead (Steps 2 and 4), suspects (Step 5), and layout checks (mirror reversal, composite-only, sibling lanes flat).

**Filed values vs the lab.** The autofiler's filed baseline and compare values come from its own windows, not necessarily the lab level at its baseline/compare commits. In #82963, 56 of 63 filed baselines matched the Nov 7–11 level rather than the lab at the baseline commit, and 57 of 63 compares matched Nov 17–20. So each filed delta spanned four steps: two before the baseline, #137465 in range, and one after the compare. With `--issue`, `lab-steps.py` checks every filed test.
- It prints how many filed values match the lab at the commits, and which stretch the others match.
- It splits each filed change into **pre-baseline**, **in range** and **after compare** parts.
- It flags `filed delta mostly pre-baseline` / `after compare` / `outside the filed range`. When that part is larger than the test's noise, the verdict becomes `BEFORE baseline` (the listed pre-baseline steps are the cause) or `mostly AFTER compare`.

A step's "share of the filed change" is relative to that filed delta. "Opposite to the filed change" usually means an overhead artifact moved the reported value the other way in range while the filed delta came from other steps. `--bdn TSV` (from `bdn-overhead-check.py --tsv` for the in-range step) adds each test's class and workload change. `--bdn-probe TSV` (the same for a probe pair, oriented like the lab pair) adds the share of the workload change the probe recovers.

**One-build levels.** When the first build after a step sits at a level of its own and the next builds move again, the step says so. #82963 `Span<Byte>.Clear(33)`: +3.25 ns overhead artifact at `.4→.5`, then −22% at `.5→.6` (#137517). One build can't tell a second change from an outlier; check the BDN split or a probe. The plot marks these, and any smaller step of a drawn test outside the colored bands, with ▼ and its size.

**Harness changes.** For every step group, `lab-steps.py` checks whether the perf-repo commit (`PerfRepo`) or the benchmark TFM (from the work item name, e.g. `net11.0 → net12.0`) changes inside the bracket. Kusto has no SDK or BDN version column; those arrive with a perf-repo change. If at least 80% of the issue lane's moving tests move on most of the lanes that went through the change, each at that lane's own first build on it, it prints `!! HARNESS CHANGE`. The runtime commit range is then **not** the cause; don't narrow it with sibling lanes, and diff dotnet/performance instead. `--perf-repo PATH` (a local clone) or `--perf-repo gh` lists the dotnet/performance commits; the plot's legend carries the note. When only a few tests fit, it prints a confounder note instead. #83086's outage also changed the perf repo and TFM, but its Mac-only gains moved on 1 lane of 10, so the harness only confounds its cross-platform tests.

**Single outliers.** Step detection tolerates one odd build next to a strong step on a stable series: an outlier far beyond both levels right after the step (#83089 SOR on Mac: 549 → 635 ms, then one 334 ms build), or a one-build spike in the pre-step window. The boundary is then placed by a majority vote over the surrounding builds. Without that, the step lands one build late or isn't found at all ("AFTER compare", "drift").

**Plot axis and outages.** Without `--from`, `lab-steps-plot.py` crops a long issue-lane outage that ends before the first drawn step. A note in the figure says so (#83701: an 8-day outage between the issue baseline and the step squeezed the step against the edge). With `--from` it warns instead.

**Outages and wide brackets.** Lab queues go down for days (#83086: every native lane had no build for 6 days, a 141-commit gap, and the Mac queue stopped again after Nov 12). `lab-steps.py` lists the issue lane's outages (no build for more than 24 h), and `--outages` prints a builds-per-day map of every lane. A group whose bracket spans more than 24 h or 50 commits (with `--repo`) gets a `!!` warning: the suspect list is a shortlist, and the attribution needs a local A/B, a bisect or a probe. A sibling lane narrows a group's range only when it **shows the same move**: the same tests moving the same way (within 2×) for at least half of the issue lane's movers. Siblings with a different move are marked and don't narrow (a Windows arm64 `StackWalk` step inside the Mac outage used to shrink the 141-commit range to one hour).

**Cross-queue check (CoreCLR wasm).** CoreCLR wasm lanes run on two queues with the same `RunConfigurations`:
- `Ubuntu.2204.Amd64.Viper.Perf` (AMD EPYC 9124, Zen 4; lane names `x64 ubuntu ...`);
- `AzureLinux.3.Amd64.Wombat.Perf` (Intel Core Ultra 7 265K, hybrid P/E cores; `x64 azurelinux ...`).

`r2r` and `r2r_composite` have run on both since `20261215.10`, and the interpreter since `20261221.1` (dotnet/performance#5383). For each wasm lane that steps in a group, `lab-steps.py` reads the twin lane (same arch and config, other queue) across that lane's bracket, using the median of up to `--window` builds on each side, and prints a `queues:` line. The same classification is in `--json` (`cross_queue`, and `twin` per member) and in the plot legend:
- **both queues**: at least half of the moving tests with twin data move the same way, by at least half as much. Code, V8 or harness are all still possible, and so is an address-dependent collision in a runtime cache (#84218, likely).
- **`<queue>` only** (e.g. `Viper only`): the twin is flat across the same builds. A real code change usually moves both queues, so a one-queue step points at a **layout or microarchitecture artifact**. For tests that copy a few KB, suspect glibc's `rep movsb` path on Viper first (#84319). For an interpreter step, check `__stack_pointer` mod 4096: #83858 was one store that crossed a 4 KB page at a single offset, and it was fixable (static-layout shift in `references/profiles/wasm.md`). With fewer than 3 tests it's marked weak.
- **twin has no data**: the twin has fewer than 2 builds on a side (the lane hadn't started yet, or an outage), or isn't in the input. KQL 11 without an OS or queue filter includes both queues. Fall back to the other lanes.

Caveat: Wombat's hybrid cores make its series noisier. A benchmark scheduled on an E-core runs slower, so a Wombat-only move of a few percent, or a twin that's "flat" within its noise, needs more builds or `--table` before it counts as evidence. Weigh the class against the step's size and each queue's CV.

**A picture for the write-up.** Once the steps are attributed, draw them:

```bash
python3 <skill-dir>/scripts/lab-steps.py series.tsv --issue issues.json --json > steps.json
python3 <skill-dir>/scripts/lab-steps-plot.py series.tsv steps.json --out steps-<N> --steps 4,5,6,7 \
   --label "7=D: dotnet/runtime#137575, #137144 (high)" --label "6=C: composite layout (high)" [--tests RX1 RX2 ...] [--from 2026-11-10]
```

**Probes in the picture.** For a lab probe pair (`perf-lab-probe`), add `--probe control=<branch prefix or BuildName> --probe revert=<...> --probe-series probes.tsv` (KQL 13).
- Probe builds carry their base commit's timestamp, so they would land on top of the main build at that commit. Instead each probe is drawn in a slot right of the series, on the row's normalized scale, with its own marker (○ control, ◆ variant) and lane color.
- A dashed guide marks each lane's level before the probed step (`--probe-step ID`, default: the step with the most filed movers). A variant on the guide undoes the step.
- `--probe-helix NAME=FILE` (`lab-helix-jobs.py BUILD --json`) turns a missing probe value into a grey marker with its reason, e.g. "Partition14 failed (exit 1)".
- `--recovery` adds one row per filed test with (variant − control) / (pre − post) per lane, where 1.0 = the variant undoes the whole step.
  - `--recovery-issue sibling.json` (perf-issue-parse output, e.g. a trade-off sibling) and `--recovery-tests REGEX ...` add rows, tagged `[#N]` / `[+]`. The sibling issue's own lane is added too.
  - `--bdn LANE=TSV` (the lab step) and `--bdn-probe LANE=TSV` (the probe pair, `--before` variant, `--after` control) switch that lane to BDN workload values. Both are repeatable per lane (`r2r=…`, `r2r_composite=…`); a bare TSV means the issue lane.
- **Name steps by build, not id.** `--steps`, `--probe-step` and `--label` take a group id, a build, a bracket (`20261117.4->20261117.9`) or `LETTER@BUILD` (`--label "E@20261117.9: #137473"`). A bare build is the step's **after** build, the first changed one: `20261117.9` means `PREV->20261117.9`. If no step ends at that build, a step that starts there (its last-good build) matches. Two candidates at the same level are an error that lists them, and the script prints every bracket it resolved. Group ids shift when the series changes; #83138's step E was group 9 with 39 tests and group 7 with 61. An explicit `--tests` list is never cut to `--max-rows`. Each `--tests` value is an exact test name, a regex, or, when the regex finds nothing or doesn't compile, a plain substring. So pasted names with `<>()[]` work as they are (`--tests-literal` forces substrings). A value that matches nothing exits with near-miss suggestions.

It writes `steps-<N>.svg` (stdlib only), a PNG when a converter is available (cairosvg, rsvg-convert, headless Chrome/Edge, or macOS qlmanage), and `steps-<N>.md` with the image reference.
- **Rows:** small multiples, one row per representative test (default: the 1–2 largest filed moves per step on the issue's lane), normalized to the level before the first step. Sibling lanes are drawn faintly.
- **Outages:** gray bands where the issue lane has no builds for more than 24 h; lines break there instead of ramping across the gap. By default it draws the 3 sibling lanes closest to the issue lane (fewest differing arch/OS/config tokens); `--siblings REGEX` picks others, `--no-siblings` none.
- **Steps:** each step is a colored band over its lab-build bracket. The dashed lines are the issue's baseline/compare commits, and steps after the compare commit are marked `*`.
- **Legend:** maps each band to its label, builds and commit range. A filed test with no step found moved within its noise; look at it with `--table` before dismissing it.

## Step 4: Split overhead artifact from real regressions (per benchmark)

BDN reports **workload − overhead**. The overhead loop calls an empty `[NoInlining]` method. If a JIT, R2R, runtime or engine change makes that call cheaper (prolog, call sequence, stack probe), every result on that lane goes *up* by a constant even though no benchmark got slower. This applies to every arch; skip this step for a single test whose shape isn't a constant shift. One lab step can mix that artifact with real regressions (#82841 did), so decide **per benchmark**, not with one verdict:

```bash
# Helix job = RunCorrelationId (KQL 1/5). Needs hlx auth. --names fetches only the filed tests' report files
# from whichever partitions hold them (seconds); drop it to fetch whole partitions for the suite-wide view.
python3 <skill-dir>/scripts/perf-issue-parse.py <N> [<M>...] > issues.json
# --prefix = RunWorkItemName without its number: x64.micro.net11.0.Partition, wasm.x64.micro.net12.0.Partition, ...
python3 <skill-dir>/scripts/fetch-bdn-reports.py <JOB_BEFORE> --partitions 0-14 --prefix <P> before/ --names issues.json
python3 <skill-dir>/scripts/fetch-bdn-reports.py <JOB_AFTER>  --partitions 0-14 --prefix <P> after/  --names issues.json
python3 <skill-dir>/scripts/bdn-overhead-check.py --before before --after after --names issues.json   # the filed tests (both kinds; --kind)
python3 <skill-dir>/scripts/bdn-overhead-check.py --before before --after after --tsv > all.tsv       # whole suite
# Confirmed list: 2-3 clean runs per side (fetch each build's job; fetch-bdn-reports --jobs-tsv does several)
python3 <skill-dir>/scripts/bdn-overhead-check.py --before b1 b2 --after a1 a2 a3 --names issues.json   # each dir is a run
```

`--names` with perf-issue-parse JSON keeps every filed benchmark, regressions and improvements; `--kind regression|improvement` keeps one kind, and a selection that comes out empty is an error. With `--names`, the listing adds `workload-improvement` to the regression classes.

**Several lanes and builds at once:** `fetch-bdn-reports.py --jobs-tsv jobs.tsv OUT --partitions 0-14 --prefix <P> [--lanes ...] [--builds ...] [--names issues.json]` takes a TSV with Lane, BuildName and HelixJobs columns (KQL 1 with a Lane column). It runs the fetches `--parallel` at a time into `OUT/<lane>/<build>/`, waits for all of them and prints one status line each. Don't loop in the shell: `while read ...; do ... & done; wait` puts the loop in a subshell, so `wait` returns before the fetches finish (#83957 hit this twice).

**Exit 3, "Helix unreachable (outage?), not expired"** means Helix didn't answer the 15 s preflight, or the listings or downloads timed out (`--timeout`, default 60 s). The reports are still there. Retry later, and meanwhile use the KQL band test (template 3). Expired storage, where every file gives 403/404, exits 1 with its own message.

For each benchmark it splits Δresult into the **overhead part** (−Δoverhead, the harness artifact) and the **workload part** (Δworkload, the real change), and assigns a class:

| Class | Meaning | Action |
|---|---|---|
| `overhead-only` | Only the overhead loop moved | Artifact. Explain it once (what made the overhead call cheaper) and rebaseline. |
| `workload-regression` | The benchmark's own loop got slower | Real. It goes on the isolation list (Step 4b). |
| `both` | A real regression *and* a material overhead shift | Real. Report the workload part, not the reported delta. |
| `workload-improvement` | The benchmark's own loop got faster | Note it; it often points at the same culprit. |
| `unchanged` | Below the thresholds (`--pct` default 5%, `--min-ns` default 1 ns, noise check) | — |

The class is decided on the **workload change itself** (relative and absolute thresholds plus a noise check), never relative to the overhead change. Otherwise a real +4 ns regression on a 6 ns benchmark hides behind a −3.25 ns overhead drop (#82851). With one run per side, the noise check only covers within-run jitter, and the script labels the list unconfirmed. With 2–3 runs per side it requires non-overlapping runs, like KQL 9. On #82851's filed tests that gave 117 real regressions, vs 104 from KQL 9 on the same builds.

Optional: if your environment provides the internal perf artifact cache (`perf-cache.py`), set `DOTNET_PERF_CACHE` and `fetch-bdn-reports.py` checks it before Helix, which also covers reports that have already expired there. `--cache-put --lane <KQL 11 Lane>,queue=<RunQueue> --build <BuildName>` stores what it fetched. Without the cache, nothing changes.

**If the reports have expired** (403/404; Helix keeps about 5–7 days): use KQL 3 between the two builds (a constant Δns across size bands is the overhead-shift signature, and a flat band table rules it out), and KQL 9 with the overhead values measured from the reports of the nearest still-available run of the same lane. BDN overhead per op is stable between steps, so a nearby run stands in for the expired one. State that you did this.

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
| Layout lottery (Step 2) | Report it and recommend closing it as not actionable. **No local A/B:** a placement effect won't reproduce on a different host or engine, and a non-repro proves nothing. Only if the mechanism is wanted: a lab probe with a control plus one variant per suspect reverted. **Exception:** if one exact layout value separates slow from fast builds, it may be a fixable bug; use padding probes, then a memory trace (#83858). |
| Engine bump in range (wasm), machine/image change, or per-partition plateau | Lab probe runs (`perf-lab-probe`, if installed; internal access). Don't trust local non-repro. |
| Harness/perf-repo change in range | Diff dotnet/performance between the two `RunPerfRepoHash` values |

When the answer is a lab probe, say so in those words and make it concrete. Load `perf-lab-probe` if it's installed, and propose the **probe set**: a control (the bad commit as-is) plus one variant per hypothesis (suspect reverted; for wasm, V8 version changed), naming the lane and partitions to compare. Never queue probes without the user's approval.

## Step 7: Report

Draft the comment and **show it to the user before posting**. Post it as a comment on the autofiled issue (or one comment covering related issues).

For multi-step issues, include the `lab-steps-plot.py` figure. GitHub accepts PNG or SVG attachments, but the API and `gh` can't put an image into a comment body by URL. Two practical paths:
- drag the image into the comment box in the browser; or
- run `gh issue comment N --repo dotnet/perf-autofiling-issues --body-file comment.md --attach steps-N.png` (needs a gh with `--attach`, see `gh issue comment --help`, and push access to that repo). gh uploads the image and rewrites the local path in the Markdown to the uploaded URL.

**Full evidence as an artifact.** The comment carries the verdict. The full interactive evidence goes in one self-contained HTML report: the timeline, the per-test table with BDN classes and verdicts, the panels and the provenance. `perf-report-html.py steps.json --out rep/N --series series.tsv --figure steps-N.svg --bdn ... --summary verdict.md` writes it, with a Markdown fallback. Publish it as a pull request artifact (a fix PR) or an issue artifact with `publish-artifact.py`, after `--dry-run`, and link it from the comment. [references/artifacts.md](references/artifacts.md) covers when to use which, the preview opt-in, the self-containment checks and the data-sensitivity rules: only content we'd already post publicly.

Never post without the user's approval; that includes artifacts. Structure:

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
11. **One compare commit, several steps.** The autofiler can group tests that moved at later builds under one compare commit (#83135). Check each filed test's step (Step 3b).
12. **Partial builds move the apparent step.** A build missing a partition (14 of 15) lacks that partition's tests, so their step bracket starts one build earlier than their neighbours'. Check KQL 1's partition count before reading a test-specific boundary as a different step.
13. **Unbounded Kusto queries.** A `BuildName`-only filter scans the whole table and can hang for minutes. Always bound `BuildTimeStamp` (every template does).
14. **Waiting to fetch reports.** Helix result files expire after about 5–7 days. Fetch them on day one.
15. **Lab outages make wide brackets.** A step across a multi-day outage can only be bracketed by the outage's ends (#83086: 141 commits). Don't let a sibling lane's unrelated step narrow it, and don't read a sub-threshold move across the gap as gradual drift (Step 3b).
16. **Harness changes look like runtime steps.** A dotnet/performance change (BDN config, warmup, jitting mode, TFM) moves every lane at that lane's first build on the new perf commit. Sibling lanes then "narrow" the range to whatever runtime commits happen to overlap (#83089: a loongarch-only commit). Check `PerfRepo` across every step (Step 3b flags it).
17. **Trusting the filed numbers.** The filed baseline/compare values can come from windows days away from the issue's commits (#82963), so a filed delta can be mostly steps outside its range. Read `lab-steps.py`'s filed-value check before attributing a filed delta to the range.
18. **Lane labels from `take_any`.** Every native tiered lane has the same `RunConfigurations` bag, so a summarize keyed on the bag alone merges lanes and scrambles arch/OS (#83086: the Mac series kept ~6 builds per test). Group by arch, OS and queue, as KQL 11 does.

## References

- [references/kql-templates.md](references/kql-templates.md): validated KQL for inventory, series, size bands, sibling lanes, partitions, mirror test, raw samples, workload reconstruction, history CV, multi-test series for `lab-steps.py`, allocation-rate bands, wasm execution-mode split and build-pair excursions, per-GC cost bands
- [references/artifacts.md](references/artifacts.md): HTML/Markdown reports as pull request or issue artifacts (`perf-report-html.py`, `publish-artifact.py`), artifact vs comment, sensitivity rules
- [references/profiles/](references/profiles/): lane profiles (coreclr-native, wasm)
- [references/case-studies.md](references/case-studies.md): #78368 (native), #83086 (native, lab outage, Mac-only), #83089 (harness change), #82963 (filed values outside the range), #83135 (multi-step improvements), #82840/#82841, #82851, #82852, #83858 (page-split store), #84319/#84174 (glibc copy path), #84218 (cache collision, open), #82538, #81299 with a shape→hypothesis cheat sheet
- [references/legacy-mono-wasm.md](references/legacy-mono-wasm.md): data gaps, dotnet/performance methodology changes, Mono SIMD patterns
