#!/usr/bin/env python3
"""Where each upstream component comes from, how its signature is checked,
and how new versions are found.

  upstream.py check [--cooldown-days N] [--only COMPONENT]
      JSON list of proposed pin changes: the newest release of each component
      that is at least N days old (default: COOLDOWN_DAYS below), by the date
      in the upstream's own download listing.
  upstream.py fetch TOOL DIR [--musl VERSION]
      Downloads the sources TOOL is built from into DIR, checks every file's
      OpenPGP signature against the key pinned in keys/ (gpgv) and writes
      DIR/SOURCES.txt (file, sha256, signing key file).
  upstream.py validate
      Fails when a value in pins.env doesn't have its expected shape.
  upstream.py verify-change BASE_PINS
      Fails when pins.env, compared to BASE_PINS, moves a component back or
      to a release younger than the cooldown (CI, for pull requests).
  upstream.py version TOOL | inputs TOOL | components TOOL | pins TOOL

Only the Python standard library and gpg/gpgv; runs on the CI runner, not in
the build container (which gets the checked sources and no network to them).
"""

import argparse
import datetime as dt
import hashlib
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COOLDOWN_DAYS = 3
UA = {"User-Agent": "zdev-static-tools-upstream-check"}

# What each tool is built from, in build order; the build group is the script
# that builds it (git and curl share one build, their libraries are the same).
TOOLS = {
    "bash": {"group": "bash", "components": ["bash"], "version": "{BASH_VERSION}.{BASH_PATCHLEVEL}"},
    "git": {"group": "net", "components": ["zlib", "gmp", "nettle", "libtasn1", "gnutls", "curl", "git"],
            "version": "{GIT_VERSION}"},
    "curl": {"group": "net", "components": ["zlib", "gmp", "nettle", "libtasn1", "gnutls", "curl"],
             "version": "{CURL_VERSION}"},
    # Not built: the build image's musl loader, libstdc++ and libgcc_s,
    # copied as Alpine ships them (scripts/build-runtime.sh).
    "musl-runtime": {"group": "runtime", "components": [], "version": "{ALPINE_RELEASE}"},
    # pi's own Linux builds are glibc only: both variants from one source
    # archive, compiled with Bun in Node (scripts/build-pi.sh).
    "pi": {"group": "pi", "components": ["bun", "pi"], "version": "{PI_VERSION}", "image": "PI_BUILD_IMAGE"},
}

VERSION_RE = re.compile(r"^[0-9]+(\.[0-9]+)*$")
PIN_SHAPES = {
    "ALPINE_IMAGE": re.compile(r"^alpine:[0-9.]+@sha256:[0-9a-f]{64}$"),
    "TEST_IMAGE": re.compile(r"^debian:[a-z]+-slim@sha256:[0-9a-f]{64}$"),
    "PI_BUILD_IMAGE": re.compile(r"^node:[0-9.]+-[a-z]+-slim@sha256:[0-9a-f]{64}$"),
    "BASH_PATCHLEVEL": re.compile(r"^[0-9]{1,3}$"),
    "PI_SOURCE_SHA256": re.compile(r"^[0-9a-f]{64}$"),
}
IMAGES = ("ALPINE_IMAGE", "TEST_IMAGE", "PI_BUILD_IMAGE")
EXTRA_PINS = ("PI_SOURCE_SHA256",)  # set together with a component's version


def read_pins():
    pins = {}
    with open(os.path.join(ROOT, "pins.env")) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                k, _, v = line.partition("=")
                pins[k] = v
    return pins


def vtuple(v):
    return tuple(int(x) for x in v.split("."))


def get(url, attempts=4):
    """GET with retries: runners and mirrors have short network hiccups."""
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except (OSError, urllib.error.URLError) as e:
            if i == attempts - 1:
                raise SystemExit(f"{url}: {e}")
            print(f"{url}: {e}, retrying", file=sys.stderr)
            time.sleep(5 * (i + 1))


MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}


