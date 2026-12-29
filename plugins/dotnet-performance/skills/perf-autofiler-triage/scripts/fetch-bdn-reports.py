#!/usr/bin/env python3
"""Download BenchmarkDotNet *-report-full.json files (and console logs) from perf-lab Helix work items.

Get the Helix job id (Kusto `RunCorrelationId`) and work items (`RunWorkItemName`, e.g.
x64.micro.net11.0.Partition5, arm64.micro.net12.0.Partition3, wasm.x64.micro.net12.0.Partition12) from KQL
template 1 or 5. --partitions needs --prefix: the work item name without its trailing number.

Uses `hlx files <job> <workitem> --json`, which returns SAS URIs that download without further
auth. (`hlx download` with a pattern has been unreliable for internal work items.) hlx must be
authenticated for internal Helix jobs: `hlx login`, or HELIX_ACCESS_TOKEN in the environment.
Never print the token. Listings and downloads run in parallel (--jobs).
Helix keeps the results only about 5-7 days: fetch the reports you need at the start of an investigation.

Helix outages: the script first checks that Helix answers (--preflight-timeout, default 15 s; --no-preflight skips
it) and bounds every `hlx files` call and download (--timeout, default 60 s). When Helix is down it exits 3 with
"Helix unreachable (outage?), not expired". Retry later: the reports are still there if the job is younger than
the retention. Expired storage (every download 403/404) exits 1 with its own message.

Usage:
  fetch-bdn-reports.py JOB WORKITEM OUTDIR [--pattern REGEX]
  fetch-bdn-reports.py JOB --partitions 0-14 --prefix x64.micro.net11.0.Partition OUTDIR   # every report, one dir per partition
  fetch-bdn-reports.py JOB --partitions 0-14 --prefix P OUTDIR --names issues.json         # only the filed tests' reports
  fetch-bdn-reports.py JOB --partitions 0-14 --prefix P OUTDIR --console                   # console logs (lab config check)

--names takes perf-issue-parse.py JSON or a text file with one benchmark full name per line, and
downloads only the report files of those benchmarks' classes (much faster than whole partitions).
--console downloads each work item's console log. Grep it for what the lab really used, e.g.
  grep -hiE "dotnet --version|Microsoft.NETCore.App|DOTNET_[A-Za-z]+=|BenchmarkDotNet v" OUTDIR/*/console*.log | sort -u   # any lane
  grep -hE "installed workloads|PERFLAB_WASM_PACKAGE_VERSION|CROSSGEN2_TASKS|V8 version|READY_TO_RUN" OUTDIR/*/console*.log | sort -u   # wasm

Several lanes and builds at once (--jobs-tsv): give KQL 1's output with a Lane column (or the per-lane inventory
in SKILL.md Step 4) as TSV with columns Lane, BuildName and HelixJobs/Jobs (a job id or a JSON list). One fetch
runs per (lane, build, job), --parallel at a time, into OUTDIR/<lane>/<build>/p<N>, and the script waits for all
of them and prints one status line each (ok / expired / Helix unreachable / failed). Use it instead of a shell
loop: `while read ...; do ... & done; wait` runs the loop in a subshell, so `wait` returns before the fetches end.
  fetch-bdn-reports.py --jobs-tsv jobs.tsv OUTDIR --partitions 0-14 --prefix wasm.x64.micro.net12.0.Partition \
      [--lanes r2r,r2r_composite] [--builds 20261214.1,20261214.3] [--names issues.json] [--parallel 4]

Optional artifact cache (off by default; needs perf-cache.py, which is not part of this skill): with
DOTNET_PERF_CACHE set (e.g. local, or a team backend), each work item is looked up in the cache first and
served from it without Helix. --cache-put stores what was fetched: it downloads each work item's complete
set (all reports + console logs, ignoring --names/--pattern) so the entry is complete, and needs
--lane/--build for the key. It stores only work items whose reports show BDN overhead evaluation
(PERFLAB_EVALUATE_OVERHEAD=1, today the wasm lanes): only there does Kusto's number lack the overhead. Without --lane/--build, lookups use the cache's Helix-job index.
perf-cache.py is found through DOTNET_PERF_CACHE_TOOL or next to this skill (../perf-lab-probe/scripts/).
  DOTNET_PERF_CACHE=local fetch-bdn-reports.py JOB --partitions 0-14 --prefix P OUTDIR \
      --lane "<KQL 11 Lane>,queue=<RunQueue>" --build <BuildName> --cache-put
"""
import argparse
import collections
import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPORT = r"report-full\.json$"
CONSOLE = r"^console.*\.log$"
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_MISS = 3


