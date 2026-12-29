#!/usr/bin/env python3
"""Generate a BenchmarkDotNet-shaped harness for local wasm R2R A/B runs.

BDN's generated code wraps every benchmark in a class derived from the benchmark type. That
class has an empty [NoInlining] Overhead() method and two loops,
`while (--invokeCount >= 0) { 16x call }`, one calling Overhead() and one calling the
benchmark. BDN reports workload - overhead. This generator emits the same shape as plain
C#, so the harness's own R2R codegen (which BDN result math depends on) is compiled and
measured too, without needing BDN to run under corerun.

Output: <out>/bench.csproj + Program.cs. Running `bench.dll [reps] [iteration] [name-filter]` prints
one line per benchmark:
  <name> overhead <ns> workload <ns> result <ns> ns/op invokeCount <n>
which ab-run.py parses. `iteration` is "<N>ms" (default 100ms): each benchmark gets its own
invokeCount from a BDN-style pilot, so ns and µs benchmarks share one harness. A plain number
is a fixed invokeCount for every benchmark (old behavior).

Benchmarks are given as TYPE::METHOD, where TYPE is a C# type expression and METHOD is a
public parameterless instance method (any return type), or as a BDN full name
(Namespace.Type.Method, e.g. straight from bdn-overhead-check.py's regression list; generic
arguments like Perf_VectorOf<Int16> compile as-is). Parameterized benchmarks need a wrapper. The type must be public, unsealed
and have a parameterless constructor:
  gen-bdn-harness.py --lib ../benchlib/benchlib.csproj --out app \\
      --bench 'B.Perf_Interlocked::Increment_int' \\
      --bench 'System.Numerics.Tests.Perf_Vector4::AddOperatorBenchmark' \\
      --setup 'MyBench::Setup'          # optional [GlobalSetup]-style call, once per type

--lib can be a .csproj (ProjectReference) or a .dll such as dotnet/performance's
MicroBenchmarks.dll (Reference + HintPath).
"""
import argparse
import os
import re
import sys

PROGRAM_TAIL = """
public static class Program
{
    // BDN-style pilot: double invokeCount until an iteration takes targetNs/4 (no extrapolation
    // from tiny, cold or timer-quantized samples), then rescale twice at full size.
    static long Calibrate(IRunnable r, double targetNs, double tick)
    {
        long n = 1;
        double t = r.WorkloadActionUnroll(n) * tick;
        while (t < targetNs / 4 && n < (1L << 40))
        {
            n *= 2;
            t = r.WorkloadActionUnroll(n) * tick;
        }
        for (int k = 0; k < 2; k++)
        {
            n = Math.Max(1, (long)(n * targetNs / Math.Max(t, 1)));
            t = r.WorkloadActionUnroll(n) * tick;
        }
        return Math.Max(1, (long)(n * targetNs / Math.Max(t, 1)));
    }

    public static int Main(string[] args)
    {
        int reps = args.Length > 0 ? int.Parse(args[0]) : 15;
        // "<N>ms" = calibrate each benchmark to N ms per iteration (default 100ms); a plain number = fixed invokeCount
        string iter = args.Length > 1 ? args[1] : "100ms";
        string filter = args.Length > 2 ? args[2] : null;
        IRunnable[] rs = { %(runnables)s };
        double tick = 1e9 / Stopwatch.Frequency;
        foreach (var r in rs)
        {
            if (filter != null && !r.Name.Contains(filter)) continue;
            r.Setup();
            long n = iter.EndsWith("ms") ? Calibrate(r, double.Parse(iter.Substring(0, iter.Length - 2)) * 1e6, tick)
                                         : long.Parse(iter);
            for (int w = 0; w < 3; w++) { r.OverheadActionUnroll(n); r.WorkloadActionUnroll(n); }
            var ov = new double[reps]; var wl = new double[reps];
            for (int i = 0; i < reps; i++)
            {
                ov[i] = r.OverheadActionUnroll(n) * tick / (n * %(unroll)d);
                wl[i] = r.WorkloadActionUnroll(n) * tick / (n * %(unroll)d);
            }
            Array.Sort(ov); Array.Sort(wl);
            double mo = ov[reps / 2], mw = wl[reps / 2];
            Console.WriteLine($"{r.Name} overhead {mo:F3} workload {mw:F3} result {mw - mo:F3} ns/op invokeCount {n}");
        }
        return 0;
    }
}
"""