def listing(url, pattern):
    """{version: datetime} for the links in a download listing that match
    pattern (one group: the version), dated by the first date after the link
    on its line (Apache, nginx and gnupg.org's listings all have one)."""
    found = {}
    for line in get(url).decode("utf-8", "replace").splitlines():
        for m in re.finditer(r'href="(?:[^"]*/)?' + pattern + r'"', line):
            rest = line[m.end():]
            d = re.search(r"(\d{4})-(\d{2})-(\d{2})(?:&nbsp;| )(\d{2}):(\d{2})", rest)
            if d:
                y, mo, da, h, mi = map(int, d.groups())
            else:
                d = re.search(r"(\d{2})-([A-Z][a-z]{2})-(\d{4}) (\d{2}):(\d{2})", rest)
                if not d:
                    continue
                da, mo, y, h, mi = int(d[1]), MONTHS[d[2]], int(d[3]), int(d[4]), int(d[5])
            found[m.group(1)] = dt.datetime(y, mo, da, h, mi, tzinfo=dt.timezone.utc)
    if not found:
        raise SystemExit(f"{url}: no release matching {pattern!r} (did the listing change?)")
    return found


def curl_releases(url, pattern):
    found = {}
    for line in get("https://curl.se/docs/releases.csv").decode().splitlines():
        f = line.split(";")
        if len(f) > 3 and VERSION_RE.match(f[1]):
            found[f[1]] = dt.datetime.fromisoformat(f[3]).replace(tzinfo=dt.timezone.utc)
    return found


def gnutls_releases(url, pattern):
    """Every 3.x series has a directory of its own; a new series shows up
    as a new version too (and, being new, needs a review)."""
    series = sorted(re.findall(r'href="v(\d+\.\d+)"', get(url).decode()), key=vtuple)
    found = {}
    for s in series[-2:]:
        found.update(listing(f"{url}v{s}/", pattern))
    return found


def github_releases(repo, tag_pattern):
    """{version: published} of a GitHub repository's releases (no drafts or
    prereleases), versions from tags matching tag_pattern."""
    found = {}
    for r in json.loads(get(f"https://api.github.com/repos/{repo}/releases?per_page=50")):
        m = re.fullmatch(tag_pattern, r["tag_name"])
        if m and not r["draft"] and not r["prerelease"] and r.get("published_at"):
            found[m[1]] = dt.datetime.fromisoformat(r["published_at"].replace("Z", "+00:00"))
    if not found:
        raise SystemExit(f"github.com/{repo}: no release tags matching {tag_pattern!r}")
    return found


PI_REPO = "earendil-works/pi"


def pi_source_sha256(version):
    """The source archive's SHA-256 from the release's SHA256SUMS (pi signs
    nothing; this is pinned when a version is proposed, so a file swapped
    on the release later fails the build)."""
    asset = f"pi-{version}-source.tar.gz"
    sums = get(f"https://github.com/{PI_REPO}/releases/download/v{version}/SHA256SUMS").decode()
    for line in sums.splitlines():
        f = line.split()
        if len(f) == 2 and f[1] == asset and re.fullmatch(r"[0-9a-f]{64}", f[0]):
            return f[0]
    raise SystemExit(f"pi {version}: SHA256SUMS has no {asset}")


# Bun's Linux builds per Docker architecture and libc: the glibc one runs the
# build, both are the bases --compile-executable-path makes pi from.
BUN_BUILDS = {
    ("amd64", "glibc"): "bun-linux-x64-baseline", ("amd64", "musl"): "bun-linux-x64-musl-baseline",
    ("arm64", "glibc"): "bun-linux-aarch64", ("arm64", "musl"): "bun-linux-aarch64-musl",
}


