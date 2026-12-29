"""Shared helpers for the wasm-r2r-local-repro scripts (imported, not run).

Python 3.7+, stdlib only, Windows/macOS/Linux: host detection, executable names, the dotnet/runtime
build script for this OS, binary architecture detection (instead of `file`), wasm Code-section
stats (instead of wasm-objdump), and git/patch helpers that never go through a shell.
"""
import glob
import os
import platform
import shutil
import struct
import subprocess
import sys

WINDOWS = os.name == "nt"
EXE = ".exe" if WINDOWS else ""


def host():
    """(os, arch) with os in osx/linux/windows and arch in x64/arm64."""
    system = platform.system()
    m = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(m)
    os_ = {"Darwin": "osx", "Linux": "linux", "Windows": "windows"}.get(system)
    if not arch or not os_:
        sys.exit("unsupported host {}/{}".format(system, platform.machine()))
    return os_, arch


def wasm_jit_lib(os_=None, arch=None):
    """(artifacts/bin/coreclr/<dir>, file name) of the wasm cross-JIT built by `build clr.wasmjit` on this host."""
    if os_ is None:
        os_, arch = host()
    name = "clrjit_universal_wasm_" + arch
    lib = {"osx": "lib{}.dylib", "linux": "lib{}.so", "windows": "{}.dll"}[os_].format(name)
    return "{}.{}.Release".format(os_, arch), lib


def build_script(repo):
    """dotnet/runtime's build entry point for this OS (build.cmd on Windows, build.sh elsewhere)."""
    return os.path.join(str(repo), "build.cmd" if WINDOWS else "build.sh")


def find_exe(directory, name):
    """directory/name(.exe) if it exists."""
    for n in (name + EXE, name):
        p = os.path.join(str(directory), n)
        if os.path.isfile(p):
            return p
    return None


def need(name, hint=""):
    p = shutil.which(name)
    if not p:
        sys.exit("{} not found on PATH{}".format(name, "; " + hint if hint else ""))
    return p


def git(repo, *args, check=True, input=None, text=True):
    kw = {"encoding": "utf-8", "errors": "replace"} if text else {}
    p = subprocess.run([need("git"), "-C", str(repo)] + [str(a) for a in args],
                       capture_output=True, input=input, **kw)
    if check and p.returncode != 0:
        err = p.stderr if text else p.stderr.decode(errors="replace")
        sys.exit("git {} failed: {}".format(args[0], err.strip()))
    return p


# Paths whose changes alter what crossgen2 emits for wasm (JIT, crossgen2/ILCompiler, the JIT-EE interface).
CODEGEN_PATHS = ("src/coreclr/jit", "src/coreclr/tools/aot", "src/coreclr/tools/Common",
                 "src/coreclr/inc/corinfo.h", "src/coreclr/inc/jiteeversionguid.h")


def browser_build(repo):
    """What a dotnet/runtime worktree's artifacts hold for R2R wasm work: {crossgen2, jit, fx, corelib, corerun}
    paths (None when missing)."""
    b = os.path.join(str(repo), "artifacts", "bin")
    clr = os.path.join(b, "coreclr", "browser.wasm.Release")
    cg = os.path.join(b, "crossgen2_inbuild", "wasm", "Release")
    jit = sorted(f for f in (os.listdir(cg) if os.path.isdir(cg) else [])
                 if f.startswith(("libclrjit_universal_wasm_", "clrjit_universal_wasm_"))
                 and f.endswith((".dylib", ".so", ".dll")))
    fx = sorted(d for d in glob.glob(os.path.join(b, "microsoft.netcore.app.runtime.browser-wasm", "Release", "runtimes",
                                              "browser-wasm", "lib", "net*")) if os.path.isdir(d))
    corelib = os.path.join(clr, "IL", "System.Private.CoreLib.dll")
    corerun = os.path.join(clr, "corerun.wasm")
    return {
        "crossgen2": cg if find_exe(cg, "crossgen2") or os.path.isfile(os.path.join(cg, "crossgen2.dll")) else None,
        "jit": os.path.join(cg, jit[0]) if jit else None,
        "fx": fx[-1] if fx else None,
        "corelib": corelib if os.path.isfile(corelib) else None,
        "corerun": corerun if os.path.isfile(corerun) else None,
    }


