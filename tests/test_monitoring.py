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
    # Never the real config.toml of whoever runs the tests.
    monkeypatch.setattr(watchdog.config_mod, "CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(
        watchdog.config_mod,
        "alert_command",
        lambda path=tmp_path / "config.toml", real=watchdog.config_mod.alert_command: real(path),
    )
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
                "entries": {
                    "a": {"status": "completed", "drive_file_id": "d1"},
                    "b": {"status": "failed"},
                },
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
        watchdog.alert('Title "x"', 'Message "y"', ["notify", "--title", "yt2drive"])
    assert calls == [["notify", "--title", "yt2drive", 'Message "y"']]
    assert "Message" in (state / "ALERT.txt").read_text()


def test_watchdog_runs_nothing_unless_an_alert_command_is_set(state):
    with (
        patch.object(watchdog.subprocess, "run") as run,
        redirect_stdout(io.StringIO()),
    ):
        watchdog.alert("Title", "Message")
        watchdog.alert("Title", "Message", [])
    run.assert_not_called()
    assert (state / "ALERT.txt").read_text().count("Message") == 2


def test_a_failing_alert_command_is_reported_not_raised(state):
    with redirect_stdout(io.StringIO()) as out:
        watchdog.alert("Title", "Message", [str(state / "no-such-program")])
    assert "alert_command failed" in out.getvalue()
    assert "Message" in (state / "ALERT.txt").read_text()


def test_the_watchdog_reads_its_alert_command_from_config(state):
    cfg = state / "config.toml"
    assert watchdog.config_mod.alert_command(cfg) == []  # no config.toml at all
    cfg.write_text('[watchdog]\nalert_command = ["say"]\n', encoding="utf-8")
    assert watchdog.config_mod.alert_command(cfg) == ["say"]
    cfg.write_text('[auth]\naccount = "home"\n', encoding="utf-8")
    assert watchdog.config_mod.alert_command(cfg) == []
    for bad in ('"say"', "[1]", '[""]'):
        cfg.write_text(f"[watchdog]\nalert_command = {bad}\n", encoding="utf-8")
        with pytest.raises(SystemExit, match="alert_command must be a list of strings"):
            watchdog.config_mod.alert_command(cfg)
    cfg.write_text('[watchdog]\nalert_comand = ["say"]\n', encoding="utf-8")
    with pytest.raises(SystemExit, match='did you mean "alert_command"'):
        watchdog.config_mod.alert_command(cfg)


def test_the_watchdog_passes_its_alert_command_to_each_alert(state):
    (state / "config.toml").write_text('[watchdog]\nalert_command = ["say"]\n', encoding="utf-8")
    alerts, out = _watch([set()], state)
    assert alerts == ["All processes stopped — finished or crashed"]
    assert "and to say (alert_command)" in out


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
        patch.object(status, "running", return_value="4321"),
        patch("sys.argv", ["watchdog", "--interval", "1"]),
        redirect_stdout(io.StringIO()) as out,
    ):
        assert watchdog.main() == 130  # stopped with Ctrl-C
    assert "watchdog stopped (runs are unaffected)" in out.getvalue()
    assert alert.call_count == 1
    assert "Supervisor died" in alert.call_args.args[1]
    rearm = next(line for line in out.getvalue().splitlines() if "re-arm:" in line)
    assert "-m yt2drive.queue --apply --wait-for-pid 4321 " in rearm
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
    for call in alert.call_args_list:
        assert call.args[2] == watchdog.config_mod.alert_command()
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
    base = NS(account="home", account_email="", file_format="txt")
    job = {"name": "A", "folder_id": "FOLDER0001", "playlist_url": "u"}
    # ps prints the arguments joined by spaces; the empty email vanishes.
    line = " ".join(a for a in queue_mod.child_command(job, base, ["--quiet"]) if a)
    assert status.matches(status.QUEUE_WORKER, line) and status.matches(status.WORKER, line)
    assert not status.matches(status.QUEUE_WORKER, "/venv/bin/yt2drive sync --apply")
    assert status.matches(status.WORKER, "/venv/bin/yt2drive sync --apply --limit 3")
    assert status.matches(status.WORKER, "python -m yt2drive sync --apply")


@pytest.mark.parametrize(
    "line",
    [
        "/venv/bin/python /venv/bin/yt2drive sync --apply --limit 5",
        "/venv/bin/python /venv/bin/yt2drive sync --limit 5 --apply",
        "/venv/bin/python /venv/bin/yt2drive sync -v --apply",
        "/venv/bin/python /venv/bin/yt2drive sync --manifest a.json --app",
        "python3 -u -m yt2drive sync --quiet --apply",
        "python3 -m yt2drive.sync -v --apply --manifest b.json",
        r"C:\venv\Scripts\yt2drive.exe sync -v --apply",
    ],
)
def test_a_sync_run_is_found_whatever_the_order_of_its_options(line):
    assert status.matches(status.WORKER, line)
    assert not status.matches(status.SUPERVISOR, line)


