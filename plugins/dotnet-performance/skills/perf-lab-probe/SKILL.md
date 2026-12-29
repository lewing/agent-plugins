---
name: perf-lab-probe
description: Get real perf-lab numbers for a modified dotnet/runtime commit by queuing internal dotnet-runtime-perf probe runs, on any lane the lab runs (CoreCLR x64/arm64/x86 on Windows/Linux/macOS, wasm CoreCLR R2R/composite/interpreter, Mono). USE FOR A/B-testing a suspect commit or fix on the lab machines, confirming a regression that does not reproduce locally, bisecting V8 versions for a wasm regression, pinning or trimming the dotnet/performance side of a probe, waiting for probe results, finding a probe's Helix job ids, reading probe results from Kusto, cleaning up probe branches, and caching investigation artifacts (BDN reports, JIT variants, snapshots, d8, lab payloads) with perf-cache.py. Requires dnceng internal access (az login). DO NOT USE FOR first-pass triage of an autofiled issue (use perf-autofiler-triage), local A/B (use runtime-performance or wasm-r2r-local-repro), or public PR perf lanes (they give no comparable numbers).
---

# Perf Lab Probe

When only the lab can answer (hardware, OS image or engine effects, code alignment, per-partition plateaus, or a magnitude local runs can't reproduce), run the real `dotnet-runtime-perf` pipeline (definition 702) on a probe branch and read the results from Kusto. The pipeline runs every lane (native CoreCLR on each queue, wasm, Mono), so one probe answers for all of them. This is how #82538 (wasm, V8) got solved after two days of local dead ends, and how #82841's #137465 attribution was confirmed.

**Cost and etiquette:** each round takes about 2–4 h on shared lab machines. **Get the user's approval before queuing.** Say how many probes, what each one tests, and the expected duration. Queue the control and the variants together, and clean up the branches when done.

`<skill-dir>` = the directory containing this SKILL.md. The scripts are stdlib-only Python 3.7+ and run on Windows, macOS and Linux (on Windows use `py -3` or `python` where this says `python3`). They need `az` (logged in with dnceng internal access) and `git`. They take the token from `az` and pass it through the environment or a request header, never in argv, files or output. `lab-git.py` runs any other git command against the internal mirrors the same way.

## 1. Design the probe set

Every round needs a **control**: the same base with no changes, queued at the same time, because lab state drifts between days. Typical sets:

| Question | Probes |
|---|---|
| Is suspect X the cause? | control = after-commit; probe = after-commit with X reverted (`--revert` or `--revert-path X:src/coreclr/jit`) |
| Does PR fix it? | control = main at the PR's merge base; probe = PR head (`--patch`, or `--base` = the PR head sha pushed to the mirror) |
| Is it the engine? (wasm only) | control; probes with `--v8 <version>` at both sides of the suspected V8 change |
| Which V8 version? (wasm only) | bisect: one probe per candidate version per round (`--v8`) |
| Is it alignment/layout? (native) | control; probe with the suspect reverted; optionally a probe setting `DOTNET_JitAlignLoops=0` or similar on the perf side, distinct `--experiment-name` |

Trim the run to the lanes under test when you can (the pipeline's job YAMLs, see [references/probe-recipes.md](references/probe-recipes.md)); a full run occupies every queue.

## 2. Queue

```bash
S=<skill-dir>/scripts
python3 $S/lab-probe-queue.py --runtime-repo ~/src/runtime --base <after-sha> --name ctl-82841 --dry-run   # check first
python3 $S/lab-probe-queue.py --runtime-repo ~/src/runtime --base <after-sha> --name ctl-82841
python3 $S/lab-probe-queue.py --runtime-repo ~/src/runtime --base <after-sha> --name novip-82841 --revert-path 1f6f3c0681e:src/coreclr/jit
```

Each prints `NAME SHA build=<id> url=...`. Branches are `$PROBE_PREFIX-NAME` (default `<user>/viper-NAME`, from `USER` or `USERNAME`; set `PROBE_PREFIX` to change it, and use the same value for queue, git and cleanup) on the internal dotnet-runtime mirror. `--perf-ref <branch>` runs a specific dotnet-performance branch from the internal mirror; use it to pin the perf commit or trim the job (see [references/probe-recipes.md](references/probe-recipes.md)). Keep the perf side identical across the control and the variants.

## 3. Wait on the right signal

```bash
python3 $S/lab-probe-wait.py control=<build-id> revert=<build-id> --lanes r2r,r2r_composite   # polls every 5 min
```

The AzDO build reports done at **Helix handoff**, before anything has run. The script waits for the **Monitor Helix Jobs** job(s) instead, and also for Helix itself: a build is `done` only when every requested lane (`--lanes`) has sent its Helix job and none of its work items is waiting or running. A monitor job has completed with 10 of 16 r2r_composite work items still running. Each line shows both states, e.g. `control=running (azdo done:succeeded; helix running)`, with a `WARNING` when they disagree. If Helix can't be read (no token, outage), the AzDO state decides, with a warning.
- Once a lane's "Send job to Helix" task has run, each poll also prints that lane's Helix work items, e.g. `control r2r linux x64: 8 running / 7 waiting / 1 finished (1 failed)`. It needs `HELIX_ACCESS_TOKEN`; on macOS it falls back to the hlx Keychain token. `--lanes` limits the lines, and `--no-helix` turns them off.
- The AzDO token is refreshed every 30 min and on a 401/403. A wait longer than the token's lifetime used to print `unknown` forever; a remaining error now shows its kind (`unknown (HTTP 404)`).
- Background waiters die with the session; after a restart, re-run it or just check Kusto.

## 4. Read results from Kusto

Probe rows land in `PerformanceData.Measurements` with `BuildName` = the AzDO build number and `BuildBranch` = `refs/heads/<runtime-branch>-<perf-branch>`. Inventory (one row per probe and lane):

```kusto
Measurements
| where BuildTimeStamp > ago(60d) and BuildRepo == 'dotnet/runtime' and BuildBranch startswith 'refs/heads/<PROBE_PREFIX>'
| where TestCounterTopCounter == 1
| extend Lane = strcat(BuildArchitecture, ' ', tostring(split(OsName, ' ')[0]), ' ', tostring(RunConfigurations))
| summarize Tests=dcount(TestName), Partitions=dcount(RunWorkItemName),
            Perf=take_any(substring(RunPerfRepoHash,0,10)), Commit=take_any(substring(BuildGitHash,0,10)),
            HelixJob=take_any(RunCorrelationId) by BuildName, BuildBranch, Lane
| order by Lane asc, BuildName asc
```

`BuildTimeStamp` is the *commit* time. A control of an old commit carries the old time, so widen the window rather than filtering the probes out. Then compare control vs probe `BuildName`s with `perf-autofiler-triage`'s KQL templates 3 (size bands), 5 (partitions) and 9, with the issue's `<LANE FILTER>` (`perf-issue-parse.py --lane-kql`); `BuildName` is unique per lane, so they work for probe builds unchanged. For the BDN overhead check, fetch reports by `HelixJob` with `perf-autofiler-triage`'s `fetch-bdn-reports.py`.

Before results reach Kusto (or for a probe whose results never land), get a lane's Helix job ids straight from the build. Neither the failure-only Helix job listing nor the MCP Helix tools can see internal jobs. This reads the build's "Send job to Helix" logs (available as soon as each lane has sent its job) and its "Monitor Helix Jobs" log. `--progress` adds each job's work item counts:

```bash
python3 $S/lab-helix-jobs.py <build-id> --lane coreclr --os windows --arch x64   # native CoreCLR JIT lane (coreclr-runtimeasync for that experiment)
python3 $S/lab-helix-jobs.py <build-id> --lane r2r_composite     # wasm: r2r, r2r_composite, interp, mono; also r2r_interpreter; --match REGEX; --ids-only; --progress
python3 $S/lab-helix-jobs.py <build-id> --json > ctl-helix.json  # per-work-item state, for lab-steps-plot.py --probe-helix (no URLs)
export HELIX_ACCESS_TOKEN="$(security find-internet-password -s helix.dot.net -a helix-api-token -w)"   # macOS keychain; or hlx login
# Windows (PowerShell): `hlx login` normally suffices; otherwise $env:HELIX_ACCESS_TOKEN = <token from your credential store>
python3 <perf-autofiler-triage>/scripts/fetch-bdn-reports.py <job-id> --partitions 0-14 --prefix <arch>.micro.<tfm>.Partition out/ --names issues.json
```

Interpretation:
- **The probe matches main-before and the control matches main-after:** the change is the cause on the lab.
- **Both match:** not the cause, or the lab state flipped. Check the per-partition breakdown and re-run the control.
- **Partial or partition-specific:** report it as such. Don't average it away.

## Diff what the lab actually ran

The lab's build artifacts hold the exact runtime and framework the benchmarks ran on: `BrowserWasmCoreCLR` for the wasm lanes, `BuildArtifacts_<os>_<arch>_Release_coreclr` for native. Diffing them for the builds around a step answers "did the code under test change, and where?" without building anything. Do it before building local JIT variants.

```bash
python3 $S/lab-payload.py pre=20261123.2 post=20261123.6 --out payload/       # ~20 s per build, ~100 MB kept
python3 <wasm-binary-analysis>/scripts/payload-diff.py payload/pre payload/post --runtime-top 20
python3 $S/lab-payload.py 20261123.2 --list | sort -rn | head                   # layout of any artifact
python3 $S/lab-payload.py 3143866 --artifact BuildArtifacts_linux_x64_Release_coreclr --include 'libcoreclr\.so$|libclrjit\.so$' --out x/
```

- **Builds:** a build is an AzDO build id or the lab build number (Kusto `BuildName`), optionally `LABEL=BUILD`.
- **Download:** each artifact is one `<name>.tar.gz` (400–1000 MB) served without range support. The script streams it once and keeps only the `--include` matches. For `BrowserWasmCoreCLR` the default keeps the runtime pack's `dotnet.native.wasm` and `.symbols`, the `native/r2r/*.wasm` R2R images and the IL (`lib/**/*.dll`, plus CoreLib's IL, which a runtime pack keeps in `native/`).
- **Many builds, runtime only:** `--include 'native/dotnet\.native\.wasm$'` keeps 4.5 MB per build for `wasm-layout.py` (wasm-binary-analysis). Each build's artifact is still streamed once.
- **Retention:** old builds' artifacts expire with the pipeline's retention, so fetch the payloads of key builds early, like BDN reports.

#83228 shows the payoff: `InvokeManagedMethod` in the runtime gained an inlined helper with a stack frame.

The payload's prebuilt `native/r2r/*.wasm` images are **not** what the wasm R2R lanes run. The benchmark app is published with `PublishReadyToRun` + `PublishTrimmed`, which recompiles the framework. For library-side codegen, use the payload's `lib/` IL with `wasm-r2r-local-repro`'s publish-shaped compile (§6b, `r2r-compile.py --fx`).

## 5. Clean up

```bash
python3 $S/lab-probe-cleanup.py                           # list $PROBE_PREFIX-* branches on the internal runtime and perf mirrors
python3 $S/lab-probe-cleanup.py --match 83946             # list one investigation's branches (regex on the name)
python3 $S/lab-probe-cleanup.py --delete --match 83946    # delete them on both mirrors, after the write-up
python3 $S/lab-probe-cleanup.py --delete --branch ctl --branch rev   # by name (full, or the part after the prefix)
python3 $S/lab-probe-cleanup.py --delete --all            # every probe branch; --delete alone refuses
```

Every listing prints the prefix it searched. `--prefix P` (or `PROBE_PREFIX=P`) searches another one. When nothing matches, the script lists the other `<user>/<name>-*` prefixes it found on the mirrors, with counts.

## 6. Artifact cache (prototype)

`scripts/perf-cache.py` keeps expiring or expensive investigation inputs: BDN reports (Helix deletes them after ~5–7 days), wasm JIT variants, browser snapshots, d8 builds and lab payloads. It has three backends: `local` (default, `~/.cache/dotnet-perf`), `azblob:ACCOUNT` (Entra auth through `az`) and `oras:REGISTRY/NS` (optional). It is off unless `DOTNET_PERF_CACHE` is set. The fetch and build scripts check it first, and store into it only with `--cache-put`: `fetch-bdn-reports.py` (perf-autofiler-triage), and `build-jit-variant.py`, `snapshot-browser-build.py --from-cache REV` and `get-d8.py` (wasm-r2r-local-repro).

```bash
export DOTNET_PERF_CACHE=local                     # or azblob:<account> once the team storage exists
python3 $S/perf-cache.py key wasmjit --sha <40-hex> --host osx-arm64 --revert <sha>
python3 $S/perf-cache.py ls bdn/                   # get KEY [--dest DIR] / put KEY PATH... / has KEY (exit 3 = missing)
```

No team storage exists yet; until it does, use `local`. Never put internal data (reports, payloads, Kusto pulls) in a gist or a public location.

## Pitfalls

1. **Filtered or trimmed runs** (`--filter` in the perf job) are faster but can miss per-partition effects. Each partition's composite depends on which benchmarks it contains. Use them to test a mechanism, not to clear a suspect.
2. **Different perf-repo commits** between control and probe invalidate the comparison. Check `RunPerfRepoHash` in the inventory.
3. **Whole-job failures** (e.g. NETSDK1112 runtime-pack version flakes) mean missing data. Re-queue; don't read anything into them.
4. **`GH_TOKEN` in the environment** overrides gh/git credentials. The scripts drop it from the environment of the git commands they run.
5. **hlx and internal Helix:** if `hlx` reports no token even though you've logged in, export `HELIX_ACCESS_TOKEN` from your credential store for that command (macOS keychain: `security find-internet-password -s helix.dot.net -a helix-api-token -w`; on Windows, set `$env:HELIX_ACCESS_TOKEN` from wherever `hlx login` stored it, e.g. Windows Credential Manager). Never echo it.
