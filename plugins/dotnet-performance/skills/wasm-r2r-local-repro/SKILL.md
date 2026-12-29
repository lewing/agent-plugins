---
name: wasm-r2r-local-repro
description: Reproduce and A/B CoreCLR browser-wasm ReadyToRun (R2R / R2R composite) performance locally from dotnet/runtime builds. USE FOR isolating a suspect JIT or crossgen2 commit behind a wasm perf regression, building wasm cross-JIT variants with a commit reverted, compiling per-assembly or composite R2R wasm with crossgen2, running a BenchmarkDotNet-shaped harness (overhead vs workload) under corerun/Node, interleaved A/B timing, and getting the lab's exact d8 version. DO NOT USE FOR triaging an autofiled issue from scratch (use perf-autofiler-triage first), Mono wasm (use runtime-performance), or getting numbers from the real perf lab (use perf-lab-probe).
---

# Wasm R2R Local Repro

Answers "does commit X change the generated code or the timing of benchmark Y?" on your own machine, in minutes. Use it after `perf-autofiler-triage` has narrowed the range and the shape.

> **When not to use this skill:** placement and layout effects (a composite-only, mixed-sign reshuffle; see `perf-autofiler-triage` Step 2) and per-partition lab plateaus. Changing the host, engine and CPU changes the layout outcome, so a local A/B can neither confirm nor clear anything. Go straight to a lab probe (`perf-lab-probe`) if the mechanism matters.

> **A local non-repro rules nothing out.** The lab is linux-x64 Viper hardware running d8 with a dotnet.js host and 15 partitioned composites. Locally you run corerun under Node, usually on arm64. Local results can **confirm a mechanism** (codegen changed; the overhead loop got cheaper), but they can't clear a suspect. For #82538 a V8 bug was "ruled out" locally and turned out to be the cause. Engine or hardware effects need `perf-lab-probe`.

`<skill-dir>` = the directory containing this SKILL.md. Scripts: stdlib-only Python 3.7+ on Windows, macOS and Linux (on Windows use `py -3` or `python` where this says `python3`; the runtime build is `build.cmd` there, and the scripts pick it); `node`; `wasm-tools` for `x64-asmdiffs.py`/`wasm-stub-module.py`. Shell snippets below are bash; the commands inside them work the same from PowerShell.

## Workflow

### 1. One browser build, then snapshot it (~20–40 min once, ~17 GB)

