"""
check_auth.py - first-run check of credentials and the destination folder.

Reports, one line each, what was checked, what was skipped and why:
that yt-dlp is installed, which Google account the token belongs to, that the destination is a
folder this account can add files to, and, when the folder holds a
Google Doc, that the Docs API can read it. Read-only: it creates and
changes nothing in Drive (a first run may write the local token file).

Reads the account profile and destination folder from config.toml. A
check that fails (an invalid config.toml, no credentials.json, a wrong
folder ID, no access) is a FAIL line, the checks that depend on it are
listed as skipped, and the checks made before it are still shown.

    yt2drive check-auth

Exit status:
  0    every check that ran passed
  1    a bad command line, or a check failed
  2    the Google token could not be refreshed because of the network;
       try again later
  130  interrupted (Ctrl-C)
"""

import sys

from googleapiclient.errors import HttpError

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import auth, fetch, paths
from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.auth import docs_service, drive_service
from yt2drive.pipeline.drive import q_literal
from yt2drive.pipeline.exits import EXIT_OK, EXIT_START, EXIT_STOPPED
from yt2drive.pipeline.resilience import with_retry

FOLDER_MIME = "application/vnd.google-apps.folder"
DOC_MIME = "application/vnd.google-apps.document"


@plog.handles_ctrl_c("yt2drive check-auth")
def main() -> int:
    args_mod.command_parser(
        "Check yt-dlp, config.toml, the account and the folder.", __doc__
    ).parse_args()
    results = []  # (status, check, detail); status is ok | FAIL | skipped

    ytdlp = fetch.ytdlp_path()
    results.append(
        ("ok", "yt-dlp installed", ytdlp)
        if ytdlp
        else ("FAIL", "yt-dlp installed", fetch.YTDLP_MISSING)
    )
    print(f"Config and tokens: {paths.CONFIG_DIR}\nManifests: {paths.STATE_DIR}", flush=True)

    try:
        cfg = config_mod.load()
    except SystemExit as exc:
        results.append(("FAIL", "config.toml valid", _one_line(exc)))
        return _report(results, "config.toml is not usable")
    results.append(("ok", "config.toml valid", str(config_mod.CONFIG_PATH)))

    auth.set_profile(cfg.account)
    print(
        f"Profile '{cfg.account}' (token: {auth.token_path().name}). "
        "A browser window may open on first use.",
        flush=True,
    )
    try:
        drive = drive_service()
    except SystemExit as exc:
        # No credentials.json, an unreadable token, or a sign-in that needs
        # a terminal: the reason is the message (or was logged just now).
        results.append(("FAIL", "Google sign-in", _one_line(exc) or "see the message above"))
        code = EXIT_STOPPED if exc.code == EXIT_STOPPED else EXIT_START
        return _report(results, "no Google sign-in", code)
    results.append(("ok", "Google sign-in", f"profile '{cfg.account}'"))

    def attempt(check: str, call, hint: str = ""):
        """call() with retries; on failure, a FAIL line for check and None."""
        try:
            return with_retry(call, label=check)
        except Exception as exc:
            results.append(("FAIL", check, _failure(exc) + (f"; {hint}" if hint else "")))
            return None

    about = attempt(
        "signed-in account",
        lambda: drive.about().get(fields="user(emailAddress)").execute(),
    )
    if about is not None:
        who = about.get("user", {}).get("emailAddress", "").lower()
        if not cfg.account_email:
            detail = f"{who} (set auth.email in config.toml to enforce it)"
        elif who != cfg.account_email:
            detail = f"{who} (config expects {cfg.account_email})"
        else:
            detail = who
        ok = not cfg.account_email or who == cfg.account_email
        results.append(("ok" if ok else "FAIL", "signed-in account", detail))

    meta = attempt(
        "destination is a folder",
        lambda: (
            drive.files()
            .get(
                fileId=cfg.folder_id,
                fields="name,mimeType,capabilities(canAddChildren)",
                supportsAllDrives=True,
            )
            .execute()
        ),
        hint=f"check destination.folder_id ({cfg.folder_id}) in config.toml and that "
        "this account can open it",
    )
    if meta is None:
        for check in ("can add files to it", "list folder contents", "Docs API read"):
            results.append(("skipped", check, "the folder could not be read"))
    else:
        is_folder = meta.get("mimeType") == FOLDER_MIME
        results.append(
            (
                "ok" if is_folder else "FAIL",
                "destination is a folder",
                f"{meta.get('name')} ({meta.get('mimeType')})",
            )
        )
        can_add = meta.get("capabilities", {}).get("canAddChildren")
        results.append(
            (
                "ok" if can_add else "FAIL",
                "can add files to it",
                "yes" if can_add else "no: --apply runs will be refused",
            )
        )
        _check_contents(cfg.folder_id, drive, results, attempt)
    results.append(("skipped", "write test", "never done here: a check must not create files"))
    return _report(results)


