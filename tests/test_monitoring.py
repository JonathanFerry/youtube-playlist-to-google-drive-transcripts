"""status, watchdog, folder-lock discovery and log verbosity."""

from __future__ import annotations

import io
import json
import logging
import os
import sys
import time
from contextlib import redirect_stdout
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from yt2drive import queue as queue_mod
from yt2drive.pipeline import lock
from yt2drive.pipeline import log as plog
from yt2drive.tools import status, watchdog


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(status, "STATE_DIR", tmp_path)
    monkeypatch.setattr(lock, "LOCK_DIR", tmp_path / ".locks")
    monkeypatch.setattr(watchdog, "STATE_DIR", tmp_path)
    (tmp_path / ".locks").mkdir()
    return tmp_path


def write_lock(state, name, pid, label):
    (state / ".locks" / f"{name}.lock").write_text(
        json.dumps({"pid": pid, "label": label, "started": "2026-12-16T10:00:00+00:00"})
    )


def test_held_locks_lists_only_live_processes(state):
    write_lock(state, "LIVEFOLDER01", os.getpid(), "alpha.json")
    write_lock(state, "DEADFOLDER01", 999999, "beta.json")
    (state / ".locks" / "BROKEN00001.lock").write_text("not json")
    with patch.object(lock, "_pid_alive", side_effect=lambda pid: pid == os.getpid()):
        held = lock.held_locks()
    assert [h["label"] for h in held] == ["alpha.json"]


