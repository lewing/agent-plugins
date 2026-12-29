#!/usr/bin/env python3
"""Wait until every probe build's "Monitor Helix Jobs" job(s) finish, with per-lane Helix progress.

Usage:
  lab-probe-wait.py [--interval SEC] [--lanes r2r,r2r_composite] [--no-helix] [LABEL=]BUILD_ID...
  lab-probe-wait.py control=3138769 revert=3138770 --lanes r2r,r2r_composite

Once a build's "Send job to Helix" tasks have run, each poll also shows the Helix work items of each
micro lane ("control r2r linux x64: 8 running / 7 waiting"), read from the Helix API with
HELIX_ACCESS_TOKEN (on macOS, falls back to the hlx token in the Keychain; never printed).
Helix calls time out after $HELIX_TIMEOUT s (default 20); during a Helix outage the lines say "Helix unreachable
(outage?)" (one timeout per poll, the other jobs skipped) while the AzDO state keeps updating.
--lanes keeps only those lanes (coreclr, coreclr-runtimeasync, r2r_interpreter, r2r, r2r_composite, interp, mono). The AzDO token is refreshed
every 30 min and on a 401/403: a wait longer than the token's life used to show "unknown" forever.

The AzDO build itself reports done at Helix handoff, before any benchmark has run, so this waits
on the monitor jobs instead, and also on Helix: a build is done only when every requested lane's Helix job has no
waiting or running work item (a Monitor Helix Jobs job has completed with 10 of 16 work items still running). Each
status line shows both (azdo ...; helix ...), with a WARNING when they disagree; when Helix can't be read the AzDO
state decides, with a warning. A build that ends without ever reaching a monitor job (e.g. the build
broke) counts as failed. Unrelated failed jobs are noted. Prints one status line per poll; exit 0
when all finished, 1 if any failed. After a session restart, background waiters are gone: re-run
this, or just query Kusto for the BuildName. Python 3.7+, stdlib only; needs az (logged in).
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lab_common as lab  # noqa: E402


def status(timeline):
    """'done:<results>[ note]' | 'failed:<jobs>' | 'running[ note]' | 'pending' from a build timeline."""
    jobs = [r for r in (timeline or {}).get("records") or [] if r.get("type") == "Job"]
    bad = [r["name"] for r in jobs if r.get("result") in ("failed", "canceled") and not r["name"].startswith("Monitor")]
    mon = [r for r in jobs if r["name"].startswith("Monitor Helix")]
    note = (" (other failed jobs: " + ",".join(bad)[:80] + ")") if bad else ""
    if mon and all(m.get("state") == "completed" for m in mon):
        return "done:" + ",".join(str(m.get("result")) for m in mon) + note
    if bad and not mon and all(r.get("state") == "completed" for r in jobs):
        return "failed:" + ",".join(bad)[:80]
    return ("running" if jobs else "pending") + note


def error_kind(e):
    code = getattr(e, "code", None)
    return "unknown (HTTP {})".format(code) if code else "unknown ({})".format(type(e).__name__)


def helix_lines(label, jobs, progress, lanes=None):
    """Per-lane Helix progress lines for one build: [(text, counts)]; jobs from lab.sent_jobs."""
    out = []
    for j in sorted(jobs, key=lambda j: j["lane"]):
        if lanes and j["lane"].split()[0] not in lanes:
            continue
        c = progress.get(j["id"])
        out.append("  {} {}: {}".format(label, j["lane"], lab.progress_text(c) if isinstance(c, dict) else c))
    return out


def helix_state(jobs, progress, lanes=None):
    """('finished' | 'running' | 'unknown' | 'none', text) over the requested lanes' Helix jobs. Finished means every
    requested lane has sent its job(s) and every work item of them is finished; 'unknown' when Helix couldn't be read."""
    sel = [j for j in jobs if not lanes or j["lane"].split()[0] in lanes]
    if not sel:
        return "none", "no Helix job sent yet"
    missing = sorted(set(lanes or []) - {j["lane"].split()[0] for j in sel})
    counts, unknown = {"waiting": 0, "running": 0, "finished": 0, "failed": 0}, 0
    for j in sel:
        c = progress.get(j["id"])
        if isinstance(c, dict):
            for k in counts:
                counts[k] += c.get(k, 0)
        else:
            unknown += 1
    text = lab.progress_text(counts) + (" ({} job(s) unreadable)".format(unknown) if unknown else "") + (
        "; lanes not sent yet: " + ",".join(missing) if missing else "")
    if unknown:
        return "unknown", text
    if missing or counts["waiting"] or counts["running"]:
        return "running", text
    return "finished", text


