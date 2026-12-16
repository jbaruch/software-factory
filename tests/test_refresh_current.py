import hashlib
import io
import os
from pathlib import Path
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "dont_write_bytecode", True):
    from scripts import refresh_current


def release(root: Path, version: str, skill=True):
    """Write a release's assets the way publish-acr.sh does: the package tarball and checksums.txt."""
    assets = root / f"assets-{version}"
    assets.mkdir()
    package = assets / f"software-factory-{version}.tar.gz"
    with tarfile.open(package, "w:gz") as tar:
        name = f"software-factory-{version}/skills/factory/SKILL.md" if skill else f"software-factory-{version}/x"
        data = f"version {version}\n".encode()
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    (assets / "checksums.txt").write_text(f"{digest}  {package.name}\n")
    return assets


class RefreshCurrentTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(self.enterContext(TemporaryDirectory())))
        self.base = self.root / "share"

    def test_each_release_becomes_current_and_keeps_only_the_one_before(self):
        for version in ("1.0.0", "1.1.0", "1.2.0"):
            result = refresh_current.install(release(self.root, version), f"v{version}", self.base)
        self.assertEqual(result, {"current": "v1.2.0", "previous": "v1.1.0", "removed": ["v1.0.0"]})
        self.assertEqual(os.readlink(self.base / "current"), "releases/v1.2.0")
        self.assertEqual((self.base / "current/skills/factory/SKILL.md").read_text(), "version 1.2.0\n")
        self.assertEqual(sorted(path.name for path in (self.base / "releases").iterdir()), ["v1.1.0", "v1.2.0"])

    def test_rerunning_for_the_current_release_changes_nothing(self):
        refresh_current.install(release(self.root, "1.0.0"), "v1.0.0", self.base)
        refresh_current.install(release(self.root, "1.1.0"), "v1.1.0", self.base)
        live = (self.base / "releases/v1.1.0").stat().st_ino
        result = refresh_current.install(release(self.root, "1.1.0-again"), "v1.1.0", self.base)
        self.assertEqual(result, {"current": "v1.1.0", "previous": None, "removed": []})
        self.assertEqual((self.base / "releases/v1.1.0").stat().st_ino, live)
        self.assertEqual(sorted(path.name for path in (self.base / "releases").iterdir()), ["v1.0.0", "v1.1.0"])

    def test_returning_to_an_unpacked_release_reuses_it(self):
        refresh_current.install(release(self.root, "1.0.0"), "v1.0.0", self.base)
        kept = (self.base / "releases/v1.0.0").stat().st_ino
        refresh_current.install(release(self.root, "1.1.0"), "v1.1.0", self.base)
        result = refresh_current.install(release(self.root, "1.0.0-again"), "v1.0.0", self.base)
        self.assertEqual(result, {"current": "v1.0.0", "previous": "v1.1.0", "removed": []})
        self.assertEqual((self.base / "releases/v1.0.0").stat().st_ino, kept)

    def test_a_tampered_package_changes_nothing(self):
        refresh_current.install(release(self.root, "1.0.0"), "v1.0.0", self.base)
        assets = release(self.root, "1.1.0")
        (assets / "software-factory-1.1.0.tar.gz").write_bytes(b"tampered")
        with self.assertRaisesRegex(refresh_current.Refused, "does not match its checksum"):
            refresh_current.install(assets, "v1.1.0", self.base)
        self.assertEqual(os.readlink(self.base / "current"), "releases/v1.0.0")
        self.assertEqual([path.name for path in (self.base / "releases").iterdir()], ["v1.0.0"])

    def test_a_package_checksums_txt_does_not_list_is_refused(self):
        assets = release(self.root, "1.0.0")
        (assets / "extra.txt").write_text("x")
        digest = hashlib.sha256(b"x").hexdigest()
        (assets / "checksums.txt").write_text(f"{digest}  extra.txt\n")
        with self.assertRaisesRegex(refresh_current.Refused, "does not list software-factory-1.0.0.tar.gz"):
            refresh_current.install(assets, "v1.0.0", self.base)
        self.assertFalse((self.base / "current").exists())

    def test_an_old_release_that_will_not_go_is_reported_after_the_switch(self):
        for version in ("1.0.0", "1.1.0"):
            refresh_current.install(release(self.root, version), f"v{version}", self.base)
        real = refresh_current.shutil.rmtree
        def stuck(path, *args, **kwargs):
            if Path(path).name == "v1.0.0":
                raise PermissionError(13, "Permission denied")
            return real(path, *args, **kwargs)
        with patch.object(refresh_current.shutil, "rmtree", side_effect=stuck):
            result = refresh_current.install(release(self.root, "1.2.0"), "v1.2.0", self.base)
        self.assertEqual(result, {"current": "v1.2.0", "previous": "v1.1.0", "removed": [],
                                  "left": ["v1.0.0: Permission denied"]})
        self.assertEqual(os.readlink(self.base / "current"), "releases/v1.2.0")

    def test_a_package_without_the_skill_is_refused(self):
        with self.assertRaisesRegex(refresh_current.Refused, "holds no skills/factory"):
            refresh_current.install(release(self.root, "1.0.0", skill=False), "v1.0.0", self.base)
        self.assertFalse((self.base / "current").exists())


if __name__ == "__main__":
    unittest.main()
