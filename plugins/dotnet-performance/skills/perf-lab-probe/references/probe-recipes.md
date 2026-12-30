# Probe recipes

`S=<skill-dir>/scripts`. `lab-git.py` runs git against the internal mirrors with your `az` token (never in argv) and expands `{RUNTIME_GIT}`, `{PERF_GIT}` and `{PROBE_PREFIX}` in its arguments. On Windows, use `py -3` or `python` where these say `python3`.

## Pin the dotnet/performance commit

Probes default to the pipeline's dotnet-performance ref, which may have moved since the regression. To compare with the lab's baseline, pin the perf commit the baseline ran (`RunPerfRepoHash` from KQL template 1):

```bash
cd ~/src/performance && git fetch origin <perf-sha>
python3 $S/lab-git.py push -f {PERF_GIT} <perf-sha>:refs/heads/{PROBE_PREFIX}-perfpin-<short>
python3 $S/lab-probe-queue.py ... --perf-ref <your PROBE_PREFIX>-perfpin-<short>
```

If the pinned commit predates a needed infra fix (e.g. dotnet/performance#5359 for NETSDK1112), cherry-pick the fix onto the pin branch and say so in the write-up.

## Trim the run to the lanes under test, or a filter

On a perf branch, edit the job list for the lanes you need (wasm: `eng/pipelines/runtime-wasm-perf-jobs.yml`; native micro jobs live in the sibling job YAMLs of the same pipeline):
- delete the jobs you don't need (keep the lane under test, e.g. the `coreclr_r2r_composite` job)
- add BDN args for a subset: `--extra-bdn-args "--filter System.MathBenchmarks.Double.* System.Text.Json.Tests.Perf_Reader.*"` (pass it as a separate argument; `--extra-bdn-args="..."` with an embedded `=` was mis-split)
- add engine flags to compare inside one run: `--wasmArgs=--no-wasm-inlining-call-indirect`, with a distinct `--experiment-name` per job so the variants don't collide in Kusto

Validate the YAML before pushing (`ruby -ryaml -e 'YAML.load_file("eng/pipelines/runtime-wasm-perf-jobs.yml")'`). Trimmed runs come back sooner, but they have the limits in SKILL.md pitfall 1.

## Set an environment variable for one job (glibc tunables)

To test whether a Viper-only flip on tests that copy a few KB is glibc's `rep movsb` path ([glibc bug 30994](https://sourceware.org/bugzilla/show_bug.cgi?id=30994), #84319), run two jobs in one probe on the same runtime build. Edit the job YAML as above:
- **control:** `additionalSetupParameters: '--experiment-name movsbControl'`
- **variant:** `additionalSetupParameters: '--run-env-vars GLIBC_TUNABLES=glibc.cpu.x86_rep_movsb_threshold=1000000 --experiment-name movsbOff'`

Give each job its own `additionalJobIdentifier`. `scripts/run_performance_job.py` needs care here:
- it splits each variable on every `=`, so change `arg.split("=")` to `arg.split("=", 1)` on the perf branch;
- `--run-env-vars` can't be the last argument, or the parser runs off the end.

Check that the setting took effect: add `/lib64/ld-linux-x86-64.so.2 --list-tunables | grep rep_movsb` to the work item's commands. The console shows `0x840` (2,112 bytes) in the control and `0xf4240` in the variant. If the slow level disappears only in the variant, it's glibc, not .NET.

## Bisect V8 (wasm lanes only)

- **By release version:** `python3 $S/lab-probe-queue.py --v8 15.7.40 ...`, one probe per version, plus a control. Release versions must exist as official d8 builds (`get-d8.py` in wasm-r2r-local-repro checks).
- **By V8 commit position** (between two releases): override the d8 download on the perf side. `scripts/run_performance_job.py` in a perf branch can pin an official canary build by commit position (the #82538 probes used one branch per position, `…-v8-pos-<N>`). This narrowed the cause to V8 `8ee73dd96b`.
- Keep the runtime commit fixed across a V8 bisect. Only `BrowserVersions.props` or the perf-side override should change.

## Test a GitHub PR on the lab

```bash
git -C ~/src/runtime fetch origin pull/<N>/head:pr-<N>
python3 $S/lab-probe-queue.py --runtime-repo ~/src/runtime --base pr-<N> --name pr<N>
python3 $S/lab-probe-queue.py --runtime-repo ~/src/runtime --base $(git -C ~/src/runtime merge-base pr-<N> origin/main) --name pr<N>-base
```

## Read console logs and BDN reports from a probe

The probe's `HelixJob` (KQL inventory) plus a partition gives the work item: `<arch>.micro.<tfm>.Partition<N>` natively, `wasm.x64.micro.<tfm>.Partition<N>` for wasm. Use:
- `perf-autofiler-triage/scripts/fetch-bdn-reports.py <job> --partitions 0-14 --prefix wasm.x64.micro.<tfm>.Partition out/` for the `*-report-full.json` files
- `hlx files <job> <workitem> --json` and fetch the console log's SAS URI. `hlx download` with a pattern has 404'd for internal work items; listing and fetching the URI directly works.

## Timing

Prior rounds took about 2–4 h from queue to Kusto rows; Helix queueing on the shared lab varies. Queue every probe in a round together, and re-run the control in each round.