def built_commit(repo, files):
    """(sha, note) of the commit a local build most likely came from. Local builds don't stamp their commit, and a
    worktree's HEAD often moved after the build (a commit, rebase or checkout), so this takes the HEAD reflog entry
    that was current when the newest of `files` was written. The note says when that differs from HEAD, when the files
    were written under different HEADs, or when the reflog doesn't reach back far enough."""
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    times = [os.path.getmtime(f) for f in files if f and os.path.exists(f)]
    if not times:
        return head, "no artifacts"
    p = git(repo, "log", "-g", "--date=unix", "--format=%H\t%gd", "HEAD", check=False)
    entries = []
    for line in (p.stdout or "").splitlines():
        sha, _, sel = line.partition("\t")
        if sel.startswith("HEAD@{") and sel.endswith("}"):
            try:
                entries.append((int(sel[6:-1]), sha))
            except ValueError:
                pass

    def at(t):
        for ts, sha in entries:  # newest first
            if ts <= t:
                return sha
        return None
    newest, oldest = at(max(times)), at(min(times))
    if newest is None:
        return head, "reflog doesn't reach the build time; assuming HEAD"
    notes = []
    if newest != head:
        notes.append("HEAD moved after the build (now {})".format(head[:10]))
    if oldest and oldest != newest:
        notes.append("artifacts written under different HEADs ({} and {})".format(oldest[:10], newest[:10]))
    return newest, "; ".join(notes)


def apply_paths(repo, sha, paths):
    """Apply sha's changes to `paths` (a cherry-pick limited to them); see revert_paths."""
    revert_paths(repo, sha, paths, reverse=False)


def revert_paths(repo, sha, paths, reverse=True):
    """Reverse-apply sha's changes to `paths` (list), like `git diff-tree -p | git apply -R`.

    The reverse patch goes to the index (--cached) and the touched files are checked out from it, so git's
    own eol conversion writes them (CRLF on Windows clones with core.autocrlf) and files the commit added
    are deleted from the working tree, not just from the index.
    """
    diff = git(repo, "diff-tree", "-p", "--binary", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/",
               sha + "^", sha, "--", *paths, text=False).stdout
    if not diff:
        return
    git(repo, "apply", *(["-R"] if reverse else []), "--cached", input=diff, text=False)
    changed = git(repo, "diff", "--cached", "--name-only", "--diff-filter=AMR", "--", *paths).stdout.split("\n")
    changed = [c for c in changed if c]
    if changed:
        git(repo, "checkout", "--", *changed)
    for d in git(repo, "diff", "--cached", "--name-only", "--diff-filter=D", "--", *paths).stdout.split("\n"):
        f = os.path.join(str(repo), d)
        if d and os.path.isfile(f):
            os.remove(f)


def restore_paths(repo, paths):
    """Put `paths` back to HEAD in the index and working tree, and remove untracked files under them.
    (A single `git checkout HEAD -- paths` aborts entirely if one path doesn't exist at HEAD.)"""
    git(repo, "reset", "-q", "--", *paths, check=False)
    changed = [c for c in git(repo, "diff", "--name-only", "--", *paths, check=False).stdout.split("\n") if c]
    if changed:
        git(repo, "checkout", "--", *changed, check=False)
    git(repo, "clean", "-fdq", "--", *paths, check=False)


def run_logged(cmd, log, cwd=None, env=None):
    """Run cmd with stdout+stderr to `log`; on failure print the log's last 20 lines and exit 1."""
    with open(log, "w", encoding="utf-8", errors="replace") as f:
        rc = subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, stdout=f, stderr=subprocess.STDOUT).returncode
    if rc != 0:
        with open(log, encoding="utf-8", errors="replace") as f:
            sys.stderr.write("".join(f.readlines()[-20:]))
        sys.exit("command failed ({}), see {}".format(rc, log))


# --- binary architecture (replaces `file`) -----------------------------------------------------
_MACHO = {0x01000007: "x86_64", 0x0100000C: "arm64"}
_ELF = {0x3E: "x86_64", 0xB7: "arm64"}
_PE = {0x8664: "x86_64", 0xAA64: "arm64", 0x14C: "x86"}


