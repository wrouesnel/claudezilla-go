#!/usr/bin/env python3
"""Build, verify and publish a claudezilla-go release. Standard library only.

    release.py build --signed-xpi FILE [--ref REF] [--out DIR]
    release.py verify ASSET_DIR [--ref REF]
    release.py publish VERSION [--out DIR] [--remote NAME] [--final]
    release.py go-version ASSET_DIR

build   Exports REF (default HEAD) with `git archive`, cross-compiles the two
        binaries for each platform from that copy alone, and writes to
        DIR/<version>/assets (default dist/release):
          claudezilla-go-<ver>-<os>-<arch>.tar.gz   Linux and macOS: the source
              tree with prebuilt bin/, the signed XPI and a RELEASE file. The
              installers in it use the prebuilt binaries, so Go isn't needed.
          claudezilla-go-<ver>-windows-amd64.zip     binaries only (no installer)
          claudezilla-go-<ver>.xpi                   the Mozilla-signed add-on
          SHA256SUMS
        and the release notes (from CHANGELOG.md) to DIR/<version>/notes.md.
        The signed XPI must contain exactly REF's extension/ (Mozilla adds only
        META-INF/), so the add-on in a release always matches its tag.

verify  Checks ASSET_DIR (a downloaded release) against SHA256SUMS, then
        rebuilds it from REF with the release's own signed XPI and compares
        every archive member by name, mode and content. Needs the Go version
        recorded in the release (`go-version` prints it).

publish Tags the commit the release was built from as v<version>, pushes the
        tag to REMOTE (default github) and creates the GitHub release with gh,
        as a draft unless --final is given.

Archives are deterministic: sorted members, the commit's timestamp, fixed
modes and owners, and Go builds with -trimpath -buildvcs=false.
"""
import argparse, gzip, hashlib, io, json, os, pathlib, re, shutil, subprocess, sys, tarfile, tempfile, zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
NAME = "claudezilla-go"
UNIX_PLATFORMS = ["linux/amd64", "linux/arm64", "darwin/amd64", "darwin/arm64"]
WINDOWS_PLATFORMS = ["windows/amd64"]
BINARIES = ["claudezilla-host", "claudezilla-mcp"]
XPI_SKIP = {".DS_Store", "CLAUDE.md"}  # as scripts/build-xpi.py
WINDOWS_DOCS = ["README.md", "LICENSE", "CHANGELOG.md", "HARDENING.md", "SECURITY.md"]
# Environment that changes Go's output; cleared so every build sees the defaults.
GO_ENV_CLEAR = ["GOFLAGS", "GOAMD64", "GOARM64", "GOEXPERIMENT", "GOTOOLCHAIN", "GOWORK", "CGO_CFLAGS", "CGO_LDFLAGS"]


def die(msg):
    sys.exit(f"release.py: {msg}")


def git(*args, raw=False):
    out = subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True).stdout
    return out if raw else out.decode().strip()


def go_version():
    return subprocess.run(["go", "env", "GOVERSION"], check=True, capture_output=True, text=True).stdout.strip()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Source:
    """REF exported to a temporary directory with git archive."""

    def __init__(self, ref):
        self.commit = git("rev-parse", "--verify", f"{ref}^{{commit}}")
        self.mtime = int(git("show", "-s", "--format=%ct", self.commit))
        self.tmp = tempfile.TemporaryDirectory(prefix="claudezilla-release-")
        self.dir = pathlib.Path(self.tmp.name) / "src"
        with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", self.commit, raw=True))) as t:
            t.extractall(self.dir, filter="tar")
        manifest = json.loads((self.dir / "extension/manifest.json").read_text())
        self.version = manifest["version"]
        self.ext_id = manifest["browser_specific_settings"]["gecko"]["id"]
        # Tracked files, with git's executable bit: the archive's tree is the package.
        self.files = sorted(p.relative_to(self.dir).as_posix() for p in self.dir.rglob("*") if p.is_file())

    def build(self, goos, goarch):
        out = pathlib.Path(self.tmp.name) / f"bin-{goos}-{goarch}"
        env = {k: v for k, v in os.environ.items() if k not in GO_ENV_CLEAR}
        env.update(CGO_ENABLED="0", GOOS=goos, GOARCH=goarch, GOTOOLCHAIN="local")
        subprocess.run(["go", "build", "-trimpath", "-buildvcs=false", "-ldflags", "-s -w", "-o", str(out) + "/", "./cmd/..."],
                       cwd=self.dir, env=env, check=True)
        ext = ".exe" if goos == "windows" else ""
        return {b: (out / (b + ext)).read_bytes() for b in BINARIES}