# Each component: the pin it sets, where releases are listed, how a release
# is downloaded and checked. "files" are (file URL, signature URL) pairs;
# "signs" says what the signature covers when that isn't the file itself.
COMPONENTS = {
    "bash": {
        "pin": "BASH_VERSION", "key": "bash",
        "releases": lambda p: listing("https://ftp.gnu.org/gnu/bash/", r"bash-(\d+\.\d+)\.tar\.gz"),
        "files": lambda p: [(f"https://ftp.gnu.org/gnu/bash/bash-{p['BASH_VERSION']}.tar.gz", ".sig")]
        + [(f"https://ftp.gnu.org/gnu/bash/bash-{p['BASH_VERSION']}-patches/"
            f"bash{p['BASH_VERSION'].replace('.', '')}-{i:03d}", ".sig")
           for i in range(1, int(p["BASH_PATCHLEVEL"]) + 1)],
    },
    "bash-patches": {
        "pin": "BASH_PATCHLEVEL", "key": "bash", "patchlevel": True,
        "releases": lambda p: {str(int(k)): v for k, v in listing(
            f"https://ftp.gnu.org/gnu/bash/bash-{p['BASH_VERSION']}-patches/",
            rf"bash{p['BASH_VERSION'].replace('.', '')}-(\d{{3}})").items()},
    },
    "git": {
        "pin": "GIT_VERSION", "key": "git",
        "releases": lambda p: listing("https://mirrors.edge.kernel.org/pub/software/scm/git/", r"git-(\d+\.\d+\.\d+)\.tar\.xz"),
        # kernel.org signs the uncompressed tarball
        "files": lambda p: [(f"https://mirrors.edge.kernel.org/pub/software/scm/git/git-{p['GIT_VERSION']}.tar.xz",
                             f"https://mirrors.edge.kernel.org/pub/software/scm/git/git-{p['GIT_VERSION']}.tar.sign")],
        "signs": "xz-content",
    },
    "curl": {
        "pin": "CURL_VERSION", "key": "curl",
        "releases": lambda p: curl_releases(None, None),
        "files": lambda p: [(f"https://curl.se/download/curl-{p['CURL_VERSION']}.tar.xz", ".asc")],
    },
    "gnutls": {
        "pin": "GNUTLS_VERSION", "key": "gnutls",
        "releases": lambda p: gnutls_releases("https://www.gnupg.org/ftp/gcrypt/gnutls/", r"gnutls-(\d+\.\d+\.\d+)\.tar\.xz"),
        "files": lambda p: [(f"https://www.gnupg.org/ftp/gcrypt/gnutls/v{'.'.join(p['GNUTLS_VERSION'].split('.')[:2])}/"
                             f"gnutls-{p['GNUTLS_VERSION']}.tar.xz", ".sig")],
        "major": 2,  # 3.8 -> 3.9 is a new series: its own review
    },
    "libtasn1": {
        "pin": "LIBTASN1_VERSION", "key": "libtasn1",
        "releases": lambda p: listing("https://ftp.gnu.org/gnu/libtasn1/", r"libtasn1-v?(\d+\.\d+\.\d+)(?:-src)?\.tar\.gz"),
        "files": lambda p: [(f"https://ftp.gnu.org/gnu/libtasn1/libtasn1-{p['LIBTASN1_VERSION']}.tar.gz", ".sig")],
    },
    "nettle": {
        "pin": "NETTLE_VERSION", "key": "nettle",
        "releases": lambda p: listing("https://ftp.gnu.org/gnu/nettle/", r"nettle-(\d+\.\d+(?:\.\d+)?)\.tar\.gz"),
        "files": lambda p: [(f"https://ftp.gnu.org/gnu/nettle/nettle-{p['NETTLE_VERSION']}.tar.gz", ".sig")],
    },
    "gmp": {
        "pin": "GMP_VERSION", "key": "nettle",  # Niels Möller signs both
        "releases": lambda p: listing("https://ftp.gnu.org/gnu/gmp/", r"gmp-(\d+\.\d+\.\d+)\.tar\.xz"),
        "files": lambda p: [(f"https://ftp.gnu.org/gnu/gmp/gmp-{p['GMP_VERSION']}.tar.xz", ".sig")],
    },
    "bun": {
        "pin": "BUN_VERSION", "key": "bun", "fetch": "bun",
        "releases": lambda p: github_releases("oven-sh/bun", r"bun-v(\d+\.\d+\.\d+)"),
    },
    "pi": {
        "pin": "PI_VERSION", "fetch": "pi",
        "releases": lambda p: github_releases(PI_REPO, r"v(\d+\.\d+\.\d+)"),
        "extra": lambda v: {"PI_SOURCE_SHA256": pi_source_sha256(v)},
    },
    "zlib": {
        "pin": "ZLIB_VERSION", "key": "zlib",
        "releases": lambda p: listing("https://zlib.net/fossils/", r"zlib-(\d+\.\d+(?:\.\d+)?)\.tar\.gz"),
        "files": lambda p: [(f"https://github.com/madler/zlib/releases/download/v{p['ZLIB_VERSION']}/zlib-{p['ZLIB_VERSION']}.tar.gz", ".asc")],
    },
}


