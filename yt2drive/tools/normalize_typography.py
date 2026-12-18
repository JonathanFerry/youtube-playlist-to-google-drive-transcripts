"""
normalize_typography.py - apply the canonical typography to a folder.

New uploads are formatted at write time, so this is only needed for
documents created before that existed, or to repair manual edits.

Font and size alone are not enough. Converting plain text to a Google Doc
applies the default NORMAL_TEXT style, which carries 1.15 line spacing and
space after each paragraph. Those survive a font change, which is why
manually reformatted documents end up loosely spaced.

Only Google Docs have typography. Plain-text and Markdown files in the
folder are counted and left alone.

    yt2drive normalize-typography                    # dry run
    yt2drive normalize-typography --apply
    yt2drive normalize-typography --folder-id XXX

Exit status:
  0    done
  1    could not start: a bad command line or config, the token belongs
       to another account, or the folder was not found or this account
       has no permission for it (one line naming its ID)
  2    a temporary failure: the network, a Drive outage, a rate limit or
       quota that outlasted the retries, or a token refresh that failed
       on the network; one line, try again later
  3    another run holds the folder
  4    finished, but a document could not be checked or styled; run again
       to retry
  130  interrupted (Ctrl-C)
"""

from __future__ import annotations

import sys

from yt2drive.pipeline import args as args_mod
from yt2drive.pipeline import auth
from yt2drive.pipeline import config as config_mod
from yt2drive.pipeline import drive as drive_mod
from yt2drive.pipeline import format as fmt
from yt2drive.pipeline import log as plog
from yt2drive.pipeline.auth import docs_service, drive_service
from yt2drive.pipeline.drive import DOC_MIME, list_docs
from yt2drive.pipeline.exits import EXIT_OK, EXIT_PARTIAL, EXIT_START
from yt2drive.pipeline.lock import run_locked
from yt2drive.pipeline.resilience import QuotaExhausted, stops_on_outage, with_retry


def _effective(own: dict, named: dict, kind: str, style_type: str) -> dict:
    """A style with inherited values filled in.

    The Docs API leaves inherited properties unset: a paragraph inherits
    from its named style, and every named style from NORMAL_TEXT.
    """
    merged: dict = {}
    for layer in (named.get("NORMAL_TEXT", {}), named.get(style_type, {})):
        merged.update(layer.get(kind, {}))
    merged.update(own)
    return merged


def _size(dim: dict | None) -> float | None:
    """A Dimension's size in points; a Dimension without a magnitude is 0."""
    if dim is None:
        return None
    return dim.get("magnitude", 0)


def audit(docs_api, file_id: str) -> list[str]:
    """Report which typography properties are non-compliant.

    Values are the effective ones, inherited from the named styles where
    a paragraph or run leaves them unset. A converted Doc that was never
    styled inherits 1.15 spacing and Arial 11 from NORMAL_TEXT and is
    reported. A property that resolves to no value at all is reported too.

    Every paragraph is checked, including the trailing empty one. It is
    invisible in the rendered document but Cmd+A selects it, so a stale
    Arial 11 there makes the toolbar show blank font and size fields.
    The body's final newline cannot be styled (the API refuses a range
    that includes it), so only explicit values are checked on that run.
    """
    doc = with_retry(
        lambda: docs_api.documents().get(documentId=file_id).execute(), label="docs get"
    )
    named = {s.get("namedStyleType"): s for s in doc.get("namedStyles", {}).get("styles", [])}
    content = doc.get("body", {}).get("content", [])
    body_end = max((el.get("endIndex", 0) for el in content), default=0)
    issues = set()

    for element in content:
        para = element.get("paragraph")
        if not para:
            continue

        own = para.get("paragraphStyle", {})
        style_type = own.get("namedStyleType", "NORMAL_TEXT")
        style = _effective(own, named, "paragraphStyle", style_type)
        if style.get("lineSpacing") != fmt.LINE_SPACING:
            issues.add("line spacing")
        for key, want in (("spaceAbove", fmt.SPACE_ABOVE_PT), ("spaceBelow", fmt.SPACE_BELOW_PT)):
            if _size(style.get(key)) != want:
                issues.add("paragraph spacing")

        for run in para.get("elements", []):
            text_run = run.get("textRun")
            if text_run is None:
                continue
            ts = text_run.get("textStyle", {})
            final_newline = text_run.get("content") == "\n" and run.get("endIndex") == body_end
            eff = ts if final_newline else _effective(ts, named, "textStyle", style_type)
            fam = eff.get("weightedFontFamily", {}).get("fontFamily")
            if fam != fmt.FONT_FAMILY and (fam or not final_newline):
                issues.add("font")
            size = _size(eff.get("fontSize"))
            if size != fmt.FONT_SIZE_PT and (size or not final_newline):
                issues.add("size")

            # An explicit colour is non-compliant even when it renders
            # identically to the default. The picker shows the stored
            # value, and an explicit colour blocks future style changes
            # from propagating.
            if "foregroundColor" in ts:
                issues.add("explicit text colour")
            if "backgroundColor" in ts:
                issues.add("explicit highlight")

    return sorted(issues)