Build at the *after* commit (or any commit containing both ends' non-JIT code), then save what the A/B needs:

```bash
cd ~/src/runtime && git checkout <after-sha> && ./build.sh clr+libs -os browser -c Release   # Windows: .\build.cmd clr+libs -os browser -c Release
python3 <skill-dir>/scripts/snapshot-browser-build.py ~/src/runtime snaps/<after-short>
```

The snapshot holds crossgen2_inbuild, framework IL, CoreLib IL, corerun.{js,wasm} and the commit the artifacts were built from (plus `dirty.patch` if the tree wasn't clean). It means the worktree can move on. `--codegen-only` skips corerun for compile-only work (§6b).

### 2. JIT variants: about 1 minute each, no full rebuild

Most wasm R2R codegen suspects live in `src/coreclr/jit`. Rebuild only the wasm cross-JIT, reverting one suspect at a time:

```bash
S=<skill-dir>/scripts
python3 $S/build-jit-variant.py ~/src/runtime after   jits/
python3 $S/build-jit-variant.py ~/src/runtime no-A    jits/ <suspectA-sha>
python3 $S/build-jit-variant.py ~/src/runtime no-B    jits/ <suspectB-sha>
python3 $S/build-jit-variant.py ~/src/runtime neither jits/ <suspectA-sha> <suspectB-sha>
python3 $S/build-jit-variant.py ~/src/runtime with-A  jits/ --apply <suspectA-sha>   # an older tree plus the suspect
```

It refuses to run on a dirty `src/coreclr/jit` and always restores it afterwards.

**Optional artifact cache** (`perf-lab-probe`'s `perf-cache.py`, off by default). With `DOTNET_PERF_CACHE` set (e.g. `local`), `build-jit-variant.py` and `get-d8.py` reuse a cached JIT or d8 for the same commit, reverts and host, and `snapshot-browser-build.py ~/src/runtime snaps/x --from-cache <rev>` restores a snapshot without a build (exit 3 = not cached: build it). Add `--cache-put` to store fresh builds; clean trees only. See `perf-lab-probe` §6. (A leftover `cherry-pick -n` once silently put the suspect into a "baseline".)

**Pick the base so the JIT fits the snapshot.** crossgen2 only loads a JIT built with the same JIT-EE interface GUID (`src/coreclr/inc/jiteeversionguid.h`), so every variant has to be built at (or near) the snapshot's commit. Build and snapshot at the **step's compare commit** (the first bad lab build) and revert the suspects there. Reverting an *old* commit on a much newer base often doesn't apply (later JIT changes touch the same lines; #137770 failed this way) or needs an older GUID. When a revert doesn't apply:
1. snapshot at the step's own compare commit instead of a later `main`, where the suspect is the most recent change to those lines; or
2. forward-port the revert by hand on the base (resolve the conflict, keep it in a patch you can show);
3. never mix a JIT from one GUID with a snapshot from another: crossgen2 fails at startup or, worse, rejects methods.

Check with `git log -1 --format=%h -- src/coreclr/inc/jiteeversionguid.h` at both the snapshot commit and the variant's base; they must resolve to the same change.

**CoreLib-only suspects** (managed changes under `src/libraries/System.Private.CoreLib`, `src/coreclr/System.Private.CoreLib`, or `src/libraries/Common/src` compiled into CoreLib) don't need a second full build either. Rebuild only CoreLib with the suspect reverted, in the worktree you snapshotted, and swap it in:

```bash
python3 $S/build-corelib-variant.py ~/src/runtime no-X corelibs/ <suspectX-sha>   # ./build.sh clr.corelib -os browser -c Release
python3 $S/r2r-compile.py --snapshot snaps/<after-short> --app app/out --corelib corelibs/corelib-no-X.dll --out runs/no-X
```

It reverts only the commit's non-test `src/` files and restores them afterwards. Disk is the usual constraint: one browser build plus snapshots, not two 17 GB trees.

If the suspect touches crossgen2 or the VM, build both ends fully and snapshot each.

### 3. A BDN-shaped harness

Autofiled numbers are BDN's **workload − overhead**. The harness reproduces BDN's generated runnable: it derives from the benchmark type, has an empty `[NoInlining] Overhead()` and runs a 16× unrolled `while (--invokeCount >= 0)` loop. A change that only affects the overhead loop therefore shows up the way it does in the lab:

```bash
$S/gen-bdn-harness.py --lib path/to/benchlib.csproj --out app \
   --bench 'B.Perf_Interlocked::Increment_int' --bench 'B.Perf_Matrix3x2::CreateScaleFromScalarWithCenterBenchmark'
dotnet build -c Release -o app/out app/bench.csproj     # SDK that matches the runtime's TFM, e.g. the runtime repo's .dotnet
```

To isolate real regressions from a mixed lab step, pass the `workload-regression` / `both` names from `perf-autofiler-triage`'s `bdn-overhead-check.py` straight in as `--bench Namespace.Type.Method`. Then compare the **workload** column across JIT-revert variants: the variant whose revert removes the slowdown is the culprit for that group.

To copy a dotnet/performance benchmark verbatim, strip its BDN dependencies: `grep -vE '^using (BenchmarkDotNet|MicroBenchmarks)|^\[BenchmarkCategory|\[Benchmark' <file>.cs > lib/X.cs`.

For the benchmark library, either copy the few benchmark methods into a small library (fastest; this is what solved #82841) or reference a dotnet/performance `MicroBenchmarks.dll` (`--lib .../MicroBenchmarks.dll`). Benchmarks need to be public, parameterless instance methods. Add `--setup TYPE::METHOD` for `[GlobalSetup]`.

### 4. Compile R2R and run

```bash
for v in after no-A no-B neither; do
  python3 $S/r2r-compile.py --snapshot snaps/<after-short> --app app/out --jit jits/jit-$v.dylib --out runs/$v
done                                   # add --composite --main bench.dll for the r2r_composite lane
python3 $S/run-corerun.py runs/after -- 11 100ms             # reps, per-benchmark iteration target (or a fixed invokeCount), [name filter]
```

`r2r-compile.py` prints each image's bytes, Code size and function count. Big jumps there matter on their own (see `wasm-binary-analysis`). Per-assembly mode compiles CoreLib + the app dlls (keep CoreLib in any `--compile` list you intend to run; R2R app code against an IL-only CoreLib fails with "function signature mismatch"), which is about 5 s with a snapshot crossgen2.

Each benchmark gets its own invokeCount from a BDN-style pilot to the iteration target (the lab's BDN uses 250 ms), so ns and µs benchmarks can share a harness. The chosen count is printed as `invokeCount N`.

### 4b. Sanity checks before trusting any timing

Local numbers have been 10–70× off the lab (#82851: `Random.Next` 750 ns locally vs 43 ns on Viper). Check these before A/B:

1. **Is R2R code actually running?** Run once with R2R disabled. Everything then runs in the interpreter, so it's much slower (minutes instead of seconds for a short run):
   `DOTNET_ReadyToRun=0 python3 $S/run-corerun.py runs/after -- 3 2000`.
   If the "R2R" timings are close to the R2R-off ones, the hot path isn't running R2R code (wrong snapshot, missing `.wasm` next to the dll, or a crossgen2 failure in `cg2-*.log`). For **per-method** fallback, trace calls into the `WasmR2RToInterpreterThunk*` functions with a CDP-capable wasm debugger:
   1. Run `node --inspect-brk ... corerun.js ...`.
   2. List the functions whose names match the thunk prefix and break on them.
   3. Continue with stacks.

   Every hit on the hot path is a method running interpreted, often a missing generic instantiation in the R2R image.
2. **Steady state:** run with two iteration targets (`-- 7 50ms` and `-- 7 400ms`). Per-op workload should agree within the run-to-run spread. If it grows with invokeCount, the measurement isn't in steady state (tier-up, GC, heap growth), so don't use it.
3. **Magnitude vs the lab:** compare the local result with the lab median for the same test and lane (`perf-autofiler-triage` KQL 2 or `kusto-query.py`). Expect within about 0.5–3× (arm64/Node locally vs x64/d8 on Viper). At 5× or more you aren't measuring what the lab measures, so fix that before reading any A/B difference.

### 5. Interleaved A/B

```bash
$S/ab-run.py --variant after=runs/after --variant no-A=runs/no-A --variant neither=runs/neither --rounds 5 --args "11 100ms"
```

Variants alternate and rotate order every round. You get overhead, workload and result medians with round-to-round spread, plus Δ/ratio vs the first variant. Only trust a difference larger than the spread, and look at **overhead and workload separately**, not just result.

### 6. Confirm the codegen

```bash
python3 <wasm-binary-analysis skill-dir>/scripts/wat-diff.py runs/after/bench.wasm runs/no-A/bench.wasm --list 20 --show 'Overhead$'
```

`wat-diff.py` matches functions by **wasm name**. Per-assembly `r2r-compile.py` output has names; a `--composite` build like the lab's (`--wasm-debug-info=none`) has none, so pass `--names` when you'll diff it (wat-diff stops with a warning otherwise).

**Per-method route without wasm names** (or to diff exactly the methods a JIT compiled): dump both JITs' listings with crossgen2 and diff them per method. This is the route that showed #137473's mechanism (`LinkedList<int>.Find`: `i32.load` 15→7; `StringReader.ReadLine` 15→3):

```bash
for v in after no-A; do
  python3 $S/r2r-compile.py --snapshot snaps/<after-short> --app app/out --jit jits/jit-$v.dylib --out runs/dis-$v \
     [--composite --main bench.dll] -- --codegenopt:JitDisasm='*Find*' --codegenopt:JitStdOutFile=$PWD/dis-$v.dasm --parallelism:1
done
python3 $S/dasm-changed-methods.py dis-no-A.dasm dis-after.dasm --ops --select 'LinkedList.*Find'   # bytes, instrs, load/store/local/call deltas
```

`--parallelism:1` keeps the listings from interleaving. In per-assembly mode each crossgen2 call writes the file again, so compile one assembly per run (`--compile X.dll`) or use `--composite`. Then `x64-asmdiffs.py` shows what V8 makes of the changed methods (it needs named modules: `--names`).

### 6b. Publish-shaped compile: crossgen2 × framework IL, before and after a lab step

The lab's wasm `r2r` and `r2r_composite` lanes don't run the runtime pack's prebuilt `native/r2r/*.wasm` images. dotnet/performance's `MicroBenchmarks.Wasm.targets` publishes the benchmark app with `PublishReadyToRun` + `PublishTrimmed` (plus `PublishReadyToRunComposite` for composite), so crossgen2 recompiles the trimmed framework with the benchmarks at publish time. To learn which side of a lab step changed the code that ran, compile the same app four ways. This is what #83228 did:

| | framework IL pre | framework IL post |
|---|---|---|
| crossgen2/JIT pre (snapshot at the pre commit) | A | B |
| crossgen2/JIT post (snapshot at the post commit) | C | D |

**crossgen2 for each row.** The lab payload's crossgen2 is the linux-x64 package, which won't run on a Mac without Docker, so the rows come from local browser builds. `find-local-builds.py` searches every worktree of `~/src/runtime` (`--repo`, plus `--worktrees`/`--snapshots`) for a wasm crossgen2 and cross-JIT build:
- **Placement:** it places each build before the step (none of the step's commits), after it (all of them) or inside it.
- **Codegen drift:** commits under `src/coreclr/jit`, `tools/aot`, `tools/Common` or the JIT-EE interface that differ from the step's end, branch commits included. 0 means an exact codegen match.
- **Built commit:** local builds don't stamp their commit, and a worktree's HEAD often moves after a build. So the script uses the HEAD reflog entry that was current when the artifacts were written, and says when that isn't HEAD.
- **Uncommitted changes** under those paths are flagged.

`snapshot-browser-build.py --codegen-only` saves just crossgen2 and the JIT (plus framework IL if the build has it), with no `corerun` needed. Most worktrees have only that much.

```bash
python3 $S/find-local-builds.py <lab before commit> <lab after commit>        # #83701: picked the 2 builds used, in 1 s
python3 $S/snapshot-browser-build.py <before worktree> snaps/pre --codegen-only
python3 $S/snapshot-browser-build.py <after worktree>  snaps/post --codegen-only
```

- **JIT-EE interface:** every build is checked against the step's JIT-EE GUID (`src/coreclr/inc/jiteeversionguid.h`). A JIT built from one GUID won't load into a crossgen2 built from another. In #83957, dotnet/runtime#139014 changed it between a candidate build and the step.
- **No exact "after" build, and the step's codegen commits are JIT-only:** the script prints the JIT-only route. Build the wasm JIT on the best GUID-compatible before build, without and with the step's JIT commits applied (`build-jit-variant.py --apply <sha>`, one suspect at a time), and compile with `r2r-compile.py --jit`. #83957 confirmed dotnet/runtime#138710 this way. The script says when the step itself changes the GUID; crossgen2 must then be built after the step.

```bash
# framework IL from the lab's own payloads (perf-lab-probe, internal) or each snapshot's fx/
python3 <perf-lab-probe>/scripts/lab-payload.py pre=<build> post=<build> --out payload/
for cg in pre post; do for fx in pre post; do
  python3 $S/r2r-compile.py --snapshot snaps/$cg --fx payload/$fx/lib/net12.0 --app app/out --out runs/$cg-$fx \
     [--composite --main MicroBenchmarks.dll] -- --codegenopt:JitDisasm='*' --codegenopt:JitStdOutFile=$PWD/$cg-$fx.dasm --parallelism:1
done; done
python3 $S/dasm-changed-methods.py pre-pre.dasm pre-post.dasm --ops | head   # A→B: framework IL only
python3 $S/dasm-changed-methods.py pre-pre.dasm post-pre.dasm --ops | head   # A→C: crossgen2/JIT only
```

`--fx` takes CoreLib's IL from the runtime pack's `native/` next to `lib/<tfm>/`, which lab-payload extracts by default. CoreLib IL from another build or source needs `--corelib`. An older payload directory without `native/System.Private.CoreLib.dll` makes `--fx` stop with that hint; without it, crossgen2 fails with "Failed to load assembly System.Private.CoreLib".

**The IL-only corner (A→B) doesn't need a browser build per side.** It holds crossgen2 and the JIT fixed. Any snapshot whose crossgen2 and JIT match both sides of the step works: no commit in the step touches `src/coreclr/jit`, `src/coreclr/tools` (crossgen2) or the JIT-EE interface (`git diff --stat pre..post -- src/coreclr/jit src/coreclr/tools src/coreclr/inc/corinfo.h`). An existing snapshot from main, or from another investigation, is fine. Build the pre and post snapshots (C/D) only when the step does change the JIT or crossgen2; `find-local-builds.py` counts the step's codegen commits and names a build that serves both rows when there are none. #83354 ran only A→B with an existing main snapshot and both lab payloads: 136,592 of 136,593 composite functions were identical.

Reading the four corners:
- **Only A→C moves the regressed methods:** the JIT or crossgen2.
- **Only A→B moves them:** the library source (IL).
- **Neither:** the code under test didn't change. Look at the runtime (`dotnet.native.wasm`, via `payload-diff.py`), the engine or the lab.
- **Caveat:** this doesn't trim. Trimming can change what crossgen2 inlines across assemblies, so a difference that only shows up with trimming needs the benchmark app's actual publish (`PERFLAB_WASM_READY_TO_RUN=true` with the perf repo at the lab's commit).

## Engine machine code (what V8 actually runs)

The wasm diff (`wat-diff.py`) shows what the JIT changed. These scripts show what V8 turns it into on x64, the lab's ISA, at the lab's V8 version.

```bash
D8=$(python3 $S/get-d8.py --flavor dbg --os mac64 --from-runtime ~/src/runtime <sha>)   # lab V8 (linux_V8Version); --os linux64 / win64 on x64 hosts
# compile mode: eager, version-exact x64 code for a whole module (CoreLib takes ~3 min under Rosetta)
python3 $S/v8-dump-wasm-code.py --d8 $D8 --out dump/after-tf  --tier turbofan compile runs/after/System.Private.CoreLib.wasm
python3 $S/v8-dump-wasm-code.py --d8 $D8 --out dump/before-tf --tier turbofan compile runs/before/System.Private.CoreLib.wasm
python3 $S/asm-diff.py dump/before-tf dump/after-tf --select 'Random_CompatPrng__InternalSample$' --top 1
python3 $S/asm-diff.py dump/before-tf dump/after-tf --json > diff.json     # aggregate Δ spills/calls/branches
# run mode: runtime tier-up and feedback-driven inlining (Node's V8, host arch)
(cd runs/after && python3 $S/v8-dump-wasm-code.py --d8 "$(command -v node)" --out ../../dump/after-run --select 'Acker$' \
   --flags "--experimental-wasm-exnref --stack-size=8192" run -- corerun.js -c $PWD $PWD/bench.dll 3 20ms Ackermann)
python3 $S/wasmtime-dump.py --out dump/after-cl runs/after/benchlib.wasm      # Cranelift second opinion (not V8)
```

- **Release d8 has no disassembler** (headers only); the scripts stop with an error. Use `--flavor dbg`. They always pass `--no-debug-code`, because without it a debug d8 inserts assertion code.
- **Arch and timing:** `mac64` dbg under `arch -x86_64` gives real x64 code on Apple silicon (applied automatically); `linux64` and `win64` are native x64. Don't time an emulated d8.
- **Names:** compile with names, i.e. without `--wasm-debug-info=none` (per-assembly `r2r-compile.py` keeps them; for `--composite`, add `--names`).
- **Tiers:** `--tier liftoff` uses `--liftoff-only`. `--liftoff --no-wasm-tier-up` still tiers up.
- **What compile mode misses:** feedback-driven speculative inlining. `--trace-wasm-inlining` in run mode shows the runtime decisions.
- **Host limitation:** `corerun.js` needs Node (`node:fs`/`node:path`), so run mode at the lab's exact V8 version isn't possible with this host.
- **What to look at in `asm-diff.py` output:** Δ stack-slot accesses (spills), Δpush/pop, Δcalls (inlining), Δbranches and loops. The counts are static (whole function), so check the hot path itself. The `.s` files mark `; ---- loop header` (aligned backward-branch targets) and `; ---- back-edge target` (slow-path re-entries), so you can walk header → common path → back edge and count per-iteration work. Check the padded `Body (size = N = code + padding)` in `raw.txt`: a size change there shifts the placement of every later function. Also check loop-alignment `nop` runs.
- **Profiling (Linux x64 only, `perf` is Linux-only; not done yet):** `perf record -k mono d8 --perf-prof --perf-prof-annotate-wasm --no-wasm-lazy-compilation ...`, then `perf inject -j` and `perf report`/`perf annotate`. Or `perf stat -e frontend_retired...` to test alignment/front-end hypotheses on the lab CPU.

Worked example, #137465 (virtual-IP store removed), V8 15.7.112 x64:
- **Benchmark hot functions** (`Ackermann.Acker`, `CryptographicOperations.FixedTimeEquals`, `CompatPrng.InternalSample`): TurboFan and Liftoff code is identical except the store (`movl [mem+sp+4],1`, 8 bytes). Register allocation, spills, stack check, calls and inlining are unchanged.
- **Contrast, #136612 (VN byref store forwarding) on `EightQueens.TryMe`:** the wasm loses a load, but TurboFan's per-iteration path stays the same length. The saved reload ran once before the loop; inside the loop, the `j == 8` test becomes a compare against `j`'s spill slot at the bottom (+1 load per iteration). Liftoff does get shorter (−5 instructions). A wasm-level improvement doesn't necessarily survive into the x64 code.
- **Module-wide:** removing it shifts later code by 8 bytes. It also changes padded code-object sizes (8% of Cryptography's functions, 32% of CoreLib's), which moves the placement of the code after them, and it flips marginal size-based inlining decisions in both directions (540 CoreLib callees).

### x64 asmdiffs for a JIT change (every changed method at once)

`x64-asmdiffs.py` does the above for every function whose wasm changed between two JITs. It stubs all other function bodies to `unreachable` (`wasm-stub-module.py`, which keeps indices, signatures and imports), eagerly compiles both stubs with the debug d8 (TurboFan and Liftoff), and writes `OUT/summary.md`: the wasm op delta next to the x64 Δbytes/insns/stack slots/loops for each method, with flags and wasm and x64 diffs for the top N. Cryptography: 2969 methods, both tiers, in 43 s.

```bash
for v in base diff; do python3 $S/r2r-compile.py --snapshot snap --app app --compile X.dll --jit jits/$v.dylib --out runs/$v; done
python3 $S/x64-asmdiffs.py --d8 $D8 --base runs/base/X.wasm --diff runs/diff/X.wasm --out xd [--select RX] [--cranelift]
# from wasm SuperPMI asmdiffs (or crossgen2 JitStdOutFile dumps; use --parallelism:1 or listings interleave):
python3 $S/dasm-changed-methods.py spmi/asm.*/base spmi/asm.*/diff --prefix S_P_CoreLib --regex > changed.txt
python3 $S/x64-asmdiffs.py --d8 $D8 --base ... --diff ... --names changed.txt --out xd
```

Flags:
- `wasm-smaller-x64-not`: the wasm shrank but the x64 grew.
- `more-stack-traffic`: extra spill-slot accesses.
- `x64-identical`: the wasm change disappears in TurboFan.
- `loop-alignment`: only loop padding moved.
- `loop-shape`: loop branches changed too.

Validated:
- #137465 → each method only loses the store (`movl [..+0x4],0x1`); 7 of 2969 Cryptography methods have `loop-alignment`.
- #136612 → `EightQueens.TryMe` gets `wasm-smaller-x64-not more-stack-traffic` (`cmpl [rbp-0x48],0x8`).

**Scope: per-method instruction-level effects only.** It can't see V8's cross-function inlining (size budget, feedback), tier-up, or code placement and alignment across the module. Use whole-module dumps and a lab probe for those.

SuperPMI `.dasm` can't feed d8 directly. Wasm JitDisasm doesn't print the function's signature, and `call_indirect`/`global.get` print symbol handles, so SPMI selects the methods and crossgen2 rebuilds real modules.

## Reading results

| Local result | Meaning | Next |
|---|---|---|
| Overhead differs, workload ~same | Harness-codegen artifact. Lab "regression" = −Δoverhead | Confirm in lab reports with `bdn-overhead-check.py` |
| Workload differs consistently, beyond the spread | Real codegen effect on this engine | `wat-diff` the benchmark's functions; check the magnitude on the lab |
| Nothing differs | Not evidence of innocence | Lab probe, especially if the engine or composite size changed |
| Magnitude differs from lab | Expected: different engine, CPU and host | Report local numbers as mechanism evidence, lab numbers as magnitude |

## Lab-faithful alternatives (slower)

When the corerun/Node approximation isn't enough, see [references/lab-faithful-setups.md](references/lab-faithful-setups.md):
- SDK publish of the in-tree `r2rbench` sample (real dotnet.js host, runs under d8)
- the dotnet/performance harness with `--wasm-runtime-flavor CoreCLR`
- replaying the lab's own payload on a Linux x64 machine
- the exact d8: `python3 $S/get-d8.py --from-runtime ~/src/runtime <sha>`, which reads `linux_V8Version`
- useful V8 flags for elimination

## Pitfalls

1. Rosetta x64 d8 and busy laptops produce noise that looks like signal. Use interleaved rounds and check the spread.
2. Filtered or single-benchmark runs don't reproduce per-partition lab effects. Every partition is a different composite.
3. Don't change two things at once (JIT *and* framework). Keep one snapshot and swap only the JIT.
4. Artifacts are huge: a browser build is about 17 GB and snapshots 0.5–1 GB each. Delete them when done.
