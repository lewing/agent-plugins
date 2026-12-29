#!/usr/bin/env python3
"""Cache for perf-investigation artifacts: BDN reports, built binaries, d8 shells, lab payloads.

Prototype. Usage and backends: perf-lab-probe SKILL.md §6.

Usage:
  perf-cache.py get KEY [--dest DIR]     print the local directory holding the entry (exit 3 on a miss)
  perf-cache.py put KEY PATH... [--meta K=V]... [--force] [--keep]
  perf-cache.py has KEY                   exit 0 if the backend has KEY, 3 if not
  perf-cache.py ls [PREFIX]               list keys
  perf-cache.py keep KEY                  azblob: exempt an artifact from the 90-day cleanup
  perf-cache.py key KIND ...              print a key: bdn, bdn-job, wasmjit, runtime-snapshot, d8, labpayload, kusto

A key is KIND/ID[/...] ("wasmjit:SHA-HOST-base" is accepted for KIND/TAG). Segments are
[A-Za-z0-9._-], at most 128 characters each. An entry is a set of files: a file PATH is stored by its
name, a directory PATH contributes its contents. Entries are immutable: put skips a key that already
exists unless --force.

Backend: --backend SPEC, else DOTNET_PERF_CACHE, else local.
  local[:DIR]                  plain directories under DIR (default DOTNET_PERF_CACHE_DIR or ~/.cache/dotnet-perf)
  azblob:ACCOUNT[/CONTAINER]   Azure Blob through `az storage blob ... --auth-mode login` (Entra only; storage
                               keys, SAS and connection strings in the environment are removed before calling az).
                               Without CONTAINER the kind picks it: bdn, bdn-job -> bdn-reports;
                               kusto -> kusto-cache; anything else -> artifacts (under cache/ or keep/).
  oras:REGISTRY/NAMESPACE      OCI artifacts through `oras` (optional; uses your oras/docker login).
                               KIND[/...] becomes the repository, the last segment the tag.
Remote entries are one archive per key (tar.zst when `zstd` is on PATH, else tar.gz; override with
DOTNET_PERF_CACHE_COMPRESS=zstd|gzip). A remote get unpacks into the local directory, which then serves
later gets without a download. Python 3.7+, stdlib only, Windows/macOS/Linux. Never prints credentials.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

MISS = 3
MANIFEST = ".perf-cache.json"
SEG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
KIND = re.compile(r"^[a-z0-9][a-z0-9-]*$")
BDN_KINDS = ("bdn", "bdn-job")
CONTAINERS = {"bdn": "bdn-reports", "bdn-job": "bdn-reports", "kusto": "kusto-cache"}
DEFAULT_CONTAINER = "artifacts"
SECRET_ENV = ("AZURE_STORAGE_KEY", "AZURE_STORAGE_CONNECTION_STRING", "AZURE_STORAGE_SAS_TOKEN")


class CacheError(Exception):
    pass


# --- keys ----------------------------------------------------------------------------------------
def normalize_key(key):
    """KIND/ID[/...] with every segment validated; KIND:TAG is accepted as KIND/TAG."""
    head, sep, tail = key.partition(":")
    if sep and "/" not in head:
        key = head + "/" + tail
    segs = key.strip("/").split("/")
    if len(segs) < 2:
        raise CacheError("key {!r} needs KIND/ID".format(key))
    if not KIND.match(segs[0]):
        raise CacheError("key kind {!r} must be lowercase [a-z0-9-]".format(segs[0]))
    for s in segs[1:]:
        if not SEG.match(s) or s in (".", ".."):
            raise CacheError("key segment {!r} must match [A-Za-z0-9._-] (max 128, no leading . or -)".format(s))
    return "/".join(segs)


def slug(text, limit=100):
    """Lowercase [a-z0-9._-] form of a free-form label (a lane); long labels keep a hash suffix."""
    s = re.sub(r"[^a-z0-9._-]+", "-", text.strip().lower()).strip("-.")
    if not s:
        raise CacheError("empty label {!r}".format(text))
    if len(s) > limit:
        s = s[:limit - 13].rstrip("-.") + "-" + hashlib.sha256(s.encode("utf-8")).hexdigest()[:12]
    return s


def _hexsha(sha, what="sha"):
    s = sha.strip().lower()
    if not re.match(r"^[0-9a-f]{7,40}$", s):
        raise CacheError("{} {!r} is not a hex commit id".format(what, sha))
    return s


def bdn_key(lane, build, workitem):
    """BDN reports + console logs of one lab work item (partition): bdn/LANE/BUILD/WORKITEM."""
    return normalize_key("bdn/{}/{}/{}".format(slug(lane), build, workitem))


def bdn_job_key(job):
    """Index from a Helix job id to its bdn/LANE/BUILD prefix (a file named `ref`)."""
    return normalize_key("bdn-job/" + job.strip().lower())


def wasmjit_key(sha, host, reverts=()):
    """Wasm cross-JIT built at SHA on HOST (e.g. osx-arm64), with the src/coreclr/jit changes of REVERTS undone."""
    sha = _hexsha(sha)
    variant = "base" if not reverts else "-".join("no" + _hexsha(r, "revert")[:10] for r in reverts)
    tag = "{}-{}-{}".format(sha, slug(host), variant)
    if len(tag) > 128:
        tag = "{}-{}-rv{}".format(sha, slug(host), hashlib.sha256(",".join(reverts).encode("utf-8")).hexdigest()[:12])
    return normalize_key("wasmjit/" + tag)


def runtime_snapshot_key(sha, host, rid="browser-wasm"):
    """snapshot-browser-build.py output for SHA (crossgen2_inbuild is a HOST binary, so the host is part of the key)."""
    return normalize_key("runtime-snapshot/{}-{}-{}".format(_hexsha(sha), slug(rid), slug(host)))


def d8_key(version, os_name, flavor):
    return normalize_key("d8/{}-{}-{}".format(version, os_name, flavor))


def labpayload_key(build, lane):
    """A lab build's runtime pack as the lab ran it (lab-payload.py), e.g. labpayload/20261113.5-browserwasmcoreclr."""
    return normalize_key("labpayload/{}-{}".format(build, slug(lane)))


