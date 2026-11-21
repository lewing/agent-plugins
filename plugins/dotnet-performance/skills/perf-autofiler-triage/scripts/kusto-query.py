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
"""
import argparse
import json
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
        sys.exit(f"Kusto error {e.code}: {str(body)[:2000]}")
    t = d["Tables"][0]
    return [c["ColumnName"] for c in t["Columns"]], t["Rows"]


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
    cols, rows = query(a.cluster, a.db, csl)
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


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