# The checks that need a usable config.toml, then a Google sign-in.
AFTER_CONFIG = ("Google sign-in",)
AFTER_SIGN_IN = (
    "signed-in account",
    "destination is a folder",
    "can add files to it",
    "list folder contents",
    "Docs API read",
)


def _report(results: list, stopped: str = "", code: int = EXIT_START) -> int:
    """Print every check, with the ones a failure stopped as skipped.

    Returns 0 when every check that ran passed, else code (1, or 2 for a
    sign-in that failed on the network).
    """
    if stopped:
        later = AFTER_SIGN_IN if stopped == "no Google sign-in" else AFTER_CONFIG + AFTER_SIGN_IN
        results += [("skipped", check, stopped) for check in later]
    print()
    for status, check, detail in results:
        print(f"  {status:8s} {check:26s} {detail}")
    failed = [r for r in results if r[0] == "FAIL"]
    ran = sum(1 for r in results if r[0] != "skipped")
    print(
        f"\n{ran - len(failed)} of {ran} checks passed; {len(results) - ran} skipped.", flush=True
    )
    return code if failed else EXIT_OK


def _one_line(exc: SystemExit) -> str:
    """A SystemExit's message on one line ("" for a bare exit status)."""
    if isinstance(exc.code, str):
        return " ".join(line.strip() for line in exc.code.splitlines() if line.strip())
    return ""


def _check_contents(folder_id, drive, results, attempt) -> None:
    resp = attempt(
        "list folder contents",
        lambda: (
            drive.files()
            .list(
                q=f"{q_literal(folder_id)} in parents and trashed = false",
                fields="files(id,name,mimeType)",
                pageSize=100,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        ),
    )
    if resp is None:
        results.append(("skipped", "Docs API read", "the folder could not be listed"))
        return
    files = resp.get("files", [])
    docs = [f for f in files if f["mimeType"] == DOC_MIME]
    results.append(
        (
            "ok",
            "list folder contents",
            f"first page: {len(files)} items, {len(docs)} Google Docs (a sample, not a count)",
        )
    )
    if not docs:
        results.append(
            ("skipped", "Docs API read", "no Google Doc in the first page of the folder")
        )
        return
    doc = attempt(
        "Docs API read",
        lambda: docs_service().documents().get(documentId=docs[0]["id"]).execute(),
    )
    if doc is not None:
        paras = sum(1 for el in doc.get("body", {}).get("content", []) if "paragraph" in el)
        results.append(("ok", "Docs API read", f"'{docs[0]['name'][:40]}', {paras} paragraphs"))


def _failure(exc: Exception) -> str:
    """One line saying why a check failed."""
    if isinstance(exc, HttpError):
        status = getattr(exc.resp, "status", "?")
        return f"HTTP {status}: {exc.reason}"[:160]
    return f"{type(exc).__name__}: {exc}"[:160]


if __name__ == "__main__":
    sys.exit(main())