def check(cooldown_days, only=None):
    pins = read_pins()
    now = dt.datetime.now(dt.timezone.utc)
    proposals = []
    for name, c in COMPONENTS.items():
        if only and name != only:
            continue
        cur = pins[c["pin"]]
        rel = c["releases"](pins)
        newer = sorted((v for v in rel if vtuple(v) > vtuple(cur)), key=vtuple)
        if not newer:
            continue
        aged = [v for v in newer if now - rel[v] >= dt.timedelta(days=cooldown_days)]
        waiting = [v for v in newer if v not in aged]
        if waiting:
            print(f"{name}: {', '.join(waiting)} waiting for the {cooldown_days}-day cooldown "
                  f"(until {min(rel[v] for v in waiting) + dt.timedelta(days=cooldown_days):%Y-%m-%d %H:%M} UTC)",
                  file=sys.stderr)
        if not aged:
            continue
        new = aged[-1]
        lead = c.get("major", 1)
        major = not c.get("patchlevel") and vtuple(new)[:lead] != vtuple(cur)[:lead]
        changes = {c["pin"]: new}
        if name == "bash":
            changes["BASH_PATCHLEVEL"] = "0"  # a new bash starts its own patch series
            major = True
        if "extra" in c:
            changes.update(c["extra"](new))
        proposals.append({"component": name, "from": cur, "to": new, "changes": changes,
                          "published": rel[new].strftime("%Y-%m-%d"), "review": major})
    return proposals


def gpgv(keyfile, sig, data):
    with tempfile.TemporaryDirectory() as t:
        ring = os.path.join(t, "keyring.gpg")
        with open(os.path.join(ROOT, "keys", keyfile + ".asc"), "rb") as k, open(ring, "wb") as out:
            subprocess.run(["gpg", "--batch", "--dearmor"], stdin=k, stdout=out, check=True)
        r = subprocess.run(["gpgv", "--keyring", ring, sig, data], capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"{os.path.basename(data)}: signature check against keys/{keyfile}.asc failed:\n{r.stderr}")


def gpgv_clearsigned(keyfile, path):
    """The text of a clear-signed file, only if its signature verifies."""
    with tempfile.TemporaryDirectory() as t:
        ring, text = os.path.join(t, "keyring.gpg"), os.path.join(t, "verified")
        with open(os.path.join(ROOT, "keys", keyfile + ".asc"), "rb") as k, open(ring, "wb") as out:
            subprocess.run(["gpg", "--batch", "--dearmor"], stdin=k, stdout=out, check=True)
        r = subprocess.run(["gpgv", "--keyring", ring, "--output", text, path], capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"{os.path.basename(path)}: signature check against keys/{keyfile}.asc failed:\n{r.stderr}")
        with open(text) as f:
            return f.read()