@pytest.mark.parametrize(
    "line",
    [
        "/venv/bin/yt2drive sync",  # a dry run writes nothing
        "/venv/bin/yt2drive sync --fetch -v",
        "/venv/bin/yt2drive sync -- --apply",  # after --, not an option
        "/venv/bin/yt2drive status --watch",
        "/venv/bin/yt2drive export --apply --manifest m.json --out x",
        "vim notes-about-yt2drive.txt --apply",
        "python3 -m pytest tests/test_sync.py --apply",
    ],
)
def test_other_command_lines_are_not_a_sync_run(line):
    assert not status.matches(status.WORKER, line)


def test_a_queue_is_found_whatever_the_order_of_its_options():
    for line in (
        "/venv/bin/yt2drive queue --apply",
        "/venv/bin/yt2drive queue -v --apply",
        "python -u -m yt2drive queue --wait-for-pid 42 --apply",
        "python -u -m yt2drive.queue --quiet --apply",
    ):
        assert status.matches(status.SUPERVISOR, line), line
        assert status.matches(status.ANY_SUPERVISOR, line), line
    assert status.matches(status.ANY_SUPERVISOR, "/venv/bin/yt2drive queue")
    assert not status.matches(status.SUPERVISOR, "/venv/bin/yt2drive queue -v")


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

    def run(cmd, **_):
        if cmd[0] == "pgrep":
            return NS(stdout="42\n43\n")
        return NS(
            stdout="  42 /venv/bin/yt2drive status\n  43 /venv/bin/yt2drive sync -v --apply\n"
        )

    with patch.object(status.subprocess, "run", side_effect=run) as calls:
        assert status.running(status.WORKER) == "43"
        assert watchdog.alive(status.WORKER)
        assert not watchdog.alive(status.ANY_SUPERVISOR)
    pgreps = [c.args[0] for c in calls.call_args_list if c.args[0][0] == "pgrep"]
    assert pgreps and all(c[:3] == ["pgrep", "-u", str(os.getuid())] for c in pgreps)
    ps = next(c.args[0] for c in calls.call_args_list if c.args[0][0] == "ps")
    assert ps[-1] == "42,43"


def test_status_names_the_manifest_of_a_run_found_out_of_order():
    with patch.object(
        status, "processes", return_value=[("7", "yt2drive sync -v --apply --manifest b.json")]
    ):
        assert status.current_manifest() == "b.json"
    with patch.object(status, "processes", return_value=[("7", "yt2drive sync --apply")]):
        assert status.current_manifest() == ""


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


def test_watchdog_warns_once_per_stall_and_again_after_a_recovery(state):
    # Minutes since the last save, at each check; the threshold is 10.
    ages = iter([1, 11, 12, 1, 11])
    with (
        patch.object(watchdog, "can_list_processes", return_value=True),
        patch.object(watchdog, "alive", side_effect=lambda kind: kind == status.WORKER),
        patch.object(watchdog, "newest_manifest_age", side_effect=lambda: next(ages)),
        patch.object(watchdog.time, "sleep", side_effect=[None] * 4 + [KeyboardInterrupt]),
        patch.object(status, "running", return_value="4321"),
        patch.object(watchdog, "alert") as alert,
        patch("sys.argv", ["watchdog", "--stall", "10"]),
        redirect_stdout(io.StringIO()),
    ):
        assert watchdog.main() == 130
    said = [c.args[1] for c in alert.call_args_list if "hung" in c.args[1]]
    assert said == ["No manifest write for 11 minutes — possibly hung"] * 2


def test_an_alert_still_reaches_the_command_when_its_file_cannot_be_written(state, capsys):
    (state / "ALERT.txt").mkdir()  # cannot be opened as a file
    with patch.object(watchdog.subprocess, "run") as command:
        watchdog.alert("yt2drive", "Supervisor died", ["notify-send"])
    assert command.call_args.args[0] == ["notify-send", "Supervisor died"]
    assert "Supervisor died" in capsys.readouterr().out


def test_ctrl_c_with_the_error_output_closed_still_exits_130(monkeypatch):
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr("sys.stderr", closed)
    assert plog.interrupted("yt2drive sync") == 130


def test_a_log_that_cannot_be_read_has_no_position(tmp_path):
    assert status.log_position(tmp_path / "absent.log") == ""
    assert status.log_position(tmp_path) == ""  # a folder: reading it fails
    (tmp_path / "new.log").write_text("starting\n", encoding="utf-8")
    assert status.log_position(tmp_path / "new.log") == ""
