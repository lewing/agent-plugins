#!/usr/bin/env python3
"""Interleaved A/B runner for wasm R2R variants.

Runs each variant once per round, rotating the order every round (A,B,C / B,C,A / ...),
so thermal and background-load drift spreads evenly instead of landing on whichever
variant ran last. Running all of A and then all of B on a laptop or shared machine can
show fake 1.1-1.2x "regressions".

Each variant is a directory (e.g. from r2r-compile.py). The command template is run through
the platform shell (sh; cmd.exe on Windows) with cwd=<dir>; {dir} (quoted for that shell) and
{args} are substituted. The default template runs corerun under
Node. Output lines are parsed with --pattern (default: gen-bdn-harness.py output).

  ab-run.py --variant base=runs/base --variant fix=runs/fix --rounds 5 --args "11 100ms"
  ab-run.py --variant a=pub/a --variant b=pub/b \\
            --cmd "$(get-d8.py 15.7.112) --module main.mjs -- {args}" \\
            --pattern '^(?P<name>\\S+)\\s+(?P<result>[\\d.]+) ns'

Reports, per benchmark and metric, the median across rounds of each variant's value,
the min, and the delta/ratio vs the first variant. Prints the round-to-round spread
(max/min of each variant's per-round values) so noise is visible next to the effect.
"""
import argparse
import os
import re
import shlex
import statistics
import subprocess
import sys

DEFAULT_CMD = ("node --experimental-wasm-exnref --stack-size=8192 corerun.js "
               "-c {dir} {dir}/bench.dll {args}")
DEFAULT_PATTERN = (r"^(?P<name>\S+) overhead (?P<overhead>-?[\d.]+) workload (?P<workload>-?[\d.]+) "
                   r"result (?P<result>-?[\d.]+) ns/op")


def quote(path):
    """Quote for the shell that runs --cmd: cmd.exe on Windows, sh elsewhere."""
    return subprocess.list2cmdline([path]) if os.name == "nt" else shlex.quote(path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variant", action="append", required=True, help="NAME=DIR (repeatable; first is the baseline)")
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--args", default="", help="substituted for {args}")
    ap.add_argument("--cmd", default=DEFAULT_CMD, help="command template; {dir} and {args} are substituted")
    ap.add_argument("--pattern", default=DEFAULT_PATTERN,
                    help="regex with a 'name' group and one named group per metric")
    ap.add_argument("--timeout", type=int, default=1800)
    a = ap.parse_args()

    variants = []
    for v in a.variant:
        name, sep, d = v.partition("=")
        if not sep or not os.path.isdir(d):
            sys.exit(f"--variant must be NAME=EXISTING_DIR, got {v!r}")
        variants.append((name, os.path.abspath(d)))
    rx = re.compile(a.pattern, re.M)
    metrics = [g for g in rx.groupindex if g != "name"]
    env = dict(os.environ, DOTNET_SYSTEM_GLOBALIZATION_INVARIANT="1")

    # data[variant][bench][metric] -> list of per-round values
    data = {n: {} for n, _ in variants}
    for r in range(a.rounds):
        order = variants[r % len(variants):] + variants[:r % len(variants)]
        for name, d in order:
            cmd = a.cmd.format(dir=quote(d), args=a.args)
            try:
                p = subprocess.run(cmd, shell=True, cwd=d, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=a.timeout)
            except subprocess.TimeoutExpired:
                sys.stderr.write(f"[round {r + 1}] {name}: timed out after {a.timeout}s; skipped\n")
                continue
            hits = list(rx.finditer(p.stdout))
            if p.returncode != 0 or not hits:
                sys.stderr.write(f"[round {r + 1}] {name}: exit {p.returncode}, {len(hits)} result line(s)\n"
                                 f"{(p.stderr or p.stdout)[-1500:]}\n")
                if not hits:
                    continue
            for m in hits:
                b = data[name].setdefault(m.group("name"), {k: [] for k in metrics})
                for k in metrics:
                    b[k].append(float(m.group(k)))
        sys.stderr.write(f"round {r + 1}/{a.rounds} done ({' '.join(n for n, _ in order)})\n")

    base = variants[0][0]
    benches = sorted({b for n in data for b in data[n]})
    for k in metrics:
        print(f"\n== {k} (median of {a.rounds} rounds; spread = max/min across rounds)")
        hdr = f"{'benchmark':48}" + "".join(f"{n:>21}" for n, _ in variants)
        print(hdr + "   Δ / ratio vs " + base)
        for b in benches:
            row, meds = f"{b[:48]:48}", []
            for n, _ in variants:
                vals = data[n].get(b, {}).get(k, [])
                if not vals:
                    row += f"{'-':>21}"
                    meds.append(None)
                    continue
                med = statistics.median(vals)
                spread = (max(vals) / min(vals)) if min(vals) > 0 else float("nan")
                row += f"{med:12.3f} (±{(spread - 1) * 100:4.1f}%)"
                meds.append(med)
            cmp_ = []
            for (n, _), m in zip(variants[1:], meds[1:]):
                if m is not None and meds[0] not in (None, 0):
                    cmp_.append(f"{n}: {m - meds[0]:+.3f} / {m / meds[0]:.3f}")
            print(row + "   " + "; ".join(cmp_))


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