EXPIRED = (
    "Every download failed with 403/404: the job's Helix result storage has expired. Retention is about 5-7 days "
    "(a 5-day-old job worked, 6 days gave 404, 7 days 403), even though `hlx files` may still list the files. "
    "Fetch reports at the start of an investigation. Without them: use KQL 3 (a constant Δns across size bands is "
    "the overhead-shift signature) and KQL 9 with per-test overhead measured from the reports of the nearest run "
    "that is still available (same lane; BDN overhead/op is stable between steps). See SKILL.md Step 4.")


UNREACHABLE = (
    "Helix unreachable (outage?), not expired: {}. Nothing is lost yet; the reports stay available for the "
    "retention (about 5-7 days from the run). Retry when Helix is back (dnceng status, or "
    "`hlx status <job>` answering). Meanwhile the KQL band test (template 3) and template 9 work without reports.")
HELIX_URL = os.environ.get("HELIX_URL", "https://helix.dot.net/api/2019-06-17/info/queues")
NET_DOWN = re.compile(r"timed? ?out|unreachable|temporary failure|name or service|nodename nor servname|"
                      r"connection (refused|reset|aborted)|network is unreachable|\b50[0234]\b|service unavailable|"
                      r"bad gateway|gateway timeout", re.I)


def failure_kind(msg):
    """'expired' (403/404 from the result storage), 'unreachable' (Helix or the network down) or 'other'."""
    if re.search(r"\b(403|404)\b", msg):
        return "expired"
    return "unreachable" if NET_DOWN.search(msg) else "other"


def preflight(url=HELIX_URL, timeout=15):
    """None when Helix answers (any status below 500, auth errors included), else why it doesn't."""
    try:
        with urllib.request.urlopen(url, timeout=timeout):
            return None
    except urllib.error.HTTPError as e:
        return None if e.code < 500 else "HTTP {} from {}".format(e.code, url)
    except (urllib.error.URLError, OSError) as e:
        return "{} ({})".format(getattr(e, "reason", None) or e, url)


def hlx_path():
    p = os.environ.get("HLX") or shutil.which("hlx")
    if not p:
        for cand in (os.path.expanduser("~/.dotnet/tools/hlx"), os.path.expanduser("~/.dotnet/tools/hlx.exe")):
            if os.path.exists(cand):
                p = cand
                break
    if not p:
        sys.exit("hlx not found: dotnet tool install -g lewing.helix.mcp (or set HLX=/path/to/hlx)")
    return p


def hlx_files(hlx, job, wi, timeout=60):
    try:
        p = subprocess.run([hlx, "files", job, wi, "--json"], capture_output=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"hlx files {job} {wi} timed out after {timeout}s (Helix unreachable?)")
    if p.returncode != 0:
        raise RuntimeError(f"hlx files {job} {wi} failed ({p.returncode}): {(p.stderr or p.stdout).strip()[:300]}")
    listing = json.loads(p.stdout)
    groups = listing.values() if isinstance(listing, dict) else [listing]
    for g in groups:
        if isinstance(g, list):
            for f in g:
                name, uri = f.get("Name") or f.get("name"), f.get("Uri") or f.get("uri")
                if name and uri:
                    yield os.path.basename(name), uri


def cache_tool():
    """perf-cache.py if available (DOTNET_PERF_CACHE_TOOL, or the sibling perf-lab-probe skill), else None."""
    p = os.environ.get("DOTNET_PERF_CACHE_TOOL") or os.path.join(HERE, "..", "..", "perf-lab-probe", "scripts", "perf-cache.py")
    return p if os.path.isfile(p) else None


