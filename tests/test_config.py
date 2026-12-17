"""Configuration values and where configuration and state are kept."""

from __future__ import annotations

import codecs
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.support import (
    BASE_CFG,
    MOCK_CFG,
    PLAYLIST,
    Base,
    MockedServices,
)
from yt2drive import queue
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

    def test_a_watchdog_table_is_accepted_by_every_command(self):
        cfg = self.load('[watchdog]\nalert_command = ["say"]\n')
        self.assertEqual(cfg.folder_id, config.load(self.root / "c.toml").folder_id)
        self.assertEqual(config.alert_command(self.root / "c.toml"), ["say"])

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


ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = (ROOT / "config.example.toml").read_text(encoding="utf-8")
JOBS_EXAMPLE = (ROOT / "jobs.example.toml").read_text(encoding="utf-8")


def _filled(text: str) -> str:
    """An example file with its placeholders replaced by real-looking values."""
    for n, placeholder in enumerate(sorted(set(config.PLACEHOLDER.findall(text)))):
        text = text.replace(placeholder, f"Filled{n}_abcdefghijk")
    return text


def _stop(fn) -> str:
    with pytest.raises(SystemExit) as stop:
        fn()
    assert isinstance(stop.value.code, str), stop.value.code  # a message: exit 1
    return stop.value.code


class TestFileEncodings:
    """A config file that is not plain UTF-8 TOML gives one clear line, never a traceback."""

    def write(self, tmp_path, data: bytes) -> Path:
        path = tmp_path / "config.toml"
        path.write_bytes(data)
        return path

    @pytest.mark.parametrize(
        "encode",
        [
            lambda s: s.encode("utf-8"),
            lambda s: codecs.BOM_UTF8 + s.encode("utf-8"),
            lambda s: s.encode("utf-16"),  # with a BOM, as PowerShell 5.1 writes it
            lambda s: codecs.BOM_UTF16_BE + s.encode("utf-16-be"),
        ],
        ids=["utf-8", "utf-8 with BOM", "utf-16", "utf-16-be with BOM"],
    )
    def test_accepted_encodings(self, tmp_path, encode):
        cfg = config.load(self.write(tmp_path, encode(BASE_CFG + "# café\n")))
        assert cfg.folder_id == "BASEFOLDER"

    def test_a_latin_1_byte_names_the_line(self, tmp_path):
        path = self.write(tmp_path, BASE_CFG.encode() + "# café\n".encode("latin-1"))
        msg = _stop(lambda: config.load(path))
        line = BASE_CFG.count("\n") + 1
        assert msg.startswith(f"config.toml is not UTF-8 text: byte 0xe9 on line {line}.")
        assert "Save it as UTF-8" in msg

    def test_utf_16_without_a_bom_is_named(self, tmp_path):
        path = self.write(tmp_path, BASE_CFG.encode("utf-16-le"))
        assert "is not UTF-8 text: byte 0x00 on line 1" in _stop(lambda: config.load(path))

    def test_a_directory(self, tmp_path):
        (tmp_path / "config.toml").mkdir()
        msg = _stop(lambda: config.load(tmp_path / "config.toml"))
        assert msg.endswith("it is a directory, not a file")

    @pytest.mark.skipif(
        os.name != "posix" or os.geteuid() == 0, reason="POSIX permissions, not root"
    )
    def test_an_unreadable_file(self, tmp_path):
        path = self.write(tmp_path, BASE_CFG.encode())
        path.chmod(0)
        try:
            assert _stop(lambda: config.load(path)).endswith("Permission denied")
        finally:
            path.chmod(0o600)


