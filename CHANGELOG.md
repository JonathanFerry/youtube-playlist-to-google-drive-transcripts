# Changelog

All notable changes to this project. Versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed
- A private or deleted video that YouTube lists without a title no longer
  has its transcript renamed to "NA". The title already on the file stays.
  A video that plays but has no title in the list is tried again on the
  next run instead of being saved under a wrong name.

## [1.5.1] - 2026-12-27

The commands behave as before; only the checks around them change.
Transcripts already made need not be made again.

### Added
- 73 offline tests, most of them of runs that are interrupted or fail part
  way: Ctrl-C between an upload and its record, a last save that fails, a
  lock file that changes hands, and one failing file in each maintenance
  tool, with the next run finishing the work. Coverage, branches included,
  goes from 93% to 97%, and the floor in CI from 89% to 95%.
- `scripts/leak_guard.py` refuses sign-ins, browser cookies, job settings,
  transcripts and personal data in the repository. CI runs it over every
  version of every file; `git config core.hooksPath .githooks` runs it
  before each commit.
- CI checks the dependencies for known vulnerabilities with `pip-audit`.

### Changed
- `.gitignore` covers whole file types. Before, cookies exported as
  `www.youtube.com_cookies.txt`, a second settings file such as
  `jobs.work.toml`, and transcripts saved outside `export/` could be added
  by accident.

## [1.5.0] - 2026-12-23

### Changed
- Markdown transcripts are named `Markdown: TITLE` in Drive, no longer
  `TITLE.md`; Drive stores the file type itself. Files named with `.md`
  keep working and keep their name until the video is renamed on YouTube or
  `rename-to-titles --apply` is run on the folder. Plain-text files keep
  `.txt`, and `export` still writes `.md` files to disk.

### Fixed
- `bootstrap` marked a transcript as made from the video's sound only when
  its Source line named Whisper. It now does so for any speech-to-text
  model. Transcripts and their format are unchanged.

### Documentation
- The README says plainly that only the sync never deletes, and that removing
  duplicate copies is a separate, optional command.

## [1.4.7] - 2026-12-21

### Fixed
- In rolling captions, a line said again after a pause could be dropped as
  if it were still on the screen. A line is now carried over only from a cue
  that had not ended more than a second before. YouTube's rolling captions
  come out as before (checked on 40 real tracks: the same text, byte for
  byte), so transcripts already made need not be made again.

### Added
- `audit --verify` checks each transcript in Drive against its manifest
  entry and lists every discrepancy, changing nothing: a file missing,
  trashed, moved, emptied or replaced; a header that lacks any of its five
  fields (Title, Video ID, URL, Words, Source) or names another video; a URL
  that is not a YouTube link to the entry's video; a header word count that
  is not a whole number, or a word count in the header or the manifest that
  differs from the text; a text changed since it was made; and files in the
  folder that no entry names.
- New transcripts record their provenance in the manifest: the caption
  track's language, whether a person wrote it or it is automatic, when it
  was downloaded, and SHA-256 checksums of the captions and of the text.
  The transcript files are unchanged, older manifests still load, and the
  schema number stays 1.

### Changed
- The README, setup guide and offline demo show Markdown first. The default
  format when `file_format` is not set is still `txt`.

## [1.4.6] - 2026-12-20

### Fixed
- Captions with word timings that do not roll, such as a person's timed
  captions, lost every line but the last of each cue. A line is now left
  out only when the cue before showed it. Rolling captions come out as
  before.
- A manifest was read without checking it: one with a schema number from a
  newer version was accepted, and a video marked `completed` without a
  Drive file was never done again. Such a video is now done again, and a
  manifest with an unknown schema number, an entry under another video's
  ID, an unknown status or a value of the wrong type is refused, untouched.
- Captions that were certainly cut short were still used when a second
  download was cut in the same place. They are now never used; the video is
  tried again on the next run. Captions that only stop early, or only lack
  the blank line at the end, are still used when two downloads agree.
- `refresh` could replace a transcript with its own first part when fewer
  than 40 words were missing at the end.

### Added
- `refresh --short` finds and completes transcripts that were saved from
  part of their captions before 1.4.5, without downloading the captions of
  every video again.
- The manifest status `skipped`, for a video you want left out for good.

## [1.4.5] - 2026-12-19

### Fixed
- `sync` saved a transcript as finished when YouTube had sent only the
  first part of its captions, and never looked at it again. Captions that
  break off in the middle of a line, or end well before the video does,
  are now downloaded again before they are used. If no two downloads
  agree, the video is tried again on the next run.

## [1.4.4] - 2026-12-19

### Fixed
- Videos of television channels came out in capitals, some with a third
  of the words missing. Since 1.2.0 captions written by a person are
  preferred to YouTube's automatic ones, and these channels upload their
  live broadcast captions as such. The automatic captions are now used
  when a person's are in capitals or have under 80% of the words.
- A video whose person-written captions cover only part of it, such as
  the introduction to a long debate, came out cut short. The same rule
  now catches it.
- `refresh` replaces a transcript in capitals or of part of a video even
  when the better captions have no punctuation. It fetches the captions of every
  finished video once more.

