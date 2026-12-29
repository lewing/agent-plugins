"""Shared helpers for the lab-probe-*.py scripts (imported, not run). Internal dnceng access required.

Python 3.7+, stdlib only, Windows/macOS/Linux. The Azure DevOps token comes from `az account
get-access-token` and never appears in argv or output: git gets it through GIT_CONFIG_* environment
variables, HTTP requests through a header.
"""
import collections
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

ADO_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"  # Azure DevOps first-party app id (az login required)
ADO = "https://dev.azure.com/dnceng/internal"
RUNTIME_GIT = ADO + "/_git/dotnet-runtime"
PERF_GIT = ADO + "/_git/dotnet-performance"
PIPELINE_ID = os.environ.get("LAB_PIPELINE_ID", "702")  # dotnet-runtime-perf


def _user():
    return os.environ.get("USER") or os.environ.get("USERNAME") or "probe"


# <user>/viper-NAME is what the probe investigations have used all along (Viper is the lab machine pool)
PROBE_PREFIX = os.environ.get("PROBE_PREFIX") or _user() + "/viper"


def tool(name):
    """Full path of an executable (finds az.cmd / git.exe on Windows via PATHEXT), or exit."""
    p = shutil.which(name)
    if not p:
        sys.exit("{} not found on PATH".format(name))
    return p


def clean_env(extra=None):
    """Environment without GH_TOKEN/GITHUB_TOKEN (they override git/gh credentials)."""
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    if extra:
        env.update(extra)
    return env


_token = None
_token_at = 0.0
TOKEN_MAX_AGE = 30 * 60  # az tokens live ~60-90 min; a long wait outlived one and every poll said "unknown"


def ado_token(force=False):
    """AzDO bearer token from az, refreshed when older than 30 min or when force=True (after a 401/403)."""
    global _token, _token_at
    if force or _token is None or time.time() - _token_at > TOKEN_MAX_AGE:
        p = subprocess.run([tool("az"), "account", "get-access-token", "--resource", ADO_RESOURCE,
                            "--query", "accessToken", "-o", "tsv"], capture_output=True, encoding="utf-8", errors="replace")
        if p.returncode != 0 or not p.stdout.strip():
            if _token is not None and not force:
                return _token  # keep the old one; the request will tell
            sys.exit("az account get-access-token failed: run 'az login' (dnceng internal access needed)")
        _token, _token_at = p.stdout.strip(), time.time()
    return _token


def git(*args, cwd=None, check=True, capture=True, auth=False):
    """Run git. auth=True supplies the AzDO bearer header through the environment, not argv."""
    extra = None
    if auth:
        extra = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraheader",
                 "GIT_CONFIG_VALUE_0": "AUTHORIZATION: bearer " + ado_token()}
    cmd = [tool("git")] + (["-C", str(cwd)] if cwd else []) + [str(a) for a in args]
    p = subprocess.run(cmd, env=clean_env(extra), capture_output=capture, encoding="utf-8", errors="replace")
    if check and p.returncode != 0:
        msg = (p.stderr or "").strip() if capture else ""
        sys.exit("git {} failed ({}){}".format(args[0], p.returncode, ": " + msg if msg else ""))
    return p


def ado_request(url, method="GET", body=None, as_json=True):
    """AzDO REST call; on 401/403 (an expired token mid-wait) it gets a fresh token and retries once."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    for attempt in (0, 1):
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": "Bearer " + ado_token(force=attempt == 1),
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                text = r.read().decode("utf-8", errors="replace")
            return json.loads(text) if as_json else text
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and attempt == 0:
                continue
            raise


# --- Helix jobs of a pipeline 702 build -------------------------------------------------------------------

HELIX_API = os.environ.get("HELIX_API", "https://helix.dot.net/api")
HELIX_TIMEOUT = float(os.environ.get("HELIX_TIMEOUT", "20"))  # seconds; an outage otherwise hangs each call
GUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
SENT_RE = re.compile(r"Sent Helix Job; see work items at https://helix\.dot\.net/api/jobs/(" + GUID + r")/workitems")
QUEUE_RE = re.compile(r"Sending Job to (\S+?)\.\.\.")
# lane -> regex on the AzDO job / Helix job name ("Performance micro wasm_coreclr wasm coreclr_r2r_v8 linux  x64 ...")
LANES = collections.OrderedDict([
    ("coreclr-runtimeasync", r"(?i)\bmicro coreclr JIT RuntimeAsync\b"),
    ("coreclr", r"(?i)\bmicro coreclr JIT (linux|windows|osx|macos)\b"),  # plain JIT lane, no experiment
    ("r2r_interpreter", r"(?i)\bmicro coreclr_r2r_interpreter\b"),
    ("r2r_composite", r"wasm_coreclr .*\bcoreclr_r2r_composite_v8\b"),
    ("r2r", r"wasm_coreclr .*\bcoreclr_r2r_v8\b"),
    ("interp", r"wasm_coreclr .*\bcoreclr_v8\b"),
    ("mono", r"^(?!.*wasm_coreclr).*\bwasm\b"),
])


def lane_of(name):
    """'r2r linux x64' etc. for an AzDO/Helix job name, or the name itself if no lane matches."""
    for lane, rx in LANES.items():
        if re.search(rx, name):
            words = [w for w in ("linux", "windows", "osx", "x64", "x86", "arm64") if re.search(r"\b" + w + r"\b", name, re.I)]
            return " ".join([lane] + words)
    return name


def parse_send_log(text):
    """(helix job id, queue) from a "Send job to Helix" task log, or (None, None) before it has sent."""
    m = SENT_RE.search(text or "")
    q = QUEUE_RE.search(text or "")
    return (m.group(1) if m else None), (q.group(1) if q else None)


_send_cache = {}


def sent_jobs(build, timeline, micro_only=True):
    """[{lane, name, id, queue}] for the build's "Send job to Helix" tasks that have finished sending. The lane
    comes from the parent AzDO job's name; logs are fetched once per build/log."""
    recs = (timeline or {}).get("records") or []
    by_id = {r.get("id"): r for r in recs}
    out = []
    for r in recs:
        if r.get("type") != "Task" or not (r.get("name") or "").startswith("Send job to Helix") or not r.get("log"):
            continue
        if r.get("state") != "completed" or r.get("result") not in ("succeeded", "succeededWithIssues"):
            continue
        parent = by_id.get(r.get("parentId")) or {}
        name = parent.get("name") or ""
        if micro_only and " micro " not in name:
            continue
        key = (str(build), r["log"]["id"])
        if key not in _send_cache:
            _send_cache[key] = parse_send_log(ado_request("{}/_apis/build/builds/{}/logs/{}?api-version=7.1".format(
                ADO, build, r["log"]["id"]), as_json=False))
        jid, queue = _send_cache[key]
        if jid:
            out.append({"lane": lane_of(name), "name": name, "id": jid, "queue": queue})
    return out


