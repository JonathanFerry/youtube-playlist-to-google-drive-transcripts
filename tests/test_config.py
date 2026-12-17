"""Configuration values and where configuration and state are kept."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.support import (
    BASE_CFG,
    MOCK_CFG,
    Base,
    MockedServices,
)
from yt2drive.pipeline import config, paths


class ConfigValues(Base):
    def load(self, extra, **overrides):
        path = self.root / "c.toml"
        path.write_text(BASE_CFG.replace("sync_renames = true\n", "") + extra, encoding="utf-8")
        return config.load(path, **overrides)

    def test_real_booleans_load(self):
        self.assertFalse(self.load("").delete_removed)
        self.assertTrue(self.load("").sync_renames)
        self.assertFalse(self.load("sync_renames = false\n").sync_renames)

    def test_bad_values_stop(self):
        for extra in (
            'rate_limit_per_minute = "20"\n',
            "rate_limit_per_minute = 0\n",
            "rate_limit_per_minute = true\n",
            "delete_removed = true\n",
            'delete_removed = "no"\n',
        ):
            with self.subTest(extra), self.assertRaises(SystemExit):
                self.load(extra)

    def test_identifiers_are_checked(self):
        for extra in (
            {"folder_id": "../x"},
            {"folder_id": "x' or name contains '"},
            {"playlist_url": "--exec=x"},
            {"playlist_url": "https://example.com/playlist?list=PL1"},
        ):
            with self.subTest(extra), self.assertRaises(SystemExit):
                self.load("", **extra)

    def test_real_identifiers_pass(self):
        for url in (
            "https://www.youtube.com/playlist?list=PLx_y-1",
            "https://youtube.com/playlist?list=PLx&si=abc",
            "https://m.youtube.com/watch?v=aBcDeFgHiJk&list=PLx&index=2",
            "https://music.youtube.com/playlist?list=OLAKx",
        ):
            with self.subTest(url):
                self.assertEqual(self.load("", playlist_url=url).playlist_url, url)
        fid = "1AbC-dEf_GhIjKlMnOpQrStUvWxYz0123"
        self.assertEqual(self.load("", folder_id=fid).folder_id, fid)

    def test_overrides_do_not_touch_the_file(self):
        path = self.root / "c.toml"
        path.write_text(BASE_CFG, encoding="utf-8")
        cfg = config.load(path, account="work", folder_id="OTHERFOLDER")
        self.assertEqual((cfg.account, cfg.folder_id), ("work", "OTHERFOLDER"))
        self.assertEqual(path.read_text(encoding="utf-8"), BASE_CFG)


class Paths(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.repo / "pyproject.toml").write_text("")
        self.enterContext(patch.dict("os.environ", {"YT2DRIVE_HOME": ""}))

    def test_existing_setup_in_the_checkout_keeps_working(self):

        for name in ("config.toml", "credentials.json", "token-work.json", "manifest.json"):
            with self.subTest(name):
                (self.repo / name).write_text("x")
                self.assertEqual(paths.resolve(self.repo), (self.repo, self.repo))
                (self.repo / name).unlink()

    def test_installed_package_never_uses_site_packages(self):
        # After a regular pip install the folder above the package is
        # site-packages, where state must never be read or written.
        site = self.repo / "site-packages"
        site.mkdir()
        (site / "config.toml").write_text("x")
        (site / "token.json").write_text("x")
        self.assertNotEqual(paths.resolve(site)[0], site)
        (site / ".git").mkdir()
        self.assertEqual(paths.resolve(site), (site, site))

    def test_new_install_uses_the_user_directories(self):

        config_dir, state_dir = paths.resolve(self.repo)
        self.assertNotEqual(config_dir, self.repo)
        self.assertEqual(config_dir.name, paths.APP)
        self.assertEqual(state_dir.name, paths.APP)

    def test_environment_variable_wins(self):

        (self.repo / "config.toml").write_text("x")
        home = self.repo / "elsewhere"
        with patch.dict("os.environ", {"YT2DRIVE_HOME": str(home)}):
            self.assertEqual(paths.resolve(self.repo), (home, home))

    @unittest.skipIf(os.name != "posix", "POSIX permission bits")
    def test_token_directory_is_private(self):

        target = self.repo / "a" / "b"
        paths.ensure_dir(target, private=True)
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)


class ConfigFile(MockedServices):
    """config.toml parsing."""

    def test_quoted_false_is_rejected(self):
        self.cfgfile.write_text(MOCK_CFG + 'sync_renames = "false"\n', encoding="utf-8")
        with self.assertRaises((ValueError, SystemExit, TypeError)):
            config.load(self.cfgfile)


def test_limit_must_not_be_negative(capsys):
    from yt2drive import sync

    assert sync.parse_args(["--limit", "0"]).limit == 0
    assert sync.parse_args(["--limit", "3"]).limit == 3
    for bad in ("-1", "x"):
        with pytest.raises(SystemExit) as stop:
            sync.parse_args(["--limit", bad])
        assert stop.value.code == 1  # a bad command line, not "try again later"
    assert "must be 0 or more" in capsys.readouterr().err


def test_windows_user_directory_needs_only_appdata(monkeypatch, tmp_path):
    # A scheduled task can run without USERPROFILE, where Path.home() fails.
    def no_home():
        raise RuntimeError("Could not determine home directory.")

    from types import SimpleNamespace

    # Only paths.py sees Windows; pathlib itself must stay as it is.
    monkeypatch.setattr(paths, "os", SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setattr(paths.Path, "home", no_home)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert paths._user_dirs() == (tmp_path / paths.APP, tmp_path / paths.APP)