def fetch_bun(pins, out, arch):
    """Bun's glibc and musl builds for arch, checked against its signed
    SHASUMS256.txt, unpacked to bun-glibc/bun and bun-musl/bun."""
    v = pins["BUN_VERSION"]
    base = f"https://github.com/oven-sh/bun/releases/download/bun-v{v}"
    asc = os.path.join(out, "SHASUMS256.txt.asc")
    download(f"{base}/SHASUMS256.txt.asc", asc)
    sums = {f[1]: f[0] for f in (l.split() for l in gpgv_clearsigned("bun", asc).splitlines()) if len(f) == 2}
    entries = [("SHASUMS256.txt.asc", hashlib.sha256(open(asc, "rb").read()).hexdigest(), "keys/bun.asc")]
    for libc in ("glibc", "musl"):
        name = BUN_BUILDS[(arch, libc)] + ".zip"
        data = download(f"{base}/{name}", os.path.join(out, name))
        sha = hashlib.sha256(data).hexdigest()
        if sums.get(name) != sha:
            raise SystemExit(f"{name}: not the file Bun's signed SHASUMS256.txt names")
        d = os.path.join(out, f"bun-{libc}")
        os.makedirs(d, exist_ok=True)
        with zipfile.ZipFile(os.path.join(out, name)) as z:
            member = next(n for n in z.namelist() if n.endswith("/bun"))
            with z.open(member) as src, open(os.path.join(d, "bun"), "wb") as dst:
                shutil.copyfileobj(src, dst)
        os.chmod(os.path.join(d, "bun"), 0o755)
        entries.append((name, sha, "Bun's SHASUMS256.txt, keys/bun.asc"))
        print(f"verified {name} (keys/bun.asc)", file=sys.stderr)
    return entries


def fetch_pi(pins, out, arch):
    v = pins["PI_VERSION"]
    name = f"pi-{v}-source.tar.gz"
    data = download(f"https://github.com/{PI_REPO}/releases/download/v{v}/{name}", os.path.join(out, name))
    sha = hashlib.sha256(data).hexdigest()
    if sha != pins["PI_SOURCE_SHA256"]:
        raise SystemExit(f"{name}: sha256 {sha}, pinned {pins['PI_SOURCE_SHA256']}")
    print(f"verified {name} (PI_SOURCE_SHA256)", file=sys.stderr)
    return [(name, sha, "PI_SOURCE_SHA256 in pins.env")]


FETCHERS = {"bun": fetch_bun, "pi": fetch_pi}


def download(url, dest):
    data = get(url)
    with open(dest, "wb") as f:
        f.write(data)
    return data


def aports(pkg, want, release, out):
    """Alpine's packaging (APKBUILD and patches) of pkg at the version the
    build image installed: the release's tag, or the branch head when the
    branch has moved on since. From Alpine's official GitHub mirror (its own
    GitLab turns CI runners away); Alpine signs its packages, not this tree,
    so the commit and the archive's sha256 go into SOURCES.txt."""
    branch = ".".join(release.split(".")[:2]) + "-stable"
    for ref in (f"v{release}", branch):
        with tempfile.TemporaryDirectory() as t:
            d = os.path.join(t, "aports")
            git = lambda *a: subprocess.run(["git", *a], cwd=t if a[0] == "clone" else d, check=True,
                                            capture_output=True, text=True).stdout.strip()
            try:
                git("clone", "-q", "--depth", "1", "--branch", ref, "--filter=blob:none", "--sparse",
                    "https://github.com/alpinelinux/aports.git", d)
            except subprocess.CalledProcessError as e:
                print(f"aports {ref}: {e.stderr.strip()}", file=sys.stderr)
                continue
            git("sparse-checkout", "set", f"main/{pkg}")
            commit = git("rev-parse", "HEAD")
            with open(os.path.join(d, "main", pkg, "APKBUILD")) as f:
                text = f.read()
            ver = re.search(r"^pkgver=(\S+)", text, re.M)[1] + "-r" + re.search(r"^pkgrel=(\S+)", text, re.M)[1]
            if ver != want:
                continue
            name = f"aports-{pkg}-{want}.tar.gz"
            path = os.path.join(out, name)
            with tarfile.open(path, "w:gz") as tar:
                tar.add(os.path.join(d, "main", pkg), arcname=f"aports-{commit[:12]}/main/{pkg}")
            with open(path, "rb") as f:
                sha = hashlib.sha256(f.read()).hexdigest()
            print(f"fetched Alpine's {pkg} {want} packaging ({ref}, {commit[:12]})", file=sys.stderr)
            return name, sha, commit
    raise SystemExit(f"aports: no {pkg} {want} at v{release} or {branch}")


