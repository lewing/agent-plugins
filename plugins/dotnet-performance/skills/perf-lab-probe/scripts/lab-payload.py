#!/usr/bin/env python3
"""Download what the perf lab actually ran: a build artifact of dotnet-runtime-perf (pipeline 702), filtered.

The lab's build artifacts (BrowserWasmCoreCLR for the wasm lanes, BuildArtifacts_<os>_<arch>_Release_coreclr
for native) hold the exact runtime and framework the benchmarks ran on. Diffing them for the builds around a
step answers "did the code under test change, and where (runtime vs libraries/JIT)?" without building anything
(#83228: a regression on the r2r lane was InvokeManagedMethod in dotnet.native.wasm; the libraries' R2R code was
unchanged).

Each artifact is one <name>/<name>.tar.gz (~400-1000 MB), served without range support, so this streams it once
and keeps only the members that match --include. Nothing else is written to disk.

Usage:
  lab-payload.py pre=20261123.2 post=20261123.6 --out payload/          # BrowserWasmCoreCLR runtime pack
  lab-payload.py 3143866 --artifact BuildArtifacts_linux_x64_Release_coreclr --include 'libcoreclr\\.so$' --out x/
  lab-payload.py 20261123.2 --list > members.tsv                         # sizes and paths, nothing extracted
Then (wasm): python3 <wasm-binary-analysis>/scripts/payload-diff.py payload/pre payload/post --runtime-top 20
Note: the wasm r2r/r2r_composite lanes don't run the payload's prebuilt native/r2r images (the benchmark app is
published with PublishReadyToRun + PublishTrimmed, recompiling the framework). Use the payload's lib/ IL with
wasm-r2r-local-repro's r2r-compile.py --fx for the lab's library codegen (the default include keeps
native/System.Private.CoreLib.dll, which --fx picks up from the sibling native/ directory).

A build is an AzDO build id or the lab build number (= Kusto BuildName; resolved in pipeline $LAB_PIPELINE_ID,
default 702), optionally LABEL=BUILD (default label: the build number). Old builds' artifacts expire with the
pipeline's retention. Python 3.7+, stdlib only; needs az (logged in, dnceng internal).
"""
import argparse
import os
import re
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lab_common as lab  # noqa: E402

# The browser-wasm runtime pack inside BrowserWasmCoreCLR: runtime, symbols, per-assembly R2R images, IL. CoreLib's
# IL is in native/, not lib/ (r2r-compile.py --fx finds it there).
# data/RuntimeList.xml lists the pack's assets (a "pgodata" asset would mean the publish can consume MIBC;
# wasm-pgo-check.py in perf-autofiler-triage reads it) and lands at data/RuntimeList.xml.
PACK_ROOT = r"microsoft\.netcore\.app\.runtime\.browser-wasm/Release/"
WASM_PACK = PACK_ROOT + r"runtimes/browser-wasm/"
DEFAULT_INCLUDE = {
    "BrowserWasmCoreCLR": r"(" + WASM_PACK + (r"(native/dotnet\.native\.(wasm|js|js\.symbols)|native/r2r/.*\.wasm"
                                              r"|native/System\.Private\.CoreLib\.dll|lib/.*\.dll)")
                          + r"|" + PACK_ROOT + r"data/RuntimeList\.xml)$",
}
DEFAULT_STRIP = {"BrowserWasmCoreCLR": r"^.*?" + PACK_ROOT + r"(runtimes/browser-wasm/)?"}


def parse_build(spec):
    """'pre=20261123.2' -> ('pre', '20261123.2'); '3143866' -> ('3143866', '3143866')."""
    label, eq, build = spec.partition("=")
    return (label, build) if eq else (spec, spec)


