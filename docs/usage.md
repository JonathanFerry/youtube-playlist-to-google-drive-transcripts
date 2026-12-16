# Usage

Every command that changes anything is a dry run until `--apply`.

- [Commands](#commands)
- [First run](#first-run)
- [What each command reads and changes](#what-each-command-reads-and-changes)
- [Exit status](#exit-status)
- [Unattended runs](#unattended-runs)
- [Several playlists](#several-playlists)
- [Maintenance](#maintenance)

## Commands

```text
yt2drive sync                  process one playlist
yt2drive queue                 process the playlists in jobs.toml in series
yt2drive bootstrap             record transcripts already in a folder
yt2drive check-auth            verify the account and the folder
yt2drive status                progress across runs
yt2drive watchdog              alert when a run breaks
yt2drive audit                 what was captured, and why the rest was not
yt2drive dedupe                move verified duplicate copies to Trash
yt2drive dedupe-all            dedupe every job in jobs.toml
yt2drive export                copy transcripts to a local folder
yt2drive rename-to-titles      name files from their header title
yt2drive normalize-typography  restyle Google Docs
yt2drive convert-to-markdown   turn tracked .txt files into .md
```

`yt2drive <command> --help` lists each command's flags. The same code
runs as modules: `yt2drive sync` is `python -m yt2drive.sync`,
`yt2drive queue` is `python -m yt2drive.queue`, and `yt2drive <tool>` is
`python -m yt2drive.tools.<tool>`. In a clone, `python run.py`,
`python run_queue.py` and `python -m tools.<tool>` are kept as forwarders
for older scripts; every form takes the same flags.

## First run

```bash
yt2drive check-auth            # yt-dlp installed? who is signed in? can it write?
yt2drive bootstrap             # dry run over transcripts already in the folder
yt2drive bootstrap --apply
yt2drive sync                  # dry run: which videos are new, what would be renamed
yt2drive sync --fetch --limit 2   # dry run that also downloads and cleans captions
yt2drive sync --apply          # process and upload
```

**Run the bootstrap first if the destination folder already contains
transcripts.** It records each complete transcript by its video ID so
existing work is not processed again. A file is recorded only if its
header, URL, video ID and body agree; anything else is listed for you.

## What each command reads and changes

| Command | Local files written | Reads from Google | Changes in Drive |
|---|---|---|---|
| `sync` (dry run) | none | playlist, folder listing | none |
| `sync --fetch` (dry run) | none | playlist, captions, folder listing | none |
| `sync --apply` | manifest, lock | playlist, captions, folder listing | creates files; renames files whose video was renamed; styles new Docs |
| `queue --apply` | one manifest per job | same, per job | same, per job (`config.toml` is never edited) |
| `bootstrap --apply` | manifest | folder files | none |
| `check-auth` | token on first use | account, folder, one Doc | none |
| `dedupe --apply` | none | folder files | moves verified copies to Trash |
| `export --apply` | files in `--out` | tracked files | none |
| `audit -o FILE` | that report | none | none |
| `rename-to-titles --apply` | none | folder files | renames files |
| `normalize-typography --apply` | none | Docs | restyles Docs |
| `convert-to-markdown --apply` | none | tracked .txt files | rewrites them as .md (same file ID; Drive keeps the old revision) |

## Exit status

`yt2drive sync`:

| Code | Meaning |
|---|---|
| 0 | Done. A video with no captions, or a private or deleted one, is a handled outcome. |
| 1 | Could not start: config, account, folder, an incomplete playlist listing, or a Google sign-in is needed outside a terminal. |
| 2 | Stopped early: circuit breaker, quota, or YouTube throttling or a network failure while listing the playlist or refreshing the Google token. |
| 3 | Another run holds the folder. |
| 4 | Finished, but some videos failed, still need formatting, or could not be renamed. The next run retries them. |
| 5 | The manifest could not be saved, so the run stopped. |

## Unattended runs

A command opens a browser to sign in only when it runs in a terminal
(stdin and stdout both a TTY) and `YT2DRIVE_NO_BROWSER` is not set. In
cron, launchd, or with output redirected to a log, a token Google has
revoked stops the run with exit 1 and a message to run `yt2drive
check-auth` from a terminal. A network failure while refreshing the
token is retried four times over about half a minute, then stops the run
with exit 2; nothing is written, and the next run carries on.

`sync` and `queue` take `--verbose` (debug detail) or `--quiet` (warnings
and errors only); the queue passes the flag on to each job.

## Several playlists

Use a separate manifest per destination folder with `--manifest`, or list
the playlists in `jobs.toml` and run `yt2drive queue --apply`. Jobs run in
series, not in parallel: they share one Google quota pool, so running two
at once doubles the request rate instead of halving the time. The code
refuses to run when a manifest's folder and the configured folder
disagree, rather than guessing.

## Maintenance

```bash
yt2drive queue --apply                          # several playlists in series (jobs.toml)
yt2drive status                                 # progress across runs
yt2drive watchdog                               # alert when a run breaks
yt2drive audit -o report.md --full              # what was captured, and why not
yt2drive dedupe --manifest X.json --folder-id Y
yt2drive export --manifest X.json --out ./export
yt2drive normalize-typography                   # Google Docs only
```

`status` reads the newest queue log from `logs/` in the state directory,
or `/tmp/queue*.log` if you own it, and lists folder locks held by
running commands.