def kusto_key(issue, name):
    """A Kusto pull too big for the investigation record, e.g. kusto/83228/series-wasm."""
    return normalize_key("kusto/{}/{}".format(issue, slug(name)))


# --- helpers -------------------------------------------------------------------------------------
def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def walk_files(root):
    """Relative '/'-separated paths of the files (and symlinks) under root, sorted."""
    out = []
    for d, dirs, files in os.walk(root):
        dirs.sort()
        for n in files + [x for x in dirs if os.path.islink(os.path.join(d, x))]:
            rel = os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/")
            if rel != MANIFEST:
                out.append(rel)
    return sorted(out)


def copy_contents(src, dest):
    """Copy src's contents into dest (merging; Python 3.7 copytree has no dirs_exist_ok), minus the manifest."""
    os.makedirs(dest, exist_ok=True)
    for rel in walk_files(src):
        s, t = os.path.join(src, *rel.split("/")), os.path.join(dest, *rel.split("/"))
        os.makedirs(os.path.dirname(t), exist_ok=True)
        if os.path.islink(s):
            if os.path.lexists(t):
                os.remove(t)
            os.symlink(os.readlink(s), t)
        else:
            shutil.copy2(s, t)


def stage(paths, dest):
    """Copy PATHs into dest: files by name, directories by their contents."""
    for p in paths:
        if os.path.isdir(p):
            copy_contents(p, dest)
        elif os.path.isfile(p):
            t = os.path.join(dest, os.path.basename(p))
            if os.path.exists(t):
                raise CacheError("two inputs named {}".format(os.path.basename(p)))
            shutil.copy2(p, t)
        else:
            raise CacheError("no such file or directory: " + p)


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tool(name, hint):
    p = shutil.which(name)
    if not p:
        raise CacheError("{} not found on PATH; {}".format(name, hint))
    return p


def default_root():
    return os.environ.get("DOTNET_PERF_CACHE_DIR") or os.path.join(os.path.expanduser("~"), ".cache", "dotnet-perf")


# --- archives (remote entries) -------------------------------------------------------------------
def compressor():
    want = (os.environ.get("DOTNET_PERF_CACHE_COMPRESS") or "auto").lower()
    if want not in ("auto", "zstd", "gzip"):
        raise CacheError("DOTNET_PERF_CACHE_COMPRESS must be zstd, gzip or auto")
    if want == "gzip" or (want == "auto" and not shutil.which("zstd")):
        return "gzip"
    tool("zstd", "install zstd or set DOTNET_PERF_CACHE_COMPRESS=gzip")
    return "zstd"


def _tarinfo_filter(ti):
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    return ti