def helix_token():
    """HELIX_ACCESS_TOKEN, else (macOS) the hlx token in the login Keychain; never printed. None: anonymous."""
    tok = os.environ.get("HELIX_ACCESS_TOKEN")
    if tok:
        return tok.strip()
    sec = shutil.which("security") if sys.platform == "darwin" else None
    if sec:
        p = subprocess.run([sec, "find-internet-password", "-s", "helix.dot.net", "-a", "helix-api-token", "-w"],
                           capture_output=True, encoding="utf-8", errors="replace")
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip()
    return None


def helix_workitems(job_id, tok=None):
    """Raw work items of a Helix job (internal jobs need a token): [{Name, State, ExitCode, ...}]."""
    req = urllib.request.Request("{}/jobs/{}/workitems?api-version=2019-06-17".format(HELIX_API, job_id),
                                 headers={"Authorization": "token " + tok} if tok else {})
    with urllib.request.urlopen(req, timeout=HELIX_TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def helix_unreachable(e):
    """True when a Helix call failed because Helix or the network is down (timeout, connection error, 5xx), as
    opposed to an answer (401/403 token, 404 unknown or expired job)."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500
    return isinstance(e, (urllib.error.URLError, OSError))


def helix_error_text(e):
    if helix_unreachable(e):
        why = getattr(e, "code", None) or getattr(e, "reason", None) or type(e).__name__
        return "Helix unreachable (outage?): {}".format(why)
    code = getattr(e, "code", None)
    if code in (401, 403):
        return "HTTP {} (Helix token missing or expired?)".format(code)
    if code == 404:
        return "HTTP 404 (job unknown or expired)"
    return "unknown ({})".format(code or type(e).__name__)


def helix_map(job_ids, fn, tok=None):
    """{job_id: fn(job_id, tok) or an error text}. After the first unreachable error the remaining jobs are skipped,
    so an outage costs one HELIX_TIMEOUT per poll instead of one per job."""
    out, down = {}, None
    for jid in job_ids:
        if down:
            out[jid] = down
            continue
        try:
            out[jid] = fn(jid, tok)
        except Exception as e:  # noqa: BLE001
            out[jid] = helix_error_text(e)
            if helix_unreachable(e):
                down = out[jid] + " (skipped)"
    return out


def helix_progress(job_id, tok=None):
    """{'waiting', 'running', 'finished', 'failed'} work item counts of a Helix job."""
    return summarize_workitems(helix_workitems(job_id, tok))


def workitem_states(items):
    """[{name, state, exit_code}] without the SAS URLs the API returns (never print those)."""
    return [{"name": w.get("Name"), "state": w.get("State"), "exit_code": w.get("ExitCode")} for w in items or []]


def summarize_workitems(items):
    c = {"waiting": 0, "running": 0, "finished": 0, "failed": 0}
    for w in items or []:
        st = (w.get("State") or "").lower()
        if st == "finished":
            c["finished"] += 1
            if w.get("ExitCode") not in (0, None):
                c["failed"] += 1
        elif st == "running":
            c["running"] += 1
        else:
            c["waiting"] += 1  # Waiting / Unscheduled
    return c


def progress_text(c):
    parts = ["{} {}".format(c[k], k) for k in ("running", "waiting", "finished") if c.get(k)]
    return " / ".join(parts or ["no work items"]) + (" ({} failed)".format(c["failed"]) if c.get("failed") else "")
