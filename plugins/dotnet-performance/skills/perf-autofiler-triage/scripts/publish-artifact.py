#!/usr/bin/env python3
"""Check a report and publish it as a GitHub pull request or issue artifact (public preview). Run with --dry-run
first: it prints the exact command or REST payload and its size, and publishes nothing.

Pull request artifacts (the PR's Artifacts tab): a Markdown body (plus --attach images/videos) or a rendered HTML
report, tied to a commit (default: the PR's head). Publishing again with the same --name updates your artifact.
  --pr URL uses the gh-pr-artifact CLI extension (`gh extension install github/gh-pr-artifact`):
      gh pr-artifact publish PR-URL --name NAME [--body-file F --attach X ...] [--commit SHA] [report.html]
  --pr URL --via rest uses `PUT /repos/O/R/pulls/N/artifacts/NAME` ({"type": "embedded_html"|"generic", "body",
      "commit_oid"}) through `gh api`; no extension needed, but no --attach (Markdown can still link images).
Issue artifacts (an issue's artifact list; types generic, link, plan, embedded_html):
  --issue URL: POST /repos/O/R/issues/N/artifacts {"type", "name", "body"}, or PATCH .../artifacts/NUMBER when an
      artifact with the same name exists (looked up first; --dry-run skips the lookup).

Checks, before anything is sent (all of them also run with --dry-run):
  - HTML is self-contained: no external <script src>, stylesheets, @import, url(http...), fonts, images or media,
    no iframes/objects/embeds/forms, no fetch/XMLHttpRequest/WebSocket/EventSource/Worker. Plain <a href="https://...">
    links are fine. Issue artifact previews document this sandbox (inline CSS/JS, data:/blob: images, no network,
    forms, frames, workers or media); pull request artifacts are assumed to be at least as strict.
  - Data sensitivity: errors on anything that looks like a credential (GitHub tokens, bearer/basic auth headers,
    Azure SAS signatures, access_token= parameters, private keys); warns on local paths (/Users/..., C:\\Users\\...,
    /home/...) and internal-only hosts (dev.azure.com/dnceng/internal, *.visualstudio.com/internal, helix job APIs).
    Publish only what we'd already post publicly in a comment on that repo. --allow-warnings publishes despite warnings;
    credential errors can't be overridden.

The preview must be enabled per account: profile picture > Feature preview > Pull Request Artifacts > Enable.
Viewers without it may not see the Artifacts tab.

Usage:
  publish-artifact.py --pr https://github.com/dotnet/runtime/pull/123 --name perf-lab-analysis --html r.html --dry-run
  publish-artifact.py --pr URL --name perf-lab-analysis --md r.md --attach r-fig1.png
  publish-artifact.py --issue https://github.com/dotnet/perf-autofiling-issues/issues/83858 --name "Lab analysis" \\
      --html r.html --dry-run
  publish-artifact.py --check r.html                       # checks only
Python 3.7+, stdlib only; needs gh (authenticated) to publish.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

API_VERSION = "2026-03-10"
NAME_RE = re.compile(r"^[^\W_](?:[\w .\-]*[^\W_])?$", re.UNICODE)
SIZE_WARN = 5 * 1024 * 1024

EXTERNAL = [
    (r"<script\b[^>]*\bsrc\s*=", "external <script src>"),
    (r"<link\b[^>]*\brel\s*=\s*[\"']?(?:stylesheet|preload|prefetch|icon|modulepreload)", "<link> to an external resource"),
    (r"@import\b", "CSS @import"),
    (r"url\(\s*[\"']?(?:https?:)?//", "CSS url() to the network"),
    (r"<(?:img|video|audio|source|track|image|use|input)\b[^>]*\b(?:src|srcset|href|poster|xlink:href)\s*=\s*[\"']?"
     r"(?:https?:)?//", "media loaded from the network"),
    (r"<(?:iframe|frame|object|embed|applet|portal)\b", "nested frame or plugin element"),
    (r"<form\b", "form"),
    (r"<base\b", "<base> element"),
    (r"<meta\b[^>]*http-equiv\s*=\s*[\"']?refresh", "meta refresh"),
    (r"\b(?:fetch|XMLHttpRequest|WebSocket|EventSource|importScripts|sendBeacon)\s*\(|new\s+(?:Shared)?Worker\b|"
     r"navigator\.serviceWorker", "network or worker API in script"),
    (r"\bimport\s*\(\s*[\"']|<script\b[^>]*type\s*=\s*[\"']?module", "module import"),
]
SECRETS = [
    (r"\bgh[pousr]_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}", "GitHub token"),
    (r"\bAuthorization\s*:\s*(?:Bearer|Basic|token)\s+[A-Za-z0-9._~+/=-]{12,}", "Authorization header"),
    (r"\bBearer\s+eyJ[A-Za-z0-9._-]{20,}", "bearer JWT"),
    (r"[?&]sig=[A-Za-z0-9%/+=]{20,}", "Azure SAS signature"),
    (r"[?&]access_token=(?!\{)[A-Za-z0-9._%-]{12,}", "access_token parameter"),
    (r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", "private key"),
    (r"\bAccountKey=[A-Za-z0-9+/=]{20,}", "storage account key"),
]
SENSITIVE = [
    (r"(?<![\w/])(?:/Users/[^/\s\"'<>]+|/home/[^/\s\"'<>]+|[A-Za-z]:\\\\?Users\\\\?[^\\\s\"'<>]+)", "local path"),
    (r"dev\.azure\.com/dnceng/internal|dnceng\.visualstudio\.com/internal|/_git/internal|"
     r"devdiv\.visualstudio\.com", "internal Azure DevOps link"),
    (r"helix\.dot\.net/api/[^\s\"'<>]*jobs/", "Helix job API link (internal jobs need auth)"),
    (r"\.blob\.core\.windows\.net/[^\s\"'<>]*\?", "signed blob URL"),
]


def scan(text, is_html):
    """(errors, warnings): lists of (what, excerpt)."""
    errors, warnings = [], []

    def hits(rules, out):
        for rx, what in rules:
            for m in re.finditer(rx, text, re.I):
                s = text[max(0, m.start() - 30):m.end() + 30].replace("\n", " ")
                out.append((what, s))
                break
    hits(SECRETS, errors)
    if is_html:
        hits(EXTERNAL, errors)
    hits(SENSITIVE, warnings)
    return errors, warnings


def redact(s):
    s = re.sub(r"(gh[pousr]_|github_pat_)[A-Za-z0-9_]+", r"\1***", s)
    s = re.sub(r"(sig=|access_token=|AccountKey=|Bearer |Basic |token )[^\s&\"'<>]+", r"\1***", s, flags=re.I)
    return s


def parse_url(url, kind):
    m = re.match(r"^https://([^/]+)/([^/]+)/([^/]+)/(pull|issues)/(\d+)(?:[/?#].*)?$", url or "")
    if not m or (kind == "pr" and m.group(4) != "pull") or (kind == "issue" and m.group(4) != "issues"):
        sys.exit("--{} wants a {} URL like https://github.com/OWNER/REPO/{}/N, got {!r}".format(
            kind, "pull request" if kind == "pr" else "issue", "pull" if kind == "pr" else "issues", url))
    return {"host": m.group(1), "owner": m.group(2), "repo": m.group(3), "number": int(m.group(5))}


def gh():
    p = shutil.which("gh")
    if not p:
        sys.exit("gh not found: install GitHub CLI and `gh auth login`")
    return p


def has_extension():
    p = subprocess.run([gh(), "extension", "list"], capture_output=True, encoding="utf-8", errors="replace")
    return p.returncode == 0 and re.search(r"\bpr-artifact\b|gh-pr-artifact", p.stdout or "") is not None


def head_sha(url):
    p = subprocess.run([gh(), "pr", "view", url, "--json", "headRefOid", "-q", ".headRefOid"], capture_output=True,
                       encoding="utf-8", errors="replace")
    if p.returncode != 0 or not re.match(r"^[0-9a-f]{40}$", p.stdout.strip()):
        sys.exit("couldn't read the PR's head commit: " + (p.stderr or p.stdout).strip()[:300])
    return p.stdout.strip()


def api_args(host):
    return ["--hostname", host] if host != "github.com" else []


def show(cmd, payload=None):
    print("command: " + " ".join(_q(c) for c in cmd))
    if payload is not None:
        body = payload.get("body", "")
        meta = {k: v for k, v in payload.items() if k != "body"}
        print("payload: {} + body ({:,} bytes, {} type)".format(json.dumps(meta), len(body.encode("utf-8")),
                                                               payload.get("type", "generic")))


def _q(s):
    return s if re.match(r"^[\w@%+=:,./-]+$", s) else "'" + s.replace("'", "'\"'\"'") + "'"


def run_api(host, method, path, payload):
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(payload, f)
        tmp = f.name
    try:
        cmd = [gh(), "api"] + api_args(host) + ["-X", method, "-H", "X-GitHub-Api-Version: " + API_VERSION,
                                               "-H", "Accept: application/vnd.github+json", path, "--input", tmp]
        p = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace")
    finally:
        os.remove(tmp)
    if p.returncode != 0:
        sys.exit("{} {} failed: {}".format(method, path, (p.stderr or p.stdout).strip()[:600]))
    return json.loads(p.stdout or "{}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    tgt = ap.add_mutually_exclusive_group(required=True)
    tgt.add_argument("--pr", help="pull request URL")
    tgt.add_argument("--issue", help="issue URL")
    tgt.add_argument("--check", metavar="FILE", help="only run the checks on FILE (.html or .md)")
    ap.add_argument("--name", help="artifact name (same name = update)")
    body = ap.add_mutually_exclusive_group()
    body.add_argument("--html", help="self-contained HTML report (embedded_html)")
    body.add_argument("--md", help="Markdown report")
    ap.add_argument("--attach", action="append", default=[], help="file the Markdown references (PR, extension only)")
    ap.add_argument("--commit", help="full commit SHA for a PR artifact (default: the PR's head)")
    ap.add_argument("--via", choices=("auto", "extension", "rest"), default="auto",
                    help="PR route: gh pr-artifact (default when installed) or the REST API")
    ap.add_argument("--issue-type", choices=("generic", "plan", "embedded_html"),
                    help="issue artifact type (default: embedded_html for --html, generic for --md)")
    ap.add_argument("--dry-run", action="store_true", help="print what would be sent; publish nothing")
    ap.add_argument("--allow-warnings", action="store_true", help="publish despite data-sensitivity warnings")
    a = ap.parse_args(argv)

    path = a.check or a.html or a.md
    if not path:
        ap.error("give --html or --md")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    is_html = path.lower().endswith((".html", ".htm")) if a.check else bool(a.html)
    errors, warnings = scan(text, is_html)
    attach = []
    for p in a.attach:
        if not os.path.isfile(p):
            errors.append(("missing attachment", p))
        else:
            attach.append(p)
            if os.path.basename(p) not in text:
                warnings.append(("attachment not referenced in the Markdown", os.path.basename(p)))
    size = len(text.encode("utf-8"))
    print("{}: {:,} bytes, {}".format(os.path.basename(path), size, "HTML" if is_html else "Markdown"))
    for what, s in errors:
        print("ERROR: {}: ...{}...".format(what, redact(s)), file=sys.stderr)
    for what, s in warnings:
        print("WARNING: {}: ...{}...".format(what, redact(s)), file=sys.stderr)
    if size > SIZE_WARN:
        print("WARNING: {:.1f} MB; the artifact size limit isn't documented. Trim the per-test table (--md-rows, "
              "fewer --all-tests) if publishing fails.".format(size / 1048576), file=sys.stderr)
    if a.check:
        print("checks: {} error(s), {} warning(s)".format(len(errors), len(warnings)))
        return 1 if errors else 0
    if errors:
        sys.exit("not publishing: {} error(s) above".format(len(errors)))
    if warnings and not (a.allow_warnings or a.dry_run):
        sys.exit("not publishing: {} warning(s) above; fix them or pass --allow-warnings if the content is public"
                 .format(len(warnings)))
    if not a.name or not NAME_RE.match(a.name) or len(a.name) > 231 or a.name.isdigit():
        ap.error("--name: letters, numbers, spaces, '.', '-', '_'; must start and end with a letter or number; not "
                 "all digits; at most 231 characters")

    if a.pr:
        t = parse_url(a.pr, "pr")
        ext = bool(shutil.which("gh")) and has_extension()
        via = a.via if a.via != "auto" else ("extension" if ext else "rest")
        if a.via == "auto" and not ext:
            print("note: gh-pr-artifact isn't installed (gh extension install github/gh-pr-artifact); using the "
                  "REST API", file=sys.stderr)
        if via == "extension" and not ext:
            msg = "gh-pr-artifact isn't installed: gh extension install github/gh-pr-artifact (or --via rest)"
            if not a.dry_run:
                sys.exit(msg)
            print("note: " + msg, file=sys.stderr)
        if attach and via == "rest":
            sys.exit("--attach needs the gh-pr-artifact extension (the REST API takes a body only)")
        commit = a.commit or ("<PR head commit>" if a.dry_run else head_sha(a.pr))
        if via == "extension":
            cmd = ["gh" if a.dry_run else gh(), "pr-artifact", "publish", a.pr, "--name", a.name, "--commit", commit]
            if a.md:
                cmd += ["--body-file", a.md]
                for p in attach:
                    cmd += ["--attach", p]
            else:
                cmd.append(a.html)
            show(cmd)
            if a.dry_run:
                print("dry run: nothing published")
                return 0
            p = subprocess.run(cmd)
            return p.returncode
        payload = {"type": "embedded_html" if a.html else "generic", "body": text, "commit_oid": commit}
        api = "repos/{}/{}/pulls/{}/artifacts/{}".format(t["owner"], t["repo"], t["number"], _urlquote(a.name))
        show(["gh", "api"] + api_args(t["host"]) + ["-X", "PUT", api, "--input", "<payload>"], payload)
        if a.dry_run:
            print("dry run: nothing published")
            return 0
        r = run_api(t["host"], "PUT", api, payload)
        print("published PR artifact #{} {!r} ({})".format(r.get("number"), r.get("name"), r.get("type")))
        return 0

    t = parse_url(a.issue, "issue")
    if attach:
        sys.exit("--attach is for pull request artifacts; an issue artifact is one body")
    typ = a.issue_type or ("embedded_html" if a.html else "generic")
    if typ == "embedded_html" and not a.html:
        sys.exit("--issue-type embedded_html needs --html")
    base = "repos/{}/{}/issues/{}/artifacts".format(t["owner"], t["repo"], t["number"])
    existing = None
    if not a.dry_run:
        p = subprocess.run([gh(), "api"] + api_args(t["host"]) + ["-H", "X-GitHub-Api-Version: " + API_VERSION,
                                                                   base + "?per_page=100"],
                           capture_output=True, encoding="utf-8", errors="replace")
        if p.returncode == 0:
            for x in json.loads(p.stdout or "[]"):
                if x.get("name") == a.name:
                    existing = x.get("number")
    if existing:
        payload = {"name": a.name, "body": text}
        method, api = "PATCH", "{}/{}".format(base, existing)
    else:
        payload = {"type": typ, "name": a.name, "body": text}
        method, api = "POST", base
    show(["gh", "api"] + api_args(t["host"]) + ["-X", method, api, "--input", "<payload>"], payload)
    if a.dry_run:
        print("dry run: nothing published (a real run first looks for an artifact named {!r} and updates it)"
              .format(a.name))
        return 0
    r = run_api(t["host"], method, api, payload)
    print("{} issue artifact #{} {!r}".format("updated" if existing else "created", r.get("number"), r.get("name")))
    return 0


def _urlquote(s):
    import urllib.parse
    return urllib.parse.quote(s, safe="")


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
