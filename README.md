# youtube-playlist-to-google-drive-transcripts

[![tests](https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/actions/workflows/tests.yml/badge.svg)](https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/actions/workflows/tests.yml)
[![release](https://img.shields.io/github/v/release/JonathanFerry/youtube-playlist-to-google-drive-transcripts)](https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/releases/latest)
[![license](https://img.shields.io/github/license/JonathanFerry/youtube-playlist-to-google-drive-transcripts)](LICENSE)

Save the English captions available for a YouTube playlist as searchable
files in Google Drive. The sync tracks videos by ID, so two interviews
can share a title. When a video leaves the playlist, sync keeps the
existing transcript.

This tool uses existing captions. It does not transcribe audio. Use it
only for material you have permission to archive. Runs on macOS and
Linux with Python 3.11+.

Jonathan Ferry designed, directed and verified this project; the code
was written with AI assistance ([Claude Code](https://claude.com/claude-code)).

## Quick start

```bash
pip install -e .                    # from a clone; provides the yt2drive command
python examples/demo.py             # offline demo, no Google account needed
yt2drive check-auth                 # after setup below: yt-dlp, account and folder check
yt2drive sync                       # dry run: which videos are new
yt2drive sync --apply               # upload
```

The code is one package, `yt2drive`. `yt2drive sync` is `python -m
yt2drive.sync`, `yt2drive queue` is `python -m yt2drive.queue`, and
`yt2drive <tool>` is `python -m yt2drive.tools.<tool>`. In a clone,
`python run.py`, `python run_queue.py` and `python -m tools.<tool>` run
the same code; every form takes the same flags. See [Setup](#setup) for credentials and
config, and [CHANGELOG.md](CHANGELOG.md) for what changed.

## See it work, offline

```bash
python examples/demo.py
```

The demo runs the real pipeline three times against an in-memory Drive
with generated captions. No Google account or network is needed. CI runs
it on every change. Output on Python 3.12 (the first line names the
Python version and the commit you run):

```text
Python 3.12.13, commit f211368

1. First run: playlist lists A, A, B; A and B are both titled 'Interview'
   exit 0; files in Drive: 2; uploads: 2
   Interview.txt   Video ID aaaaaaaaaaa  "rivers carve canyons over millions of years"
   Interview.txt   Video ID bbbbbbbbbbb  "a second interview that happens to share the"

2. Second run: A renamed on YouTube, B removed from the playlist
   exit 0; new uploads: 0; A's file ID unchanged: True; A's file now named: 'Interview (2019).txt'
   B still in Drive: True; cleanup preview (exit 0): verified copies        : 0

3. Recovery: C uploads as a Google Doc; styling fails once
   run 1 exit 4: status 'format_pending', file f3
   run 2 exit 0: status 'completed', file f3; uploads for C: 1; styled: ['f3']
```

## What you get

One file per video in your Drive folder, named after the video (invented
sample):

```text
Title: How Rivers Carve Canyons
Video ID: aBcDeFgHiJk
URL: https://www.youtube.com/watch?v=aBcDeFgHiJk
Words: 1842
Source: YouTube captions via yt-dlp
------------------------------------------------------------
Most of the canyon you see today was cut in the last five million years. The river didn't do it alone, though: every flood carried sand and boulders that worked like sandpaper on the riverbed...
```

The header lets the tool, or anyone reading, match a file back to its
video. The body is one flowing paragraph with YouTube's rolling-caption
repetition removed, so it reads like a transcript rather than subtitles.
Plain text is the default; Markdown (`file_format = "md"`) and Google
Docs (`"gdoc"`) are also available.

## How it tells videos apart

A title cannot identify a video. Two interviews can share one, and a
creator can rename a video at any time. So:

- A local manifest records every video by its YouTube ID, with the Drive
  file that holds its transcript. Only a video whose ID is recorded as
  complete is skipped; everything else is retried on the next run.
- A video listed twice in a playlist is processed once.
- Every file this tool creates carries its video ID as a private Drive
  property. If an upload succeeds on Google's side but the reply is lost,
  the next attempt finds that file instead of uploading a second copy.
- A renamed video keeps its file; only the name (and the header line, for
  Docs and Markdown) changes.
- A video that leaves the playlist keeps its transcript. Sync never
  deletes or trashes anything. A separate cleanup command, `tools.dedupe`,
  can move files to Drive's Trash, and only a file that is an exact copy
  of a transcript the manifest tracks.

## Setup

Requires Python 3.11+ and [yt-dlp](https://github.com/yt-dlp/yt-dlp).
Tested on macOS and Linux. The Windows lock code exists but is not tested.

```bash
python3 -m venv .venv
.venv/bin/pip install -e .          # or: .venv/bin/pip install -r requirements.txt
mkdir -p "$HOME/Library/Application Support/yt-playlist-transcripts"   # macOS
cp config.example.toml "$HOME/Library/Application Support/yt-playlist-transcripts/config.toml"
mkdir -p ~/.config/yt-playlist-transcripts                              # Linux
cp config.example.toml ~/.config/yt-playlist-transcripts/config.toml
```

### Where files are kept

Configuration and credentials (`config.toml`, `jobs.toml`,
`credentials.json`, `token-<profile>.json`) go in a config directory, and
the manifests and lock files in a state directory, outside the code
checkout:

| System | Config directory | State directory |
|---|---|---|
| macOS | `~/Library/Application Support/yt-playlist-transcripts` | same |
| Linux | `~/.config/yt-playlist-transcripts` | `~/.local/state/yt-playlist-transcripts` |
| Windows | `%APPDATA%\yt-playlist-transcripts` | same |

Set `YT2DRIVE_HOME` to use one directory of your choice for both. A
checkout that already has `config.toml`, `jobs.toml`, `credentials.json`,
a token or `manifest.json` in the repository folder keeps using that
folder, so existing setups need no changes. `python -m tools.check_auth`
prints the directories in use.

`yt-dlp` is invoked as a command, not imported, and needs updating far
more often than anything else here; YouTube changes break it regularly.
Install it separately (`brew install yt-dlp` or `pipx install yt-dlp`) so
it can be upgraded on its own schedule.

### Google credentials

1. Create a project at [console.cloud.google.com](https://console.cloud.google.com)
2. Enable the **Google Drive API** and **Google Docs API**
3. Under **Google Auth Platform → Data Access**, add these scopes:
   `auth/drive`, `auth/documents`
4. Under **Audience**, publish the app. Apps left in Testing mode issue
   refresh tokens that expire after seven days
5. Under **Clients**, create an OAuth client of type **Desktop app** and
   download the JSON as `credentials.json` into the config directory

The broad `auth/drive` scope is used rather than the narrower
`drive.file` because the bootstrap reads transcripts the app did not
create. Tokens are saved in the config directory as `token.json` for
the `default` profile and `token-<profile>.json` for any other, written
readable by your user only. A token gives full access to that account's
Drive: keep the config directory out of synced folders and backups, and
revoke the app at myaccount.google.com if a token leaks.

If you use more than one Google account, give each a profile name
(`[auth] account`) and its email (`[auth] email`). A run and every
tool that changes Drive (`dedupe`, `rename_to_titles`,
`normalize_typography`, `convert_to_markdown`) then refuse to start,
with exit 2 for the tools, if the saved token belongs to a different
account.

## Usage

```bash
python -m tools.check_auth          # yt-dlp installed? who is signed in? can it write?
python -m tools.bootstrap           # dry run over transcripts already in the folder
python -m tools.bootstrap --apply
python run.py                       # dry run: which videos are new, what would be renamed
python run.py --fetch --limit 2     # dry run that also downloads and cleans captions
python run.py --apply               # process and upload
```

**Run the bootstrap first if the destination folder already contains
transcripts.** It records each complete transcript by its video ID so
existing work is not processed again. A file is recorded only if its
header, URL, video ID and body agree; anything else is listed for you.

Every command is a dry run until `--apply`.

### What each command reads and changes

| Command | Local files written | Reads from Google | Changes in Drive |
|---|---|---|---|
| `run.py` (dry run) | none | playlist, folder listing | none |
| `run.py --fetch` (dry run) | none | playlist, captions, folder listing | none |
| `run.py --apply` | manifest, lock | playlist, captions, folder listing | creates files; renames files whose video was renamed; styles new Docs |
| `run_queue.py --apply` | one manifest per job | same, per job | same, per job (`config.toml` is never edited) |
| `tools.bootstrap --apply` | manifest | folder files | none |
| `tools.check_auth` | token on first use | account, folder, one Doc | none |
| `tools.dedupe --apply` | none | folder files | moves verified copies to Trash |
| `tools.export --apply` | files in `--out` | tracked files | none |
| `tools.audit -o FILE` | that report | none | none |
| `tools.rename_to_titles --apply` | none | folder files | renames files |
| `tools.normalize_typography --apply` | none | Docs | restyles Docs |
| `tools.convert_to_markdown --apply` | none | tracked .txt files | rewrites them as .md (same file ID; Drive keeps the old revision) |

### Exit status of `run.py`

`0` done · `1` could not start (config, account, folder, an
incomplete playlist listing, or a Google sign-in is needed outside a
terminal) · `2` stopped early (circuit breaker, quota, or YouTube
throttling or a network failure while listing the playlist or
refreshing the Google token) · `3` another run holds the folder · `4`
finished, but some videos failed, still need formatting, or could not
be renamed; the next run retries them · `5` the manifest could not be
saved, so the run stopped.

### Unattended runs

A command opens a browser to sign in only when it runs in a terminal
(stdin and stdout both a TTY) and `YT2DRIVE_NO_BROWSER` is not set. In
cron, launchd, or with output redirected to a log, a token Google has
revoked stops the run with exit 1 and a message to run `yt2drive
check-auth` from a terminal. A network failure while refreshing the
token is retried four times over about half a minute, then stops the run
with exit 2; nothing is written, and the next run carries on.

### Maintenance

```bash
python run_queue.py --apply                     # several playlists in series (jobs.toml)
python -m tools.status                          # progress across runs
python -m tools.watchdog                        # alert when a run breaks
python -m tools.audit -o report.md --full       # what was captured, and why not
python -m tools.dedupe --manifest X.json --folder-id Y
python -m tools.export --manifest X.json --out ./export
python -m tools.normalize_typography            # Docs only
```

`run.py` and `run_queue.py` take `--verbose` (debug detail) or `--quiet`
(warnings and errors only); the queue passes the flag on to each job.
`tools.status` reads the newest queue log from `logs/` in the state
directory, or `/tmp/queue*.log` if you own it, and lists folder locks
held by running commands.

### Tests

```bash
pip install -e ".[dev]"
pytest --cov
ruff check . && ruff format --check .
```

The tests run offline against in-memory stand-ins for YouTube, Drive and
Docs (`tests/fakes.py`), one module per area (`test_sync.py`,
`test_clean.py`, `test_lock.py`, ...).

## Limits

- **English captions only.** The tool asks for the `en-orig`, `en-US` and
  `en` tracks. A video with none of them is reported as "no captions" and
  retried later; how many there are depends on the playlist. The track
  name does not say whether a person or YouTube's recogniser wrote it,
  and for a video in another language the `en` track may be YouTube's
  machine translation.
- **Browser cookies.** `cookies_from_browser` hands yt-dlp that
  browser's whole cookie jar, and bulk fetching while signed in can get
  the Google account flagged. Use a separate browser profile (for
  example `chrome:Profile 2`).
- **Rolling captions.** De-duplication applies only to YouTube's rolling
  auto-captions, recognised by their inline word timings; other tracks
  keep every cue. In an auto-caption track, a word or phrase repeated
  right after a line that ends with the same words is indistinguishable
  from YouTube's own repetition and is dropped once.
- **One computer at a time.** The folder lock stops two runs on the same
  computer that use the same state directory. It cannot see a run on
  another computer, or one started with a different `YT2DRIVE_HOME`.
- **Google Docs output** is covered by the offline tests against the
  in-memory Drive. For 1.1.0 its recovery paths were also checked by
  hand against real Google services in a test folder; that check is not
  automated, so try it in a test folder before relying on it.

## Layout

```
yt2drive/               the package (the only thing pip installs)
  cli.py                the yt2drive command
  sync.py               process one playlist (yt2drive sync)
  queue.py              process several in series (yt2drive queue)
  pipeline/             imported, never run directly
    auth  config  format  clean  fetch
    drive  manifest  resilience  lock  paths  log
  tools/                run occasionally, on their own
    bootstrap             record transcripts already in a folder
    check_auth            verify the account and the folder
    audit                 what was captured, and why the rest was not
    status / watchdog     progress, and alerts when a run breaks
    dedupe / dedupe_all   move verified duplicate copies to Trash
    export                copy transcripts to a local folder
    rename_to_titles      names from each file's header title
    normalize_typography  restyle Google Docs
    convert_to_markdown   turn tracked .txt files into .md in place

run.py  run_queue.py    forwarders, so commands run from a clone keep
pipeline/  tools/       working (python run.py, python -m tools.status)
examples/demo.py        the offline demonstration above
tests/                  offline tests and the in-memory Drive they use
```

## Files kept out of git

These normally live outside the checkout (see "Where files are kept").
For setups that keep them in the repository folder, `credentials.json`,
every `token*.json`, `config.toml`, `jobs.toml`, the manifests, logs,
`./export` and `report.md` are gitignored: secrets, your playlist and
folder IDs, and machine-local state.

## Notes

**Multiple playlists.** Use a separate manifest per destination folder via
`--manifest`, or list the playlists in `jobs.toml` for `run_queue.py`.
The code refuses to run when the manifest's folder and the configured
folder disagree, rather than guessing.

**Typography.** Setting font and size alone is not enough. Converting
plain text to a Google Doc applies the default NORMAL_TEXT style, which
carries 1.15 line spacing and space after each paragraph, and those
survive a font change. All four properties are set together, from the
first character to just before the document's final newline, which the
Docs API does not allow a style range to include.

## Forking and contributions

Fork it, change it, build on it: that's what it's for. I'm not taking pull
requests or issues; this repository stays a working personal tool.

Transcripts belong to the people who made the videos. Use this on
playlists you have a right to archive, and keep the output for your own
reference.

## License and credit

[Apache License 2.0](LICENSE). If you redistribute this code or a
derivative, keep the [NOTICE](NOTICE) file with it. To cite it, use
GitHub's **Cite this repository** button ([CITATION.cff](CITATION.cff)).