def resolve(build):
    """AzDO build id for a build id or a lab build number."""
    if re.fullmatch(r"\d{6,}", build):
        return int(build)
    if not re.fullmatch(r"\d{8}\.\d+", build):
        sys.exit("{!r}: not an AzDO build id or a lab build number like 20261123.2".format(build))
    d = lab.ado_request("{}/_apis/build/builds?definitions={}&buildNumber={}&api-version=7.1".format(
        lab.ADO, lab.PIPELINE_ID, urllib.parse.quote(build)))
    hits = d.get("value") or []
    if not hits:
        sys.exit("no build {} in pipeline {}".format(build, lab.PIPELINE_ID))
    return hits[0]["id"]


def tar_stream(build_id, artifact):
    a = lab.ado_request("{}/_apis/build/builds/{}/artifacts?artifactName={}&api-version=7.1".format(
        lab.ADO, build_id, urllib.parse.quote(artifact)))
    base = a["resource"]["downloadUrl"].split("?")[0]
    url = base + "?format=file&subPath=" + urllib.parse.quote("/{}.tar.gz".format(artifact), safe="")
    for attempt in (0, 1):
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + lab.ado_token(force=attempt == 1)})
        try:
            return urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and attempt == 0:
                continue
            if e.code == 404:
                sys.exit("build {}: artifact {} has no {}.tar.gz (expired, or a different layout)".format(
                    build_id, artifact, artifact))
            raise


def target(name, include, strip):
    """Output-relative path for a tar member, or None to skip it."""
    if not include.search(name):
        return None
    rel = strip.sub("", name, count=1) if strip else name
    rel = rel.lstrip("/")
    if not rel or rel.startswith("..") or "/../" in "/" + rel:
        return None
    return rel


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("builds", nargs="+", help="[LABEL=]BUILD: AzDO build id or lab build number")
    ap.add_argument("--artifact", default="BrowserWasmCoreCLR")
    ap.add_argument("--include", help="regex on member paths to keep (default for BrowserWasmCoreCLR: the runtime "
                                      "pack's runtime, symbols, R2R images and IL)")
    ap.add_argument("--strip", help="regex removed from the front of kept paths (default for BrowserWasmCoreCLR: up "
                                    "to runtimes/browser-wasm/)")
    ap.add_argument("--out", help="output directory; each build goes to OUT/LABEL")
    ap.add_argument("--list", action="store_true", help="print size<TAB>path of every member instead")
    a = ap.parse_args()
    if not a.list and not a.out:
        ap.error("--out is required (or --list)")
    inc_src = a.include or DEFAULT_INCLUDE.get(a.artifact)
    if not a.list and not inc_src:
        ap.error("--include is required for artifact {}".format(a.artifact))
    include = re.compile(inc_src or ".")
    strip_src = a.strip if a.strip is not None else DEFAULT_STRIP.get(a.artifact)
    strip = re.compile(strip_src) if strip_src else None
    for spec in a.builds:
        label, build = parse_build(spec)
        bid = resolve(build)
        n = size = r2r = 0
        with tar_stream(bid, a.artifact) as r, tarfile.open(fileobj=r, mode="r|gz") as t:
            for m in t:
                if not m.isfile():
                    continue
                if a.list:
                    print("{}\t{}".format(m.size, m.name))
                    continue
                rel = target(m.name, include, strip)
                if not rel:
                    continue
                dst = os.path.join(a.out, label, *rel.split("/"))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "wb") as f:
                    f.write(t.extractfile(m).read())
                n, size = n + 1, size + m.size
                r2r += "/r2r/" in "/" + rel and rel.endswith(".wasm")
        if not a.list:
            print("{} (build {}): {} files, {:.1f} MB -> {}".format(label, bid, n, size / 1e6, os.path.join(a.out, label)))
            if r2r:
                print("  note: the wasm R2R lanes don't run native/r2r/*.wasm (publish recompiles the framework); "
                      "use lib/ with r2r-compile.py --fx for library codegen", file=sys.stderr)
            if not n:
                print("  nothing matched --include; run with --list to see the layout", file=sys.stderr)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
