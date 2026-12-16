"""
check_auth.py - first-run check of credentials and the destination folder.

Reports, one line each, what was checked, what was skipped and why:
that yt-dlp is installed, which Google account the token belongs to, that the destination is a
folder this account can add files to, and, when the folder holds a
Google Doc, that the Docs API can read it. Read-only: it creates and
changes nothing in Drive (a first run may write the local token file).

Reads the account profile and destination folder from config.toml.

    python -m tools.check_auth
"""

import argparse
import sys

from yt2drive.pipeline import auth, fetch, paths
from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline.auth import docs_service, drive_service
from yt2drive.pipeline.drive import q_literal

FOLDER_MIME = "application/vnd.google-apps.folder"
DOC_MIME = "application/vnd.google-apps.document"


def main() -> int:
    argparse.ArgumentParser(description=__doc__.split("\n\n")[1]).parse_args()
    cfg = config_mod.load()
    auth.set_profile(cfg.account)
    results = []  # (status, check, detail); status is ok | FAIL | skipped

    ytdlp = fetch.ytdlp_path()
    results.append(
        ("ok", "yt-dlp installed", ytdlp)
        if ytdlp
        else ("FAIL", "yt-dlp installed", fetch.YTDLP_MISSING)
    )

    print(f"Config and tokens: {paths.CONFIG_DIR}\nManifests: {paths.STATE_DIR}")
    print(
        f"Profile '{cfg.account}' (token: {auth.token_path().name}). "
        "A browser window may open on first use."
    )
    drive = drive_service()

    who = auth.signed_in_email(drive)
    if cfg.account_email:
        results.append(
            (
                "ok" if who == cfg.account_email else "FAIL",
                "signed-in account",
                f"{who}"
                + ("" if who == cfg.account_email else f" (config expects {cfg.account_email})"),
            )
        )
    else:
        results.append(
            ("ok", "signed-in account", f"{who} (set auth.email in config.toml to enforce it)")
        )

    meta = (
        drive.files()
        .get(fileId=cfg.folder_id, fields="name,mimeType,capabilities(canAddChildren)")
        .execute()
    )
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

    resp = (
        drive.files()
        .list(
            q=f"{q_literal(cfg.folder_id)} in parents and trashed = false",
            fields="files(id,name,mimeType)",
            pageSize=100,
        )
        .execute()
    )
    files = resp.get("files", [])
    docs = [f for f in files if f["mimeType"] == DOC_MIME]
    results.append(
        (
            "ok",
            "list folder contents",
            f"first page: {len(files)} items, {len(docs)} Google Docs (a sample, not a count)",
        )
    )

    if docs:
        doc = docs_service().documents().get(documentId=docs[0]["id"]).execute()
        paras = sum(1 for el in doc.get("body", {}).get("content", []) if "paragraph" in el)
        results.append(("ok", "Docs API read", f"'{docs[0]['name'][:40]}', {paras} paragraphs"))
    else:
        results.append(
            ("skipped", "Docs API read", "no Google Doc in the first page of the folder")
        )
    results.append(("skipped", "write test", "never done here: a check must not create files"))

    print()
    for status, check, detail in results:
        print(f"  {status:8s} {check:26s} {detail}")
    failed = [r for r in results if r[0] == "FAIL"]
    ran = sum(1 for r in results if r[0] != "skipped")
    print(f"\n{ran - len(failed)} of {ran} checks passed; {len(results) - ran} skipped.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