def pack(src, workdir, key):
    """One archive of the entry directory src (manifest included); returns its path."""
    kind = key.split("/", 1)[0]
    how = compressor()
    if how == "gzip":
        out = os.path.join(workdir, "entry.tar.gz")
        with tarfile.open(out, "w:gz", compresslevel=9 if kind in BDN_KINDS else 6) as t:
            for rel in [MANIFEST] + walk_files(src):
                t.add(os.path.join(src, *rel.split("/")), arcname=rel, recursive=False, filter=_tarinfo_filter)
        return out
    tar = os.path.join(workdir, "entry.tar")
    with tarfile.open(tar, "w") as t:
        for rel in [MANIFEST] + walk_files(src):
            t.add(os.path.join(src, *rel.split("/")), arcname=rel, recursive=False, filter=_tarinfo_filter)
    level = os.environ.get("DOTNET_PERF_CACHE_ZSTD_LEVEL") or ("19" if kind in BDN_KINDS else "3")
    p = subprocess.run([tool("zstd", ""), "-q", "-f", "-T0", "-" + level, tar, "-o", tar + ".zst"],
                       capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise CacheError("zstd failed: " + (p.stderr or p.stdout).strip()[:300])
    os.remove(tar)
    return tar + ".zst"


def _inside(root, path):
    root = os.path.abspath(root)
    path = os.path.abspath(path)
    return path == root or path.startswith(root + os.sep)


def unpack(archive, dest):
    """Extract an entry archive into dest, refusing absolute paths, .. and links that leave dest."""
    if archive.endswith(".zst"):
        tar = archive[:-4]
        p = subprocess.run([tool("zstd", "this entry is zstd-compressed; install zstd"), "-q", "-d", "-f", archive,
                            "-o", tar], capture_output=True, encoding="utf-8", errors="replace")
        if p.returncode != 0:
            raise CacheError("zstd -d failed: " + (p.stderr or p.stdout).strip()[:300])
        archive, mode = tar, "r:"
    else:
        mode = "r:gz"
    os.makedirs(dest, exist_ok=True)
    with tarfile.open(archive, mode) as t:
        members = t.getmembers()
        for m in members:
            target = os.path.join(dest, m.name)
            if os.path.isabs(m.name) or ".." in m.name.replace("\\", "/").split("/") or not _inside(dest, target):
                raise CacheError("unsafe path in archive: " + m.name)
            if m.issym() and not _inside(dest, os.path.join(os.path.dirname(target), m.linkname)):
                raise CacheError("symlink leaves the entry: {} -> {}".format(m.name, m.linkname))
            if m.islnk() or m.isdev() or m.isfifo():
                raise CacheError("unsupported member type in archive: " + m.name)
        kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}  # 3.12+: avoid the default-filter warning
        t.extractall(dest, members, **kw)


# --- backends ------------------------------------------------------------------------------------
class Local:
    """Entries are plain directories: ROOT/KIND/ID/... with a .perf-cache.json manifest."""

    def __init__(self, root=None):
        self.root = os.path.abspath(os.path.expanduser(root or default_root()))

    def path(self, key):
        return os.path.join(self.root, *key.split("/"))

    def has(self, key):
        return os.path.isfile(os.path.join(self.path(key), MANIFEST))

    def get(self, key):
        return self.path(key) if self.has(key) else None

    def install(self, key, staged):
        """Move a staged entry directory into place (atomic rename; replaces an existing entry)."""
        final = self.path(key)
        os.makedirs(os.path.dirname(final), exist_ok=True)
        old = None
        if os.path.exists(final):
            old = final + ".old-" + uuid.uuid4().hex[:8]
            os.replace(final, old)
        os.replace(staged, final)
        if old:
            shutil.rmtree(old, ignore_errors=True)
        return final

    def tmpdir(self):
        d = os.path.join(self.root, ".tmp", uuid.uuid4().hex)
        os.makedirs(d)
        return d

    def put(self, key, paths, meta):
        tmp = self.tmpdir()
        try:
            entry = os.path.join(tmp, "entry")
            os.makedirs(entry)
            stage(paths, entry)
            files = {rel: {"size": os.path.getsize(os.path.join(entry, *rel.split("/"))),
                           "sha256": sha256_file(os.path.join(entry, *rel.split("/")))}
                     for rel in walk_files(entry) if not os.path.islink(os.path.join(entry, *rel.split("/")))}
            if not files:
                raise CacheError("nothing to store for " + key)
            with open(os.path.join(entry, MANIFEST), "w", encoding="utf-8") as f:
                json.dump({"version": 1, "key": key, "created": utcnow(), "meta": meta, "files": files}, f,
                          indent=1, sort_keys=True)
            return self.install(key, entry)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def ls(self, prefix):
        out = []
        for d, dirs, files in os.walk(self.root):
            if os.path.relpath(d, self.root).split(os.sep)[0] == ".tmp":
                dirs[:] = []
                continue
            if MANIFEST in files:
                key = os.path.relpath(d, self.root).replace(os.sep, "/")
                if key.startswith(prefix):
                    out.append(key)
                dirs[:] = []
        return sorted(out)


