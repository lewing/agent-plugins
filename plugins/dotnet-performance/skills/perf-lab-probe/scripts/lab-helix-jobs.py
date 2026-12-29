#!/usr/bin/env python3
"""List the Helix job ids of a dotnet-runtime-perf (pipeline 702) build, optionally for one lane.

Needed when results haven't reached Kusto yet (or never will, e.g. a failed probe), so
RunCorrelationId isn't available. Reads the build's "Send job to Helix" task logs (available as soon as
each lane has sent its job) and "Monitor Helix Jobs" logs through the AzDO REST API with an Azure CLI
token (az login; dnceng internal access). The token stays in this process (request header only) and is
never printed. --progress adds each job's Helix work item counts (HELIX_ACCESS_TOKEN, or on macOS the hlx
Keychain token). Helix calls time out after $HELIX_TIMEOUT s (default 20); in a Helix outage the first one says
"Helix unreachable (outage?)" and the rest are skipped. The job ids come from AzDO and still list.

Usage:
  lab-helix-jobs.py BUILD_ID                       # every job: id, status, name
  lab-helix-jobs.py BUILD_ID --lane coreclr --os windows --arch x64   # native CoreCLR (JIT) micro job
  lab-helix-jobs.py BUILD_ID --lane r2r_composite  # a wasm lane's job id(s)
  lab-helix-jobs.py BUILD_ID --match 'coreclr_r2r_v8' --ids-only
  lab-helix-jobs.py BUILD_ID --lane r2r --progress  # 8 running / 7 waiting / 0 finished
  lab-helix-jobs.py BUILD_ID --json > ctl-helix.json  # jobs + per-work-item state, for lab-steps-plot --probe-helix

Lanes: coreclr (native "micro coreclr JIT <os>"), coreclr-runtimeasync, r2r_interpreter, and for wasm r2r (coreclr_r2r_v8), r2r_composite
(coreclr_r2r_composite_v8), interp (coreclr_v8 under wasm_coreclr), mono (wasm jobs without wasm_coreclr).
--os and --arch match words in the job name (e.g. 'linux  x64', 'windows ... arm64'). Then, for example:
  perf-autofiler-triage/scripts/fetch-bdn-reports.py <id> --partitions 0-14 --prefix x64.micro.net11.0.Partition out/
(the Helix jobs are internal: export HELIX_ACCESS_TOKEN or `hlx login` for hlx)
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lab_common as lab  # noqa: E402

ADO = lab.ADO
JOB_RE = re.compile(r"Job '?(?P<name>Performance .+?) \((?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\)'?"
                    r"(?: (?P<status>succeeded|failed|completed)| has been (?P<sent>sent|created))?")
LANES = lab.LANES


def parse_jobs(text):
    """{id: {"name", "status"}} from monitor log text; a later final status wins over 'sent'/'completed'."""
    jobs = {}
    for m in JOB_RE.finditer(text):
        j = jobs.setdefault(m.group("id"), {"name": m.group("name").strip(), "status": "running"})
        st = m.group("status")
        if st in ("succeeded", "failed"):
            j["status"] = st
        elif st == "completed" and j["status"] == "running":
            j["status"] = "completed"
    return jobs


def select(jobs, rx=None, os_word=None, arch=None):
    def ok(name):
        return ((not rx or rx.search(name))
                and (not os_word or re.search(rf"\b{re.escape(os_word)}\b", name, re.I))
                and (not arch or re.search(rf"\b{re.escape(arch)}\b", name, re.I)))
    return {k: v for k, v in jobs.items() if ok(v["name"])}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("build", help="AzDO build id (the number in ...buildId=NNN), not the build name")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--lane", choices=sorted(LANES))
    g.add_argument("--match", help="regex on the Helix job name")
    ap.add_argument("--os", help="word in the job name: linux, windows, osx")
    ap.add_argument("--arch", help="word in the job name: x64, arm64, x86")
    ap.add_argument("--ids-only", action="store_true")
    ap.add_argument("--progress", action="store_true", help="add Helix work item counts per job")
    ap.add_argument("--json", action="store_true",
                    help="JSON: jobs with their lane and per-work-item state (name, state, exit code; no URLs)")
    a = ap.parse_args()

    tl = lab.ado_request(f"{ADO}/_apis/build/builds/{a.build}/timeline?api-version=7.1")
    jobs = {j["id"]: {"name": j["name"], "status": "sent"} for j in lab.sent_jobs(a.build, tl, micro_only=False)}
    logs = [r["log"]["id"] for r in tl.get("records", [])
            if r.get("type") == "Task" and (r.get("name") or "").startswith("Monitor Helix") and r.get("log")]
    for lid in logs:
        jobs.update(parse_jobs(lab.ado_request(f"{ADO}/_apis/build/builds/{a.build}/logs/{lid}?api-version=7.1",
                                               as_json=False)))
    if not jobs:
        sys.exit(f"build {a.build}: no Helix job sent yet (still building, or failed before sending Helix jobs)")
    rx = re.compile(LANES[a.lane] if a.lane else a.match) if (a.lane or a.match) else None
    sel = select(jobs, rx, a.os, a.arch)
    if not sel:
        sys.exit(f"no matching jobs among {len(jobs)}")
    htok = lab.helix_token() if (a.progress or a.json) else None
    order = sorted(sel, key=lambda k: sel[k]["name"])
    if a.json:
        items = lab.helix_map(order, lab.helix_workitems, htok)
        out = []
        for k in order:
            v = sel[k]
            j = {"id": k, "name": v["name"], "lane": lab.lane_of(v["name"]), "status": v["status"]}
            if isinstance(items[k], str):
                j["workitems"], j["error"] = None, items[k]
            else:
                j["workitems"] = lab.workitem_states(items[k])
            out.append(j)
        json.dump({"build": a.build, "jobs": out}, sys.stdout, indent=1)
        sys.stdout.write("\n")
        return
    progress = lab.helix_map(order, lab.helix_progress, htok) if a.progress and not a.ids_only else {}
    for k in order:
        v = sel[k]
        if a.ids_only:
            print(k)
            continue
        extra = ""
        if a.progress:
            c = progress[k]
            extra = "\t" + (lab.progress_text(c) if isinstance(c, dict) else "progress unavailable: " + c)
        print(f"{k}\t{v['status']}\t{v['name']}{extra}")


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    main()