def test_status_shows_locks_and_the_active_manifest(state):
    write_lock(state, "LIVEFOLDER01", os.getpid(), "alpha.json")
    (state / "alpha.json").write_text(
        json.dumps(
            {
                "entry_count": 2,
                "updated_at": "2026-12-16T10:11:12+00:00",
                "entries": {"a": {"status": "completed"}, "b": {"status": "failed"}},
            }
        )
    )
    logs = state / "logs"
    logs.mkdir()
    (logs / "queue.log").write_text("[1/4] One\n[3/4] Three\n")
    with (
        patch.object(
            status,
            "running",
            side_effect=lambda p: "123" if p in (status.WORKER, status.QUEUE_WORKER) else None,
        ),
        patch.object(status, "can_list_processes", return_value=True),
        patch.object(status, "current_manifest", return_value=""),
        patch.object(status, "manifest_paths", return_value=[state / "alpha.json"]),
        redirect_stdout(io.StringIO()) as out,
    ):
        status.snapshot()
    text = out.getvalue()
    assert "worker      running  alpha.json" in text
    assert "nothing will start after it" in text
    assert "FOLDER LOCKS" in text and "alpha.json" in text
    assert "alpha              2 seen       1 ok (50.0%)" in text
    assert "failed=1" in text
    assert "CURRENT JOB   3/4 (75%)   [queue.log]" in text


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="files have an owner uid only on POSIX")
def test_status_ignores_tmp_logs_from_other_users(state, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("tmp")
    mine, theirs = tmp / "queue_a.log", tmp / "queue_b.log"
    mine.write_text("x")
    theirs.write_text("x")
    real_stat = os.stat

    class Fake:
        def __init__(self, p):
            self.p = p

        def glob(self, pattern):
            return [mine, theirs]

    def owner(path, *a, **k):
        st = real_stat(path, *a, **k)
        if str(path) == str(theirs):
            return os.stat_result((st.st_mode, 0, 0, 0, os.getuid() + 1, *st[5:]))
        return st

    with patch.object(status, "Path", Fake), patch("pathlib.Path.stat", lambda p: owner(p)):
        found = status.run_logs()
    assert mine in found and theirs not in found


def test_log_position():
    assert status.log_position(status.Path("/nonexistent/queue.log")) == ""


def test_watchdog_alert_passes_text_as_arguments(state):
    calls = []
    with (
        patch.object(watchdog.subprocess, "run", side_effect=lambda cmd, **k: calls.append(cmd)),
        redirect_stdout(io.StringIO()),
    ):
        watchdog.alert('Title "x"', 'Message "y"', "spoken")
    osascript = calls[0]
    assert osascript[-2:] == ['Message "y"', 'Title "x"']
    assert all('"y"' not in part for part in osascript[:-2])
    assert "Message" in (state / "ALERT.txt").read_text()


def test_watchdog_reports_a_broken_chain_once(state):
    ticks = iter([None, KeyboardInterrupt()])

    def sleep(_):
        nxt = next(ticks)
        if nxt:
            raise nxt

    with (
        patch.object(watchdog, "can_list_processes", return_value=True),
        patch.object(
            watchdog, "alive", side_effect=lambda p: p in (status.WORKER, status.QUEUE_WORKER)
        ),
        patch.object(watchdog, "newest_manifest_age", return_value=1.0),
        patch.object(watchdog.time, "sleep", sleep),
        patch.object(watchdog, "alert") as alert,
        patch.object(watchdog, "LOG_DIR", state / "logs"),
        patch("sys.argv", ["watchdog", "--interval", "1"]),
        redirect_stdout(io.StringIO()) as out,
    ):
        assert watchdog.main() == 130  # stopped with Ctrl-C
    assert "watchdog stopped (runs are unaffected)" in out.getvalue()
    assert alert.call_count == 1
    assert "Supervisor died" in alert.call_args.args[1]
    rearm = next(line for line in out.getvalue().splitlines() if "re-arm:" in line)
    assert "-m yt2drive.queue --apply --wait-for-pid" in rearm
    assert str(state / "logs" / "queue_next.log") in rearm


def _watch(states, state_dir):
    """Run the watchdog over one check per item of states: the set of
    patterns alive at that check. Returns (alerts, output)."""
    checks = iter(states)
    current: set = next(checks)

    def sleep(_):
        nonlocal current
        current = next(checks, None)
        if current is None:
            raise KeyboardInterrupt

    with (
        patch.object(watchdog, "can_list_processes", return_value=True),
        patch.object(watchdog, "alive", side_effect=lambda p: p in current),
        patch.object(watchdog, "newest_manifest_age", return_value=1.0),
        patch.object(watchdog.time, "sleep", sleep),
        patch.object(watchdog, "alert") as alert,
        patch.object(watchdog, "LOG_DIR", state_dir / "logs"),
        patch("sys.argv", ["watchdog", "--interval", "1"]),
        redirect_stdout(io.StringIO()) as out,
    ):
        assert watchdog.main() == 130
    return [c.args[1] for c in alert.call_args_list], out.getvalue()


def test_watchdog_is_quiet_about_a_sync_run_on_its_own(state):
    alerts, out = _watch([{status.WORKER}] * 3, state)
    assert alerts == []
    assert "] ok  worker=y supervisor=n" in out
    assert "re-arm" not in out


def test_watchdog_reports_a_queue_whose_supervisor_dies(state):
    supervisor = watchdog.ANY_SUPERVISOR
    # A queue's job that does not look like one (an older queue, say): the
    # supervisor seen at the first check is what makes it a queue.
    alerts, _ = _watch([{status.WORKER, supervisor}, {status.WORKER}, {status.WORKER}], state)
    assert [a for a in alerts if "Supervisor died" in a] == [
        "Supervisor died — nothing will run after this job"
    ]


def test_status_does_not_warn_about_a_sync_run_on_its_own(state):
    with (
        patch.object(
            status, "running", side_effect=lambda p: "123" if p == status.WORKER else None
        ),
        patch.object(status, "can_list_processes", return_value=True),
        patch.object(status, "current_manifest", return_value="m.json"),
        patch.object(status, "manifest_paths", return_value=[]),
        redirect_stdout(io.StringIO()) as out,
    ):
        status.snapshot()
    assert "supervisor  none (a single sync run, not a queue)" in out.getvalue()
    assert "nothing will start after it" not in out.getvalue()


def test_the_queue_worker_pattern_matches_the_queues_command_line():
    import re

    base = NS(account="home", account_email="", file_format="txt")
    job = {"name": "A", "folder_id": "FOLDER0001", "playlist_url": "u"}
    line = " ".join(queue_mod.child_command(job, base))
    assert re.search(status.QUEUE_WORKER, line) and re.search(status.WORKER, line)
    assert not re.search(status.QUEUE_WORKER, "/venv/bin/yt2drive sync --apply")
    assert re.search(status.WORKER, "/venv/bin/yt2drive sync --apply --limit 3")
    assert re.search(status.WORKER, "python -m yt2drive sync --apply")


def test_watchdog_alerts_when_everything_stops(state):
    with (
        patch.object(watchdog, "can_list_processes", return_value=True),
        patch.object(watchdog, "alive", return_value=False),
        patch.object(watchdog, "newest_manifest_age", return_value=0.0),
        patch.object(watchdog.time, "sleep", side_effect=KeyboardInterrupt),
        patch.object(watchdog, "alert") as alert,
        patch("sys.argv", ["watchdog"]),
        redirect_stdout(io.StringIO()),
    ):
        watchdog.main()
    assert "All processes stopped" in alert.call_args.args[1]


@pytest.fixture
def restore_level():
    yield
    plog.configure()


@pytest.mark.parametrize(
    ("flags", "shown"),
    [
        ((False, False), ["info", "warning"]),
        ((False, True), ["warning"]),
        ((True, False), ["debug", "info", "warning"]),
    ],
)
def test_verbosity(flags, shown, restore_level):
    plog.configure(*flags)
    log = plog.get("test")
    with redirect_stdout(io.StringIO()) as out:
        log.debug("debug")
        log.info("info")
        log.warning("warning")
    assert out.getvalue().split() == shown


def test_default_level_is_info():
    assert plog.get().getEffectiveLevel() == logging.INFO


def test_queue_passes_verbosity_to_each_job():
    base = NS(account="home", account_email="", file_format="txt")
    job = {"name": "A", "folder_id": "FOLDER0001", "playlist_url": "u"}
    cmd = queue_mod.child_command(job, base, plog.child_flags(NS(verbose=False, quiet=True)))
    assert cmd[2:5] == ["-m", "yt2drive.sync", "--apply"] and cmd[-1] == "--quiet"
    assert queue_mod.child_command(job, base)[-1] != "--quiet"


def test_newest_manifest_age(state):
    p = state / "m.json"
    p.write_text("{}")
    os.utime(p, (time.time() - 600, time.time() - 600))
    with patch("yt2drive.tools.status.manifest_paths", return_value=[p]):
        assert 9 < watchdog.newest_manifest_age() < 11


def test_watchdog_without_pgrep_stops_with_a_message(monkeypatch, capsys):
    from yt2drive.tools import watchdog

    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(SystemExit, match="needs pgrep"):
        watchdog.alive("x")
    monkeypatch.setattr(sys, "argv", ["watchdog"])
    assert watchdog.main() == 1
    assert "needs pgrep" in capsys.readouterr().out


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX user ids")
def test_process_checks_see_only_this_users_processes():
    from yt2drive.tools import status, watchdog

    with patch.object(status.subprocess, "run", return_value=NS(stdout="42\n")) as run:
        assert status.running("x") == "42"
        assert watchdog.alive("x")
    for call in run.call_args_list:
        assert call.args[0][:3] == ["pgrep", "-u", str(os.getuid())]


def test_status_and_watchdog_without_user_ids(state, monkeypatch, capsys):
    # Windows has no os.getuid, and no pgrep unless one was installed.
    monkeypatch.delattr(os, "getuid", raising=False)
    assert status.pgrep("x") == ["pgrep", "-f", "x"]
    monkeypatch.setenv("PATH", str(state / "empty"))
    assert status.running("x") is None
    assert status.run_logs() == []
    with patch.object(status, "manifest_paths", return_value=[]):
        status.snapshot()
    out = capsys.readouterr().out
    assert "not shown: needs pgrep" in out
    assert "NOT RUNNING" not in out
    with pytest.raises(SystemExit, match="needs pgrep"):
        watchdog.alive("x")


def test_status_command_runs_without_user_ids(state, monkeypatch, capsys):
    from yt2drive import cli

    monkeypatch.delattr(os, "getuid", raising=False)
    with patch.object(status, "manifest_paths", return_value=[]):
        assert cli.main(["status"]) == 0
    assert "PROCESSES" in capsys.readouterr().out


def test_watchdog_alert_file_is_utf8(state, monkeypatch):
    from tests.support import legacy_locale

    with (
        legacy_locale(),
        patch.object(watchdog.subprocess, "run"),
        redirect_stdout(io.StringIO()),
    ):
        watchdog.alert("Title", "Stopped on 日本語のタイトル", "spoken")
    assert "日本語のタイトル" in (state / "ALERT.txt").read_text(encoding="utf-8")


def test_redirected_output_is_utf8_on_windows():
    legacy = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    plog.utf8_output([legacy], windows=True)
    legacy.write("日本語")
    legacy.flush()
    assert legacy.buffer.getvalue() == "日本語".encode()


def test_other_output_keeps_its_encoding_and_does_not_crash():
    utf8 = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    plog.utf8_output([utf8], windows=False)
    assert (utf8.encoding, utf8.errors) == ("utf-8", "strict")
    latin = io.TextIOWrapper(io.BytesIO(), encoding="latin-1")
    plog.utf8_output([latin], windows=False)
    latin.write("Café 日本")
    latin.flush()
    assert latin.buffer.getvalue() == "Café ??".encode("latin-1")


def test_ascii_output_with_surrogateescape_does_not_drop_lines():
    # stdout under LC_ALL=C with PYTHONUTF8=0.
    ascii_out = io.TextIOWrapper(
        io.BytesIO(), encoding="ascii", errors="surrogateescape", newline="\n"
    )
    plog.utf8_output([ascii_out], windows=False)
    assert ascii_out.errors == "replace"
    ascii_out.write("[1/1] 日本語 Café\n")
    ascii_out.flush()
    assert ascii_out.buffer.getvalue() == b"[1/1] ??? Caf?\n"


def test_a_log_line_is_written_even_to_a_stream_that_cannot_hold_it():
    strict = io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict", newline="\n")
    with patch.object(sys, "stdout", strict), patch.object(logging, "raiseExceptions", True):
        plog.get("test").warning("[2/9] 日本語")
    strict.flush()
    assert strict.buffer.getvalue() == b"[2/9] ???\n"