def fetch(tool, out, musl=None, musl_pkg=None, gcc_pkg=None, alpine_release=None, arch=None):
    pins = read_pins()
    os.makedirs(out, exist_ok=True)
    manifest = []
    if tool == "musl-runtime":
        # The corresponding source of what is copied: upstream musl and GCC
        # (libstdc++ and libgcc_s are GCC's), and Alpine's patches to both.
        if not (musl_pkg and gcc_pkg and alpine_release):
            raise SystemExit("musl-runtime needs --musl-pkg, --gcc-pkg and --alpine-release")
        musl = musl_pkg.split("-r")[0]
        gcc = gcc_pkg.split("-r")[0]
        url = f"https://ftp.gnu.org/gnu/gcc/gcc-{gcc}/gcc-{gcc}.tar.xz"
        path = os.path.join(out, os.path.basename(url))
        data = download(url, path)
        download(url + ".sig", path + ".sig")
        gpgv("gcc", path + ".sig", path)
        manifest.append((os.path.basename(url), hashlib.sha256(data).hexdigest(), "keys/gcc.asc"))
        print(f"verified {os.path.basename(url)} (keys/gcc.asc)", file=sys.stderr)
        for pkg, want in (("musl", musl_pkg), ("gcc", gcc_pkg)):
            name, sha, commit = aports(pkg, want, alpine_release, out)
            manifest.append((name, sha, f"Alpine's aports, commit {commit}"))
        with open(os.path.join(out, "alpine-packages"), "w") as f:
            f.write(f"musl-{musl_pkg}\nlibstdc++-{gcc_pkg}\nlibgcc-{gcc_pkg}\n")
    comps = TOOLS[tool]["components"]
    for name in comps:
        c = COMPONENTS[name]
        if "fetch" in c:
            if not arch:
                raise SystemExit(f"{tool} needs --arch")
            manifest += FETCHERS[c["fetch"]](pins, out, arch)
            continue
        for url, sig in c["files"](pins):
            fname = os.path.basename(url)
            sig_url = url + sig if sig.startswith(".") else sig
            path, sig_path = os.path.join(out, fname), os.path.join(out, os.path.basename(sig_url))
            data = download(url, path)
            download(sig_url, sig_path)
            if c.get("signs") == "xz-content":
                with tempfile.NamedTemporaryFile() as raw:
                    raw.write(lzma.decompress(data))
                    raw.flush()
                    gpgv(c["key"], sig_path, raw.name)
            else:
                gpgv(c["key"], sig_path, path)
            manifest.append((fname, hashlib.sha256(data).hexdigest(), f"keys/{c['key']}.asc"))
            print(f"verified {fname} (keys/{c['key']}.asc)", file=sys.stderr)
    if musl:
        # Not built from here (the build links the image's musl), but part
        # of every static binary, so its source comes along.
        url = f"https://musl.libc.org/releases/musl-{musl}.tar.gz"
        path = os.path.join(out, os.path.basename(url))
        data = download(url, path)
        download(url + ".asc", path + ".asc")
        gpgv("musl", path + ".asc", path)
        manifest.append((os.path.basename(url), hashlib.sha256(data).hexdigest(), "keys/musl.asc"))
        print(f"verified {os.path.basename(url)} (keys/musl.asc)", file=sys.stderr)
    with open(os.path.join(out, "SOURCES.txt"), "w") as f:
        for fname, sha, how in manifest:
            f.write(f"{sha}  {fname}  ({how})\n")