def cache_call(tool, *args):
    p = subprocess.run([sys.executable, tool] + list(args), capture_output=True, encoding="utf-8", errors="replace")
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def overhead_evaluated(d, sample=5):
    """True if the BDN reports in d measured the overhead loop (EvaluateOverhead on); checks a few reports."""
    seen = 0
    for n in sorted(os.listdir(d)):
        if not re.search(REPORT, n):
            continue
        try:
            with open(os.path.join(d, n), encoding="utf-8") as f:
                benchmarks = json.load(f).get("Benchmarks") or []
        except (OSError, ValueError):
            continue
        for b in benchmarks:
            if "EvaluateOverhead=False" in (b.get("DisplayInfo") or ""):
                return False
            if any(m.get("IterationMode") == "Overhead" and m.get("IterationStage") == "Actual" for m in b.get("Measurements") or []):
                return True
        seen += 1
        if seen >= sample:
            break
    return False


def cache_base(tool, job, lane, build):
    """bdn/LANE/BUILD prefix for this job's work items: from --lane/--build, else the cache's job index."""
    if lane and build:
        rc, out, err = cache_call(tool, "key", "bdn", "--lane", lane, "--build", build, "--workitem", "x")
        if rc != 0:
            sys.exit("perf-cache key: " + err)
        return out.rsplit("/", 1)[0]
    rc, out, _ = cache_call(tool, "get", "bdn-job/" + job.lower())
    if rc == 0:
        with open(os.path.join(out, "ref"), encoding="utf-8") as f:
            return f.read().strip()
    return None


def split_top(s, sep_chars):
    """Yield indexes of sep_chars in s that are outside <...>."""
    depth = 0
    for i, ch in enumerate(s):
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        elif depth == 0 and ch in sep_chars:
            yield i


def report_stem(benchmark):
    """BDN report file stem for a benchmark full name: class name with <> replaced by _."""
    paren = next(split_top(benchmark, "("), len(benchmark))
    no_params = benchmark[:paren]
    dots = list(split_top(no_params, "."))
    cls = no_params[:dots[-1]] if dots else no_params
    return cls.replace("<", "_").replace(">", "_")