def check_signed_xpi(src: Source, data: bytes):
    """The signed XPI must be REF's extension/ plus Mozilla's META-INF/."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = {n for n in z.namelist() if not n.endswith("/")}
        if not any(n.startswith("META-INF/") for n in names):
            die("the XPI isn't signed (no META-INF/)")
        packaged = {n: z.read(n) for n in names if not n.startswith("META-INF/")}
    ext = src.dir / "extension"
    expected = {p.relative_to(ext).as_posix(): p.read_bytes() for p in ext.rglob("*")
                if p.is_file() and p.name not in XPI_SKIP and not p.name.endswith((".swp", ".swo"))}
    if set(packaged) != set(expected):
        die(f"XPI files differ from extension/ at {src.commit[:12]}: "
            f"only in XPI {sorted(set(packaged) - set(expected))}, only in source {sorted(set(expected) - set(packaged))}")
    for n, body in expected.items():
        same = json.loads(packaged[n]) == json.loads(body) if n == "manifest.json" else packaged[n] == body
        if not same:
            die(f"XPI file {n} differs from extension/{n} at {src.commit[:12]}")


def release_info(src: Source, platform: str) -> bytes:
    return (f"name={NAME}\nversion={src.version}\ncommit={src.commit}\nplatform={platform}\n"
            f"go={go_version()}\nbuild=CGO_ENABLED=0 go build -trimpath -buildvcs=false -ldflags '-s -w'\n").encode()


def tar_gz(entries, mtime) -> bytes:
    """entries: [(path, mode, data)], files only; directories are added for each path."""
    buf = io.BytesIO()
    dirs = sorted({str(pathlib.PurePosixPath(p).parents[i]) for p, _, _ in entries
                   for i in range(len(pathlib.PurePosixPath(p).parents) - 1)})
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0, filename="", compresslevel=9) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as t:
            def add(path, mode, data=None):
                info = tarfile.TarInfo(path)
                info.mtime, info.mode, info.uid, info.gid, info.uname, info.gname = mtime, mode, 0, 0, "", ""
                if data is None:
                    info.type = tarfile.DIRTYPE
                    t.addfile(info)
                else:
                    info.size = len(data)
                    t.addfile(info, io.BytesIO(data))
            for d in dirs:
                add(d + "/", 0o755)
            for path, mode, data in sorted(entries):
                add(path, mode, data)
    return buf.getvalue()


def zip_bytes(entries, mtime) -> bytes:
    import time
    when = time.gmtime(max(mtime, 315532800))[:6]  # zip can't go before 1980
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for path, mode, data in sorted(entries):
            info = zipfile.ZipInfo(path, date_time=when)
            info.external_attr = mode << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)
    return buf.getvalue()


def changelog_notes(text: str, version: str) -> str:
    m = re.search(rf"^## v{re.escape(version)}\b.*?\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not m:
        die(f"CHANGELOG.md has no '## v{version}' section")
    return m.group(1).strip() + "\n"


def build_assets(src: Source, xpi: bytes) -> dict:
    check_signed_xpi(src, xpi)
    assets = {f"{NAME}-{src.version}.xpi": xpi}
    tree = []
    for rel in src.files:
        p = src.dir / rel
        tree.append((rel, 0o755 if os.access(p, os.X_OK) else 0o644, p.read_bytes()))
    for platform in UNIX_PLATFORMS:
        goos, goarch = platform.split("/")
        base = f"{NAME}-{src.version}-{goos}-{goarch}"
        print(f"  {platform}", file=sys.stderr)
        bins = src.build(goos, goarch)
        entries = [(f"{base}/{rel}", mode, data) for rel, mode, data in tree]
        entries += [(f"{base}/bin/{b}", 0o755, data) for b, data in bins.items()]
        entries += [(f"{base}/{NAME}-{src.version}.xpi", 0o644, xpi),
                    (f"{base}/RELEASE", 0o644, release_info(src, platform))]
        assets[base + ".tar.gz"] = tar_gz(entries, src.mtime)
    for platform in WINDOWS_PLATFORMS:
        goos, goarch = platform.split("/")
        base = f"{NAME}-{src.version}-{goos}-{goarch}"
        print(f"  {platform}", file=sys.stderr)
        bins = src.build(goos, goarch)
        entries = [(f"{base}/bin/{b}.exe", 0o755, data) for b, data in bins.items()]
        entries += [(f"{base}/{d}", 0o644, (src.dir / d).read_bytes()) for d in WINDOWS_DOCS]
        entries += [(f"{base}/RELEASE", 0o644, release_info(src, platform))]
        assets[base + ".zip"] = zip_bytes(entries, src.mtime)
    assets["SHA256SUMS"] = "".join(f"{sha256(d)}  {n}\n" for n, d in sorted(assets.items())).encode()
    return assets


def members(name: str, data: bytes) -> dict:
    """Archive contents as {path: (mode, sha256)}, for comparing rebuilds."""
    out = {}
    if name.endswith(".tar.gz"):
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            for m in t.getmembers():
                body = t.extractfile(m).read() if m.isfile() else b""
                out[m.name] = (m.type, m.mode, m.mtime, m.uid, m.gid, sha256(body))
    elif name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for i in z.infolist():
                out[i.filename] = (i.external_attr >> 16, i.date_time, sha256(z.read(i)))
    return out


def cmd_build(a):
    xpi = pathlib.Path(a.signed_xpi).read_bytes()
    src = Source(a.ref)
    print(f"Building {NAME} {src.version} from {src.commit[:12]} with {go_version()}", file=sys.stderr)
    if src.commit == git("rev-parse", "HEAD") and git("status", "--porcelain", "--untracked-files=no"):
        print("note: the working tree has uncommitted changes; the release is built from the commit only", file=sys.stderr)
    assets = build_assets(src, xpi)
    out = pathlib.Path(a.out).resolve() / src.version
    if out.exists():
        shutil.rmtree(out)
    (out / "assets").mkdir(parents=True)
    for n, d in assets.items():
        (out / "assets" / n).write_bytes(d)
    (out / "notes.md").write_text(changelog_notes((src.dir / "CHANGELOG.md").read_text(), src.version))
    (out / "build.json").write_text(json.dumps({"version": src.version, "commit": src.commit, "go": go_version()}, indent=2) + "\n")
    sys.stdout.write((out / "assets" / "SHA256SUMS").read_text())
    print(out)


def read_sums(d: pathlib.Path) -> dict:
    sums = {}
    for line in (d / "SHA256SUMS").read_text().splitlines():
        h, n = line.split(None, 1)
        sums[n.lstrip("*")] = h
    return sums


def cmd_verify(a):
    d = pathlib.Path(a.assets)
    sums = read_sums(d)
    for n, h in sums.items():
        if sha256((d / n).read_bytes()) != h:
            die(f"{n} doesn't match SHA256SUMS")
    print(f"SHA256SUMS: {len(sums)} files match", file=sys.stderr)
    xpis = [n for n in sums if n.endswith(".xpi")]
    if len(xpis) != 1:
        die(f"expected one XPI in SHA256SUMS, found {xpis}")
    src = Source(a.ref)
    want = recorded_go(d)
    if go_version() != want:
        die(f"the release was built with {want}, but this is {go_version()}")
    print(f"Rebuilding {src.version} from {src.commit[:12]} with {want}", file=sys.stderr)
    rebuilt = build_assets(src, (d / xpis[0]).read_bytes())
    if set(rebuilt) - {"SHA256SUMS"} != set(sums):
        die(f"asset names differ: release {sorted(sums)}, rebuild {sorted(set(rebuilt) - {'SHA256SUMS'})}")
    bad = []
    for n, data in sorted(rebuilt.items()):
        if n == "SHA256SUMS" or n.endswith(".xpi"):
            continue
        theirs, ours = members(n, (d / n).read_bytes()), members(n, data)
        if theirs != ours:
            diff = sorted(k for k in set(theirs) | set(ours) if theirs.get(k) != ours.get(k))
            bad.append(f"{n}: {len(diff)} members differ, e.g. {diff[:5]}")
        else:
            same = "byte-identical" if sha256(data) == sums[n] else "same contents"
            print(f"  ok {n} ({same})", file=sys.stderr)
    if bad:
        die("rebuild doesn't match the release:\n  " + "\n  ".join(bad))
    print(f"Release {src.version} matches commit {src.commit}")


def recorded_go(d: pathlib.Path) -> str:
    tars = sorted(d.glob(f"{NAME}-*-linux-amd64.tar.gz"))
    if not tars:
        die(f"no linux-amd64 tarball in {d}")
    with tarfile.open(tars[0]) as t:
        member = next((m for m in t.getmembers() if m.name.endswith("/RELEASE")), None)
        if member is None:
            die(f"{tars[0].name} has no RELEASE file")
        info = dict(line.split("=", 1) for line in t.extractfile(member).read().decode().splitlines() if "=" in line)
    return info["go"]


def cmd_go_version(a):
    print(recorded_go(pathlib.Path(a.assets)).removeprefix("go"))


def cmd_publish(a):
    out = pathlib.Path(a.out).resolve() / a.version
    info = json.loads((out / "build.json").read_text())
    tag, commit = f"v{a.version}", info["commit"]
    existing = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"],
                              capture_output=True, text=True).stdout.strip()
    if existing and existing != commit:
        die(f"tag {tag} already points at {existing[:12]}, not {commit[:12]}")
    if not existing:
        git("tag", "-a", tag, commit, "-m", f"{NAME} {a.version}")
    url = git("remote", "get-url", a.remote)
    m = re.match(r"(?:https://github\.com/|git@github\.com:)([^/]+/[^/]+?)(?:\.git)?$", url)
    if not m:
        die(f"remote {a.remote} ({url}) isn't a GitHub repository")
    subprocess.run(["git", "-C", str(ROOT), "push", a.remote, f"refs/tags/{tag}"], check=True)
    assets = sorted(str(p) for p in (out / "assets").iterdir())
    cmd = ["gh", "release", "create", tag, "--repo", m.group(1), "--verify-tag", "--title", f"{NAME} {a.version}",
           "--notes-file", str(out / "notes.md"), *assets]
    if not a.final:
        cmd.insert(4, "--draft")
    subprocess.run(cmd, check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--signed-xpi", required=True)
    b.add_argument("--ref", default="HEAD")
    b.add_argument("--out", default=str(ROOT / "dist/release"))
    v = sub.add_parser("verify")
    v.add_argument("assets")
    v.add_argument("--ref", default="HEAD")
    p = sub.add_parser("publish")
    p.add_argument("version")
    p.add_argument("--out", default=str(ROOT / "dist/release"))
    p.add_argument("--remote", default="github")
    p.add_argument("--final", action="store_true")
    g = sub.add_parser("go-version")
    g.add_argument("assets")
    a = ap.parse_args()
    {"build": cmd_build, "verify": cmd_verify, "publish": cmd_publish, "go-version": cmd_go_version}[a.cmd](a)


if __name__ == "__main__":
    main()