## [1.4.3] - 2026-12-19

### Fixed
- Live television captions that grow word by word ("NEWS", "NEWS
  REPORTER", ...) came out with every step in the text. Each word is now
  kept once.
- A caption given several times at the same moment is kept once.
- `refresh` accepts a much shorter text when the old one repeats itself
  like this, if nothing that was said is missing. It fetches the captions
  of every finished video once more.

## [1.4.2] - 2026-12-19

### Fixed
- `refresh` now finds the transcripts made by 1.4.0 and earlier that the
  caption fixes in 1.4.1 and below apply to. 1.4.1 took them for up to
  date. It fetches the captions of every finished video once more.
- Your own yt-dlp configuration file no longer affects a run. Options
  there, such as `--download-archive` or `--convert-subs`, could make
  videos look as if they had no captions. For a proxy, set
  `HTTPS_PROXY`.
- A word that starts with a dot keeps the space before it: "Java to
  .NET", "the .env file".
- The README said that a video in another language may get YouTube's
  machine translation. It is recorded as having no captions.

## [1.4.1] - 2026-12-19

### Fixed
- `refresh` no longer stops for good at a video whose captions YouTube
  keeps refusing: it lists the video and goes on. Two in a row still
  stop the run.
- On a video with dubbed audio, the English track can be a dub's captions
  translated into English. It is no longer used, also when it is the only
  one: the video then counts as having no English captions.
- `refresh` now notices a long missing passage that has everyday phrases
  in it; before, such phrases could hide the loss.
- `refresh` leaves a transcript alone when the new captions are stuck on
  one phrase, repeated over and over.
- Formatting typed into captions as text (`<i>`, `<b>`) is removed.

## [1.4.0] - 2026-12-19

Transcripts made by an earlier version can be brought up to date.

### Added
- **`yt2drive refresh`** fetches the captions of finished videos again
  and, where the text comes out different, overwrites the same Drive
  file, so links keep working. Until now a fix to the caption cleaner,
  such as 1.3.0's for spoken repeats and misplaced lines, reached only
  videos added after it. It is a dry run by default, goes at the pace
  set in `config.toml`, carries on where a stopped run left off, and
  saves each old text in `refresh-backup/` first. It leaves alone, and
  lists, files a person has added to or whose new text would be worse:
  much shorter, a passage or the punctuation missing, or all in
  capitals. See [usage](docs/usage.md#bringing-old-transcripts-up-to-date).
- The manifest records which caption rules made each transcript
  (`text_rules`). Manifests from earlier versions need no change.

### Fixed
- **No more machine translations in place of the speech.** Two kinds of
  video could get English that YouTube had translated back from another
  language: a video with dubbed audio, whose automatic `en` captions can
  come from a dub (`en-orig`, the speech as recognised, is now used),
  and a video with human captions in other languages, whose English
  translations were requested and, when refused, kept the real English
  track from being fetched (they are no longer requested).
- When a person's English captions exist but their download fails, the
  video is retried later instead of using the automatic ones.

## [1.3.2] - 2026-12-18

Small fixes to the exit-code contract that 1.3.1 set out: 2 means "try
again later", 4 means some items failed and are retried, and 1 means
the setup needs fixing. Where the code disagreed with its own `--help`,
the code now follows the help.

### Exit codes
What a script reading the exit status sees differently from 1.3.1.

`yt2drive sync`: **2 instead of 4** when a run stopped by per-video
failures then meets exhausted quota while mirroring renames. Quota is
systemic, so the run ends "RUN STOPPED EARLY", as any quota stop does,
not under the per-video banner. In a queue, this stops the queue.

`yt2drive rename-to-titles`, `dedupe`, `normalize-typography`, `export`,
`bootstrap`: **2** when quota or a rate limit runs out (or Drive is full)
partway through the files, at the first file that meets it, with one
line. Before, each file was tried in turn and listed as failed: exit 4,
or 0 where the failure was in reading files (`bootstrap`, and the reads
in `rename-to-titles` and `dedupe`).

`yt2drive status`, `watchdog`: **1** for `--interval` below 1 (a usage
error). `watchdog --interval -5` gave a traceback (also exit 1);
`watchdog --interval 0` and `status --watch --interval 0` ran with no
pause, and `status --interval 0` showed the snapshot (exit 0).

Unchanged codes, clearer output: a Drive folder or file that was not
found (404) or that the account has no permission for (403) still exits
1 from the tools, now with one line naming its ID instead of a
traceback.

### Fixed
- **A quota stop during renames is reported as one.** Renames still run
  after a per-video stop; if they meet exhausted quota, the run now
  says so and exits 2.
- **The Drive tools stop at the first exhausted quota**, as their
  `--help` and `docs/usage.md` say, instead of retrying every remaining
  file against it. Each per-file loop lets it through to the shared
  guard (`resilience.stops_on_outage`).
- **A mistyped folder ID or a missing permission is one line** in every
  tool that uses that guard, naming the folder or file ID and the likely
  cause. Sign-in errors are handled as before.
- **`--interval` must be 1 or more** in `status` and `watchdog`.

## [1.3.1] - 2026-12-18

Fixes where 1.3.0 broke its own exit-code contract: 2 means a systemic
failure that a later run is expected to get past, 4 means some items
failed and are retried, and 1 means the setup needs fixing. The changes
below bring the code into line with that contract, so this is a patch
release.

### Exit codes
What a script reading the exit status sees differently from 1.3.0.

`yt2drive sync`: **4 instead of 2** when the circuit breaker is tripped
by per-video failures alone, such as five new premieres in a row. The
run still stops there and still mirrors renames, as in 1.3.0. A stop
with any systemic failure in the streak (throttling, the network, Drive)
still exits 2.

`yt2drive queue`: a job stopped that way no longer stops the queue; the
jobs after it run. The queue exits 4 if nothing else went wrong.

`yt2drive bootstrap`, `dedupe`, `export`, `rename-to-titles`,
`normalize-typography`, `convert-to-markdown`: **2 instead of 1** (a
traceback) when Drive is down or the network drops and the retries run
out, with a one-line message. A permanent error, such as a rejected
sign-in or a missing permission, is unchanged.

`yt2drive convert-to-markdown`: **2 instead of 4** when the Drive
account's storage is full. It stops at the first write Drive refuses
instead of trying every file.

### Fixed
- **Per-video failures no longer stop the queue.** A breaker trip caused
  only by failures that each belong to one video exited 2, which the
  queue reads as systemic, so it skipped every later playlist, and could
  do so month after month. The run now ends "RUN STOPPED AFTER REPEATED
  PER-VIDEO FAILURES" (exit 4), and the breaker's message no longer
  calls such a stop systemic.
- **The queue summary names the cause.** A job with failed videos reads
  "some videos failed; retried next run", and a stopped job "stopped
  early (throttling, quota, a full Drive, the network or Drive errors)".
- **The Drive tools answer an outage in one line** (exit 2), from one
  shared guard (`resilience.stops_on_outage`), instead of a traceback.
- **A full Drive stops `convert-to-markdown`** at the first refused write,
  as 1.3.0's notes said it did.
- **Several files found for one video during an upload** are recorded as
  the "several files" (per-video) failure they are. The note's wording
  did not match the category, so in the run it happened the breaker
  counted it as a Drive error.

### Changed
- The README no longer quotes test and line counts, which went stale.
- `docs/architecture.md` has a "Known limitations" section: an outdated
  yt-dlp is read as per-video failures, and a Doc that can never be
  styled counts as systemic on every run.

## [1.3.0] - 2026-12-17

1.2.1 changed exit codes and began refusing some configurations that
1.2.0 accepted, so under Semantic Versioning it should have been a minor
release, not a patch. This release changes exit codes again and is
numbered as a minor release.

### Exit codes
What a script reading the exit status sees differently from 1.2.1. Every
command now uses the same numbers for the same meanings
(`yt2drive.pipeline.exits`): 1 could not start, 2 try again later, 3
locked, 4 finished with some items failed, 5 manifest not saved, 6 this
playlist, folder or manifest cannot be used.

`yt2drive sync`:
- **2 instead of 4** when the Drive account's storage is full. The run
  stops at the first upload Drive refuses. Before, each video failed in
  turn, and once every video had failed once, every run tried them all
  and exited 4.
- **2 instead of 4** when a Drive error (or any other systemic failure)
  repeats on the next run. 1.2.1 stopped counting any failure whose
  message matched the last run's; only per-video failures are exempt
  now (see Fixed).
- **4 instead of 2** when the only repeat failures are per-video ones
  whose message changes between runs, such as "Premieres in 3 days",
  then "in 2 days".
- **1** for a `--manifest` name kept for another file (`credentials.json`,
  `token*.json`, `client_secret*`, `config.*`, `jobs.*`) or an empty one.
  Before, `credentials.json` and `token.json` exited 0 and were replaced
  by a manifest; `config.toml` and `''` exited 6.

`yt2drive dedupe`, `rename-to-titles`, `normalize-typography`,
`convert-to-markdown`: **1 instead of 2** when they refuse to start (the
token belongs to another account; for `dedupe`, a manifest that is
missing, unreadable or for another folder; for `convert-to-markdown`, no
job by that name or a job for another account). 2 now only ever means
"try again later".

`yt2drive dedupe`, `rename-to-titles`, `normalize-typography`, `export`,
`convert-to-markdown`: **4 instead of 1** when the command finished but
some items failed or need attention (a read, move to Trash, rename,
restyle, export or conversion). `dedupe-all` passes the code of the
`dedupe` it stopped at through, as before.

`yt2drive bootstrap`: **5 instead of 1** when the manifest cannot be
saved, as for `sync`.

`yt2drive bootstrap`, `dedupe`, `export`, `audit`: **1** for a
`--manifest` name kept for another file, as for `sync`. Before, `export`
and `audit` read it as an empty manifest (exit 0) and `dedupe` refused it
as another folder's (exit 2).

`yt2drive convert-to-markdown`: **4** with one line for a job whose
manifest is not valid JSON or not a manifest, instead of a traceback
(exit 1). The job is skipped and listed; the others run.

`yt2drive queue`: a job may now be named `production` (exit 0 instead of
1). The table of all codes is in `docs/usage.md`; each command's `--help`
lists its own.

### Fixed
- **The circuit breaker classifies failures instead of comparing their
  text.** Each failure is throttling, network, Drive (systemic), or a
  premiere not yet out, another yt-dlp error about the video, or several
  files for one video (per-video). A per-video failure that repeats the
  same category as the same video's last run is not counted; a systemic
  one always is. In 1.2.1 a message that changed from run to run
  ("Premieres in N days") counted every time, so five such videos
  stopped every run, and a full Drive's constant message stopped
  counting after one pass. The rules are in `docs/architecture.md`.
- **Renames are mirrored when only per-video failures stopped the run.**
  A breaker trip caused by per-video failures alone no longer skips the
  rename step, which makes no YouTube calls. A systemic stop (quota, a
  full Drive, throttling, the network, Drive errors) still skips it.
  New videos are still taken first.
- **A full Drive stops the run** (exit 2) at the first refused upload, in
  `sync` and in every other upload through the retry code, as
  `docs/architecture.md` says.
- **`status` and `watchdog` see a run whatever the order of its
  options.** `yt2drive sync -v --apply`, `sync --limit 5 --apply` and
  `queue -v --apply` were reported as not running, and `watchdog` raised
  "All processes stopped". Each process's command line is now read as a
  command and its options; the queue's jobs are still told apart from a
  sync run on its own. The watchdog's re-arm line names the worker's pid.
- **`--manifest` cannot replace credentials or settings.** One rule, shared
  with the queue's job names, refuses `credentials.json`, `token*.json`,
  `client_secret*`, `config.*` and `jobs.*` in every command that takes
  `--manifest`. On macOS and Windows those files sit beside the
  manifests.
- **Every command that reads a manifest answers a broken one in one
  line**: not JSON, not UTF-8, a JSON list, or entries that are not
  objects. `convert-to-markdown` crashed with a traceback; `status`,
  `audit`, `dedupe` and the queue's entry count could crash on a
  manifest that was valid JSON but not a manifest. They share one
  checked loader, `manifest.read_data`.

### Changed
- **Watchdog notifications are opt-in.** The watchdog no longer runs
  `osascript` and `say` itself. Alerts go to `ALERT.txt` and its output;
  set `[watchdog] alert_command` in `config.toml` to run a program of
  your choice with the alert text (the example config shows a macOS
  banner with speech and a Linux `notify-send`).
- The queue no longer reserves the job name `production`. A job that
  shares a name with another folder's manifest is still refused by the
  manifest's folder check (exit 6).
- `sync --help` explains `--manifest`.
- `docs/usage.md` lists the tools' exit codes beside `sync` and `queue`.

## [1.2.1] - 2026-12-17

### Exit codes
What a script reading the exit status sees differently from 1.2.0.

`yt2drive sync`:
- **2** now also covers a rate limit or quota that outlasts the upload
  retries. Before, the video was recorded as failed and the run went on
  to the next one, usually ending with exit 4.
- **3** now also covers a manifest file that another run is using, even
  for another folder. Before, both runs went ahead (exit 0) and the one
  that saved last dropped the other's records.
- **1** for a `config.toml` that is not UTF-8 (or UTF-16), cannot be
  read, is a directory, names a table or key the tool does not use, or
  still holds the example's placeholders. Before, an unknown key was
  ignored (exit 0, with the default in its place), a bad encoding or a
  directory ended in a traceback, and the example's placeholders were
  sent to Google (exit 6 after signing in).
- **4 instead of 2** when the only failures are videos that fail exactly
  as they did on the last run. Those no longer count toward the circuit
  breaker, so the run reaches every other video and ends "partial".

`yt2drive queue`, `dedupe-all`, `convert-to-markdown`: **1** for the same
`config.toml` problems, and for a `jobs.toml` with an unknown key or
table or a placeholder left in.

`yt2drive bootstrap`: **3 (new)** when another run is using the manifest.

`yt2drive export`: **1** with one line for a manifest that is not valid
JSON, instead of a traceback.

### Fixed
- **New videos are always reached.** A run now takes new videos first,
  then ones that failed before, then ones found to have no captions or
  to be unavailable, with or without `--limit`. A video that fails with
  the same error as on the last run is logged and recorded but not
  counted by the circuit breaker, so a handful of permanently failing
  videos can no longer stop every run before it gets to the new ones.
  Throttling ("rate limited", YouTube's "try again later") always
  counts, so the breaker still stops a run quickly while YouTube is
  throttling it.
- A rate limit or quota that outlasts the upload retries stops the run
  with exit 2, as it already did during renames, instead of failing each
  remaining video in turn.
- A run that has stopped (circuit breaker, quota, Ctrl-C) no longer goes
  on to the rename step.
- Two first runs into different folders that share a manifest name no
  longer lose records: each run also locks its manifest file, and the
  second is refused with exit 3.
- `rename-to-titles` renames only files with a whole transcript header
  (title, a well-formed video ID and the delimiter line or front
  matter). A notes file with a `Title:` line is left alone.
- `export` writes each video once. Re-running after a second video with
  the same title has joined no longer writes the first video again under
  its new, ID-suffixed name; a video already in the folder under any
  name is skipped. Titles that differ only in case (including Unicode
  case, such as "ΟΔΟΣ" and "οδοσ") are treated as shared, as macOS and
  Windows treat them as one file name.
- `config.toml` is read as bytes and checked: a UTF-8 or UTF-16
  byte-order mark is accepted (the UTF-16 that Windows PowerShell 5.1
  writes with `>`), and any other encoding, an unreadable file or a
  directory stops with one line naming it. An unknown table or key
  (`[behavior]`, `file_fromat`) is refused with the nearest real name,
  as `jobs.toml` already was. The example's placeholder values are
  refused before signing in.
- `watchdog` and `status` no longer report "Supervisor died" for a
  `sync --apply` run on its own, with no queue behind it.
- `check-auth` without `credentials.json`, or with an unusable
  `config.toml`, still lists the checks it could make (yt-dlp, the
  config) before the failed one, and lists the rest as skipped.
- A bug while reading the destination folder at the start of a run is
  raised as the bug it is, instead of being reported as "could not list
  the Drive folder".

### Changed
- Every command's `--help` has a one-line description and ends with its
  exit statuses.
- `docs/setup.md` gives one install route per system (macOS, Linux,
  Windows), each ending in a working `yt2drive check-auth`. The
  `pip install -r requirements.txt` route, which installed the
  dependencies but not the command, is gone; `requirements.txt` stays,
  checked by a test against `pyproject.toml`.
- `docs/usage.md` and the `status` help say which log files `status`
  reads and how to write one.
- The exit statuses are defined in one module,
  `yt2drive.pipeline.exits`.
- CI installs the built wheel in a clean virtual environment and runs
  `yt2drive --help` and the demo with it, and the coverage floor is 89%.
- The test Drive pages its listings, so the code that follows
  `nextPageToken` is tested.

### Removed
- The forwarders kept in a checkout for 1.1.0 commands: the top-level
  `tools/` and `pipeline/` packages, `run.py` and `run_queue.py`. Every
  command is `yt2drive <command>`, or `python -m yt2drive <command>`
  from a checkout. Configuration, tokens and manifests are found in the
  same place as before (see `yt2drive check-auth`).

  | Before | Now |
  |---|---|
  | `python run.py [options]` | `python -m yt2drive sync [options]` |
  | `python -u run_queue.py --apply` | `python -u -m yt2drive queue --apply` |
  | `python -m tools.check_auth` | `python -m yt2drive check-auth` |
  | `python -m tools.<tool>` (for example `tools.rename_to_titles`) | `python -m yt2drive <tool with dashes>` (`rename-to-titles`) |
  | `from pipeline.<module> import ...` | `from yt2drive.pipeline.<module> import ...` |
  | `from tools.<tool> import ...` | `from yt2drive.tools.<tool> import ...` |
  | `python -m pytest -q` | unchanged |

  With the package installed (`pip install -e .`), `yt2drive <command>`
  is the same as the `python -m` form.

## [1.2.0] - 2026-12-17

### Exit codes
What a script reading the exit status sees differently from 1.1.0.

`yt2drive sync`:
- **6 (new)**: this playlist, folder or manifest cannot be used, and
  nothing was changed. That is a playlist that does not exist, is
  private or could not be listed completely; a folder that was not found
  or is read-only; or a manifest that cannot be read or belongs to
  another folder. All of these exited 1 before.
- **2** now also covers a temporary failure on the first Drive calls
  (reading the folder, checking the account, listing the folder): a
  network error (including "Network is unreachable" and "No route to
  host"), a timeout, an HTTP 5xx or 429, or Drive's rate limit or quota
  (daily and project quotas included), after retries. These exited 1
  before. A permanent error there (such as a missing permission) still
  exits 1.
- **2** now also covers a rate limit or quota that runs out while files
  are being renamed. This exited 4 before, after every remaining rename
  had been retried against it.
- **2** now also covers an HTTP 5xx from YouTube, or a network failure
  such as "Resource temporarily unavailable", while listing the
  playlist. A 503 ("Service Unavailable") or "temporarily unavailable"
  exited 6 before.
- **130 (new)**: Ctrl-C, with one line instead of a traceback. Before,
  Python's own handling ended the process by the signal, which a shell
  also reports as 130, but a parent process saw -2.
- **1** now means only a set-up problem that would fail for any
  playlist: a bad command line, configuration, a missing `yt-dlp`, the
  wrong signed-in account, a token file that cannot be read, a sign-in
  needed outside a terminal, or a permanent Drive refusal.
- 0, 3, 4 and 5 are unchanged.

`yt2drive queue --apply`:
- **6 (new)**: the queue ran to the end, but at least one job failed on
  its own (its sync exited 3 or 6). Before, such a job stopped the queue
  (exit 2), and so did a job whose manifest could not be read or
  belonged to another folder.
- **130 (new)**: Ctrl-C. This exited 2 before.
- 0, 1, 2 and 4 keep their meanings. 2 still means the queue stopped on
  a systemic failure: a job exited 1, 2 or 5, or ended any other way
  (including a job interrupted on its own, without the queue).

Every command:
- **130 (new)** on Ctrl-C, with one line instead of a traceback, from
  all 13 `yt2drive` commands however they are started (`yt2drive
  <command>`, `python -m yt2drive...`, and `python run.py`, `python
  run_queue.py` and `python -m tools.<tool>` in a checkout). `status
  --watch` and `watchdog` exited 0 on Ctrl-C before; the others printed
  a traceback.
- **1 (was 2)** for a bad command line (an unknown option or a
  malformed value) and for `yt2drive` with an unknown command. argparse's
  usual 2 would read as "try again later".

### Changed
- **The queue goes on past a job's own failure.** A job whose sync exits
  3 or 6 is recorded and the next job starts; before, any exit other
  than 0 or 4 stopped the queue. Exits 1, 2 and 5 and anything else
  still stop it, and so does Ctrl-C. The summary names the failed jobs
  and why.
- `queue`, and its dry run, check every job's `file_format` and `account`
  before the first job starts. `file_format` is read case-insensitively,
  as in `config.toml`.
- `sync --limit N` takes new videos first, then failed ones, then ones
  already found to have no captions or to be unavailable, so videos that
  fail or are empty on every run can no longer fill the limit each time.
  Without `--limit`, videos are processed in playlist order as before.
- Drive calls name shared drives, so a destination folder in a shared
  drive works.
- Windows is supported and tested in CI.
- `queue --wait-for-pid` works on Windows.
- The README is shorter and leads with an image of the offline demo.
  Setup, command reference and design notes moved to `docs/setup.md`,
  `docs/usage.md` and `docs/architecture.md`.
- `docs/demo.svg` is rendered from the demo's output by
  `examples/render_demo_svg.py`, and a test fails when it goes stale.
- The code is one package, `yt2drive` (`yt2drive.sync`, `yt2drive.queue`,
  `yt2drive.pipeline`, `yt2drive.tools`), and the wheel installs only that
  name instead of the generic top-level `pipeline`, `tools`, `run`,
  `run_queue` and `yt2drive` modules. In a clone, `python run.py`,
  `python run_queue.py`, `python -m tools.<tool>` and imports such as
  `from pipeline.lock import FolderLock` still work through thin
  forwarders. The queue starts each job as `python -m yt2drive.sync`;
  `tools.status` and `tools.watchdog` recognise both forms.
- A dry run (`run.py` without `--apply`) lists the new videos and the
  renames it would make without downloading any captions or pausing
  between videos, so it finishes in seconds. `--fetch` keeps the old
  behaviour (download and clean each new video's captions). A run no
  longer pauses after its last video.
- `run.py`, `run_queue.py` and the pipeline modules log through Python's
  `logging` module. Default output is unchanged.
- Tests run under pytest and are organised by behaviour; the fakes raise
  real `HttpError`s, so the retry code runs in the tests.
- CI adds ruff (lint and format), a coverage floor, Python 3.14, a macOS
  job, a timeout and Dependabot.
- `.gitignore` is regrouped and covers standard Python build and coverage
  files.
- Shorter code comments; unused code removed (`drive.get_name`,
  `format.SOURCE_ASR`, the `as_doc` parameters and the unused `docs_api`
  argument of `drive.read_header`).

### Fixed
- A temporary Drive failure at the start of a run (network, 5xx, rate
  limit or quota) stops it with exit 2, "try again later", instead of
  exit 1, which reads as a configuration problem.
- "HTTP Error 503: Service Unavailable" from YouTube while listing the
  playlist is temporary (exit 2), not a playlist that cannot be used
  (exit 6). In a queue it now stops the queue instead of every job
  failing in turn against the same outage.
- "Video unavailable. This content isn't available, try again later",
  YouTube's answer to a throttled session, counts as throttling: it is
  retried with backoff and counted by the circuit breaker, instead of
  recorded as a deleted video.
- A network failure that the Google client passes on as a plain
  `OSError` ("Network is unreachable", "No route to host") is retried
  and then treated as temporary (exit 2), as the token refresh already
  did; it exited 1 at once. Drive calls and the token refresh now share
  one rule for network errors.
- Drive's `dailyLimitExceeded` and `quotaExceeded` errors are retried
  as rate limits and stop the run with exit 2 when they persist.
- A rate limit or quota that runs out during the rename step stops the
  run (exit 2), as it does during uploads, instead of retrying each
  remaining rename five times and ending with exit 4.
- "Resource temporarily unavailable" and other network failures while
  listing the playlist are temporary (exit 2), not a playlist that
  cannot be used (exit 6).
- A bad command line exits 1 with the usage message, not 2.
- Ctrl-C ends `sync`, `queue` and every other command with one line and
  exit 130 instead of a traceback, including the `python -m
  tools.<tool>` forwarders, `status --watch` and `watchdog`. The folder
  lock is still released.
  The queue gives the job it interrupted a few seconds to finish
  cleanly, and its summary reports that job as interrupted, not as not
  started.
- One queue job's unreadable manifest, or a manifest that belongs to
  another folder, no longer stops the whole queue: the job exits 6 and
  the queue goes on. The mismatch message names where the folder ID came
  from (`config.toml`, or `jobs.toml` / `--folder-id`) instead of always
  saying `config.toml`.
- A file adopted from an interrupted run whose header cannot be read is
  recorded under its name in Drive, not the video's current title, so a
  rename made on YouTube in between is still applied.
- A token file that cannot be read (not JSON, not UTF-8, not a JSON
  object, or missing fields) stops with a message to delete it and sign
  in again, instead of a traceback.
- A `.txt` header title wrapped in quotation marks keeps them when read
  back (by `bootstrap`, `rename-to-titles` and adoption).
- `rename-to-titles` names a file exactly as `sync` does; it no longer
  turns `/` in a title into `-`.
- Log lines with non-ASCII titles are no longer dropped when output is
  ASCII with `PYTHONUTF8=0`; characters the output cannot hold are
  replaced.
- Ctrl-C while the manifest is being saved no longer leaves a temporary
  file behind.
- `bootstrap --apply` reports a manifest it cannot save with a message
  and exit 1 instead of a traceback.
- `export` avoids the file names Windows reserves (`CON`, `NUL`, `COM1`
  and so on).
- Saving the manifest works on Windows. It fsynced a read-only handle,
  which Windows refuses, so every run stopped after one video.
- Video titles from yt-dlp are read as UTF-8 whatever the locale. On
  Windows a non-ASCII title was garbled.
- `audit -o`, the watchdog's `ALERT.txt` and the other text files are
  written and read as UTF-8, and output redirected to a file on Windows
  is UTF-8, so non-ASCII titles no longer crash them.
- `status` and `watchdog` no longer crash on Windows. Without `pgrep`,
  `status` says processes are not shown, and `watchdog` stops with a
  message.
- A file adopted from an interrupted run (uploaded, but the manifest
  was not saved) is renamed when its video is renamed, like any other.
- On Windows, folder lock files are removed after a run, a lock held by
  a running command can be read by `status`, and a lock left by a
  finished process is no longer reported as held.
- Rolling auto-captions are cleaned by their cue layout (the new line of
  each cue) instead of by matching words, so speech the speaker really
  repeats ("no, no", "in Paris, in Paris") is no longer dropped.
- A video with English captions written by a person (`en`, `en-US`,
  `en-GB` or another `en-*`) now uses them instead of YouTube's automatic
  captions. `en-GB` and other regional tracks were not requested before.
- A sync rename of a `.txt` file now updates the Title line in its header
  too, as it already did for `.md`, so `rename_to_titles` no longer
  renames the file back to the old title.
- Updating a Google Doc's Title line is safe to retry: a retry after a
  lost reply no longer garbles the line.
- `audit` sorts misses by manifest status and the HTTP status of Google
  errors, not by words inside the message: a Drive 503 is no longer
  reported as a deleted video, nor a full Drive as age-restricted.
- `check-auth` reports a folder it cannot open (a wrong ID, no access)
  as a FAIL line and exits 1, instead of a traceback. Its calls are
  retried like the rest of the tool's.
- A network failure while refreshing the Google token is retried, then
  stops the run with exit 2. It no longer opens a browser sign-in.
- A browser sign-in starts only in an interactive terminal and when
  `YT2DRIVE_NO_BROWSER` is unset; otherwise the run stops with exit 1
  and says to run `yt2drive check-auth`.
- A queue job on another account no longer inherits `auth.email` from
  `config.toml`. `email = ""` in a job turns the account check off.
- `normalize_typography` resolves styles inherited from the Doc's named
  styles, so never-styled Docs are no longer counted as compliant.
- `rename_to_titles`, `normalize_typography` and `convert_to_markdown`
  refuse to write as the wrong account (exit 2), like sync and dedupe.
- Values in `jobs.toml` are stripped the same way by every command.
- `--limit` rejects negative numbers.
- Only speaker labels are removed from the start of caption lines.
- YouTube's bot check is treated as throttling whatever the apostrophe.
- `dedupe` skips a copy whose tracked original changed since the preview.
- The watchdog stops with a message when `pgrep` is missing; status and
  watchdog look only at the current user's processes.
- A pip-installed copy never keeps state in `site-packages`.
- The source distribution includes the test helpers, so its tests run.
- `yt2drive` prints the error message of a command that stops with one
  (a missing or invalid config, missing credentials) instead of exiting
  silently, and restores `sys.argv` afterwards.
- Dropped connections, timeouts, DNS and TLS failures on Google API calls
  are retried with backoff like 5xx errors. If the folder cannot be read
  or listed at the start of a run, the run stops with exit 1 and a
  one-line error instead of a traceback.
- A missing `yt-dlp` stops the run with install instructions instead of a
  `FileNotFoundError` traceback; `tools.check_auth` reports whether it is
  installed.
- `tools.export` limits file names by bytes as well as characters, so
  long emoji or CJK titles no longer fail with "File name too long".
- `tools.rename_to_titles` decides which of several same-title files gets
  the ` [videoId]` suffix by the files themselves (the one already holding
  the plain name, else the oldest), not by listing order, so a second run
  renames nothing.
- Renaming a Google Doc whose header `Title:` line is empty no longer sends
  an empty delete range, which the Docs API rejects.
- A manifest written by a newer version (unknown keys) loads, and a
  truncated or corrupt manifest stops the run with its path instead of a
  traceback. Manifests now record `"schema": 1`.
- A playlist listing that fails because YouTube is throttling or the
  network is down is reported as such (exit 2) instead of "check the URL
  … playlist is public". A wrong, private or deleted playlist is still
  exit 1.
- Bootstrap records each file's header title, not its filename, so the
  first run after a bootstrap no longer renames every `.txt`/`.md` file
  or re-uploads the `.md` ones.
- Caption de-duplication applies only to YouTube's rolling auto-captions;
  manual tracks keep every cue.
- Drive's 403 `rateLimitExceeded` / `userRateLimitExceeded` errors are
  retried with backoff. Other 403s are still permanent.
- `tools.convert_to_markdown` works without `jobs.toml`, converting the
  `config.toml` folder with `manifest.json`.
- `run_queue.py --wait-for-pid` treats a process owned by another user as
  still running.

### Security
- Values in Drive queries are quoted and escaped by one helper.
- New state and lock directories are created readable by the current user
  only (on macOS they are the same directory as the credentials), and
  lock files are written `0600`.
- `tools.dedupe`, which moves files to Trash, checks the signed-in account
  like a sync run does: `--account-email`, or `[auth] email` for the
  configured profile. `tools.dedupe_all` passes each job's `email`.
- Config, credentials, tokens and state live in the per-user config and
  state directories (or `YT2DRIVE_HOME`), outside the code checkout. A
  checkout that already keeps them in the repository folder keeps using it.
- Folder IDs, playlist URLs and video IDs are validated; yt-dlp receives
  `--` before the URL.
- The redundant `drive.metadata.readonly` scope is no longer requested.
  Existing tokens refresh without a new consent.
- `tools.status` reads `/tmp/queue*.log` only when the file is owned by
  the current user; the watchdog passes notification text to `osascript`
  as arguments.

### Added
- `pyproject.toml`, so `pip install -e .` works, with a `dev` extra for
  the test and lint tools.
- A `yt2drive` command whose subcommands (`sync`, `queue`, `status`,
  `bootstrap`, ...) run the existing entry points with the same flags.
- `--verbose` / `--quiet` for `run.py` and `run_queue.py`; the queue
  passes the flag on to each job.
- `tools.status` lists the folder locks held by running commands and
  reads run logs from `logs/` in the state directory.
- `run.sync()` returns a `RunResult` with the counts and exit code.

## [1.1.0] - 2026-12-16

### Fixed
- Every file the tool creates carries its video ID as a private Drive
  property, so a create whose reply is lost is found again instead of
  uploaded twice.
- Cleanup and bootstrap identify transcripts by video ID, never by title.
  Cleanup moves only an exact copy of a tracked transcript to Trash and
  re-checks each file just before it does.
- A Google Doc whose styling fails is recorded as `format_pending` and
  styled on the next run. Google Docs output works again (the styling
  helper was missing in 1.0.0).
- Manifest saves are atomic; a failed save stops the run (exit 5) and
  keeps the last good copy.
- An operating-system file lock stops two runs writing to one folder.
- Network errors and timeouts are retried later, not reported as
  unavailable videos.
- The caption cleaner reads cue timing and removes rolling repetition
  only between adjacent cues.
- Export reads each file by its stored type, never overwrites a different
  file, and writes atomically.

### Added
- Exit codes for `run.py`: 0 done, 1 could not start, 2 stopped early,
  3 folder locked, 4 partial, 5 manifest not saved.
- Optional `[auth] email`: a run refuses to write when the saved token
  belongs to a different account.
- `examples/demo.py`, an offline demonstration whose output the README
  quotes.

### Changed
- The queue never edits `config.toml`; each job's settings are passed to
  that job alone, and job files are validated.
- `delete_removed = true` is refused; `tools.dedupe` needs a manifest for
  the folder; the default report covers `manifest.json` plus one manifest
  per `jobs.toml` job.
- Tokens are written readable by the current user only.

## [1.0.0] - 2026-12-14

First versioned release.

- Lists a playlist with yt-dlp, downloads existing English captions and
  removes YouTube's rolling-caption repetition.
- Uploads plain text or Google Docs with a header naming the video.
- Syncs titles, reprocesses documents deleted from Drive, and reports
  videos it could not process.
- Several playlists in series (`run_queue.py`), each with its own account
  and manifest.
- Every command is a dry run until `--apply`.
- Licensed under Apache-2.0.

[Unreleased]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.5.1...HEAD
[1.5.1]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.4.7...v1.5.0
[1.4.7]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.4.6...v1.4.7
[1.4.6]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.4.5...v1.4.6
[1.4.5]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.4.4...v1.4.5
[1.4.4]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.4.3...v1.4.4
[1.4.3]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.4.2...v1.4.3
[1.4.2]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.4.1...v1.4.2
[1.4.1]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.3.2...v1.4.0
[1.3.2]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.3.1...v1.3.2
[1.3.1]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/JonathanFerry/youtube-playlist-to-google-drive-transcripts/releases/tag/v1.0.0