def binary_archs(path):
    """Set of CPU archs ('x86_64', 'arm64', 'x86') of a Mach-O (thin or fat), ELF or PE executable."""
    path = os.path.realpath(str(path))
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return set()
    if len(head) < 64:
        return set()
    magic_be = struct.unpack(">I", head[:4])[0]
    magic_le = struct.unpack("<I", head[:4])[0]
    if magic_le in (0xFEEDFACF, 0xFEEDFACE):  # thin Mach-O, little-endian
        return {_MACHO.get(struct.unpack("<I", head[4:8])[0], "unknown")}
    if magic_be in (0xCAFEBABE, 0xCAFEBABF):  # fat Mach-O (big-endian header)
        n = struct.unpack(">I", head[4:8])[0]
        step = 20 if magic_be == 0xCAFEBABE else 32
        return {_MACHO.get(struct.unpack(">I", head[8 + i * step:12 + i * step])[0], "unknown")
                for i in range(min(n, 8))}
    if head[:4] == b"\x7fELF":
        return {_ELF.get(struct.unpack("<H", head[18:20])[0], "unknown")}
    if head[:2] == b"MZ":
        off = struct.unpack("<I", head[0x3C:0x40])[0]
        if off + 6 <= len(head) and head[off:off + 4] == b"PE\0\0":
            return {_PE.get(struct.unpack("<H", head[off + 4:off + 6])[0], "unknown")}
    return set()


def needs_rosetta(exe):
    """True on Apple silicon when exe is x86_64-only (run it under `arch -x86_64`)."""
    return host() == ("osx", "arm64") and binary_archs(exe) == {"x86_64"}


# --- wasm Code section (replaces wasm-objdump -h) ----------------------------------------------
def _uleb(b, i):
    result = shift = 0
    while True:
        byte = b[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, i
        shift += 7


def wasm_code_stats(path):
    """(code section bytes, function count) of a wasm module, or None."""
    with open(str(path), "rb") as f:
        b = f.read()
    if b[:4] != b"\0asm":
        return None
    i = 8
    while i < len(b):
        sid = b[i]
        size, j = _uleb(b, i + 1)
        if sid == 10:
            count, _ = _uleb(b, j)
            return size, count
        i = j + size
    return None


# --- optional artifact cache (perf-lab-probe/scripts/perf-cache.py) ----------------------------
# Off unless DOTNET_PERF_CACHE is set (reads) or a script gets --cache-put (writes; implies reads).
CACHE_MISS = 3
_cache_note = []


def cache_active(put=False):
    return bool(os.environ.get("DOTNET_PERF_CACHE")) or put


def _cache(*args):
    """Run perf-cache.py ARGS -> (rc, stdout, stderr), or None (with a one-time note) if it isn't installed."""
    here = os.path.dirname(os.path.abspath(__file__))
    tool = os.environ.get("DOTNET_PERF_CACHE_TOOL") or os.path.join(here, "..", "..", "perf-lab-probe", "scripts", "perf-cache.py")
    if not os.path.isfile(tool):
        if not _cache_note:
            _cache_note.append(1)
            print("note: artifact cache requested but perf-cache.py was not found (perf-lab-probe skill, or "
                  "DOTNET_PERF_CACHE_TOOL); continuing without it", file=sys.stderr)
        return None
    p = subprocess.run([sys.executable, tool] + [str(a) for a in args], capture_output=True, encoding="utf-8", errors="replace")
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def cache_key(kind, *args):
    """perf-cache.py key KIND ARGS, or None."""
    r = _cache("key", kind, *args)
    if r and r[0] != 0:
        sys.exit("perf-cache key: " + r[2])
    return r[1] if r else None


def cache_get(key):
    """Local directory holding KEY's files, or None on a miss (or any cache error, which is reported)."""
    r = _cache("get", key) if key else None
    if not r or r[0] == CACHE_MISS:
        return None
    if r[0] != 0:
        print("cache: " + r[2], file=sys.stderr)
        return None
    print("cache hit: " + key, file=sys.stderr)
    return r[1]


def cache_put(key, paths, meta=()):
    """Store PATHs under KEY; reports and swallows errors (the build already succeeded)."""
    r = _cache("put", key, *paths, *[x for kv in meta for x in ("--meta", kv)]) if key else None
    if r and r[0] != 0:
        print("cache put failed: " + r[2], file=sys.stderr)
    elif r:
        print("cached: " + key, file=sys.stderr)
    return bool(r) and r[0] == 0
