#!/usr/bin/env python3
"""Run a read-only KQL query against the dotnet perf lab Kusto cluster and print the result.

For sessions without a Kusto MCP tool. Auth comes from the Azure CLI (`az login`); the token is
fetched in-process and sent only in the request header (never printed). Uses the query endpoint
(/v1/rest/query), which can't run control commands that modify data.

Usage:
  kusto-query.py 'Measurements | where BuildName == "20261113.5" | take 3'
  kusto-query.py -f query.kql --format json
  echo 'Measurements | getschema' | kusto-query.py -

Defaults: cluster https://dotnetperf.westus.kusto.windows.net, database PerformanceData.
Output: an aligned table (default; values are never truncated), tsv (best for long test names
and for piping) or json (list of row objects). --max-rows caps printed rows.

Partial results (e.g. over the 500,000-record limit) and QueryStatus errors/warnings are reported on stderr,
and the exit code is 3: the printed rows are then incomplete.

Kusto also caps a result's size in bytes (E_QUERY_RESULT_SET_TOO_LARGE, about 64 MB), which long rows hit far below
the row limit: KQL 11 with 1,678 tests x 5 lanes stopped at ~262,000 rows (#83858). --chunk-tests N splits a query
that declares `let tests = dynamic([...]);` into queries of N tests each and concatenates their rows (one header),
so lab-steps.py reads the result as one series:
  kusto-query.py -f series.kql --format tsv --max-rows 2000000 --chunk-tests 300 > series.tsv
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

CLUSTER = "https://dotnetperf.westus.kusto.windows.net"
DB = "PerformanceData"


def token(cluster):
    az = shutil.which("az")
    if not az:
        sys.exit("az (Azure CLI) not found; install it and run 'az login'")
    p = subprocess.run([az, "account", "get-access-token", "--resource", cluster, "--query", "accessToken", "-o", "tsv"],
                       capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode != 0 or not p.stdout.strip():
        sys.exit("az account get-access-token failed; run 'az login' (Microsoft corp account)")
    return p.stdout.strip()


def query(cluster, db, csl):
    req = urllib.request.Request(
        cluster.rstrip("/") + "/v1/rest/query",
        data=json.dumps({"db": db, "csl": csl}).encode(),
        headers={"Authorization": "Bearer " + token(cluster), "Content-Type": "application/json",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            d = json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            body = json.loads(body)["error"]["@message"]
        except Exception:  # noqa: BLE001
            pass
        sys.exit(f"Kusto error {e.code}: {str(body)[:2000]}" + (("\n" + SIZE_HINT.format(rows="no")) if SIZE_RE.search(
            str(body)) else ""))
    return parse_response(d)


SIZE_RE = re.compile(r"E_QUERY_RESULT_SET_TOO_LARGE|exceeded the internal data size limit|result set (?:size )?is too large",
                     re.I)
SIZE_HINT = ("The result hit Kusto's size cap in bytes, not the row limit ({rows} rows came back). Split it: "
             "--chunk-tests N for a query with `let tests = dynamic([...]);` (KQL 11, 13), or one lane per query; "
             "lab-steps.py reads the combined TSV. Or project fewer/shorter columns.")
TESTS_RE = re.compile(r"(let\s+tests\s*=\s*dynamic\(\s*\[)(.*?)(\]\s*\)\s*;)", re.S)
KQL_STR = re.compile("@'(?:[^']|'')*'" + '|@"(?:[^"]|"")*"' + r"|'(?:[^'\\]|\\.)*'" + r'|"(?:[^"\\]|\\.)*"')


def chunk_queries(csl, n):
    """The query once per chunk of n tests of its `let tests = dynamic([...]);` list."""
    m = TESTS_RE.search(csl)
    if not m:
        sys.exit("--chunk-tests needs a `let tests = dynamic([...]);` line in the query")
    lits = KQL_STR.findall(m.group(2))
    if not lits:
        sys.exit("--chunk-tests: no string literals in the tests list")
    return [csl[:m.start(2)] + ", ".join(lits[i:i + n]) + csl[m.end(2):] for i in range(0, len(lits), n)], len(lits)


def _exc_message(e):
    if isinstance(e, dict):
        err = e.get("error", e)
        return str(err.get("@message") or err.get("message") or err)
    return str(e)


def parse_response(d):
    """(columns, rows, results, problems) from a v1 response.

    results: number of QueryResult tables (the first is returned). problems: (kind, message) for anything
    that makes the rows incomplete or suspect: 'partial' for an {"Exceptions": [...]} row (e.g. the 500,000
    record limit: the rows are truncated, and the response then has no status tables), 'error'/'warning'
    for QueryStatus rows at those severities.
    """
    tables = d.get("Tables") or []
    problems = []
    if not tables:
        return [], [], 0, [("error", "response has no tables")]
    toc = None
    last = tables[-1]
    if len(tables) > 1 and [c["ColumnName"] for c in last["Columns"]][:3] == ["Ordinal", "Kind", "Name"]:
        toc = last
    if toc:
        kinds = [r[1] for r in toc["Rows"] if isinstance(r, list)]
        result_ix = [i for i, k in enumerate(kinds) if k == "QueryResult"]
        for i, k in enumerate(kinds):
            if k == "QueryStatus" and i < len(tables):
                cols = [c["ColumnName"] for c in tables[i]["Columns"]]
                for r in tables[i]["Rows"]:
                    if not isinstance(r, list):
                        continue
                    row = dict(zip(cols, r))
                    sev = str(row.get("SeverityName", "")).lower()
                    if sev in ("critical", "error", "warning"):
                        problems.append(("error" if sev != "warning" else "warning", str(row.get("StatusDescription"))))
    else:
        result_ix = [0]
    t = tables[result_ix[0] if result_ix else 0]
    rows = []
    for r in t["Rows"]:
        if isinstance(r, dict):
            for e in r.get("Exceptions") or [r]:
                problems.append(("partial", _exc_message(e)))
        else:
            rows.append(r)
    return [c["ColumnName"] for c in t["Columns"]], rows, len(result_ix), problems


def report_problems(problems, results, n_rows, out=sys.stderr):
    """Print warnings; return the exit code (3 when the result is partial or the query reported an error)."""
    if results > 1:
        print(f"note: the query returned {results} result tables; only the first is shown", file=out)
    for kind, msg in problems:
        print(f"{'PARTIAL RESULT' if kind == 'partial' else kind.upper()}: {msg[:600]}", file=out)
    if any(SIZE_RE.search(msg) for _, msg in problems):
        print(SIZE_HINT.format(rows=n_rows), file=out)
    if any(k == "partial" for k, _ in problems):
        print(f"PARTIAL RESULT: only {n_rows} row(s) came back and they are NOT the full answer. Aggregate more, "
              "narrow the BuildTimeStamp bounds or the test list, or split the query.", file=out)
    return 3 if any(k in ("partial", "error") for k, _ in problems) else 0


def cell(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return "" if v is None else str(v)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("query", nargs="?", help="KQL text, or - for stdin")
    ap.add_argument("-f", "--file", help="read KQL from a file")
    ap.add_argument("--cluster", default=CLUSTER)
    ap.add_argument("--db", default=DB)
    ap.add_argument("--format", choices=["table", "tsv", "json"], default="table")
    ap.add_argument("--max-rows", type=int, default=500)
    ap.add_argument("--chunk-tests", type=int, metavar="N",
                    help="run the query once per N tests of its `let tests = dynamic([...]);` list and concatenate")
    a = ap.parse_args()
    if a.file:
        csl = open(a.file, encoding="utf-8").read()
    elif a.query == "-" or (a.query is None and not sys.stdin.isatty()):
        csl = sys.stdin.read()
    elif a.query:
        csl = a.query
    else:
        ap.error("give a query, -f FILE, or - for stdin")
    if csl.lstrip().startswith("."):
        sys.exit("control commands ('.show ...') aren't supported; use e.g. 'Measurements | getschema'")
    if a.chunk_tests:
        parts, n_tests = chunk_queries(csl, a.chunk_tests)
        cols, rows, results, problems = None, [], 1, []
        for i, part in enumerate(parts, 1):
            c, r, res, prob = query(a.cluster, a.db, part)
            print("chunk {}/{}: {} row(s)".format(i, len(parts), len(r)), file=sys.stderr)
            if cols is not None and c != cols:
                sys.exit("chunk {} returned different columns ({} vs {})".format(i, c, cols))
            cols = c
            rows += r
            results = max(results, res)
            problems += [(k, "chunk {}: {}".format(i, msg)) for k, msg in prob]
        print("{} tests in {} chunk(s): {} row(s)".format(n_tests, len(parts), len(rows)), file=sys.stderr)
    else:
        cols, rows, results, problems = query(a.cluster, a.db, csl)
    shown = rows[:a.max_rows]
    if a.format == "json":
        json.dump([dict(zip(cols, r)) for r in shown], sys.stdout, indent=1, ensure_ascii=False)
        sys.stdout.write("\n")
    elif a.format == "tsv":
        print("\t".join(cols))
        for r in shown:
            print("\t".join(cell(v) for v in r))
    else:
        cells = [[cell(v) for v in r] for r in shown]
        # never truncate: test names are long and must stay exact for follow-up queries
        widths = [max([len(c)] + [len(r[i]) for r in cells]) for i, c in enumerate(cols)]
        print("  ".join(c.ljust(w) for c, w in zip(cols, widths)).rstrip())
        for r in cells:
            print("  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())
    if len(rows) > len(shown):
        print(f"... {len(rows) - len(shown)} more row(s); raise --max-rows or aggregate", file=sys.stderr)
    return report_problems(problems, results, len(rows))


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
