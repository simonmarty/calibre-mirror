#!/usr/bin/env python3
"""Mirror calibre binary releases to this repository's GitHub Releases.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from github import Auth, Github
from github.GitRelease import GitRelease
from github.GithubException import GithubException
from github.Repository import Repository

DOWNLOAD_BASE = "https://download.calibre-ebook.com/"

SIGNATURE_BASES = (
    "https://calibre-ebook.com/signatures",
    "https://calibre-ebook.com/signatures/old",
    "https://code.calibre-ebook.com/signatures",
    "https://code.calibre-ebook.com/signatures/old",
)

DEFAULT_MIN_VERSION = "9.15.0"
USER_AGENT = "calibre-mirror/1.0 (automated release mirror; stdlib urllib)"

VERSION_RE = re.compile(r"\d+(?:\.\d+)*")
SHA512_RE = re.compile(r"[0-9a-f]{128}")
SERIES_HREF_RE = re.compile(r'href="((\d+(?:\.\d+)*)\.html)"')
VERSION_HREF_RE = re.compile(r'href="(\d+(?:\.\d+)*)/"')
DL_SECTION_RE = re.compile(r"<dt>(.*?)</dt>\s*<dd>(.*?)</dd>", re.DOTALL | re.IGNORECASE)
HREF_RE = re.compile(r'href="([^"]+)"')
TAG_RE = re.compile(r"<[^>]+>")

SOURCE_SUFFIXES = (".tar.xz", ".tar.gz", ".tar.bz2", ".zip")

CHUNK = 1 << 20
API_TIMEOUT = 300

_repo: Repository | None = None
_releases: dict[str, GitRelease] | None = None


class MirrorError(RuntimeError):
    """Fatal mirroring error."""


def _open(url: str, timeout: int):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_text(url: str, *, retries: int = 4, timeout: int = 60) -> str:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            with _open(url, timeout) as resp:
                return resp.read(4 << 20).decode("utf-8", "replace")
        except Exception as exc:
            last = exc
            if attempt + 1 < retries:
                time.sleep(2 ** attempt)
    raise MirrorError(f"could not fetch {url}: {last}")


def parse_version(text: str) -> tuple[int, ...]:
    if not VERSION_RE.fullmatch(text):
        raise MirrorError(f"not a calibre version: {text!r}")
    return tuple(int(part) for part in text.split("."))


def upstream_versions(min_version: tuple[int, ...]) -> list[str]:
    index = fetch_text(DOWNLOAD_BASE)
    series_pages = sorted(
        {(parse_version(m.group(2)), m.group(1)) for m in SERIES_HREF_RE.finditer(index)},
        reverse=True,
    )
    if not series_pages:
        raise MirrorError(f"no release series found on {DOWNLOAD_BASE}")

    found: set[tuple[int, ...]] = set()
    for series, page in series_pages:
        if series[0] < min_version[0]:
            continue
        for match in VERSION_HREF_RE.finditer(fetch_text(DOWNLOAD_BASE + page)):
            version = parse_version(match.group(1))
            if version >= min_version:
                found.add(version)

    return [".".join(str(p) for p in v) for v in sorted(found, reverse=True)]


def binary_assets(version: str) -> list[str]:
    page = fetch_text(f"{DOWNLOAD_BASE}{version}/")
    names: list[str] = []
    skipped_source = False

    for section in DL_SECTION_RE.finditer(page):
        title = html.unescape(TAG_RE.sub("", section.group(1))).strip().lower()
        if "source" in title:
            skipped_source = True
            continue
        for href in HREF_RE.findall(section.group(2)):
            name = html.unescape(href)
            if "/" in name or not name.startswith("calibre-"):
                continue
            if version not in name:
                continue
            if name.lower().endswith(SOURCE_SUFFIXES):
                skipped_source = True
                continue
            if name not in names:
                names.append(name)

    if not names:
        raise MirrorError(
            f"no binary artifacts found for calibre {version}; "
            f"upstream page layout may have changed"
        )
    if not skipped_source:
        raise MirrorError(
            f"could not identify the source archive for calibre {version}; "
        )
    return names


def fetch_sha512(name: str) -> str:
    errors: list[str] = []
    for base in SIGNATURE_BASES:
        url = f"{base}/{name}.sha512"
        try:
            raw = fetch_text(url, retries=2, timeout=30).strip()
        except MirrorError as exc:
            errors.append(str(exc))
            continue
        candidate = raw.rsplit("@", 1)[0].strip().lower()
        if SHA512_RE.fullmatch(candidate):
            return candidate
        errors.append(f"{url}: no SHA-512 digest in response")
    raise MirrorError(f"no upstream digest for {name}:\n  " + "\n  ".join(errors))


def download_verified(url: str, dest: Path, expected_sha512: str, *, retries: int = 3) -> int:
    last: Exception | None = None
    for attempt in range(retries):
        digest = hashlib.sha512()
        size = 0
        try:
            with _open(url, 300) as resp, dest.open("wb") as out:
                declared = resp.headers.get("Content-Length")
                while True:
                    chunk = resp.read(CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                    out.write(chunk)
                    size += len(chunk)
            if declared is not None and int(declared) != size:
                raise MirrorError(f"truncated download: got {size} of {declared} bytes")
            actual = digest.hexdigest()
            if actual != expected_sha512:
                raise MirrorError(
                    f"SHA-512 mismatch for {url}\n"
                    f"  expected {expected_sha512}\n"
                    f"  actual   {actual}"
                )
            return size
        except MirrorError:
            dest.unlink(missing_ok=True)
            raise
        except Exception as exc:
            last = exc
            dest.unlink(missing_ok=True)
            if attempt + 1 < retries:
                time.sleep(2 ** attempt)
    raise MirrorError(f"could not download {url}: {last}")


def repo() -> Repository:
    global _repo
    if _repo is None:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        slug = os.environ.get("GITHUB_REPOSITORY") or os.environ.get("GH_REPO")
        if not token:
            raise MirrorError("set GITHUB_TOKEN (or GH_TOKEN) to a contents:write token")
        if not slug:
            raise MirrorError("set GITHUB_REPOSITORY (or GH_REPO) to <owner>/<repo>")
        client = Github(auth=Auth.Token(token), timeout=API_TIMEOUT, per_page=100)
        try:
            _repo = client.get_repo(slug)
        except GithubException as exc:
            raise MirrorError(f"cannot open repository {slug}: {exc}") from exc
    return _repo


def releases(*, refresh: bool = False) -> dict[str, GitRelease]:
    global _releases
    if _releases is None or refresh:
        try:
            _releases = {r.tag_name: r for r in repo().get_releases()}
        except GithubException as exc:
            raise MirrorError(f"cannot list releases: {exc}") from exc
    return _releases


def tag_for(version: str) -> str:
    return f"v{version}"


def release_state(version: str) -> dict | None:
    release = releases().get(tag_for(version))
    if release is None:
        return None
    return {
        "draft": release.draft,
        "assets": {a.name for a in release.get_assets() if a.state == "uploaded"},
    }


def is_complete(version: str, state: dict | None, expected: set[str]) -> bool:
    return bool(state) and not state["draft"] and expected <= state["assets"]


def published_versions() -> list[tuple[int, ...]]:
    versions = []
    for tag, release in releases(refresh=True).items():
        if release.draft:
            continue
        name = tag.lstrip("v")
        if VERSION_RE.fullmatch(name):
            versions.append(parse_version(name))
    return versions


def create_draft(version: str, notes: str) -> GitRelease:
    try:
        release = repo().create_git_release(
            tag=tag_for(version),
            name=f"calibre {version}",
            message=notes,
            draft=True,
            make_latest="false",
        )
    except GithubException as exc:
        raise MirrorError(f"cannot create release {tag_for(version)}: {exc}") from exc
    releases()[release.tag_name] = release
    return release


def upload_asset(release: GitRelease, path: Path, *, retries: int = 3) -> None:
    content_type = "application/octet-stream"
    last: Exception | None = None
    for attempt in range(retries):
        try:
            for asset in release.get_assets():
                if asset.name == path.name:
                    asset.delete_asset()
            release.upload_asset(str(path), name=path.name, content_type=content_type)
            return
        except Exception as exc:
            last = exc
            if attempt + 1 < retries:
                time.sleep(2 ** attempt)
    raise MirrorError(f"could not upload {path.name} to {release.tag_name}: {last}")


def set_notes(release: GitRelease, version: str, notes: str) -> GitRelease:
    try:
        return release.update_release(
            name=f"calibre {version}",
            message=notes,
            draft=release.draft,
            prerelease=release.prerelease,
        )
    except GithubException as exc:
        raise MirrorError(f"cannot update {release.tag_name}: {exc}") from exc


def publish(release: GitRelease, version: str, notes: str, *, latest: bool) -> GitRelease:
    try:
        return release.update_release(
            name=f"calibre {version}",
            message=notes,
            draft=False,
            prerelease=False,
            make_latest="true" if latest else "false",
        )
    except GithubException as exc:
        raise MirrorError(f"cannot publish {release.tag_name}: {exc}") from exc


def is_newest_release(version: str) -> bool:
    """True if *version* is this repository's highest published version."""
    mine = parse_version(version)
    return all(other <= mine for other in published_versions())