class Remote:
    """Shared get/put for backends that store one archive per key, read through the local directory."""

    def __init__(self):
        self.local = Local()

    def get(self, key):
        hit = self.local.get(key)
        if hit:
            return hit
        tmp = self.local.tmpdir()
        try:
            archive = self.fetch(key, tmp)
            if not archive:
                return None
            entry = os.path.join(tmp, "entry")
            unpack(archive, entry)
            if not os.path.isfile(os.path.join(entry, MANIFEST)):
                raise CacheError("{}: archive has no {}".format(key, MANIFEST))
            return self.local.install(key, entry)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def put(self, key, paths, meta, force=False, keep=False):
        entry = self.local.put(key, paths, meta)
        tmp = self.local.tmpdir()
        try:
            archive = pack(entry, tmp, key)
            self.push(key, archive, sha256_file(archive), force, keep)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return entry


def _run(cmd, cwd=None, env=None):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, encoding="utf-8", errors="replace")


class AzBlob(Remote):
    """Azure Blob via the az CLI with Entra auth. Blob names: KEY.tar.zst|gz (artifacts: cache/KEY... or keep/KEY...)."""

    def __init__(self, account, container=None):
        Remote.__init__(self)
        self.account, self.container = account, container

    def where(self, key):
        c = self.container or CONTAINERS.get(key.split("/", 1)[0], DEFAULT_CONTAINER)
        prefixes = ("keep/", "cache/") if c == DEFAULT_CONTAINER else ("",)  # artifacts: keep/ wins over cache/
        return c, prefixes

    def az(self, *args):
        env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
        p = _run([tool("az", "install the Azure CLI and run `az login`"), "storage", "blob"] + list(args) +
                 ["--auth-mode", "login", "--account-name", self.account, "--only-show-errors"], env=env)
        if p.returncode != 0:
            raise CacheError("az storage blob {} failed: {}".format(args[0], (p.stderr or p.stdout).strip()[:400]))
        return p.stdout

    def list_names(self, container, prefix):
        out = self.az("list", "--container-name", container, "--prefix", prefix, "--num-results", "*",
                      "--query", "[].name", "-o", "tsv")
        return [l.strip() for l in out.splitlines() if l.strip()]

    def find(self, key):
        c, prefixes = self.where(key)
        for pre in prefixes:
            names = set(self.list_names(c, pre + key + ".tar."))
            for ext in (".tar.zst", ".tar.gz"):
                if pre + key + ext in names:
                    return c, pre + key + ext
        return None

    def has(self, key):
        return self.find(key) is not None

    def fetch(self, key, tmp):
        hit = self.find(key)
        if not hit:
            return None
        c, name = hit
        dest = os.path.join(tmp, os.path.basename(name))
        self.az("download", "--container-name", c, "--name", name, "--file", dest)
        return dest

    def push(self, key, archive, digest, force, keep):
        c, prefixes = self.where(key)
        name = (prefixes[0] if keep else prefixes[-1]) + key + (".tar.zst" if archive.endswith(".zst") else ".tar.gz")
        self.az("upload", "--container-name", c, "--name", name, "--file", archive, "--overwrite", "true" if force else "false",
                "--metadata", "sha256=" + digest, "perfcache=1")

    def keep(self, key):
        c, prefixes = self.where(key)
        if prefixes == ("",):
            raise CacheError("keep applies to the artifacts container; {} lives in {}".format(key, c))
        hit = self.find(key)
        if not hit:
            raise CacheError("not cached: " + key)
        if hit[1].startswith("keep/"):
            return hit[1]
        tmp = self.local.tmpdir()
        try:
            archive = self.fetch(key, tmp)
            self.push(key, archive, sha256_file(archive), False, True)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return "keep/" + hit[1][len("cache/"):]

    def ls(self, prefix):
        if self.container:
            targets = [self.container]
        elif "/" in prefix or prefix in CONTAINERS or prefix in ("wasmjit", "runtime-snapshot", "d8", "labpayload"):
            targets = [self.where(prefix.split("/", 1)[0] + "/x")[0]]
        else:
            targets = sorted(set(CONTAINERS.values()) | {DEFAULT_CONTAINER})
        keys = set()
        for c in targets:
            for pre in (("keep/", "cache/") if c == DEFAULT_CONTAINER else ("",)):
                for n in self.list_names(c, pre + prefix):
                    n = n[len(pre):]
                    for ext in (".tar.zst", ".tar.gz"):
                        if n.endswith(ext):
                            keys.add(n[:-len(ext)])
        return sorted(keys)


