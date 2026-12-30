# KQL templates for the dotnet perf lab

Cluster `https://dotnetperf.westus.kusto.windows.net`, database `PerformanceData`
(the same cluster the autofiled issues' "ADX - Test Multi Config Graph" links open).
Query it with a Kusto tool if available, or with `scripts/kusto-query.py` (Azure CLI auth). The templates were validated
on a wasm lane (#82841, `20261113.4` → `20261113.5`) and a native one (#78368, Windows x64 tiered, `129ada6e62` → `f9b6d584af`).

**`<LANE FILTER>`** selects one lane. Paste the output of `perf-issue-parse.py <N> --lane-kql`:

```kusto
| where BuildArchitecture =~ 'x64' and OsName startswith 'Windows'
| where BuildRepo == 'dotnet/runtime' and BuildBranch == 'refs/heads/main'
| where RunQueue =~ 'Windows.11.Amd64.Viper.Perf'
| where array_length(bag_keys(RunConfigurations)) == 2
| extend IssueRunConfigurations = parse_json(tolower(tostring(RunConfigurations)))
| where tostring(IssueRunConfigurations['compilationmode']) == 'tiered'
    and tostring(IssueRunConfigurations['runkind']) == 'micro'
| project-away IssueRunConfigurations
```

The filter compares config keys and values without case. The exact key count matters: an `ExperimentName` lane (e.g. `runtimeasync`) or an `R2RType` lane (`r2r_interpreter`) shares
the queue and arch with plain tiered, and a filter on `CompilationMode` alone mixes them.
When the Run Information `Queue` row has a full lab queue name, the filter matches it to avoid mixing device or machine pools with identical configs. Legacy labels such as `ViperWindows` aren't used as `RunQueue` values. Keep the OS family filter rather than an exact OS version: the host OS can change within a queue.

For templates that intentionally compare multiple lanes, substitute `<BUILD REPO>` and `<BUILD BRANCH>` from `lane.repo` and `lane.branch` in the parser JSON, not the full lane filter. For example, SDK 11.0 issues use `dotnet/sdk` and `11.0`; runtime main issues use `dotnet/runtime` and `refs/heads/main`. Probe branches are selected separately.

## Facts that matter

| Column | Meaning |
|---|---|
| `BuildName` | Lab build id, e.g. `20261113.5`. Wasm lanes of one runtime build share it, but **native lanes don't** (the same commit is `20260821.4` on one lane and `.5` on another). Within one lane it identifies a run; across lanes, join on `BuildGitHash`. |
| `BuildTimeStamp` | Commit time of the built commit, **not** when it ran. The issue's `RegressionDate` is the compare build's `BuildTimeStamp`. It is not the culprit commit. |
| `BuildGitHash` | Commit that was built in `BuildRepo`. |
| `RunPerfRepoHash` | dotnet/performance commit used. **If it changes across the step, suspect the harness first.** |
| `BuildArchitecture`, `OsName`, `RunQueue` | Lane hardware/OS (`x64`/`arm64`/`x86`; `ubuntu 22.04`, `Windows 10.0.22631`, `azurelinux 3.0`, `Mac OS X ...`). |
| `RunConfigurations` | The lane's config bag, e.g. `{"CompilationMode":"Tiered","RunKind":"micro"}`, `{..., "ExperimentName":"runtimeasync"}`, `{"CompilationMode":"wasm", "RuntimeType":"coreclr", "R2RType":"r2r_composite", ...}`. Keys and values can differ in casing from the issue. The `RunConfigurations*` columns mirror some keys. |
| `RunConfigurationsJsEngine` | Often empty for wasm. Get the V8 version from `eng/testing/BrowserVersions.props` at the commit instead (wasm profile). |
| `RunCorrelationId` | **Helix job id** for the run. Use it to download BDN reports. |
| `RunWorkItemName` | Partition = Helix work item: `x64.micro.net11.0.Partition5`, `arm64.micro...`, `wasm.x64.micro.net12.0.Partition12`. Each partition runs on its own machine (and, for wasm, is its own app/composite). A test lives in one partition. |
| `OsMachineName` | Lab machine (`PERFVIPERnnn` on Viper x64, `DOTCJADE-nn` / `ddarmcedar-nnnn` on arm64). |
| `TestCounterTopCounter == 1` | Keep only the headline counter. |
| `TestCounterResultAverage` | ns per invocation for "Duration of single invocation". BDN-reported, i.e. **workload − overhead**. |
| `TestCounterResults` | Raw per-iteration samples. |
| `RunHidden == false` | Excludes hidden runs. |

**Always bound `BuildTimeStamp`.** `Measurements` is huge and partitioned by time; a query filtered only on `BuildName` (or `BuildGitHash`) scans everything and can hang for minutes (one took more than 90 s and was cancelled). Every template below has a `BuildTimeStamp between (...)` clause; keep it, about ±1 day around the builds you name. KQL 1 gives each build's `BuildTimeStamp`.

KQL gotcha: `has` matches whole terms only. `TestName has 'FirstSpan'` misses `FirstSpanTenSegments`. Use `contains` (or `has_cs` on a complete term) for substrings.

Lane label for comparing lanes (KQL 4, 10; KQL 11 builds a canonical one with sorted keys):

```kusto
| extend Lane = strcat(BuildArchitecture, ' ', tostring(split(OsName, ' ')[0]), ' ', tostring(RunConfigurations))
```

## 1. Run inventory around the step

Lists each build in the window with its commit, perf-repo hash, Helix job, and partition/machine counts. Run this first. Then pick the last-good and first-bad `BuildName` and confirm the perf-repo hash is constant across them.

```kusto
Measurements
| where BuildTimeStamp between (datetime(<FROM>) .. datetime(<TO>))
<LANE FILTER>
| where RunHidden == false and TestCounterTopCounter == 1
| summarize Tests=dcount(TestName), Partitions=dcount(RunWorkItemName), HelixJobs=make_set(RunCorrelationId, 4),
            Machines=dcount(OsMachineName), PerfRepo=take_any(substring(RunPerfRepoHash,0,10)), Queue=take_any(RunQueue)
         by BuildTimeStamp, BuildName, Commit=substring(BuildGitHash,0,10)
| order by BuildTimeStamp asc
```

A build with fewer tests or partitions than its neighbours is a partial run. Don't use it as an endpoint.

For a single test (native issues usually file one test each), add `| where TestName == '<FULL TEST NAME>'` and
`V=round(avg(TestCounterResultAverage),2)` to the summarize: the step is the first build where the series moves and stays.
A step between two consecutive lab builds narrows the range to the commits between their `Commit`s, often one or two.
For a filed size counter, replace the top-counter predicate with the exact `TestCounterName` and `TestCounterMetricName == 'bytes'` so that byte counters stay separate from timings.

## 2. One test's series (what the ADX link shows)

`perf-issue-parse.py --adx` decodes this exact query from the issue, with the lane's config. It's useful to see whether the move is a single step or a plateau that comes and goes. The function matches on config only, not arch/OS, so prefer KQL 1 with `<LANE FILTER>` and a `TestName` filter for a one-lane series.

```kusto
GetHistoricalDataWithComparisons(test=@'<FULL TEST NAME>', after=datetime(<FROM>), repo='<BUILD REPO>',
    branch='<BUILD BRANCH>', config=dynamic({<the issue's Configs as 'Key':'value'>}))
| where RunHidden == false
| project BuildTimeStamp, BuildGitHash, V=TestCounterResultAverage, RunPerfRepoHash, OsMachineName
| order by BuildTimeStamp asc
```

## 3. Suite-wide A/B by size band: constant vs proportional

**This is the shape test.** A per-invocation constant gives a flat `MedianDelta` across bands and a `MedianRatio` that shrinks toward 1. That points at harness overhead or call cost, so go to the BDN overhead check. A proportional slowdown gives a flat `MedianRatio`. Repeat the query with two earlier builds as a control.

```kusto
let before = '<LAST GOOD BuildName>';
let after  = '<FIRST BAD BuildName>';
let t0 = datetime(<BEFORE BuildTimeStamp>) - 1d; let t1 = datetime(<AFTER BuildTimeStamp>) + 1d;   // every query needs a BuildTimeStamp bound
let q = (b:string) { Measurements
  | where BuildTimeStamp between (t0 .. t1) and BuildName == b
  <LANE FILTER>
  | where RunHidden == false and TestCounterTopCounter == 1
  | summarize V=avg(TestCounterResultAverage) by TestName };
q(before) | join kind=inner (q(after) | project TestName, A=V) on TestName
| where V > 0
| extend D = A - V, R = A / V
| extend Band = case(V < 2, '0: <2', V < 5, '1: 2-5', V < 10, '2: 5-10', V < 20, '3: 10-20', V < 50, '4: 20-50',
                     V < 100, '5: 50-100', V < 1000, '6: 100-1000', V < 10000, '7: 1k-10k', '8: >=10k')
| summarize Tests=count(), MedianDelta=round(percentile(D, 50), 3), MedianRatio=round(percentile(R, 50), 3),
            ShareUp=round(1.0*countif(R > 1.1)/count(), 2) by Band
| order by Band asc
```

For #82841, `MedianDelta` was about +2.2 to +2.9 ns in every band below 1 µs, and `MedianRatio` fell from 3.7 to 1.006: a constant.

To break it down by namespace, replace the last two lines with
`| extend Ns = strcat_array(array_slice(split(tostring(split(TestName,'(')[0]),'.'),0,-3),'.') | summarize N=count(), Reg=countif(R>1.1), Imp=countif(R<0.9), MedR=round(percentile(R,50),3) by Ns | order by Reg desc`.

## 4. Which lanes moved

Compare the same commits on every sibling lane: other archs/OSes (x64 vs arm64 vs x86, Windows vs Linux), and other configs (R2R vs composite vs interpreter for wasm; runtimeasync / r2r_interpreter experiments for native). **Join on `BuildGitHash`, not `BuildName`**: native lanes number their builds independently. Patterns:
- Only one arch moves, or arm64 improves while x64 regresses: an arch-specific codegen change or code-alignment shift (#78368: #132630 dropped an arm64 barrier; Windows x64 regressed, Linux x64 didn't).
- Only the R2R/composite wasm lanes move and the interpreter doesn't: R2R codegen of the benchmark *or the harness*.
- Every lane moves: engine, harness, perf repo or machines.

```kusto
let before = '<BEFORE COMMIT SHA (10+ chars)>'; let after = '<AFTER COMMIT SHA>';
let around = datetime(<COMPARE BuildTimeStamp>);   // bounds the scan; without it the query is very slow
let q = (c:string) { Measurements
  | where BuildTimeStamp between ((around - 3d) .. (around + 1d))
  | where BuildGitHash startswith c and BuildRepo == '<BUILD REPO>' and BuildBranch == '<BUILD BRANCH>'
      and RunConfigurationsRunKind =~ '<RUN KIND>'  // the issue's RunKind, e.g. micro
  | where RunHidden == false and TestCounterTopCounter == 1
  | extend Lane = strcat(BuildArchitecture, ' ', tostring(split(OsName, ' ')[0]), ' ', tostring(RunConfigurations))
  | summarize V=avg(TestCounterResultAverage) by Lane, TestName };
q(before) | join kind=inner (q(after) | project Lane, TestName, A=V) on Lane, TestName
| where V > 0 and V < 100
| summarize Tests=count(), MedianDelta=round(percentile(A - V, 50), 3), MedianRatio=round(percentile(A / V, 50), 3),
            ShareUp=round(1.0*countif(A / V > 1.1)/count(), 2), ShareDown=round(1.0*countif(A / V < 0.9)/count(), 2) by Lane
```

For a few filed tests, add `| where TestName in (<filed>)` to `q` and drop the `V < 100` cap. If the two commits weren't both built on a lane, use the nearest builds (KQL 1 per lane).

## 5. Per partition (machine / composite plateaus)

Each partition runs on a different machine (with its own composite, for wasm). If the move is confined to some partitions, or flips per partition between runs, suspect a hardware or engine state (#82538 / #81299). If every partition moves, suspect something global. Mostly useful for many-test issues; a single native test lives in one partition, so compare its machines over time instead (KQL 1's `OsMachineName`). This query also returns the Helix job ids and partitions you need to download reports.

```kusto
let before = '<BuildName>'; let after = '<BuildName>';
let t0 = datetime(<BEFORE BuildTimeStamp>) - 1d; let t1 = datetime(<AFTER BuildTimeStamp>) + 1d;   // every query needs a BuildTimeStamp bound
let q = (b:string) { Measurements
  | where BuildTimeStamp between (t0 .. t1) and BuildName == b
  <LANE FILTER>
  | where RunHidden == false and TestCounterTopCounter == 1
  | summarize V=avg(TestCounterResultAverage), Machine=take_any(OsMachineName), Job=take_any(RunCorrelationId)
           by TestName, RunWorkItemName };
q(before) | join kind=inner (q(after) | project TestName, RunWorkItemName, A=V, MachineAfter=Machine, JobAfter=Job)
            on TestName, RunWorkItemName
| where V > 0
| summarize Tests=count(), MedianRatio=round(percentile(A / V, 50), 3),
            SmallMedianDelta=round(percentile(iff(V < 100, A - V, real(null)), 50), 3),
            ShareUp=round(1.0*countif(A / V > 1.1)/count(), 2),
            MachineBefore=take_any(Machine), MachineAfter=take_any(MachineAfter),
            JobBefore=take_any(Job), JobAfter=take_any(JobAfter) by RunWorkItemName
| order by RunWorkItemName asc
```

## 6. Mirror test (did an earlier step go the other way?)

Use this when a regression "returns" values to an older level, or when the series looks bimodal. Join four builds (A0→A1 is an earlier step, B0→B1 the reported one). Many tests with `LA*LB < 0` and `|LA+LB|` near 0 means the same state is toggling, not a new product change.

```kusto
let t0 = datetime(<A0 BuildTimeStamp>) - 1d; let t1 = datetime(<B1 BuildTimeStamp>) + 1d;
let q = (b:string) { Measurements
  | where BuildTimeStamp between (t0 .. t1) and BuildName == b and TestCounterTopCounter == 1
  <LANE FILTER>
  | summarize V=avg(TestCounterResultAverage) by TestName };
q('<A0>') | join kind=inner (q('<A1>') | project TestName, A1=V) on TestName
| join kind=inner (q('<B0>') | project TestName, B0=V) on TestName
| join kind=inner (q('<B1>') | project TestName, B1=V) on TestName
| where V > 0 and A1 > 0 and B0 > 0 and B1 > 0
| extend LA = log(A1/V), LB = log(B1/B0)
| extend Bucket = case(LB > 0.18, 'reg>20%', LB < -0.18, 'imp>20%', 'flat')
| summarize N=count(), MedA=round(exp(percentile(LA,50)),3), MedB=round(exp(percentile(LB,50)),3),
            Mirror=countif(LA*LB < 0 and abs(LA+LB) < 0.1) by Bucket
```

## 7. Raw samples (bimodality, outliers)

```kusto
Measurements
| where BuildTimeStamp between (datetime(<before BuildTimeStamp>) - 1d .. datetime(<after BuildTimeStamp>) + 1d)
| where BuildName in ('<before>', '<after>') and TestName == '<FULL TEST NAME>'
      and TestCounterTopCounter == 1
<LANE FILTER>
| project BuildName, RunWorkItemName, OsMachineName, Avg=TestCounterResultAverage, Samples=TestCounterResults
```

## 8. Schema discovery

`Measurements | getschema`, `RunInfo | getschema`. With a Kusto tool that allows control commands you can also use `.show tables` and
`.show functions | where Name == 'GetHistoricalDataWithComparisons' | project Body` (`kusto-query.py` rejects `.` commands).

## 9. Suite-wide workload reconstruction (mixed overhead + real regressions)

> **Check both windows first.** If an earlier step falls inside the "before" builds (or a later one inside the "after" builds), it contaminates the result. In #82852, including the #82841 overhead step inflated the movers from 83 to 245. Run KQL 3 between the first and last build of each side and confirm they're flat before trusting this query. If there's no overhead shift, set both `ov_` values to 0.

When the BDN overhead moved (`bdn-overhead-check.py` gives the before and after overhead medians), every lab result is off by that constant. Add it back to reconstruct each test's **workload**, and compare **3 builds per side** so that single-run noise doesn't create false regressions. Only count a test when the after range doesn't overlap the before range. This is the method that separated #82841's real regressions from the artifact (r2r: about 100 real regressions vs about 330 improvements across 5,671 tests). Pick builds with the same `RunPerfRepoHash` where possible, and repeat the query per lane (with its own `<LANE FILTER>` and overhead values; e.g. wasm `r2r`, `r2r_composite`, interpreter as a control; native x64 vs arm64).

```kusto
// paste the output of: bdn-overhead-check.py --before <reports> --after <reports> --emit-low-overhead-kql low.kql
let low_overhead = dynamic([<...>]);
let ov_before = <median OverheadActual before, this lane>; let ov_after = <... after, this lane>;
let before = dynamic(['<B1>', '<B2>', '<B3>']);
let after  = dynamic(['<A1>', '<A2>', '<A3>']);
let min_builds = 2;   // per side; a partial build (missing partition) shouldn't drop a test
let exclude_low = true;   // drop tests whose own overhead/op is ~0 (see below)
let shift = ov_before - ov_after;
Measurements
| where BuildTimeStamp between (datetime(<B1 BuildTimeStamp>) - 1d .. datetime(<A3 BuildTimeStamp>) + 1d)
| where BuildName in (before) or BuildName in (after)
<LANE FILTER>
| where RunHidden == false and TestCounterTopCounter == 1
| where not(exclude_low and TestName in (low_overhead))
| summarize V = avg(TestCounterResultAverage) by TestName, BuildName
| extend Side = iff(BuildName in (before), 'B', 'A')
| extend W = V + iff(Side == 'B', ov_before, ov_after)            // reconstructed workload ns/op
| summarize Lo = min(W), Hi = max(W), Med = percentile(W, 50), N = count() by TestName, Side
| summarize BLo = take_anyif(Lo, Side == 'B'), BHi = take_anyif(Hi, Side == 'B'), BMed = take_anyif(Med, Side == 'B'), BN = take_anyif(N, Side == 'B'),
            ALo = take_anyif(Lo, Side == 'A'), AHi = take_anyif(Hi, Side == 'A'), AMed = take_anyif(Med, Side == 'A'), AN = take_anyif(N, Side == 'A')
         by TestName
| extend Kept = BN >= min_builds and AN >= min_builds
| extend D = AMed - BMed, Pct = 100.0 * (AMed - BMed) / BMed
| extend Class = case(not(Kept), 'dropped', ALo > BHi and Pct > 5 and D > 1, 'regression', AHi < BLo and Pct < -5 and D < -1, 'improvement', 'flat')
| summarize Tests = count(), Regressions = countif(Class == 'regression'), Improvements = countif(Class == 'improvement'),
            ImprovementsAtMinusShift = countif(Class == 'improvement' and abs(D + shift) < 0.15 * shift),
            Dropped = countif(Class == 'dropped'), DroppedExamples = make_list_if(TestName, Class == 'dropped', 5)
```

**Overhead is per lane.** Measure it from that lane's own reports (`bdn-overhead-check.py` prints the before/after medians). The lanes differ (#82851: r2r 3.30→0.17 vs composite 3.33→0.077), and using r2r's values for the composite lane changed the count from 307 to 212.

**Benchmarks with ~0 overhead/op get a fake improvement.** The lane-wide constant is wrong for benchmarks with `OperationsPerInvoke > 1` (`StoreBlock`, `GuardedDevirtualization`, `Span` slicing, …). Their BDN overhead per operation is ~0, so adding 3.3 ns to their before value fakes a −3.25 ns "improvement". In #82851's composite lane that was 182 of KQL 9's 599 improvements (and about 130 of r2r's 343); regressions barely change (200 → 199). Always exclude them:
1. Run `bdn-overhead-check.py` on one before/after pair of whole-suite reports with `--emit-low-overhead-kql low.kql`.
2. Paste the generated `let low_overhead = ...;` line (365 tests for #82851's composite lane) over the placeholder.

`ImprovementsAtMinusShift` is a red-flag check: it counts improvements within 15% of exactly −Δoverhead. Without the exclusion it was 152 of 599. If a large share sits there, the improvement count is the artifact, not real change. Prefer `bdn-overhead-check.py` (per-benchmark overhead) for improvement counts in any case.

**Partial builds:** a build missing a partition lacks those tests. `min_builds = 2` with 3 builds per side keeps them, and `Dropped` reports what was still excluded instead of silently shrinking the denominator.

Replace the last `summarize` with `| where Class == 'regression' | project TestName, BMed, AMed, Pct, BN, AN | order by Pct desc` to get the list. Add `| where TestName in (<filed>)` (from `perf-issue-parse.py`) to restrict it to the filed tests.

## 10. History stability by lane (CV and level switches)

Is a test's level stable in this lane, or does it hop between discrete levels from build to build? This query computes, per lane, the coefficient of variation and the number of consecutive-build jumps above 15%. High CV and many switches in one lane with quiet siblings mean a **layout lottery**: code placement decides the level, and that lane is a poor regression signal for the test. Wasm example (#82852): `IterateFor<Int32>.IList` CV 0.27 / 14 switches in `r2r_composite` vs 0.04 / 3 in `r2r`. Natively the same happens with loop/method alignment (often one OS or arch only). For sub-10 ns tests, CV is dominated by the overhead constant and by noise, so compare absolute deltas instead.

```kusto
let tests = dynamic(['<FULL TEST NAME>', '<FULL TEST NAME>']);
let start = datetime(<FROM, ~3 weeks back>); let stop = datetime(<TO>);
let jump = 0.15;   // a level switch = consecutive builds differing by more than 15%
Measurements
| where BuildTimeStamp between (start .. stop)
| where BuildRepo == '<BUILD REPO>' and BuildBranch == '<BUILD BRANCH>'
    and RunConfigurationsRunKind =~ '<RUN KIND>'  // the issue's RunKind, e.g. micro
| where RunHidden == false and TestCounterTopCounter == 1 and TestName in (tests)
| extend Lane = strcat(BuildArchitecture, ' ', tostring(split(OsName, ' ')[0]), ' ', tostring(RunConfigurations))
// optional: | where Lane has 'wasm'   (or restrict to the issue's arch)
| summarize V = avg(TestCounterResultAverage) by Lane, TestName, BuildTimeStamp
| order by Lane asc, TestName asc, BuildTimeStamp asc
| extend Prev = iff(prev(Lane) == Lane and prev(TestName) == TestName, prev(V), real(null))
| summarize Builds = count(), CV = round(stdev(V) / avg(V), 3),
            Switches = countif(isnotnull(Prev) and abs(log(V / Prev)) > log(1 + jump)),
            Min = round(min(V), 1), P50 = round(percentile(V, 50), 1), Max = round(max(V), 1)
         by Lane, TestName
| order by TestName asc, Lane asc
```

Add `Series = make_list(round(V, 0))` to the summarize to see the levels themselves.

## 11. Multi-test series on the issue's lane and its siblings (input for `lab-steps.py`)

One row per test, lane and build: the input for `scripts/lab-steps.py` (multi-step attribution, SKILL.md Step 3b) and its `--table` view. `Lane` is a canonical label (arch, OS family, sorted `key=value` config), because `tostring(RunConfigurations)` orders the keys differently between runs. Start about 3–4 weeks before the baseline so each test's noise and earlier steps (for the mirror test) are visible, and end today so steps after the compare commit show up. Validated on #83135 (12 tests × 3 wasm lanes × 5 weeks ≈ 4,900 rows, about 4 s) and #83086 (108 tests × 11 native tiered lanes × 8 weeks ≈ 171,000 rows). Stay well under 500,000 rows: past that Kusto truncates, and `kusto-query.py` reports a partial result and exits 3.

```kusto
let tests = dynamic([<@'FULL TEST NAME', ...>]);   // perf-issue-parse.py JSON: [b.name for b in benchmarks]
Measurements
| where BuildTimeStamp between (datetime(<~4 weeks before baseline>) .. datetime(<today>))
| where BuildRepo == '<BUILD REPO>' and BuildBranch == '<BUILD BRANCH>'
//| where BuildArchitecture =~ '<arch>' and OsName startswith '<OsName prefix>'  // optional: first line of --lane-kql (the issue's arch/OS only)
| where tolower(tostring(RunConfigurations['CompilationMode'])) == '<the issue's CompilationMode>'  // same family of lanes (tiered, wasm, ...)
| where RunHidden == false and TestCounterTopCounter == 1 and TestName in (tests)
| summarize V=avg(TestCounterResultAverage), Part=take_any(RunWorkItemName), PerfRepo=take_any(substring(RunPerfRepoHash,0,8)),
            Cfg=take_any(RunConfigurations)
         by TestName, Arch=tolower(BuildArchitecture), Os=tolower(tostring(split(OsName,' ')[0])), Queue=RunQueue,
            BuildTimeStamp, BuildName, Commit=substring(BuildGitHash,0,10), CfgS=tostring(RunConfigurations)
| mv-apply k = bag_keys(Cfg) to typeof(string) on (summarize Kv = make_list(strcat(k, '=', tolower(tostring(Cfg[k])))))
| extend Lane = strcat(Arch, ' ', Os, ' ', strcat_array(array_sort_asc(Kv), ','))
| project Lane, TestName, BuildTimeStamp, BuildName, Commit, V, Part, PerfRepo, Queue
| order by Lane asc, TestName asc, BuildTimeStamp asc
```

Arch, OS and queue are grouping keys, not `take_any` values. Every native tiered lane (x64/arm64 × Linux/Windows/Mac) has the same `RunConfigurations` bag, so a summarize keyed only by the bag merges them and scrambles the `Lane` labels: in #83086 the Mac lane kept only ~6 builds per test. `lab-steps.py` appends `,queue=<RunQueue>` to a lane that has more than one queue.

Run it with `kusto-query.py -f series.kql --format tsv --max-rows 50000 > series.tsv` (the default row cap is lower). Many tests can also hit Kusto's **size cap in bytes** (`E_QUERY_RESULT_SET_TOO_LARGE`) well before 500,000 rows: #83858's 1,678 tests × 5 lanes stopped at about 262,000 rows. kusto-query.py then exits 3 and suggests `--chunk-tests N`, which runs the query once per N tests of the `let tests` list and writes one combined TSV (`--chunk-tests 300 --max-rows 2000000`). Native lanes number builds independently, so `lab-steps.py` groups steps by commit time, not `BuildName`.

## 12. Allocation-rate bands: does the change scale with allocation?

BenchmarkDotNet's MemoryDiagnoser `Allocated` counter (bytes per op) is in `Measurements` next to the duration, as `TestCounterName == 'Allocated'`. Bin a before/after window pair by allocation rate (bytes per ns) to test an allocation-path hypothesis (allocation helpers, GC, TLS access). A change in the allocator shows a median ratio that moves with the band and stays at 1.0 for tests that allocate nothing. Run the same pair on a sibling lane as the control.

```kusto
let lane = (t0:datetime, t1:datetime) { Measurements
  | where BuildTimeStamp between (t0 .. t1)
  <LANE FILTER>
  | where RunHidden == false and TestCounterName in ('Duration of single invocation', 'Allocated')
  | summarize D=percentile(iff(TestCounterName == 'Duration of single invocation', TestCounterResultAverage, real(null)), 50),
              Al=percentile(iff(TestCounterName == 'Allocated', TestCounterResultAverage, real(null)), 50) by TestName };
let b = lane(datetime(<BEFORE FROM>), datetime(<BEFORE TO>));   // a few builds just before the step
let a = lane(datetime(<AFTER FROM>), datetime(<AFTER TO>));     // a few builds just after it
b | join kind=inner (a | project TestName, DA=D) on TestName
| where D > 0
| extend R = DA / D, Rate = Al / D
| extend Band = case(isnull(Al), '?', Al == 0, '0 none', Rate < 0.05, '1 <0.05 B/ns', Rate < 0.2, '2 0.05-0.2',
                     Rate < 0.5, '3 0.2-0.5', Rate < 1, '4 0.5-1', '5 >=1 B/ns')
| summarize N=count(), MedR=round(percentile(R, 50), 3), Down10=round(1.0 * countif(R < 0.9) / count(), 3),
            Up10=round(1.0 * countif(R > 1.1) / count(), 3) by Band
| order by Band asc
```

Validated on #83086 (Mac arm64, across the Oct 29 → Nov 4 outage, about 2 s): `0 none` 1.000, `5 >=1 B/ns` 0.983 with 5.9% of tests >10% faster; AzureLinux arm64 over the same window was flat. That pointed at the allocation helpers (dotnet/runtime#136626).

## 13. Probe rows (input for `lab-steps-plot.py --probe-series`)

KQL 11's columns plus `Branch`, for lab probe builds (`perf-lab-probe`). A probe build carries its base commit's `BuildTimeStamp`, so bound the time from just before that commit. Select the probes by branch prefix (the probe pipeline appends the perf branch, e.g. `refs/heads/<runtime-branch>-<perf-branch>`) or by `BuildName`.

```kusto
let tests = dynamic([<@'FULL TEST NAME', ...>]);   // the same list as KQL 11
Measurements
| where BuildTimeStamp between (datetime(<a day before the probes' base commit>) .. datetime(<today>))
| where BuildRepo == '<BUILD REPO>'
    and (BuildBranch startswith 'refs/heads/<control branch prefix>' or BuildBranch startswith 'refs/heads/<variant branch prefix>')
| where tolower(tostring(RunConfigurations['CompilationMode'])) == '<the issue's CompilationMode>'
| where RunHidden == false and TestCounterTopCounter == 1 and TestName in (tests)
| summarize V=avg(TestCounterResultAverage), Part=take_any(RunWorkItemName), PerfRepo=take_any(substring(RunPerfRepoHash,0,8)),
            Cfg=take_any(RunConfigurations)
         by TestName, Arch=tolower(BuildArchitecture), Os=tolower(tostring(split(OsName,' ')[0])), Queue=RunQueue,
            Branch=BuildBranch, BuildTimeStamp, BuildName, Commit=substring(BuildGitHash,0,10), CfgS=tostring(RunConfigurations)
| mv-apply k = bag_keys(Cfg) to typeof(string) on (summarize Kv = make_list(strcat(k, '=', tolower(tostring(Cfg[k])))))
| extend Lane = strcat(Arch, ' ', Os, ' ', strcat_array(array_sort_asc(Kv), ','))
| project Lane, TestName, Branch, BuildTimeStamp, BuildName, Commit, V, Part, PerfRepo, Queue
| order by Lane asc, TestName asc, BuildName asc
```

Validated on #83138's probe pair (39 tests × 3 wasm lanes, about 2 s). A test missing from one probe on a lane is a failed or unfinished partition, not "no change". `lab-helix-jobs.py BUILD --json` (perf-lab-probe) records each work item's state for the plot's `--probe-helix`.

## 14. Wasm per-lane step stats (input for `mode-split.py`)

Per test and CoreCLR wasm lane (`interp`, `r2r`, `r2r_composite`), the min/max/median over 2–3 lab builds on each side of a step. `mode-split.py` classifies each test by where its `r2r` time sits between composite and the interpreter (precompiled / mixed / mostly interpreted), then counts regressions and improvements per class and lane. Use it when `r2r` moves more than its siblings (wasm profile: `r2r`-only signature).

```kusto
let before = dynamic(['<BUILD>', '<BUILD>', '<BUILD>']);   // 2-3 lab builds on each side of the step (KQL 1)
let after  = dynamic(['<BUILD>', '<BUILD>', '<BUILD>']);
Measurements
| where BuildTimeStamp between (datetime(<a day before the first build>) .. datetime(<a day after the last>))
| where (BuildName in (before) or BuildName in (after)) and BuildRepo == '<BUILD REPO>' and BuildBranch == '<BUILD BRANCH>'
| where tolower(tostring(RunConfigurations['CompilationMode'])) == 'wasm'
    and tolower(tostring(RunConfigurations['RuntimeType'])) == 'coreclr' and BuildArchitecture =~ 'x64'
    and RunQueue == '<QUEUE, e.g. Ubuntu.2204.Amd64.Viper.Perf>'   // one machine pool: other queues run the same lanes
| where RunHidden == false and TestCounterTopCounter == 1
| extend R2R = tolower(tostring(RunConfigurations['R2RType']))
| extend Lane = iff(isempty(R2R), 'interp', R2R)
| summarize W = avg(TestCounterResultAverage) by Lane, TestName, BuildName
| extend Side = iff(BuildName in (before), 'B', 'A')
| summarize Lo = min(W), Hi = max(W), Med = percentile(W, 50), N = count() by Lane, TestName, Side
| summarize BLo = take_anyif(Lo, Side == 'B'), BHi = take_anyif(Hi, Side == 'B'), BMed = take_anyif(Med, Side == 'B'),
            BN = take_anyif(N, Side == 'B'), ALo = take_anyif(Lo, Side == 'A'), AHi = take_anyif(Hi, Side == 'A'),
            AMed = take_anyif(Med, Side == 'A'), AN = take_anyif(N, Side == 'A') by Lane, TestName
| where BN >= 2   // keeps before-only rows: a lane that stopped running still classifies the tests
```

Validated on #83390 (`20261127.2/.8/.10` vs `20261128.1/.3/.4`): 17,013 rows in about 5 s. Save it as TSV (`kusto-query.py -f k14.kql --format tsv --max-rows 100000 > perlane.tsv`). For a control, run it on two earlier build triples with no step between them; the classes should be balanced on every lane. **Queue:** since `20261215.10` the AzureLinux.3.Amd64.Wombat.Perf queue also runs `r2r` and `r2r_composite` on x64; without the `RunQueue` filter their rows merge with Viper's under one lane. A lane with rows but no after values stopped running inside the window (the Viper interpreter had no builds between `20261214.3` and `20261221.1`): mode-split uses its before medians for the classes and reports no counts for it.

## 15. Wasm lane-wide change per build pair (input for `mode-split.py --pairs`)

Each wasm CoreCLR lane's suite-wide geomean ratio between consecutive lab builds in a window. A lane-wide shift that reverses a few builds later is a lab excursion, not the step. If KQL 14's before/after builds include it, that lane's counts measure the excursion. `mode-split.py --pairs` flags it.

```kusto
let builds = dynamic(['<BUILD>', '<BUILD>', '<BUILD>', '<BUILD>', '<BUILD>', '<BUILD>']);   // the window, in order (KQL 1)
Measurements
| where BuildTimeStamp between (datetime(<a day before the first build>) .. datetime(<a day after the last>))
| where BuildName in (builds) and BuildRepo == '<BUILD REPO>' and BuildBranch == '<BUILD BRANCH>'
| where tolower(tostring(RunConfigurations['CompilationMode'])) == 'wasm'
    and tolower(tostring(RunConfigurations['RuntimeType'])) == 'coreclr' and BuildArchitecture =~ 'x64'
    and RunQueue == '<QUEUE, e.g. Ubuntu.2204.Amd64.Viper.Perf>'   // one machine pool: other queues run the same lanes
| where RunHidden == false and TestCounterTopCounter == 1
| extend R2R = tolower(tostring(RunConfigurations['R2RType']))
| extend Lane = iff(isempty(R2R), 'interp', R2R)
| summarize V = avg(TestCounterResultAverage), At = min(BuildTimeStamp) by Lane, TestName, BuildName
| where V > 0
| order by Lane asc, TestName asc, At asc, BuildName asc
| extend Same = prev(Lane) == Lane and prev(TestName) == TestName
| extend R = iff(Same, V / prev(V), real(null)), From = iff(Same, prev(BuildName), '')
| where isnotnull(R)
| summarize N = count(), GeoMean = round(exp(avg(log(R))), 4), Up10 = countif(R > 1.1), Down10 = countif(R < 0.9),
            At = min(At) by Lane, Pair = strcat(From, '->', BuildName)
| order by Lane asc, At asc
```

Validated on #83701 (`20261208.1` … `20261209.3`, about 2 s). The interpreter lane read ×1.166 at `.2 → .4` with 3,535 of 5,266 tests up more than 10%, then ×0.859 at `.5 → 20261209.1`; `r2r` and composite stayed within 0.5%. Rows with a small `N` are pairs that skip a build, for tests missing from it; mode-split drops them. Builds are ordered by `BuildTimeStamp` (commit time), which matches lab order on main.

## 16. Per-GC cost bands (input for `gc-cost.py`)

Per test and lane: median duration before and after a step, the BDN `Gen0` counter (gen0 collections per 1000 operations) on both sides, and `Allocated` bytes per op. `gc-cost.py` bands the tests by Gen0 rate and reports the median Δns per band, the implied cost per gen0 GC and whether the GC counts changed. This is like KQL 12, but it bands by GC rate instead of allocation rate. Shown for the wasm CoreCLR lanes. For native lanes, replace the wasm filters with `<LANE FILTER>` and the `Lane` expression with KQL 4's.

```kusto
let before = dynamic(['<BUILD>', '<BUILD>']);              // 2-3 lab builds on each side of the step (KQL 1)
let after  = dynamic(['<BUILD>', '<BUILD>', '<BUILD>']);
let q = (b:dynamic) { Measurements
  | where BuildTimeStamp between (datetime(<a day before the first build>) .. datetime(<a day after the last>))
  | where BuildName in (b) and BuildRepo == '<BUILD REPO>' and BuildBranch == '<BUILD BRANCH>'
  | where tolower(tostring(RunConfigurations['CompilationMode'])) == 'wasm'
      and tolower(tostring(RunConfigurations['RuntimeType'])) == 'coreclr' and BuildArchitecture =~ 'x64'
      and RunQueue == '<QUEUE, e.g. Ubuntu.2204.Amd64.Viper.Perf>'
  | where RunHidden == false and TestCounterName in ('Duration of single invocation', 'Gen0', 'Allocated')
  | extend R2R = tolower(tostring(RunConfigurations['R2RType']))
  | extend Lane = iff(isempty(R2R), 'interp', R2R)
  | summarize D = percentile(iff(TestCounterName == 'Duration of single invocation', TestCounterResultAverage, real(null)), 50),
              G0 = percentile(iff(TestCounterName == 'Gen0', TestCounterResultAverage, real(null)), 50),
              Al = percentile(iff(TestCounterName == 'Allocated', TestCounterResultAverage, real(null)), 50)
           by Lane, TestName };
q(before) | join kind=inner (q(after) | project Lane, TestName, DA = D, G0A = G0) on Lane, TestName
| where D > 0 and DA > 0
| project Lane, TestName, D, DA, G0, G0A, Al
```

Validated on #83946 (`20261208.1/.2` vs `.4/.5/20261209.1`): about 5,660 rows per lane in about 2.5 s. `gc-cost.py` reports composite at +6.7 µs per gen0 GC and `r2r` at −4.4 µs, with Gen0 ratios of 1.000. On that window the interpreter lane is in a lane-wide excursion (KQL 15), so every band moves, the no-GC tests included, and the script declines it. Save it as TSV (`kusto-query.py -f k16.kql --format tsv --max-rows 100000 > gc.tsv`).
