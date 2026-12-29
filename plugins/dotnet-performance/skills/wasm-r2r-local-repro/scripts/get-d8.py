#!/usr/bin/env python3
"""Install a V8 shell (d8) and print its path.

Usage:
  get-d8.py [--flavor rel|dbg] [--os linux64|mac64|mac-arm64|win64] VERSION
  get-d8.py [--flavor rel|dbg] [--os ...] --from-runtime RUNTIME_REPO [REV]

The perf lab pins the version in dotnet/runtime eng/testing/BrowserVersions.props (<linux_V8Version>);
--from-runtime reads it at REV (default HEAD). Builds come from the official V8 zips
(storage.googleapis.com/chromium-v8/official/canary/v8-OS-FLAVOR-VERSION.zip), unpacked under
${D8_CACHE:-~/.cache/v8}/OS-FLAVOR-VERSION/:
  rel (default): release d8. Use it for timing. Release d8 has NO disassembler: --print-wasm-code
                 prints headers only.
  dbg:           debug d8. Use it for machine code (always pass --no-debug-code).
Cross-OS: --os mac64 on Apple silicon gives the lab's x64 code under Rosetta (run it with
`arch -x86_64`; v8-dump-wasm-code.py does that automatically; disassembly only, never timing).
win64 is x64 (it runs under emulation on Windows arm64). The lab is linux-x64 (linux64).
Optional artifact cache (perf-lab-probe's perf-cache.py, key d8/VERSION-OS-FLAVOR): with DOTNET_PERF_CACHE
set, a d8 missing from ${D8_CACHE} is taken from the cache before downloading; --cache-put stores a download.
Python 3.7+, stdlib only.
"""
import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _repro_common as rc  # noqa: E402

URL = "https://storage.googleapis.com/chromium-v8/official/canary/v8-{os}-{flavor}-{version}.zip"
OSES = ("linux64", "mac64", "mac-arm64", "win64")


def host_os():
    h = rc.host()
    m = {("osx", "arm64"): "mac-arm64", ("osx", "x64"): "mac64", ("linux", "x64"): "linux64",
         ("windows", "x64"): "win64", ("windows", "arm64"): "win64"}
    if h not in m:
        sys.exit("no official d8 build for host {}/{}; pass --os explicitly".format(*h))
    return m[h]


def lab_version(repo, rev="HEAD"):
    text = rc.git(repo, "show", rev + ":eng/testing/BrowserVersions.props").stdout
    m = re.search(r"<linux_V8Version>([^<]+)</linux_V8Version>", text)
    if not m:
        sys.exit("no linux_V8Version at " + rev)
    return m.group(1).strip()


def d8_name(os_name):
    return "d8.exe" if os_name == "win64" else "d8"


def extract(zip_path, dest):
    """Unzip keeping Unix permission bits (zipfile drops them)."""
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            path = z.extract(info, dest)
            mode = info.external_attr >> 16
            if mode and not info.is_dir():
                os.chmod(path, stat.S_IMODE(mode) | stat.S_IRUSR)


def unquarantine(d):
    if sys.platform == "darwin" and shutil.which("xattr"):
        subprocess.run(["xattr", "-dr", "com.apple.quarantine", d], capture_output=True)


def install(os_name, flavor, version, cache, cache_put=False):
    d = os.path.join(cache, "{}-{}-{}".format(os_name, flavor, version))
    exe = os.path.join(d, d8_name(os_name))
    key = rc.cache_key("d8", "--version", version, "--os", os_name, "--flavor", flavor) if rc.cache_active(cache_put) else None
    if os.path.isfile(exe):
        if cache_put and key:
            rc.cache_put(key, [d])  # seeds the cache from an existing install (skipped if already cached)
        return exe
    if key:
        hit = rc.cache_get(key)
        if hit and os.path.isfile(os.path.join(hit, d8_name(os_name))):
            shutil.rmtree(d, ignore_errors=True)
            shutil.copytree(hit, d, symlinks=True, ignore=shutil.ignore_patterns(".perf-cache.json"))
            unquarantine(d)
            return exe
    url = URL.format(os=os_name, flavor=flavor, version=version)
    print("downloading " + url, file=sys.stderr)
    os.makedirs(cache, exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".zip", dir=cache)
    os.close(fd)
    try:
        try:
            with urllib.request.urlopen(url, timeout=600) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
        except Exception as e:  # noqa: BLE001
            sys.exit("no official build at {} ({})".format(url, e))
        shutil.rmtree(d, ignore_errors=True)
        extract(tmp, d)
    finally:
        os.remove(tmp)
    if not os.path.isfile(exe):
        sys.exit("no {} in {}".format(d8_name(os_name), d))
    unquarantine(d)
    if cache_put and key:
        rc.cache_put(key, [d], ["source=" + url])
    return exe


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("version", nargs="?", help="V8 version, e.g. 15.7.112 (or --version)")
    ap.add_argument("--version", dest="version_opt", metavar="VERSION", help="the same as the positional version")
    ap.add_argument("--flavor", choices=["rel", "dbg"], default="rel")
    ap.add_argument("--os", choices=OSES)
    ap.add_argument("--from-runtime", nargs="+", metavar=("REPO", "REV"),
                    help="read <linux_V8Version> from REPO at REV (default HEAD)")
    ap.add_argument("--cache-put", action="store_true", help="store a downloaded d8 in the artifact cache")
    a = ap.parse_args()
    if a.version and a.version_opt and a.version != a.version_opt:
        ap.error("two different versions given: {} and --version {}".format(a.version, a.version_opt))
    version = a.version or a.version_opt
    if a.from_runtime:
        if len(a.from_runtime) > 2:
            ap.error("--from-runtime takes REPO [REV]")
        rev = a.from_runtime[1] if len(a.from_runtime) > 1 else "HEAD"
        version = lab_version(a.from_runtime[0], rev)
        print("lab V8 at {}: {}".format(rev, version), file=sys.stderr)
    if not version:
        ap.error("give VERSION or --from-runtime REPO [REV]")
    cache = os.environ.get("D8_CACHE") or os.path.join(os.path.expanduser("~"), ".cache", "v8")
    print(install(a.os or host_os(), a.flavor, version, cache, a.cache_put))
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