class Oras(Remote):
    """OCI artifacts via oras: KIND[/...] -> REGISTRY/NAMESPACE/KIND[/...] repository, last key segment -> tag."""

    MEDIA = "application/vnd.dotnet.perf-cache.entry.v1"

    def __init__(self, base):
        Remote.__init__(self)
        self.base = base.rstrip("/")

    def oras(self, *args, cwd=None, check=True):
        exe = shutil.which("oras")
        if not exe:
            raise CacheError("oras not found on PATH: the oras backend is optional. Install it from "
                             "https://oras.land/docs/installation, or use DOTNET_PERF_CACHE=local or azblob:ACCOUNT")
        p = _run([exe] + list(args), cwd=cwd)
        if check and p.returncode != 0:
            raise CacheError("oras {} failed: {}".format(args[0], (p.stderr or p.stdout).strip()[:400]))
        return p

    def ref(self, key):
        segs = key.split("/")
        repo = "/".join(segs[:-1])
        if repo != repo.lower():
            raise CacheError("oras repositories must be lowercase: {}".format(repo))
        return "{}/{}:{}".format(self.base, repo, segs[-1])

    def has(self, key):
        return self.oras("manifest", "fetch", "--descriptor", self.ref(key), check=False).returncode == 0

    def fetch(self, key, tmp):
        if not self.has(key):
            return None
        out = os.path.join(tmp, "pull")
        self.oras("pull", self.ref(key), "-o", out)
        for ext in (".tar.zst", ".tar.gz"):
            if os.path.isfile(os.path.join(out, "entry" + ext)):
                return os.path.join(out, "entry" + ext)
        raise CacheError("{}: pulled artifact has no entry.tar.zst/.tar.gz".format(key))

    def push(self, key, archive, digest, force, keep):
        if not force and self.has(key):
            raise CacheError("already exists remotely: " + key)
        name = os.path.basename(archive)
        self.oras("push", self.ref(key), "{}:{}+{}".format(name, self.MEDIA, "zstd" if name.endswith(".zst") else "gzip"),
                  "--artifact-type", self.MEDIA, "--annotation", "org.dotnet.perf-cache.key=" + key,
                  "--annotation", "org.dotnet.perf-cache.sha256=" + digest, cwd=os.path.dirname(archive))

    def keep(self, key):
        raise CacheError("keep is an azblob concept; retention on a registry is the registry's policy")

    def ls(self, prefix):
        repo, _, tag_prefix = prefix.rpartition("/")
        if not repo:
            raise CacheError("oras ls needs KIND/ (registries such as GHCR don't list repositories)")
        p = self.oras("repo", "tags", "{}/{}".format(self.base, repo), check=False)
        if p.returncode != 0:
            return []
        return sorted("{}/{}".format(repo, t.strip()) for t in p.stdout.splitlines() if t.strip().startswith(tag_prefix))


def backend(spec=None):
    spec = spec or os.environ.get("DOTNET_PERF_CACHE") or "local"
    name, _, arg = spec.partition(":")
    if name == "local":
        return Local(arg or None)
    if name == "azblob":
        account, _, container = arg.partition("/")
        if not account:
            raise CacheError("azblob needs azblob:ACCOUNT[/CONTAINER]")
        return AzBlob(account, container or None)
    if name == "oras":
        if not arg:
            raise CacheError("oras needs oras:REGISTRY/NAMESPACE")
        return Oras(arg)
    raise CacheError("unknown backend {!r}: use local[:DIR], azblob:ACCOUNT[/CONTAINER] or oras:REGISTRY/NAMESPACE".format(name))