def release_notes(version: str, digests: dict[str, str]) -> str:
    return f"""
Upstream: <{DOWNLOAD_BASE}{version}/> — digests: <{SIGNATURE_BASES[0]}/>

calibre is GPLv3. These are unmodified upstream builds.
"""


def cmd_discover(args: argparse.Namespace) -> int:
    min_version = parse_version(args.min_version)
    versions = upstream_versions(min_version)
    print(f"upstream releases >= {args.min_version}: {len(versions)}", file=sys.stderr)

    pending: list[str] = []
    for version in versions:
        state = release_state(version)
        if state is None:
            reason = "no release"
        elif state["draft"]:
            reason = "release is a draft"
        else:
            missing = set(binary_assets(version)) - state["assets"]
            if not missing:
                continue
            reason = f"missing {len(missing)} asset(s): {', '.join(sorted(missing))}"
        print(f"  {version}: {reason}", file=sys.stderr)
        pending.append(version)

    pending.reverse()
    if args.limit > 0:
        pending = pending[: args.limit]

    payload = json.dumps(pending)
    print(payload)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"versions={payload}\n")
            fh.write(f"count={len(pending)}\n")
    return 0


def cmd_mirror(args: argparse.Namespace) -> int:
    version = ".".join(str(p) for p in parse_version(args.version))
    tag = tag_for(version)

    names = binary_assets(version)
    print(f"calibre {version}: {len(names)} binary artifact(s)")
    for name in names:
        print(f"  {name}")

    digests = {name: fetch_sha512(name) for name in names}

    state = release_state(version)
    expected = set(names)
    if is_complete(version, state, expected):
        print(f"{tag} already mirrored; nothing to do")
        return 0

    if args.dry_run:
        print(f"[dry-run] would mirror {len(names)} file(s) to {tag}")
        for name in sorted(digests):
            print(f"  {digests[name]}  {name}")
        return 0

    notes = release_notes(version, digests)

    if state is None:
        print(f"creating draft release {tag}")
        release = create_draft(version, notes)
        already: set[str] = set()
    else:
        already = state["assets"]
        release = set_notes(releases()[tag], version, notes)

    work = Path(args.work_dir) if args.work_dir else Path(
        tempfile.mkdtemp(prefix="calibre-mirror-downloads-")
    )
    work.mkdir(parents=True, exist_ok=True)

    for name in names:
        if name in already and not args.force:
            print(f"{name}: already uploaded, skipping")
            continue
        dest = work / name
        url = f"{DOWNLOAD_BASE}{version}/{name}"
        print(f"{name}: downloading and verifying SHA-512 ...", flush=True)
        size = download_verified(url, dest, digests[name])
        print(f"{name}: verified {size / 1e6:.1f} MB, uploading ...", flush=True)
        try:
            upload_asset(release, dest)
        finally:
            dest.unlink(missing_ok=True)
        print(f"{name}: uploaded")

    latest = is_newest_release(version)
    publish(release, version, notes, latest=latest)
    print(f"published {tag} (latest={str(latest).lower()})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    discover = sub.add_parser("discover", help="list unmirrored versions")
    discover.add_argument("--min-version", default=DEFAULT_MIN_VERSION)
    discover.add_argument(
        "--limit", type=int, default=0, help="max versions per run (0 = all)"
    )
    discover.set_defaults(func=cmd_discover)

    mirror = sub.add_parser("mirror", help="mirror one version")
    mirror.add_argument("version")
    mirror.add_argument("--work-dir", default=None)
    mirror.add_argument("--force", action="store_true", help="re-upload existing assets")
    mirror.add_argument("--dry-run", action="store_true")
    mirror.set_defaults(func=cmd_mirror)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except MirrorError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
