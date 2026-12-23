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
yt2drive convert-to-markdown   turn tracked .txt files into Markdown
yt2drive refresh               make finished transcripts again, in place
```

`yt2drive <command> --help` lists each command's flags. Without an
install, from a source checkout, `python -m yt2drive <command>` is the
same command. The same code also runs as modules: `yt2drive sync` is
`python -m yt2drive.sync`, `yt2drive queue` is `python -m
yt2drive.queue`, and `yt2drive <tool>` is `python -m
yt2drive.tools.<tool>`. Every form takes the same flags.

## First run

```bash
yt2drive check-auth            # yt-dlp installed? who is signed in? can it write?
yt2drive bootstrap             # dry run over transcripts already in the folder
yt2drive bootstrap --apply
yt2drive sync                  # dry run: which videos are new, what would be renamed
yt2drive sync --fetch --limit 2   # dry run that also downloads and cleans captions
yt2drive sync --apply          # process and upload
```

Each run takes videos it has never tried first, then ones that failed
before, then ones found to have no captions or to be unavailable, so a
video that fails on every run never holds up new ones. `--limit N`
processes the first N in that order.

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
| `audit --verify` | the report, if `-o` | tracked files, folder listing | none |
| `rename-to-titles --apply` | none | folder files | renames files |
| `normalize-typography --apply` | none | Docs | restyles Docs |
| `convert-to-markdown --apply` | none | tracked .txt files | rewrites them as Markdown, named "Markdown: TITLE" (same file ID; Drive keeps the old revision) |
| `refresh --fetch` (dry run) | none | captions, tracked files | none |
| `refresh --apply` | manifest, lock, old texts in `refresh-backup/` | captions, tracked files | rewrites changed transcripts (same file ID; Drive keeps the old revision) |

Keep the transcripts in the folder the tool writes to. One that you move
elsewhere or put in Trash counts as missing, and the next `sync --apply`
makes it again.

## Bringing old transcripts up to date

`sync` never goes back to a finished video, so a release that improves how
captions are cleaned changes only the videos after it. `refresh` applies
it to the ones already in Drive:

```bash
yt2drive refresh                                   # how many transcripts, per job
yt2drive refresh --fetch --limit 5                 # compare five of each, change nothing
yt2drive refresh --apply --job FirstPlaylist
```

It fetches each video's captions again and overwrites the same Drive file
when the text differs, so links keep working. It goes at the pace of
`rate_limit_per_minute`: at 20 a minute, 1,000 transcripts take about 50
minutes. The manifest records what is done, so a stopped run carries on.

Files that are not exactly what the tool writes (a note added, a header
changed), Google Docs, and texts that would come out worse (much shorter, a
passage, the end or the punctuation missing, all in capitals, stuck on
one phrase) are left alone and listed. A word corrected by hand inside a transcript is not noticed and
is replaced; every old text is first saved in
`refresh-backup/` beside the manifests, which you can delete once you are
happy with the result.

Before version 1.4.5, `sync` could record a transcript as finished when
YouTube had sent only part of the captions. A plain `refresh` passes those
by, because they were made with the current rules. `--short` looks for
them instead, without downloading everything again:

```bash
yt2drive refresh --short              # how many have few words for the length of their video
yt2drive refresh --short --fetch      # download the captions of those and compare
yt2drive refresh --short --apply      # complete the ones that lack a part
```

It takes the length of each video from the playlist and picks the
transcripts with fewer than 120 words a minute; people say about 150 to
190. Among 3,028 whole transcripts of talks and interviews, 83 fall under
that, and so would every one of the others if cut to half, 88% if cut to
60% and 32% if cut to 75%. To look for smaller losses, give a higher
number: `--short 150`, or `--short 1000` for all of them. Videos that are
no longer in the playlist have no length there; they are counted, not
checked. The rules above still hold: a text that is shorter, or only the
first part of the one in Drive, is never written.

## Exit status

`yt2drive sync`:

| Code | Meaning |
|---|---|
| 0 | Done. A video with no captions, or a private or deleted one, is a handled outcome. |
| 1 | Could not start: a bad command line, config, a missing `yt-dlp`, the signed-in account is not the expected one, the saved token cannot be read, a Google sign-in is needed outside a terminal, or Drive refused access for a reason that is not temporary. |
| 2 | Stopped early: the circuit breaker tripped on systemic failures (throttling, the network, Drive), quota or a rate limit that ran out while uploading or renaming, a full Drive, or a temporary failure (network, timeout, HTTP 5xx or 429, YouTube throttling) while reading the Drive folder, checking the account, listing the folder or the playlist, or refreshing the Google token. Run again later. |
| 3 | Another run holds the folder, or is saving the same manifest file (for another folder). |
| 4 | Finished, but some videos failed, still need formatting, or could not be renamed; or the circuit breaker stopped the run on failures that each belong to one video (premieres not yet out, other yt-dlp errors about a video), which say nothing about YouTube or Drive. The next run retries them. |
| 5 | The manifest could not be saved, so the run stopped. |
| 6 | This playlist, folder or manifest cannot be used: the playlist does not exist, is private, or could not be listed completely; the Drive folder was not found or the account cannot add files to it; or the manifest cannot be read or belongs to another folder. Nothing was changed. |
| 130 | Interrupted with Ctrl-C. Finished videos are recorded; the next run resumes. |

Codes 1 and 6 both mean nothing was done. 1 is about the setup and would
fail for any playlist; 6 is about this playlist, folder or manifest alone.
Code 2 is temporary: the same run is expected to work later.

A bad command line (an unknown command or option, or a malformed value)
exits 1 with a usage message, for `yt2drive` and every command, not
argparse's usual 2: a scheduler that retries on 2 would otherwise retry
a typo for ever.

`yt2drive queue --apply`:

| Code | Meaning |
|---|---|
| 0 | Every job ran cleanly. |
| 1 | A bad command line, or `config.toml` or `jobs.toml` is invalid or lists no jobs; no job was started. |
| 2 | The queue stopped on a systemic failure (a job's sync exited 1, 2 or 5, or ended any other way); the jobs after it were not started. |
| 4 | Every job ran; in some, videos failed (or per-video failures stopped the job early), and the next run retries them. |
| 6 | The queue ran to the end, but at least one job could not run (its sync exited 3 or 6). |
| 130 | Interrupted with Ctrl-C; the jobs after the interrupted one were not started. |

The other commands use the same numbers for the same meanings, so a
script can treat every `yt2drive` command alike: 2 never means anything
but "try again later".

| Code | Meaning for the tools |
|---|---|
| 0 | Done. |
| 1 | Could not start: a bad command line or config, a refusal (the token belongs to another account, a job for another account, no job by that name, a manifest that is missing, unreadable or for another folder, a read-only folder), a Drive folder or file that was not found or that the account has no permission for (one line naming its ID), or `watchdog` without `pgrep`. |
| 2 | A temporary failure: the network, a Drive outage (HTTP 5xx or 429), or a rate limit or quota that outlasted the retries, or the Google token could not be refreshed because of the network. One line, no traceback; try again later. A tool stops at the first file whose call meets exhausted quota or a rate limit, and `convert-to-markdown` at the first write a full Drive refuses, rather than trying every file. `refresh` also stops here when YouTube throttles two videos in a row or failures look systemic. (`check-auth` reports a failed token refresh this way and lists the rest in its table.) |
| 3 | Another run holds the folder or manifest (`bootstrap`, `dedupe`, `rename-to-titles`, `normalize-typography`, `convert-to-markdown`, `refresh`). |
| 4 | Finished, but some items failed or need attention: a file not renamed, restyled, exported, moved to Trash, converted or refreshed. They are listed; running again retries them. |
| 5 | `bootstrap --apply` or `refresh --apply` could not save the manifest. |
| 130 | Interrupted with Ctrl-C. |

`dedupe-all` stops at the first folder whose `dedupe` does not exit 0 and
exits with that code. Each command's `--help` ends with its own list.

Ctrl-C exits 130 with a one-line message, not a traceback, from every
command (all 14 `yt2drive` commands) however it is started:
`yt2drive <command>`, `python -m yt2drive <command>`, `python -m
yt2drive.sync`, `python -m yt2drive.queue` and `python -m
yt2drive.tools.<tool>`. `status --watch` and
`watchdog` print their usual "stopped" line first.

The queue's summary lists each job's outcome, names the jobs that failed
and why, marks a job stopped by Ctrl-C as interrupted, and names any job
not started.

## Unattended runs

A command opens a browser to sign in only when it runs in a terminal
(stdin and stdout both a TTY) and `YT2DRIVE_NO_BROWSER` is not set. In
cron, launchd, or with output redirected to a log, a token Google has
revoked, or a token file that cannot be read, stops the run with exit 1
and a message saying what to do: sign in with `yt2drive check-auth`
from a terminal, after deleting an unreadable token file. A network failure while refreshing the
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

Every job in `jobs.toml` is checked before the first one starts, by the
dry run (`yt2drive queue`) too: names, folder IDs, playlist URLs,
`file_format` and `account` must be ones a single `sync` would accept.

When a job fails for a reason of its own, the queue records it and goes
on to the next job: a deleted or private playlist, a listing that did
not finish, a folder that is missing or read-only, a manifest that
cannot be read or belongs to another folder (sync exit 6), or another
run holding its folder (exit 3). A job that finishes with failed items
(exit 4) is reported and the queue goes on, including one the circuit
breaker stopped on per-video failures alone (five new premieres, say). Anything systemic stops the
queue: a sign-in problem, the account check, a missing `yt-dlp` or
another start-up error (exit 1), throttling, quota or the network
(exit 2), a manifest that cannot be saved (exit 5), or any other ending.
Carrying on would only repeat the failure for every playlist left.
Ctrl-C stops the queue as well (exit 130): the job it interrupted gets a
few seconds to release its folder lock, and the summary reports it as
interrupted. Each manifest resumes where it stopped on the next run.

## Maintenance

```bash
yt2drive queue --apply                          # several playlists in series (jobs.toml)
yt2drive status                                 # progress across runs
yt2drive watchdog                               # alert when a run breaks
yt2drive audit -o report.md --full              # what was captured, and why not
yt2drive audit --verify --manifest talks.json    # and is each transcript in Drive still sound?
yt2drive dedupe --manifest X.json --folder-id Y
yt2drive export --manifest X.json --out ./export
yt2drive normalize-typography                   # Google Docs only
```

`status` lists the running sync and queue processes, the folder locks
they hold and each configured manifest's counts. It also shows how far
the current job has got, from the newest `*.log` file in `logs/` in the
state directory (or a `/tmp/queue*.log` you own). Nothing writes those
logs by itself: send a long run's output there to see its position, for
example on macOS:

```bash
mkdir -p "$HOME/Library/Application Support/yt-playlist-transcripts/logs"
yt2drive queue --apply > "$HOME/Library/Application Support/yt-playlist-transcripts/logs/queue.log" 2>&1
```

`watchdog` alerts when a queue's supervisor dies while its current job
runs, when everything has stopped, and when no manifest has been written
for `--stall` minutes. A `sync --apply` run on its own has no supervisor,
and is not reported as a broken queue. `status` and `watchdog` recognise
a run by its command and an `--apply` among its options, in any order
(`yt2drive sync -v --apply` included).

Alerts are written to `ALERT.txt` in the state directory and to the
watchdog's output. To be told another way as well, set
`[watchdog] alert_command` in `config.toml` to a program and its
arguments; the watchdog runs it with the alert text as the last argument
(examples in [`config.example.toml`](../config.example.toml)). Nothing
else is run unless it is set.