# --- CLI -----------------------------------------------------------------------------------------
def cmd_key(a):
    k = a.kind
    if k == "bdn":
        return bdn_key(a.lane, a.build, a.workitem)
    if k == "bdn-job":
        return bdn_job_key(a.job)
    if k == "wasmjit":
        return wasmjit_key(a.sha, a.host, a.revert or ())
    if k == "runtime-snapshot":
        return runtime_snapshot_key(a.sha, a.host, a.rid)
    if k == "d8":
        return d8_key(a.version, a.os, a.flavor)
    if k == "labpayload":
        return labpayload_key(a.build, a.lane)
    return kusto_key(a.issue, a.name)


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backend", help="local[:DIR] | azblob:ACCOUNT[/CONTAINER] | oras:REGISTRY/NAMESPACE (default $DOTNET_PERF_CACHE or local)")
    sub = ap.add_subparsers(dest="cmd")
    g = sub.add_parser("get", help="materialize KEY locally and print its directory")
    g.add_argument("key")
    g.add_argument("--dest", help="also copy the entry's files into DIR")
    p = sub.add_parser("put", help="store PATHs under KEY")
    p.add_argument("key")
    p.add_argument("paths", nargs="+")
    p.add_argument("--meta", action="append", default=[], metavar="K=V")
    p.add_argument("--force", action="store_true", help="replace an existing entry")
    p.add_argument("--keep", action="store_true", help="azblob artifacts: store under keep/ (no 90-day cleanup)")
    h = sub.add_parser("has", help="exit 0 if KEY exists, 3 if not")
    h.add_argument("key")
    l = sub.add_parser("ls", help="list keys under PREFIX")
    l.add_argument("prefix", nargs="?", default="")
    kp = sub.add_parser("keep", help="azblob: copy an artifact to keep/")
    kp.add_argument("key")
    k = sub.add_parser("key", help="print a key")
    ks = k.add_subparsers(dest="kind")
    x = ks.add_parser("bdn"); x.add_argument("--lane", required=True); x.add_argument("--build", required=True); x.add_argument("--workitem", required=True)
    x = ks.add_parser("bdn-job"); x.add_argument("--job", required=True)
    x = ks.add_parser("wasmjit"); x.add_argument("--sha", required=True); x.add_argument("--host", required=True); x.add_argument("--revert", action="append")
    x = ks.add_parser("runtime-snapshot"); x.add_argument("--sha", required=True); x.add_argument("--host", required=True); x.add_argument("--rid", default="browser-wasm")
    x = ks.add_parser("d8"); x.add_argument("--version", required=True); x.add_argument("--os", required=True); x.add_argument("--flavor", default="rel")
    x = ks.add_parser("labpayload"); x.add_argument("--build", required=True); x.add_argument("--lane", required=True)
    x = ks.add_parser("kusto"); x.add_argument("--issue", required=True); x.add_argument("--name", required=True)
    return ap


def main(argv=None):
    ap = parser()
    a = ap.parse_args(argv)
    if not a.cmd or (a.cmd == "key" and not a.kind):
        ap.print_help()
        return 1
    try:
        if a.cmd == "key":
            print(cmd_key(a))
            return 0
        be = backend(a.backend)
        if a.cmd == "ls":
            prefix = a.prefix.replace(":", "/", 1) if ":" in a.prefix.split("/", 1)[0] else a.prefix
            for key in be.ls(prefix):
                print(key)
            return 0
        key = normalize_key(a.key)
        if a.cmd == "has":
            return 0 if be.has(key) else MISS
        if a.cmd == "get":
            d = be.get(key)
            if not d:
                print("not cached: " + key, file=sys.stderr)
                return MISS
            if a.dest:
                copy_contents(d, a.dest)
                d = os.path.abspath(a.dest)
            print(d)
            return 0
        if a.cmd == "put":
            meta = {}
            for kv in a.meta:
                k, sep, v = kv.partition("=")
                if not sep:
                    raise CacheError("--meta takes K=V")
                meta[k] = v
            if not a.force and be.has(key):
                print("already cached: " + key, file=sys.stderr)
                return 0
            if isinstance(be, Local):
                d = be.put(key, a.paths, meta)
            else:
                d = be.put(key, a.paths, meta, a.force, a.keep)
            print(d)
            return 0
        if a.cmd == "keep":
            if not isinstance(be, AzBlob):
                raise CacheError("keep needs the azblob backend")
            print(be.keep(key))
            return 0
    except CacheError as e:
        print("perf-cache: " + str(e), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # Windows pipes default to the ANSI code page
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
