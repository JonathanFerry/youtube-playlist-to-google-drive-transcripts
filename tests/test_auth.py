"""Account profiles, tokens and the auth check."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

import pytest
from google.auth.exceptions import RefreshError, TransportError

from tests.fakes import FakeHttpError
from tests.support import (
    A,
    Base,
    MockedServices,
    txt,
)
from yt2drive import sync as run
from yt2drive.pipeline import auth, config, exits, fetch
from yt2drive.tools import (
    check_auth,
)


class TokenScopes(unittest.TestCase):
    """A token granted the older, larger scope set refreshes without consent."""

    def test_existing_token_refreshes_without_a_new_consent(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old_scopes = auth.SCOPES + ["https://www.googleapis.com/auth/drive.metadata.readonly"]
        token = root / "token.json"
        token.write_text(
            json.dumps(
                {
                    "token": "old",
                    "refresh_token": "r",
                    "client_id": "c",
                    "client_secret": "s",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "scopes": old_scopes,
                    "expiry": "2020-01-01T00:00:00Z",
                }
            )
        )
        sent = []

        def transport(url, method="GET", body=None, headers=None, **_):
            sent.append(body)
            return NS(
                status=200,
                headers={},
                data=json.dumps(
                    {"access_token": "new", "expires_in": 3600, "scope": " ".join(old_scopes)}
                ).encode(),
            )

        self.enterContext(patch.object(auth, "_TOKEN_PATH", token))
        self.enterContext(patch.object(auth, "_profile", "default"))
        self.enterContext(patch.object(auth, "Request", return_value=transport))
        self.enterContext(
            patch.object(auth, "InstalledAppFlow", side_effect=AssertionError("consent prompt"))
        )
        creds = auth.get_credentials()
        self.assertEqual(creds.token, "new")
        self.assertEqual(len(sent), 1)
        from urllib.parse import parse_qs

        scope = parse_qs(sent[0].decode())["scope"][0]
        self.assertEqual(sorted(scope.split()), sorted(old_scopes))
        self.assertEqual(json.loads(token.read_text())["token"], "new")


class Identity(Base):
    """A run that expects one email refuses a token for another."""

    def test_wrong_signed_in_account_refuses_before_writing(self):
        cfg = config.Config(
            "p", "", "F", "txt", "work", False, True, 60, account_email="someone.else@example.com"
        )
        args = NS(manifest="m.json", limit=0, apply=True)
        with (
            patch.object(run, "drive_service", return_value=self.drive),
            patch.object(run, "docs_service", return_value=self.docs),
            patch.object(run.fetch, "playlist") as listing,
        ):
            rc = run._run(args, cfg, False)
        self.assertEqual(rc, 1)
        listing.assert_not_called()
        self.assertEqual(self.drive.creates, 0)
        self.assertIn("REFUSING", self.out.getvalue())

    def test_profile_names_are_checked(self):
        for name in ("../x", "a b", ""):
            with self.subTest(name):
                if name:
                    with self.assertRaises(SystemExit):
                        auth.set_profile(name)
        auth._profile = None


class AuthCheck(Base):
    """Say what was checked and what was skipped."""

    def run_check(self, email="", ytdlp="/usr/local/bin/yt-dlp", sign_in=None):
        cfg = config.Config("p", "", "F", "txt", "home", False, True, 60, account_email=email)
        with (
            patch.object(fetch.shutil, "which", return_value=ytdlp),
            patch.object(config, "load", return_value=cfg),
            patch.object(check_auth, "drive_service", return_value=self.drive, side_effect=sign_in),
            patch.object(check_auth, "docs_service", return_value=self.docs),
            patch.object(sys, "argv", ["check_auth"]),
        ):
            rc = check_auth.main()
        auth._profile = None
        return rc

    def test_skips_are_reported_not_passed(self):
        self.drive.add("One.txt", txt("One", A))
        self.assertEqual(self.run_check(), 0)
        self.assertIn("skipped  Docs API read", self.out.getvalue())
        self.assertIn("2 skipped", self.out.getvalue())
        self.assertEqual(self.drive.creates, 0)

    def test_wrong_account_fails(self):
        self.assertEqual(self.run_check("other@example.com"), 1)

    def test_a_folder_that_cannot_be_read_is_a_failed_check(self):
        self.drive.faults["get"] = [FakeHttpError(404, "File not found: F")]
        self.assertEqual(self.run_check(), 1)
        out = self.out.getvalue()
        self.assertIn("FAIL     destination is a folder    HTTP 404: File not found: F;", out)
        self.assertIn("check destination.folder_id (F)", out)
        self.assertIn("skipped  list folder contents       the folder could not be read", out)
        self.assertIn("4 of 5 checks passed; 4 skipped.", out)

    def test_a_transient_error_is_retried(self):
        self.drive.faults["get"] = [FakeHttpError(503, "Service Unavailable")]
        self.assertEqual(self.run_check(), 0)
        self.assertIn("ok       destination is a folder", self.out.getvalue())

    def test_listing_and_docs_failures_are_reported(self):
        self.drive.faults["list"] = [FakeHttpError(403, "Insufficient permissions")]
        self.assertEqual(self.run_check(), 1)
        out = self.out.getvalue()
        self.assertIn("FAIL     list folder contents       HTTP 403: Insufficient permissions", out)
        self.assertIn("skipped  Docs API read              the folder could not be listed", out)

        self.drive.add("Doc", txt("Doc", A), "application/vnd.google-apps.document")
        self.docs.documents = lambda: (_ for _ in ()).throw(OSError("connection refused"))
        self.assertEqual(self.run_check(), 1)
        self.assertIn(
            "FAIL     Docs API read              OSError: connection refused", self.out.getvalue()
        )

    def test_every_check_passes_when_the_folder_holds_a_readable_doc(self):
        self.drive.add("Talk", txt("Talk", A), "application/vnd.google-apps.document")
        self.assertEqual(self.run_check("tester@example.com"), 0)
        out = self.out.getvalue()
        self.assertIn("ok       signed-in account          tester@example.com\n", out)
        self.assertIn("ok       Docs API read              'Talk', 1 paragraphs", out)
        self.assertIn("8 of 8 checks passed; 1 skipped.", out)  # only the write test

    def test_without_credentials_the_earlier_checks_are_still_shown(self):
        missing = SystemExit("Missing /cfg/credentials.json\nDownload the Desktop app OAuth client")
        self.assertEqual(self.run_check(sign_in=missing), 1)
        out = self.out.getvalue()
        self.assertIn("ok       yt-dlp installed", out)
        self.assertIn("ok       config.toml valid", out)
        self.assertIn(
            "FAIL     Google sign-in             Missing /cfg/credentials.json Download the", out
        )
        self.assertIn("skipped  destination is a folder    no Google sign-in", out)
        self.assertIn("2 of 3 checks passed; 5 skipped.", out)

    def test_a_token_refresh_lost_to_the_network_exits_2(self):
        self.assertEqual(self.run_check(sign_in=SystemExit(2)), 2)
        self.assertIn(
            "FAIL     Google sign-in             see the message above", self.out.getvalue()
        )

    def test_an_invalid_config_is_a_failed_check(self):
        bad = SystemExit("config.toml: unknown section 'behavior'; did you mean \"behaviour\"?")
        with (
            patch.object(fetch.shutil, "which", return_value="/usr/local/bin/yt-dlp"),
            patch.object(config, "load", side_effect=bad),
            patch.object(check_auth, "drive_service") as sign_in,
            patch.object(sys, "argv", ["check_auth"]),
        ):
            self.assertEqual(check_auth.main(), 1)
        sign_in.assert_not_called()
        out = self.out.getvalue()
        self.assertIn("ok       yt-dlp installed", out)
        self.assertIn("FAIL     config.toml valid          config.toml: unknown section", out)
        self.assertIn("skipped  Google sign-in             config.toml is not usable", out)

    def test_missing_ytdlp_fails(self):
        self.assertEqual(self.run_check(ytdlp=None), 1)
        self.assertIn("FAIL     yt-dlp installed", self.out.getvalue())
        self.assertIn("brew install yt-dlp", self.out.getvalue())


class ProfileConfig(MockedServices):
    """Profile names read from config.toml."""

    def test_bad_profile_config_stops(self):
        self.cfgfile.write_text("[auth\n", encoding="utf-8")
        with self.assertRaises((ValueError, SystemExit)):
            auth._profile_from_config()


class RefreshFailures(unittest.TestCase):
    """A failed token refresh never opens a browser outside a terminal."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "credentials.json").write_text("{}")
        self.token = root / "token.json"
        self.token.write_text("{}")
        self.creds = MagicMock(valid=False, expired=True, refresh_token="r")
        self.flow = MagicMock()
        self.flow.run_local_server.return_value = MagicMock(to_json=lambda: '{"token": "new"}')
        self.sleep = self.enterContext(patch.object(auth.time, "sleep"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(auth, "_TOKEN_PATH", self.token))
        self.enterContext(patch.object(auth, "CREDENTIALS_PATH", root / "credentials.json"))
        self.enterContext(patch.object(auth, "_profile", "default"))
        self.enterContext(patch.dict(auth.os.environ, {}, clear=False))
        auth.os.environ.pop(auth.NO_BROWSER_ENV, None)
        self.enterContext(
            patch.object(auth.Credentials, "from_authorized_user_file", return_value=self.creds)
        )
        self.enterContext(
            patch.object(auth.InstalledAppFlow, "from_client_secrets_file", return_value=self.flow)
        )

    def tty(self, on: bool):
        return patch.object(auth, "can_prompt", return_value=on)

    def test_network_error_retries_then_exits_2_without_a_prompt(self):
        self.creds.refresh.side_effect = TransportError("Unable to find the server")
        with self.tty(True), self.assertRaises(SystemExit) as stop:
            auth.get_credentials()
        self.assertEqual(stop.exception.code, exits.EXIT_STOPPED)
        self.assertEqual(self.creds.refresh.call_count, auth.REFRESH_ATTEMPTS)
        self.assertEqual(self.sleep.call_count, auth.REFRESH_ATTEMPTS - 1)
        self.flow.run_local_server.assert_not_called()

    def test_network_blip_recovers_on_retry(self):
        self.creds.refresh.side_effect = [OSError("reset"), None]
        self.creds.to_json.return_value = '{"token": "fresh"}'
        self.assertIs(auth.get_credentials(), self.creds)
        self.flow.run_local_server.assert_not_called()
        self.assertEqual(json.loads(self.token.read_text())["token"], "fresh")

    def test_retryable_token_endpoint_error_is_not_a_sign_in(self):
        self.creds.refresh.side_effect = RefreshError("server error", retryable=True)
        with self.tty(True), self.assertRaises(SystemExit) as stop:
            auth.get_credentials()
        self.assertEqual(stop.exception.code, exits.EXIT_STOPPED)
        self.flow.run_local_server.assert_not_called()

    def test_revoked_token_without_a_terminal_exits_with_instructions(self):
        self.creds.refresh.side_effect = RefreshError("invalid_grant: Token has been revoked.")
        out = io.StringIO()
        with self.tty(False), redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            auth.get_credentials()
        self.assertEqual(stop.exception.code, exits.EXIT_START)
        self.assertEqual(self.creds.refresh.call_count, 1)
        self.flow.run_local_server.assert_not_called()
        self.assertIn("check-auth", out.getvalue())
        self.assertIn("invalid_grant", out.getvalue())

    def test_revoked_token_in_a_terminal_signs_in_again(self):
        self.creds.refresh.side_effect = RefreshError("invalid_grant")
        with self.tty(True):
            auth.get_credentials()
        self.flow.run_local_server.assert_called_once()
        self.assertEqual(json.loads(self.token.read_text())["token"], "new")

    def test_no_token_without_a_terminal_does_not_prompt(self):
        self.token.unlink()
        with self.tty(False), self.assertRaises(SystemExit) as stop:
            auth.get_credentials()
        self.assertEqual(stop.exception.code, exits.EXIT_START)
        self.flow.run_local_server.assert_not_called()

    def test_a_refreshed_token_that_cannot_be_saved_is_still_used(self):
        # A full disk must not stop a run whose sign-in is good.
        self.creds.refresh.return_value = None
        out = io.StringIO()
        full = OSError(28, "No space left on device")
        with redirect_stdout(out), patch.object(auth, "_write_token", side_effect=full):
            self.assertIs(auth.get_credentials(), self.creds)
        self.assertIn("Could not save the refreshed token", out.getvalue())
        self.flow.run_local_server.assert_not_called()

    def test_a_token_without_a_refresh_token_needs_a_new_sign_in(self):
        self.creds.refresh_token = None
        out = io.StringIO()
        with self.tty(False), redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            auth.get_credentials()
        self.assertEqual(stop.exception.code, exits.EXIT_START)
        self.assertIn("the saved token cannot be refreshed", out.getvalue())
        self.creds.refresh.assert_not_called()

    def test_a_missing_client_file_says_where_to_put_it(self):
        self.token.unlink()
        auth.CREDENTIALS_PATH.unlink()
        with self.tty(True), self.assertRaisesRegex(SystemExit, "Missing .*credentials.json"):
            auth.get_credentials()
        self.flow.run_local_server.assert_not_called()

    def test_can_prompt_needs_a_terminal_and_no_opt_out(self):
        tty = MagicMock(isatty=lambda: True)
        pipe = MagicMock(isatty=lambda: False)
        with patch.object(auth.sys, "stdin", tty), patch.object(auth.sys, "stdout", tty):
            self.assertTrue(auth.can_prompt())
            with patch.dict(auth.os.environ, {auth.NO_BROWSER_ENV: "1"}):
                self.assertFalse(auth.can_prompt())
        with patch.object(auth.sys, "stdin", pipe), patch.object(auth.sys, "stdout", tty):
            self.assertFalse(auth.can_prompt())
        with patch.object(auth.sys, "stdin", tty), patch.object(auth.sys, "stdout", pipe):
            self.assertFalse(auth.can_prompt())
        with patch.object(auth.sys, "stdin", None), patch.object(auth.sys, "stdout", tty):
            self.assertFalse(auth.can_prompt())


@pytest.mark.parametrize(
    "text", ['{"token": "x", ', '{"token": "x"}', "\udcff", "[]", '"x"', "null", "1", ""]
)
def test_an_unreadable_token_says_to_delete_it(text, tmp_path, monkeypatch):
    token = tmp_path / "token.json"
    token.write_text(text, encoding="utf-8", errors="surrogateescape")
    (tmp_path / "credentials.json").write_text("{}")
    monkeypatch.setattr(auth, "_TOKEN_PATH", token)
    monkeypatch.setattr(auth, "CREDENTIALS_PATH", tmp_path / "credentials.json")
    monkeypatch.setattr(auth, "_profile", "default")
    monkeypatch.setattr(auth, "can_prompt", lambda: True)
    flow = MagicMock()
    monkeypatch.setattr(auth.InstalledAppFlow, "from_client_secrets_file", flow)
    with pytest.raises(SystemExit) as stop:
        auth.get_credentials()
    message = str(stop.value.code)
    assert "The saved Google token for profile 'default' cannot be read" in message
    assert str(token) in message
    assert "Delete that file" in message
    assert "check-auth" in message
    flow.assert_not_called()  # no sign-in over a token that may be fine once restored