def validate():
    pins = read_pins()
    bad = []
    for name, c in COMPONENTS.items():
        v = pins.get(c["pin"], "")
        shape = PIN_SHAPES.get(c["pin"], VERSION_RE)
        if not shape.match(v):
            bad.append(f"{c['pin']}={v!r}")
    for k in IMAGES:
        if not PIN_SHAPES[k].match(pins.get(k, "")):
            bad.append(f"{k}={pins.get(k)!r} (must be the official image, pinned by digest)")
    for k in EXTRA_PINS:
        if not PIN_SHAPES[k].match(pins.get(k, "")):
            bad.append(f"{k}={pins.get(k)!r}")
    known = {c["pin"] for c in COMPONENTS.values()} | set(IMAGES) | set(EXTRA_PINS)
    bad += [f"{k} (unknown pin)" for k in pins if k not in known]
    if bad:
        raise SystemExit("pins.env: " + "; ".join(bad))


def verify_change(base_file, cooldown_days):
    """What a change to pins.env may do without a code owner (pins.env has
    none, so this check is its only gate): move a component forward, to a
    release older than the cooldown, and move the images to another
    digest of the same official image, not to an older version. A downgrade
    (an old, vulnerable release is still validly signed) or a release
    younger than the cooldown fails here; merging it anyway takes an
    admin's decision."""
    base = {}
    with open(base_file) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                k, _, v = line.partition("=")
                base[k] = v
    pins = read_pins()
    now = dt.datetime.now(dt.timezone.utc)
    bad = []
    if set(base) != set(pins):
        bad.append(f"pins added or removed: {sorted(set(base) ^ set(pins))}")
    # The build image's tag is a version (alpine:3.24.4); the test image's a
    # Debian codename, where only the digest moves.
    tag = lambda ref: ref.split(":", 1)[1].split("@")[0]
    old, new = base.get("ALPINE_IMAGE", ""), pins.get("ALPINE_IMAGE", "")
    if old and new and old != new and vtuple(tag(new)) < vtuple(tag(old)):
        bad.append(f"ALPINE_IMAGE: {old} -> {new} is a downgrade")
    old, new = base.get("TEST_IMAGE", ""), pins.get("TEST_IMAGE", "")
    if old and new and old != new and tag(old) != tag(new):
        bad.append(f"TEST_IMAGE: {tag(old)} -> {tag(new)} is another Debian release")
    # node:24.22.3-bookworm-slim: the version may move up, the Debian release not
    old, new = base.get("PI_BUILD_IMAGE", ""), pins.get("PI_BUILD_IMAGE", "")
    if old and new and old != new:
        (ov, _, orest), (nv, _, nrest) = tag(old).partition("-"), tag(new).partition("-")
        if vtuple(nv) < vtuple(ov):
            bad.append(f"PI_BUILD_IMAGE: {old} -> {new} is a downgrade")
        if orest != nrest:
            bad.append(f"PI_BUILD_IMAGE: {orest} -> {nrest} is another Debian release")
    # The pinned pi archive moves only with pi's version, to the hash pi's
    # release publishes for it
    if base.get("PI_SOURCE_SHA256") != pins.get("PI_SOURCE_SHA256"):
        if base.get("PI_VERSION") == pins.get("PI_VERSION"):
            bad.append("PI_SOURCE_SHA256 changed without a new PI_VERSION")
        elif pins.get("PI_SOURCE_SHA256") != pi_source_sha256(pins["PI_VERSION"]):
            bad.append(f"PI_SOURCE_SHA256 is not what pi {pins['PI_VERSION']}'s SHA256SUMS says")
    for name, c in COMPONENTS.items():
        k = c["pin"]
        old, new = base.get(k), pins.get(k)
        if old == new or old is None or new is None:  # added or removed: reported above
            continue
        new_bash = k == "BASH_PATCHLEVEL" and base.get("BASH_VERSION") != pins.get("BASH_VERSION")
        if vtuple(new) < vtuple(old) and not new_bash:
            bad.append(f"{k}: {old} -> {new} is a downgrade")
            continue
        published = c["releases"](pins).get(new)
        if published is None:
            bad.append(f"{k}={new}: no such release upstream")
        elif now - published < dt.timedelta(days=cooldown_days):
            bad.append(f"{k}={new}: released {published:%Y-%m-%d %H:%M} UTC, younger than the {cooldown_days}-day cooldown")
        else:
            print(f"{k}: {old} -> {new} (released {published:%Y-%m-%d})")
    if bad:
        raise SystemExit("pins.env change needs a code owner's decision:\n  " + "\n  ".join(bad))