@plog.handles_ctrl_c("yt2drive normalize-typography")
@stops_on_outage("yt2drive normalize-typography")
def main() -> int:
    ap = args_mod.command_parser("Apply the house typography to Google Docs.", __doc__)
    ap.add_argument("--apply", action="store_true", help="restyle (default: dry run)")
    ap.add_argument("--folder-id", default="", help="default: destination.folder_id")
    auth.add_account_arguments(ap)
    args = ap.parse_args()

    cfg = config_mod.load()
    if args.account:
        auth.set_profile(args.account)
    folder_id = args.folder_id or cfg.folder_id
    if args.apply:
        return run_locked(folder_id, "normalize_typography", lambda: _normalize(args, folder_id))
    return _normalize(args, folder_id)


def _normalize(args, folder_id) -> int:
    drive = drive_service()
    refusal = auth.refuse_wrong_account(drive, args.account, args.account_email)
    if refusal:
        print(refusal)
        return EXIT_START
    docs_api = docs_service()

    name = with_retry(
        lambda: (
            drive.files().get(fileId=folder_id, fields="name", supportsAllDrives=True).execute()
        ),
        label="folder",
    )["name"]
    print(f"{'[APPLY]' if args.apply else '[DRY RUN]'} {name}")
    print(
        f"  target: {fmt.FONT_FAMILY} {fmt.FONT_SIZE_PT}pt, single spacing, no paragraph spacing\n"
    )

    listed = list_docs(drive, folder_id)
    files = [f for f in listed if f.get("mimeType") == DOC_MIME]
    print(f"{len(files)} Google Docs ({len(listed) - len(files)} text/Markdown files left alone)\n")

    changed, already, failed = 0, 0, []

    for i, f in enumerate(files, 1):
        if i % 25 == 0:
            print(f"  ...{i}/{len(files)}")
        try:
            issues = audit(docs_api, f["id"])
            if not issues:
                already += 1
                continue
            print(f"  {f['name'][:52]:54s} {', '.join(issues)}")
            if args.apply:
                drive_mod.apply_typography(docs_api, f["id"])
            changed += 1
        except QuotaExhausted:
            raise  # exhausted quota or a full Drive: stop, exit 2 (stops_on_outage)
        except Exception as exc:
            failed.append((f["name"], str(exc)[:90]))

    print("\n" + "=" * 60)
    print(f"Already compliant : {already}")
    print(f"{'Reformatted' if args.apply else 'Would reformat'}       : {changed}")
    print(f"Failed            : {len(failed)}")

    for fname, why in failed[:20]:
        print(f"  - {fname[:50]} ({why})")

    if not args.apply and changed:
        print("\nDry run — nothing written. Re-run with --apply.")
    return EXIT_PARTIAL if failed else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