def combine(azdo, helix):
    """(overall, warning) from the AzDO state (status()) and helix_state()'s state. The AzDO build reports done when
    its Monitor Helix Jobs job completes, which has been seen with 10 of 16 work items still running (#83946's
    probe), so done also needs every requested lane's Helix job finished."""
    hs = helix[0] if helix else None
    if azdo.startswith("failed:"):
        return azdo, None
    if azdo.startswith("done:"):
        if hs == "running":
            return "running", "AzDO says {} but Helix is still running ({}); waiting on Helix".format(azdo, helix[1])
        if hs in ("unknown", "none"):
            return azdo, "AzDO says {} but Helix progress is {} ({}); trusting AzDO".format(azdo, hs, helix[1])
        return azdo, None
    if hs == "finished" and azdo == "running":
        return "running", "Helix finished but AzDO is still running (monitor job winding down)"
    return azdo, None


def parse_builds(args):
    out = []
    for x in args:
        label, eq, b = x.partition("=")
        out.append((label, b) if eq else (x, x))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--interval", type=int, default=300)
    ap.add_argument("--lanes", help="comma list of lanes for the Helix lines (e.g. r2r,r2r_composite,coreclr)")
    ap.add_argument("--no-helix", action="store_true", help="only the AzDO build state")
    ap.add_argument("builds", nargs="+", help="BUILD_ID or LABEL=BUILD_ID")
    a = ap.parse_args()
    builds = parse_builds(a.builds)
    lanes = [x.strip() for x in a.lanes.split(",")] if a.lanes else None
    htok = None if a.no_helix else lab.helix_token()
    while True:
        line, detail, pending, failed = [time.strftime("%H:%M:%S")], [], False, False
        for label, b in builds:
            tl = None
            try:
                tl = lab.ado_request("{}/_apis/build/builds/{}/timeline?api-version=7.1".format(lab.ADO, b))
                s = status(tl)
            except Exception as e:  # noqa: BLE001  (transient network/API errors: keep polling)
                s = error_kind(e)
            helix = None
            if tl is not None and not a.no_helix and not s.startswith("failed:"):
                try:
                    jobs = lab.sent_jobs(b, tl)
                except Exception as e:  # noqa: BLE001
                    detail.append("  {}: Helix jobs {}".format(label, error_kind(e)))
                    jobs = []
                ids = [j["id"] for j in jobs if not lanes or j["lane"].split()[0] in lanes]
                progress = lab.helix_map(ids, lab.helix_progress, htok)
                if not htok:
                    progress = {k: v if isinstance(v, dict) else v + ", no HELIX_ACCESS_TOKEN"
                                for k, v in progress.items()}
                helix = helix_state(jobs, progress, lanes)
                if helix[0] != "finished":
                    detail += helix_lines(label, jobs, progress, lanes)
            overall, warn = combine(s, helix)
            line.append("{}={}".format(label, overall) + (" (azdo {}; helix {})".format(s, helix[0]) if helix else ""))
            if warn:
                detail.append("  {}: WARNING: {}".format(label, warn))
            if overall.startswith("failed:"):
                failed = True
            elif not overall.startswith("done:"):
                pending = True
        print(" ".join(line), flush=True)
        for d in detail:
            print(d, flush=True)
        if not pending:
            return 1 if failed else 0
        time.sleep(a.interval)


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
