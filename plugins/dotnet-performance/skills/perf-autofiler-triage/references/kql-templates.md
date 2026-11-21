# KQL templates for the dotnet perf lab

Cluster `https://dotnetperf.westus.kusto.windows.net`, database `PerformanceData`
(the same cluster the autofiled issues' "ADX - Test Multi Config Graph" links open).
Query it with a Kusto tool if available, or with `scripts/kusto-query.py` (Azure CLI auth). The templates were validated
on a wasm lane (#82841, `20261113.4` → `20261113.5`) and a native one (#78368, Windows x64 tiered, `129ada6e62` → `f9b6d584af`).

**`<LANE FILTER>`** selects one lane. Paste the output of `perf-issue-parse.py <N> --lane-kql`:

```kusto
| where BuildArchitecture =~ 'x64' and OsName startswith 'windows'
| where array_length(bag_keys(RunConfigurations)) == 2
    and tolower(tostring(RunConfigurations['CompilationMode'])) == 'tiered'
    and tolower(tostring(RunConfigurations['RunKind'])) == 'micro'
```

The exact key count matters: an `ExperimentName` lane (e.g. `runtimeasync`) or an `R2RType` lane (`r2r_interpreter`) shares
the queue and arch with plain tiered, and a filter on `CompilationMode` alone mixes them.

## Facts that matter

| Column | Meaning |
|---|---|
| `BuildName` | Lab build id, e.g. `20261113.5`. Wasm lanes of one runtime build share it, but **native lanes don't** (the same commit is `20260821.4` on one lane and `.5` on another). Within one lane it identifies a run; across lanes, join on `BuildGitHash`. |
| `BuildTimeStamp` | Commit time of the built commit, **not** when it ran. The issue's `RegressionDate` is the compare build's `BuildTimeStamp`. It is not the culprit commit. |
| `BuildGitHash` | Runtime commit that was built. |
| `RunPerfRepoHash` | dotnet/performance commit used. **If it changes across the step, suspect the harness first.** |
| `BuildArchitecture`, `OsName`, `RunQueue` | Lane hardware/OS (`x64`/`arm64`/`x86`; `ubuntu 22.04`, `Windows 10.0.22631`, `azurelinux 3.0`, `Mac OS X ...`). |
| `RunConfigurations` | The lane's config bag, e.g. `{"CompilationMode":"Tiered","RunKind":"micro"}`, `{..., "ExperimentName":"runtimeasync"}`, `{"CompilationMode":"wasm", "RuntimeType":"coreclr", "R2RType":"r2r_composite", ...}`. Values' case varies. The `RunConfigurations*` columns mirror some keys. |
| `RunConfigurationsJsEngine` | Often empty for wasm. Get the V8 version from `eng/testing/BrowserVersions.props` at the commit instead (wasm profile). |
| `RunCorrelationId` | **Helix job id** for the run. Use it to download BDN reports. |
| `RunWorkItemName` | Partition = Helix work item: `x64.micro.net11.0.Partition5`, `arm64.micro...`, `wasm.x64.micro.net12.0.Partition12`. Each partition runs on its own machine (and, for wasm, is its own app/composite). A test lives in one partition. |
| `OsMachineName` | Lab machine (`PERFVIPERnnn` on Viper x64, `DOTCJADE-nn` / `ddarmcedar-nnnn` on arm64). |
| `TestCounterTopCounter == 1` | Keep only the headline counter. |
| `TestCounterResultAverage` | ns per invocation for "Duration of single invocation". BDN-reported, i.e. **workload − overhead**. |
| `TestCounterResults` | Raw per-iteration samples. |
| `RunHidden == false` | Excludes hidden runs. |

KQL gotcha: `has` matches whole terms only. `TestName has 'FirstSpan'` misses `FirstSpanTenSegments`. Use `contains` (or `has_cs` on a complete term) for substrings.

Lane label for comparing lanes (KQL 4, 10):

```kusto
| extend Lane = strcat(BuildArchitecture, ' ', tostring(split(OsName, ' ')[0]), ' ', tostring(RunConfigurations))
```

## 1. Run inventory around the step

Lists each build in the window with its commit, perf-repo hash, Helix job, and partition/machine counts. Run this first. Then pick the last-good and first-bad `BuildName` and confirm the perf-repo hash is constant across them.

```kusto
Measurements
| where BuildTimeStamp between (datetime(<FROM>) .. datetime(<TO>))
| where BuildRepo == 'dotnet/runtime' and BuildBranch == 'refs/heads/main'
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

## 2. One test's series (what the ADX link shows)

`perf-issue-parse.py --adx` decodes this exact query from the issue, with the lane's config. It's useful to see whether the move is a single step or a plateau that comes and goes. The function matches on config only, not arch/OS, so prefer KQL 1 with `<LANE FILTER>` and a `TestName` filter for a one-lane series.

```kusto
GetHistoricalDataWithComparisons(test=@'<FULL TEST NAME>', after=datetime(<FROM>), repo='dotnet/runtime',
    branch='refs/heads/main', config=dynamic({<the issue's Configs as 'Key':'value'>}))
| where RunHidden == false
| project BuildTimeStamp, BuildGitHash, V=TestCounterResultAverage, RunPerfRepoHash, OsMachineName
| order by BuildTimeStamp asc
```

## 3. Suite-wide A/B by size band: constant vs proportional

**This is the shape test.** A per-invocation constant gives a flat `MedianDelta` across bands and a `MedianRatio` that shrinks toward 1. That points at harness overhead or call cost, so go to the BDN overhead check. A proportional slowdown gives a flat `MedianRatio`. Repeat the query with two earlier builds as a control.

```kusto
let before = '<LAST GOOD BuildName>';
let after  = '<FIRST BAD BuildName>';
let q = (b:string) { Measurements
  | where BuildName == b and BuildRepo == 'dotnet/runtime'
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
  | where BuildGitHash startswith c and BuildRepo == 'dotnet/runtime' and RunConfigurationsRunKind == '<micro>'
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
let q = (b:string) { Measurements
  | where BuildName == b and BuildRepo == 'dotnet/runtime'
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
let q = (b:string) { Measurements
  | where BuildName == b and BuildRepo == 'dotnet/runtime' and TestCounterTopCounter == 1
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
| where BuildName in ('<before>', '<after>') and BuildRepo == 'dotnet/runtime' and TestName == '<FULL TEST NAME>'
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
| where (BuildName in (before) or BuildName in (after)) and BuildRepo == 'dotnet/runtime'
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
| where BuildRepo == 'dotnet/runtime' and BuildBranch == 'refs/heads/main' and RunConfigurationsRunKind == '<micro>'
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