def load_names(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        d = json.loads(text)
    except json.JSONDecodeError:
        return {l.strip() for l in text.splitlines() if l.strip()}
    issues = d if isinstance(d, list) else [d]
    return {b["name"] for i in issues for b in i.get("benchmarks", [])}


def read_jobs_tsv(path, lanes=None, builds=None):
    """[(lane, build, job)] from a TSV with Lane, BuildName and HelixJobs/Jobs/RunCorrelationId columns."""
    import csv
    out = []
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    if not rows:
        sys.exit("--jobs-tsv {}: no rows".format(path))
    jcol = next((c for c in ("HelixJobs", "Jobs", "HelixJob", "RunCorrelationId") if c in rows[0]), None)
    if not jcol or "BuildName" not in rows[0]:
        sys.exit("--jobs-tsv {}: needs BuildName and HelixJobs/Jobs columns (has: {})".format(
            path, ", ".join(rows[0])))
    for r in rows:
        lane = (r.get("Lane") or "lane").strip() or "lane"
        if lanes and lane not in lanes or builds and r["BuildName"] not in builds:
            continue
        v = (r[jcol] or "").strip()
        try:
            ids = json.loads(v) if v.startswith("[") else [v]
        except ValueError:
            ids = re.findall(r"[0-9a-f]{8}-[0-9a-f-]{27}", v)
        for j in ids:
            if j and (lane, r["BuildName"], j) not in out:
                out.append((lane, r["BuildName"], j))
    return out


def fan_out(a, passthrough):
    """One child fetch per (lane, build, job), --parallel at a time; waits for all and summarizes."""
    lanes = set(a.lanes.split(",")) if a.lanes else None
    builds = set(a.builds.split(",")) if a.builds else None
    todo = read_jobs_tsv(a.jobs_tsv, lanes, builds)
    if not todo:
        sys.exit("--jobs-tsv {}: no rows left after --lanes/--builds".format(a.jobs_tsv))
    per = collections.Counter((ln, b) for ln, b, _ in todo)
    if not a.no_preflight:
        down = preflight(timeout=a.preflight_timeout)
        if down:
            print(UNREACHABLE.format(down), file=sys.stderr)
            sys.exit(3)
    me = os.path.abspath(__file__)

    def one(t):
        lane, build, job = t
        d = os.path.join(a.out, re.sub(r"[^\w.,=-]+", "_", lane), build)
        if per[(lane, build)] > 1:
            d = os.path.join(d, job[:8])
        cmd = [sys.executable, me, job, d, "--no-preflight", "--jobs", str(max(2, a.jobs // a.parallel))] + passthrough
        p = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace")
        err = (p.stderr or "").strip().splitlines()
        status = {0: "ok", 3: "Helix unreachable"}.get(p.returncode) or (
            "expired" if "has expired" in (p.stderr or "") else "failed ({})".format(err[-1][:120] if err else p.returncode))
        files = sum(int(m) for m in re.findall(r": (\d+) file\(s\)", p.stdout or ""))
        return t, d, status, files, p.returncode

    print("fetching {} job(s) for {} lane/build pair(s), {} at a time".format(len(todo), len(per), a.parallel),
          file=sys.stderr)
    worst = 0
    with cf.ThreadPoolExecutor(max_workers=a.parallel) as ex:
        for (lane, build, job), d, status, files, rc in ex.map(one, todo):
            print("{}\t{}\t{}\t{}\t{} files\t{}".format(lane, build, job, status, files, d))
            worst = max(worst, rc if rc in (1, 3) else (1 if rc else 0))
    return worst


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job", help="Helix job id (with --jobs-tsv: the output directory)")
    ap.add_argument("workitem", nargs="?", help="work item name (omit with --partitions)")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--jobs-tsv", help="fan out over a TSV of lanes/builds/Helix jobs (see the usage above)")
    ap.add_argument("--lanes", help="with --jobs-tsv: comma list of Lane values to fetch")
    ap.add_argument("--builds", help="with --jobs-tsv: comma list of BuildName values to fetch")
    ap.add_argument("--parallel", type=int, default=4, help="with --jobs-tsv: fetches at a time (default 4)")
    ap.add_argument("--pattern", help=f"regex on file names (default {REPORT!r})")
    ap.add_argument("--names", help="only reports for these benchmarks (perf-issue-parse.py JSON or text list)")
    ap.add_argument("--console", action="store_true", help="download console logs instead of reports")
    ap.add_argument("--partitions", help="range like 0-14 or list like 0,7,12")
    ap.add_argument("--prefix", help="work item name minus the partition number, e.g. x64.micro.net11.0.Partition")
    ap.add_argument("--jobs", type=int, default=16, help="parallel downloads")
    ap.add_argument("--lane", help="cache key: the lane label (KQL 11 Lane plus ,queue=RunQueue)")
    ap.add_argument("--build", help="cache key: the lab BuildName, e.g. 20261113.5")
    ap.add_argument("--cache-put", action="store_true", help="store complete work items in the artifact cache")
    ap.add_argument("--timeout", type=float, default=60, help="seconds per hlx listing / download read (default 60)")
    ap.add_argument("--preflight-timeout", type=float, default=15,
                    help="seconds for the up-front Helix reachability check (default 15)")
    ap.add_argument("--no-preflight", action="store_true", help="skip the Helix reachability check")
    argv = sys.argv[1:]
    a = ap.parse_args(argv)
    if a.jobs_tsv:
        if a.workitem or a.out:
            ap.error("--jobs-tsv takes only the output directory as a positional argument")
        if a.cache_put or a.lane or a.build:
            ap.error("--jobs-tsv doesn't take --cache-put/--lane/--build (run one fetch per lane for the cache)")
        a.out = a.job
        drop = {"--jobs-tsv": 1, "--lanes": 1, "--builds": 1, "--parallel": 1, "--jobs": 1}
        passthrough, i, passthrough_seen = [], 0, set()
        while i < len(argv):
            x = argv[i]
            key = x.split("=", 1)[0]
            if key in drop:
                i += 1 if "=" in x else 2
                continue
            if x == a.job and a.job not in passthrough_seen:  # the output directory (once)
                passthrough_seen.add(x)
                i += 1
                continue
            passthrough.append(x)
            i += 1
        sys.exit(fan_out(a, passthrough))
    if a.out is None:  # JOB OUTDIR (with --partitions): argparse filled WORKITEM first
        if not a.workitem:
            ap.error("the following arguments are required: out")
        a.out, a.workitem = a.workitem, None
    if a.cache_put and not (a.lane and a.build):
        ap.error("--cache-put needs --lane and --build (the cache key; from KQL 1/5/11)")

    if a.partitions:
        if not a.prefix:
            ap.error("--partitions needs --prefix (RunWorkItemName without its number, from KQL 1/5)")
        parts = []
        for tok in a.partitions.split(","):
            lo, _, hi = tok.partition("-")
            parts += list(range(int(lo), int(hi or lo) + 1))
        items = [(f"{a.prefix}{p}", os.path.join(a.out, f"p{p}")) for p in parts]
    elif a.workitem:
        items = [(a.workitem, a.out)]
    else:
        ap.error("give WORKITEM or --partitions")

    pattern = re.compile(a.pattern or (CONSOLE if a.console else REPORT))
    stems = None
    if a.names:
        stems = {report_stem(n) + "-report-full.json" for n in load_names(a.names)}

    def want(name):
        return pattern.search(name) and (stems is None or name in stems)

    full = re.compile("|".join((REPORT, CONSOLE)))
    cache = base = None
    if os.environ.get("DOTNET_PERF_CACHE") or a.cache_put:
        cache = cache_tool()
        if not cache:
            print("note: artifact cache requested but perf-cache.py was not found (set DOTNET_PERF_CACHE_TOOL); "
                  "fetching from Helix only", file=sys.stderr)
        else:
            base = cache_base(cache, a.job, a.lane, a.build)

    per_wi, found, failures, outdir = {}, set(), [], dict(items)

    def from_cache(item):
        wi, d = item
        rc, out, err = cache_call(cache, "get", base + "/" + wi)
        if rc == CACHE_MISS:
            return None
        if rc != 0:
            print("cache: " + err, file=sys.stderr)
            return None
        names = [n for n in os.listdir(out) if not n.startswith(".") and os.path.isfile(os.path.join(out, n))]
        os.makedirs(d, exist_ok=True)
        hits = [n for n in names if want(n)]
        for n in hits:
            shutil.copy2(os.path.join(out, n), os.path.join(d, n))
        return hits

    remaining = items
    if base:
        with cf.ThreadPoolExecutor(max_workers=min(a.jobs, len(items))) as ex:
            served = dict(zip(items, ex.map(from_cache, items)))
        remaining = [it for it in items if served[it] is None]
        for (wi, d), hits in served.items():
            if hits is not None:
                per_wi[wi] = len(hits)
                found.update(hits)
        if len(remaining) < len(items):
            print(f"cache: {len(items) - len(remaining)} of {len(items)} work item(s) served from {base}/", file=sys.stderr)

    staging = tempfile.mkdtemp(prefix="bdn-cache-") if a.cache_put and cache and remaining else None
    todo = []
    if remaining:
        hlx = hlx_path()
        if not a.no_preflight:
            down = preflight(timeout=a.preflight_timeout)
            if down:
                print(UNREACHABLE.format(down), file=sys.stderr)
                if staging:
                    shutil.rmtree(staging, ignore_errors=True)
                sys.exit(3)
        with cf.ThreadPoolExecutor(max_workers=min(a.jobs, len(remaining))) as ex:
            listings = {ex.submit(lambda wi: list(hlx_files(hlx, a.job, wi, a.timeout)), wi): (wi, d) for wi, d in remaining}
            for fut in cf.as_completed(listings):
                wi, d = listings[fut]
                try:
                    files = fut.result()
                except Exception as e:  # noqa: BLE001
                    failures.append((wi, str(e)))
                    continue
                for name, uri in files:
                    if staging and full.search(name):
                        todo.append((wi, os.path.join(staging, wi), name, uri))
                    elif not staging and want(name):
                        todo.append((wi, d, name, uri))

    def get(t):
        _, d, name, uri = t
        os.makedirs(d, exist_ok=True)
        dest = os.path.join(d, name)
        for attempt in range(4):  # blob downloads occasionally time out; retry with backoff
            try:
                with urllib.request.urlopen(uri, timeout=a.timeout) as r, open(dest + ".part", "wb") as f:
                    shutil.copyfileobj(r, f)
                os.replace(dest + ".part", dest)
                return None
            except OSError as e:
                err = e
                time.sleep(2 ** attempt)
        return f"{t[0]}/{name}: {err}"

    with cf.ThreadPoolExecutor(max_workers=a.jobs) as ex:
        for t, err in zip(todo, ex.map(get, todo)):
            if err:
                failures.append((t[0], err))
            elif want(t[2]):
                if staging:
                    os.makedirs(outdir[t[0]], exist_ok=True)
                    shutil.copy2(os.path.join(t[1], t[2]), os.path.join(outdir[t[0]], t[2]))
                per_wi[t[0]] = per_wi.get(t[0], 0) + 1
                found.add(t[2])
    if staging:
        failed = {wi for wi, _ in failures}
        stored, no_overhead = 0, []
        for wi, _ in remaining:
            src = os.path.join(staging, wi)
            if wi in failed or not os.path.isdir(src):
                continue
            if not overhead_evaluated(src):
                no_overhead.append(wi)
                continue
            rc, _, err = cache_call(cache, "put", base + "/" + wi, src, "--meta", "helix_job=" + a.job, "--meta", "workitem=" + wi)
            if rc != 0:
                print("cache put: " + err, file=sys.stderr)
            else:
                stored += 1
        if stored:
            ref = os.path.join(staging, "_index")
            os.makedirs(ref)
            with open(os.path.join(ref, "ref"), "w", encoding="utf-8") as f:
                f.write(base + "\n")
            cache_call(cache, "put", "bdn-job/" + a.job.lower(), os.path.join(ref, "ref"))
            print(f"cache: stored {stored} work item(s) under {base}/", file=sys.stderr)
        if no_overhead:
            print(f"cache: not storing {len(no_overhead)} work item(s) without BDN overhead evaluation "
                  "(Kusto already has their full number)", file=sys.stderr)
        shutil.rmtree(staging, ignore_errors=True)
    failures = [f for _, f in failures]

    for wi, d in items:
        if per_wi.get(wi):
            print(f"{wi}: {per_wi[wi]} file(s) -> {d}")
    if stems is not None:
        missing = sorted(stems - found)
        print(f"--names: {len(stems)} report file(s) wanted, {len(found)} found" +
              (f"; not in these work items: {', '.join(missing[:5])}{' ...' if len(missing) > 5 else ''}" if missing else ""))
    for f in failures[:20]:
        print(f, file=sys.stderr)
    if len(failures) > 20:
        print(f"... {len(failures) - 20} more failure(s)", file=sys.stderr)
    kinds = {failure_kind(f) for f in failures}
    if failures and kinds == {"expired"}:
        print(EXPIRED, file=sys.stderr)
    elif "unreachable" in kinds:
        n = sum(1 for f in failures if failure_kind(f) == "unreachable")
        print(UNREACHABLE.format("{} of {} failure(s) were timeouts or connection errors".format(n, len(failures))),
              file=sys.stderr)
        if kinds == {"unreachable"}:
            sys.exit(3)
    if not found and not failures:
        sys.exit("no matching files")
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