class TestUnknownKeys:
    """A misspelt table or key is refused with the nearest real name."""

    @pytest.mark.parametrize(
        "old, new, expected",
        [
            (
                "[behaviour]",
                "[behavior]",
                "unknown section 'behavior'; did you mean \"behaviour\"?",
            ),
            ("file_format =", "file_fromat =", 'did you mean "file_format"?'),
            ("sync_renames =", "sync_rename =", 'did you mean "sync_renames"?'),
            (
                "[source]\n",
                '[source]\nfile_format = "md"\n',
                "file_format belongs in [destination]",
            ),
            ("[behaviour]", "[extras]", "unknown section 'extras' (known: auth, source, desti"),
            ("[auth]", "stray = 1\n[auth]", "unknown section 'stray'"),
        ],
    )
    def test_refused(self, tmp_path, old, new, expected):
        path = tmp_path / "config.toml"
        path.write_text(BASE_CFG.replace(old, new), encoding="utf-8")
        assert expected in _stop(lambda: config.load(path))

    def test_tools_that_read_only_the_account_refuse_them_too(self, tmp_path, monkeypatch):
        from yt2drive.pipeline import auth

        (tmp_path / "config.toml").write_text(BASE_CFG + "[behavior]\n", encoding="utf-8")
        monkeypatch.setattr(auth, "BASE_DIR", tmp_path)
        monkeypatch.setattr(auth, "_profile", None)
        assert 'did you mean "behaviour"?' in _stop(auth.active_profile)


class TestPlaceholders:
    """An unedited copy of an example file is refused before any sign-in."""

    def test_the_example_config_is_refused(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(EXAMPLE, encoding="utf-8")
        msg = _stop(lambda: config.load(path))
        assert "playlist_url still holds the example's placeholder YOUR_PLAYLIST_ID" in msg
        path.write_text(EXAMPLE.replace("YOUR_PLAYLIST_ID", "PLmine"), encoding="utf-8")
        assert "folder_id still holds the example's placeholder YOUR_FOLDER_ID" in _stop(
            lambda: config.load(path)
        )

    def test_the_example_files_are_otherwise_valid(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(_filled(EXAMPLE), encoding="utf-8")
        assert config.load(path).file_format == "txt"
        jobs = tmp_path / "jobs.toml"
        jobs.write_text(_filled(JOBS_EXAMPLE), encoding="utf-8")
        assert [j["name"] for j in queue.read_jobs(jobs)] == ["FirstPlaylist", "SecondPlaylist"]

    def test_the_example_jobs_are_refused(self, tmp_path):
        jobs = tmp_path / "jobs.toml"
        jobs.write_text(JOBS_EXAMPLE, encoding="utf-8")
        assert "folder_id still holds the example's placeholder YOUR_FOLDER_ID" in _stop(
            lambda: queue.read_jobs(jobs)
        )

    def test_a_queue_needs_only_the_account_from_config_toml(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(EXAMPLE, encoding="utf-8")
        assert config.load(path, allow_placeholders=True).account == "default"
        # A job's own playlist and folder replace the placeholders.
        cfg = config.load(path, playlist_url=PLAYLIST + "x", folder_id="JOBFOLDER01")
        assert cfg.folder_id == "JOBFOLDER01"

    @pytest.mark.parametrize(
        "text, expected",
        [
            ('[[jobs]]\nname = "A"\n', "unknown table 'jobs'; did you mean \"job\"?"),
            (
                '[[job]]\nname = "A"\nfolder = "F"\n',
                "jobs.toml job 1: unknown key 'folder'; did you mean \"folder_id\"?",
            ),
        ],
    )
    def test_jobs_toml_typos(self, tmp_path, text, expected):
        jobs = tmp_path / "jobs.toml"
        jobs.write_text(text, encoding="utf-8")
        assert expected in _stop(lambda: queue.read_jobs(jobs))


def test_sync_refuses_the_example_config_before_signing_in(tmp_path):
    """End to end: no credentials.json, and the placeholder is what is reported."""
    import subprocess
    import sys

    (tmp_path / "config.toml").write_text(EXAMPLE, encoding="utf-8")
    env = {**os.environ, "YT2DRIVE_HOME": str(tmp_path), "YT2DRIVE_NO_BROWSER": "1"}
    proc = subprocess.run(
        [sys.executable, "-m", "yt2drive", "sync"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert "placeholder YOUR_PLAYLIST_ID" in proc.stderr
    assert "credentials.json" not in proc.stderr + proc.stdout
