#!/usr/bin/env python3
"""Make the latest published Factory release the host's user-level Factory.

ACR installs Factory per project; sessions outside such a project, and the Mini launcher's outage path, use the
user-level links ~/.claude/skills/factory and ~/.agents/skills/factory. Those links point at
~/.local/share/software-factory/current/skills/factory, and this script keeps `current` on the latest release, so a
user-level copy never goes stale the way the hand-pinned foreman/vX copies did. Run it after every publish.

It downloads the release's assets with gh, verifies checksums.txt, unpacks the package into
~/.local/share/software-factory/releases/<tag>, and atomically repoints `current`. It keeps the previous release
for a session still reading it and removes older ones, which GitHub keeps.

Usage: refresh_current.py [--tag TAG]   (default: the latest release)
stdout: one JSON object {"current", "previous", "removed", "left"?}; `left` names old releases that could not be
removed after the switch, which is still a success. Exit 0 when `current` is the release, 1 when the download
or its verification failed (nothing changed), 2 on a usage error.
"""

from argparse import ArgumentParser
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

REPO = "jbaruch/software-factory"
BASE = Path.home() / ".local/share/software-factory"


class Refused(Exception):
    pass


def verify(assets: Path):
    """Check every asset listed in checksums.txt against its SHA-256."""
    listed = (assets / "checksums.txt").read_text().split("\n")
    entries = [line.split() for line in listed if line.strip()]
    if not entries:
        raise Refused("checksums.txt lists no assets")
    for digest, name in entries:
        if hashlib.sha256((assets / name.lstrip("*")).read_bytes()).hexdigest() != digest:
            raise Refused(f"{name} does not match its checksum")
    return {name.lstrip("*") for _, name in entries}


def install(assets: Path, tag: str, base: Path = BASE):
    """Unpack a verified release from its downloaded assets and make it current. Return what changed."""
    current = base / "current"
    previous = os.readlink(current) if current.is_symlink() else None
    if previous and Path(previous).name == tag:
        # Already current: change nothing, so a rerun never disturbs a session reading it.
        return {"current": tag, "previous": None, "removed": []}
    listed = verify(assets)
    package, = assets.glob("software-factory-*.tar.gz")
    if package.name not in listed:
        raise Refused(f"checksums.txt does not list {package.name}")
    releases = base / "releases"
    releases.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = releases / tag
    # An unpacked release is immutable: an earlier unpack of the same tag is reused, never rebuilt in place.
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=releases) as staging:
            with tarfile.open(package) as tar:
                tar.extractall(staging, filter="data")
            root, = Path(staging).iterdir()
            if not (root / "skills/factory/SKILL.md").is_file():
                raise Refused(f"{package.name} holds no skills/factory")
            root.rename(target)
    link = base / ".current.tmp"
    link.unlink(missing_ok=True)
    link.symlink_to(Path("releases") / tag)
    # A rename replaces the old link in one step; a session never sees `current` missing.
    os.replace(link, current)
    keep = {tag, Path(previous).name if previous else None}
    removed, left = [], []
    for old in sorted(releases.iterdir()):
        if old.name not in keep:
            # `current` already points at the new release; an old one that will not go is only a leftover.
            try:
                shutil.rmtree(old)
                removed.append(old.name)
            except OSError as exc:
                left.append(f"{old.name}: {exc.strerror or exc}")
    result = {"current": tag, "previous": Path(previous).name if previous else None, "removed": removed}
    if left:
        result["left"] = left
    return result


def main(argv=None):
    parser = ArgumentParser(description="Make the latest published Factory release the user-level Factory.")
    parser.add_argument("--tag", help="release tag to install instead of the latest")
    args = parser.parse_args(argv)
    try:
        tag = args.tag or subprocess.run(
            ["gh", "api", f"repos/{REPO}/releases/latest", "--jq", ".tag_name"],
            capture_output=True, text=True, check=True, timeout=60).stdout.strip()
        with tempfile.TemporaryDirectory() as download:
            subprocess.run(["gh", "release", "download", tag, "-R", REPO, "-D", download],
                           capture_output=True, check=True, timeout=300)
            result = install(Path(download), tag)
        if "left" in result:
            print(f"{tag} is current, but some old releases could not be removed: {'; '.join(result['left'])}. "
                  f"Check their permissions under {BASE / 'releases'} and delete them by hand.", file=sys.stderr)
    except subprocess.CalledProcessError as exc:
        print(f"gh {exc.cmd[1]} failed with exit {exc.returncode}. Run `gh auth status` and check that the release "
              f"exists on {REPO}, then rerun; nothing changed.", file=sys.stderr)
        return 1
    except (Refused, ValueError, tarfile.TarError) as exc:
        print(f"The release was not installed: {exc}. Rerun to download it again; if it fails the same way, the "
              f"published assets are broken, so republish the release. Nothing changed.", file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"The release was not installed: {exc}. Install gh if it is missing, and check that {BASE} is "
              "writable and the disk has room, then rerun. Nothing changed.", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