def runnable(i, typ, method, setup, unroll):
    calls_o = "".join("                this.Overhead();\n" for _ in range(unroll))
    calls_w = "".join(f"                base.{method}();\n" for _ in range(unroll))
    setup_body = f"base.{setup}();" if setup else ""
    short = re.sub(r"^.*\.", "", typ.split("<")[0]) + (("<" + typ.split("<", 1)[1]) if "<" in typ else "")
    return f"""
public sealed class Runnable_{i} : {typ}, IRunnable
{{
    public string Name => "{short}.{method}";
    public void Setup() {{ {setup_body} }}
    [MethodImpl(MethodImplOptions.NoInlining)] private void Overhead() {{ }}
    public long OverheadActionUnroll(long invokeCount)
    {{
        long t = Stopwatch.GetTimestamp();
        while (--invokeCount >= 0)
        {{
{calls_o}        }}
        return Stopwatch.GetTimestamp() - t;
    }}
    public long WorkloadActionUnroll(long invokeCount)
    {{
        long t = Stopwatch.GetTimestamp();
        while (--invokeCount >= 0)
        {{
{calls_w}        }}
        return Stopwatch.GetTimestamp() - t;
    }}
}}
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bench", action="append", required=True, help="TYPE::METHOD or Namespace.Type.Method (repeatable)")
    ap.add_argument("--setup", action="append", default=[], help="TYPE::METHOD called once before measuring")
    ap.add_argument("--lib", required=True, help="benchmark library .csproj or .dll")
    ap.add_argument("--out", required=True)
    ap.add_argument("--tfm", default="net12.0")
    ap.add_argument("--unroll", type=int, default=16, help="calls per loop iteration (BDN default 16)")
    a = ap.parse_args()

    setups = {}
    for s in a.setup:
        t, _, m = s.partition("::")
        setups[t] = m
    benches = []
    for b in a.bench:
        t, sep, m = b.partition("::")
        if not sep:
            if "(" in b:
                sys.exit(f"parameterized benchmark {b!r}: wrap it in a parameterless method in --lib first")
            t, _, m = b.rpartition(".")  # BDN full name: Namespace.Type.Method
        if not t or not m:
            sys.exit(f"--bench must be TYPE::METHOD or Namespace.Type.Method, got {b!r}")
        if (t, m) not in benches:
            benches.append((t, m))

    os.makedirs(a.out, exist_ok=True)
    lib = os.path.abspath(a.lib)
    if lib.endswith(".csproj"):
        ref = f'<ProjectReference Include="{lib}" />'
    else:
        name = os.path.splitext(os.path.basename(lib))[0]
        ref = f'<Reference Include="{name}"><HintPath>{lib}</HintPath></Reference>'
    with open(os.path.join(a.out, "bench.csproj"), "w", encoding="utf-8") as f:
        f.write(f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>{a.tfm}</TargetFramework>
    <AssemblyName>bench</AssemblyName>
    <Optimize>true</Optimize>
    <ImplicitUsings>disable</ImplicitUsings>
    <Nullable>disable</Nullable>
    <AllowUnsafeBlocks>true</AllowUnsafeBlocks>
    <TreatWarningsAsErrors>false</TreatWarningsAsErrors>
  </PropertyGroup>
  <ItemGroup>{ref}</ItemGroup>
</Project>
""")
    with open(os.path.join(a.out, "Program.cs"), "w", encoding="utf-8") as f:
        f.write("// Generated by gen-bdn-harness.py\nusing System;\nusing System.Diagnostics;\n"
                "using System.Runtime.CompilerServices;\n\n"
                "public interface IRunnable { string Name { get; } void Setup(); "
                "long OverheadActionUnroll(long n); long WorkloadActionUnroll(long n); }\n")
        for i, (t, m) in enumerate(benches):
            f.write(runnable(i, t, m, setups.get(t), a.unroll))
        f.write(PROGRAM_TAIL % {"runnables": ", ".join(f"new Runnable_{i}()" for i in range(len(benches))),
                                "unroll": a.unroll})
    print(f"{a.out}: {len(benches)} benchmark(s). Build: dotnet build -c Release {a.out}/bench.csproj")


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
