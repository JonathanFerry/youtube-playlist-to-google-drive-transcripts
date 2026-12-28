# youtube-playlist-to-google-drive-transcripts

[![tests](https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/actions/workflows/tests.yml/badge.svg)](https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/actions/workflows/tests.yml)
[![python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue)](.github/workflows/tests.yml)
[![release](https://img.shields.io/github/v/release/JonathanFerry/youtube-playlist-to-google-drive-transcripts)](https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/releases/latest)
[![license](https://img.shields.io/github/license/JonathanFerry/youtube-playlist-to-google-drive-transcripts)](LICENSE)

A Python command-line tool that saves the English captions of every
video in a YouTube playlist to a Google Drive folder as clean, searchable
transcripts, one file per video, and keeps the folder in step as the
playlist grows. For anyone who wants a playlist's spoken content as text
to search, quote or feed to other tools.

## At a glance

- **Safe to repeat.** A second run adds only what is new. An upload that
  was interrupted, or whose reply was lost, is found again and finished,
  not duplicated.
- **Never deletes on its own.** The sync has no delete step, and nothing
  changes until you pass `--apply`.
- **Traceable.** Each new transcript has a record of its caption track,
  its download time and checksums, and `audit --verify` checks the files
  in Drive against it.
- **Tested by making things fail.** 904 automated tests cover 97% of the
  code on Linux and 95% on Windows, branches included; CI fails under 95%.
  They inject lost replies, network errors and stops part way through a run.
- **CI on Linux, macOS and Windows.** The tests run offline, against
  stand-ins for YouTube and Google. [What that leaves out](#limitations)

Jonathan Ferry designed, directed and verified this project. [Claude Code](https://claude.com/claude-code)
(Anthropic's Claude) wrote most of the code as his co-author. Commits from
18 December 2026 on credit it by name; it worked on earlier ones too.

![Terminal output of the offline demo: three runs of the real sync pipeline against an in-memory Google Drive](docs/demo.svg)

The demo above runs the real pipeline three times against an in-memory
Drive and generated captions, saving Markdown files: two videos with the
same title get two files, a renamed video keeps its file, a video removed
from the playlist keeps its transcript, and a Google Doc whose styling
fails after upload is finished on the next run without a second upload.

<details>
<summary>Demo output as text</summary>

```text
1. First run: playlist lists A, A, B; A and B are both titled 'Interview'
   exit 0; files in Drive: 2; uploads: 2
   Markdown: Interview Video ID aaaaaaaaaaa  "rivers carve canyons over millions of years"
   Markdown: Interview Video ID bbbbbbbbbbb  "a second interview that happens to share the"
   The first file, as saved:
   | ---
   | Title: "Interview"
   | Video ID: "aaaaaaaaaaa"
   | URL: "https://www.youtube.com/watch?v=aaaaaaaaaaa"
   | Words: 7
   | Source: "YouTube captions via yt-dlp"
   | ---
   |
   | # Interview
   |
   | rivers carve canyons over millions of years

2. Second run: A renamed on YouTube, B removed from the playlist
   exit 0; new uploads: 0; A's file ID unchanged: True; A's file now named: 'Markdown: Interview (2019)'
   B still in Drive: True; cleanup preview (exit 0): verified copies        : 0

3. Recovery: C uploads as a Google Doc; styling fails once
   run 1 exit 4: status 'format_pending', file f3
   run 2 exit 0: status 'completed', file f3; uploads for C: 1; styled: ['f3']
```

</details>

## Quick start

Needs Python 3.11+. Steps 1 to 3 run offline, with no Google account.

```bash
# 1. Install
git clone https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts.git
cd youtube-playlist-to-google-drive-transcripts
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'

# 2. Run the demo above
python examples/demo.py

# 3. Run the test suite
pytest
```

To use it on your own playlist, install [yt-dlp](https://github.com/yt-dlp/yt-dlp),
create a Google OAuth client and a `config.toml` ([setup guide](docs/setup.md)),
then:

```bash
yt2drive check-auth       # yt-dlp found? which account? can it write to the folder?
yt2drive sync             # dry run: lists new and renamed videos, changes nothing
yt2drive sync --apply     # fetch, clean and upload
```

## Features

- **One file per video**, as Markdown (front matter with the title, video
  ID, URL, word count and source, then a heading and the captions as one
  readable paragraph), plain text with the same header, or a Google Doc.
- **Checked against Drive on request.** `yt2drive audit --verify` reads
  each transcript and reports any that is missing, emptied, edited, or
  disagrees with its manifest entry, and changes nothing.
- **Provenance in the manifest.** Each new transcript records which
  caption track it came from (language, written by a person or automatic),
  when it was downloaded, and checksums of the captions and of the text.
  The file itself is unchanged.
- **Rolling auto-captions de-duplicated**, so the text reads like a
  transcript rather than subtitles.
- **Incremental and resumable.** Re-running adds only new videos; an
  interrupted run picks up where it stopped.
- **The sync never deletes.** Videos that leave the playlist keep their
  transcripts; renamed videos keep their file.
- **Optional duplicate cleanup, a separate command.** `yt2drive dedupe`
  lists extra copies of a transcript; only `dedupe --apply` moves them to
  Trash, and only copies with the same video ID and the same transcript,
  word for word. The sync never runs it.
- **Dry run by default.** Nothing changes until `--apply`.
- **Unattended-safe.** Distinct exit codes for scripts and cron, the
  same for every command (2 means try again later, 1 means fix the
  setup; see [usage](docs/usage.md#exit-status)), a folder lock against
  overlapping runs, and no browser prompts outside a terminal.
- **Maintenance tools** for importing an existing folder, auditing gaps,
  exporting, de-duplicating and monitoring long runs
  ([usage](docs/usage.md)).

Sample output file (invented content):

```text
Title: How Rivers Carve Canyons
Video ID: aBcDeFgHiJk
URL: https://www.youtube.com/watch?v=aBcDeFgHiJk
Words: 1842
Source: YouTube captions via yt-dlp
------------------------------------------------------------
Most of the canyon you see today was cut in the last five million years. The river didn't do it alone, though: every flood carried sand and boulders that worked like sandpaper on the riverbed...
```

## How it works

```mermaid
flowchart LR
    P[YouTube playlist] -->|yt-dlp| S[yt2drive sync]
    M[(manifest<br/>per folder)] <-->|skip completed,<br/>save after each video| S
    S --> C[clean captions] --> F[format header + body]
    F -->|upload, tagged with video ID| D[Google Drive folder]
```

- **Package.** One installable package, `yt2drive`: `sync.py` runs one
  playlist, `queue.py` runs several in series, `pipeline/` holds the
  library modules (`fetch`, `clean`, `format`, `drive`, `manifest`,
  `resilience`, `lock`, `auth`, `config`), and `tools/` holds the
  occasional commands.
- **State.** A JSON manifest per destination folder records every video
  by YouTube ID with a status and its Drive file ID. Only `completed`
  is skipped; everything else is retried on the next run. Saves are
  atomic, after every video.
- **Retries.** Google API calls retry transient errors (429, 5xx, network)
  with exponential backoff and jitter; a circuit breaker stops a run when
  failures look systemic. Every write is safe to repeat (see below).
- **Auth.** OAuth installed-app flow with a cached refresh token per
  account profile, and an optional check that the token belongs to the
  expected account before anything is written.

Details: [docs/architecture.md](docs/architecture.md).

## Design choices

- **A manifest keyed by video ID, not by file name.** Titles collide and
  change. Keying state by the YouTube ID makes duplicates in a playlist,
  same-title videos and renames ordinary cases, and lets an interrupted
  run resume exactly where it stopped.
- **Uploads are idempotent without a server-side key.** Drive has no
  idempotency token for file creation, so each file is tagged with its
  video ID as a private app property. After a failed create, the tool
  looks for that tag before trying again: a create that landed but lost
  its reply is adopted, not duplicated. Doc header edits re-read the
  document on each attempt and pin the revision they were computed from.
- **The file header is the source of truth for the title.** File names
  can lose characters on a trip through a local disk; the header keeps
  the full title (only its spacing is tidied, and the look-alike
  characters that download tools put in file names are turned back),
  video ID and URL. Tools that work without a manifest
  (`bootstrap`, `rename-to-titles`) read it, and a sync rename updates
  the header and the file name together so they cannot disagree.
- **No browser on token refresh.** A network failure while refreshing
  is retried and then ends the run with exit 2; a revoked or unreadable
  token ends it with exit 1. Only an interactive terminal may open a
  sign-in, so a scheduled run fails fast with a clear message instead of
  hanging.
- **Append-only by design.** A video pulled from YouTube leaves its
  transcript as the only copy, so removal is never mirrored and the
  config option to do so is refused. The one cleanup command only moves
  to Trash a copy whose transcript is the same, word for word.
- **Tested offline against fakes.** `tests/fakes.py`
  is an in-memory Drive and Docs that enforces the API rules the code
  relies on and can fail on cue (including "committed, reply lost"). The
  demo runs the real pipeline on the same fakes, and CI checks that the
  README and the image above still match its output.

## Configuration

Settings live in `config.toml` in a per-user config directory, outside
the checkout. The essentials:

```toml
[source]
playlist_url = "https://www.youtube.com/playlist?list=YOUR_PLAYLIST_ID"

[destination]
folder_id = "YOUR_FOLDER_ID"
file_format = "md"    # Markdown; or "txt" (the default when not set), "gdoc"
```

- [docs/setup.md](docs/setup.md): Google Cloud credentials, file
  locations, every config key, multiple accounts.
- [docs/usage.md](docs/usage.md): all commands, what each reads and
  changes, exit codes, unattended runs, several playlists.
- [config.example.toml](config.example.toml) and
  [jobs.example.toml](jobs.example.toml): annotated examples.

## Testing and CI

```bash
pytest --cov                              # offline; no credentials needed
ruff check . && ruff format --check .
mypy
python scripts/leak_guard.py              # no private data in the files git tracks
```

GitHub Actions ([tests.yml](.github/workflows/tests.yml)) runs on
Python 3.11 to 3.14 on Ubuntu, 3.12 on Windows and, on pull requests,
3.13 on macOS: lint,
type check, the test suite (904 tests, a few of them skipped on Windows)
with a 95% coverage floor, branches included (measured: 97% on Linux, 95%
on Windows), `--help` for every command, the offline demo, a check that the
wheel ships only the `yt2drive` package and works when installed on its
own, and the tests again from the source distribution. A separate job
checks the dependencies for known vulnerabilities and every version of
every file for private data (see
[Files kept out of git](docs/setup.md#files-kept-out-of-git)).

## Limitations

- **Uses existing captions; does not transcribe audio.** It asks for
  every English track and prefers one written by a person (`en`,
  `en-US`, `en-GB`, then other `en-*`) over YouTube's automatic
  captions, unless it is in capitals or lacks many of the words, as the
  live captions of television channels do; see [Caption track choice](docs/architecture.md#caption-track-choice).
  A video without one is recorded as "no captions" and retried later.
  So is a video in another language, unless a person wrote English
  captions for it: YouTube's machine translations are not used.
- **Depends on yt-dlp**, which breaks when YouTube changes and must be
  kept up to date separately.
- **Browser cookies** (for private playlists) hand yt-dlp the whole
  cookie jar, so use a separate browser profile. Bulk fetching while
  signed in can get an account flagged.
- **One computer at a time.** The folder lock is local.
- **Google Docs output** recovery paths are covered offline and were
  checked by hand against real Google services; that check is not
  automated.
- **macOS, Linux and Windows**, all three tested in CI. `status` and
  `watchdog` see running processes only through `pgrep` (macOS, Linux).

## Responsible use

Transcripts belong to the people who made the videos. Use this on
playlists you have a right to archive, and keep the output for your own
reference. yt-dlp is not an official YouTube tool, and
[YouTube's terms](https://www.youtube.com/t/terms) restrict downloading
and automated access, so check that they allow what you plan to do.

## Contributing

Forks are welcome. Pull requests and issues are not being accepted.
See [CHANGELOG.md](CHANGELOG.md) for release history.

## License

[Apache License 2.0](LICENSE). If you redistribute this code or a
derivative, keep the [NOTICE](NOTICE) file with it. To cite it, use
GitHub's **Cite this repository** button ([CITATION.cff](CITATION.cff)).