def tool_pins(tool):
    """The pins.env lines TOOL is built from: its components and its build image."""
    pins = read_pins()
    names = [COMPONENTS[c]["pin"] for c in TOOLS[tool]["components"]]
    if "bash" in TOOLS[tool]["components"]:
        names.append("BASH_PATCHLEVEL")
    if "pi" in TOOLS[tool]["components"]:
        names.append("PI_SOURCE_SHA256")
    names.append(TOOLS[tool].get("image", "ALPINE_IMAGE"))
    return [f"{n}={pins[n]}" for n in names]


def inputs(tool):
    """Hash of everything that shapes TOOL's binaries: its components'
    pins, the build image and its build script. A release is made when it
    changes (scripts/release.sh)."""
    pins = read_pins()
    h = hashlib.sha256()
    for line in tool_pins(tool):
        h.update(f"{line}\n".encode())
    with open(os.path.join(ROOT, "scripts", f"build-{TOOLS[tool]['group']}.sh"), "rb") as f:
        h.update(f.read())
    return h.hexdigest()[:16]


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--cooldown-days", type=float, default=COOLDOWN_DAYS)
    c.add_argument("--only")
    f = sub.add_parser("fetch")
    f.add_argument("tool", choices=TOOLS)
    f.add_argument("dir")
    f.add_argument("--musl")
    f.add_argument("--musl-pkg", help="musl package version in the build image (musl-runtime)")
    f.add_argument("--gcc-pkg", help="libstdc++ package version in the build image (musl-runtime)")
    f.add_argument("--alpine-release", help="the build image's /etc/alpine-release (musl-runtime)")
    f.add_argument("--arch", choices=("amd64", "arm64"), help="the runner's architecture (pi: Bun's builds)")
    sub.add_parser("validate")
    v = sub.add_parser("verify-change")
    v.add_argument("base", help="pins.env of the branch the change goes into")
    v.add_argument("--cooldown-days", type=float, default=COOLDOWN_DAYS)
    for name in ("version", "inputs", "components", "pins", "image"):
        s = sub.add_parser(name)
        s.add_argument("tool", choices=TOOLS)
    a = ap.parse_args()
    if a.cmd == "check":
        print(json.dumps(check(a.cooldown_days, a.only), indent=2))
    elif a.cmd == "fetch":
        fetch(a.tool, a.dir, a.musl, a.musl_pkg, a.gcc_pkg, a.alpine_release, a.arch)
    elif a.cmd == "validate":
        validate()
    elif a.cmd == "verify-change":
        validate()
        verify_change(a.base, a.cooldown_days)
    elif a.cmd == "image":
        print(read_pins()[TOOLS[a.tool].get("image", "ALPINE_IMAGE")])
    elif a.cmd == "version":
        pins = read_pins()
        pins["ALPINE_RELEASE"] = pins["ALPINE_IMAGE"].split(":", 1)[1].split("@")[0]
        print(TOOLS[a.tool]["version"].format(**pins))
    elif a.cmd == "inputs":
        print(inputs(a.tool))
    elif a.cmd == "pins":
        print("\n".join(tool_pins(a.tool)))
    elif a.cmd == "components":
        print(" ".join(TOOLS[a.tool]["components"]))


if __name__ == "__main__":
    main()
