# Architecture

How a sync run works and why it is built the way it is. The
[README](../README.md#design-choices) has the short version.

- [Package layout](#package-layout)
- [One run, step by step](#one-run-step-by-step)
- [The manifest](#the-manifest)
- [Telling videos apart](#telling-videos-apart)
- [Retries and idempotent writes](#retries-and-idempotent-writes)
- [The circuit breaker](#the-circuit-breaker)
- [Locking](#locking)
- [Authentication](#authentication)
- [Caption cleaning](#caption-cleaning)
- [Output format](#output-format)
- [Testing](#testing)
- [Known limitations](#known-limitations)

## Package layout

```text
yt2drive/               the package (the only thing pip installs)
  cli.py                the yt2drive command
  sync.py               process one playlist (yt2drive sync)
  queue.py              process several in series (yt2drive queue)
  pipeline/             library modules, never run directly
    auth                OAuth sign-in, token cache, account check
    config              config.toml and jobs.toml loading and validation
    fetch               yt-dlp: playlist listing and caption download
    clean               WebVTT to prose, rolling-caption de-duplication
    format              transcript header and body, in one place
    drive               Drive and Docs calls: upload, rename, read
    manifest            per-folder state keyed by video ID
    resilience          retry with backoff, circuit breaker
    lock                one writer per destination folder
    paths  log          config/state directories, logging
  tools/                run occasionally, on their own
    bootstrap             record transcripts already in a folder
    check_auth            verify the account and the folder
    audit                 what was captured, and why the rest was not
    status / watchdog     progress, and alerts when a run breaks
    dedupe / dedupe_all   move verified duplicate copies to Trash
    export                copy transcripts to a local folder
    rename_to_titles      names from each file's header title
    normalize_typography  restyle Google Docs
    convert_to_markdown   turn tracked .txt files into Markdown in place
    refresh               bring older transcripts up to date

examples/demo.py        the offline demonstration
tests/                  offline tests and the in-memory Drive they use
```

## One run, step by step

```mermaid
flowchart LR
    P[YouTube playlist] -->|yt-dlp: list IDs + titles| S[sync]
    M[(manifest.json<br/>per folder)] <-->|skip completed,<br/>save after each video| S
    S -->|yt-dlp: English captions| C[clean: WebVTT to prose]
    C --> F[format: header + body]
    F -->|create, tagged with video ID| D[Drive folder<br/>.txt / Markdown / Google Doc]
    S -->|renamed on YouTube| D
```

1. Take the folder lock and load the manifest for that folder. A
   manifest that cannot be read, or that belongs to another folder,
   stops the run (exit 6) with nothing changed.
2. List the playlist with yt-dlp. An incomplete listing stops the run
   (exit 6) rather than reporting most videos as removed.
3. For each video ID not recorded as `completed`: download its English
   captions, clean them, build the header and body, and upload. The
   manifest is saved after every video, atomically, so an interrupted
   run resumes where it stopped. Videos never tried before come first,
   then ones to retry after a failure, then ones already found to have no
   captions or to be unavailable; within each group, playlist order.
   `--limit N` takes the first N in that order. Videos that fail on every
   run therefore never keep a run from reaching new ones.
4. For videos renamed on YouTube, rename the Drive file and update its
   header `Title:` line. Skipped when the run has stopped for a systemic
   reason (quota, a full Drive, throttling, the network, Drive errors),
   since every rename would meet the same problem. A stop caused only by
   per-video failures (see [the circuit breaker](#the-circuit-breaker))
   does not skip it: renames make no YouTube calls.
5. Report what was added, skipped, renamed, and what left the playlist.
   Nothing is ever deleted.

## The manifest

One JSON file per destination folder, keyed by YouTube video ID. Each
entry records a status and, once uploaded, the Drive file ID. A finished
entry also records which version of the caption rules made its text
(`text_rules`), so `refresh` can find the transcripts made with older
ones.

| Status | Meaning | Next run |
|---|---|---|
| `completed` | Transcript exists in Drive | skipped |
| `format_pending` | Google Doc uploaded, styling not yet applied | styles that same file, no second upload |
| `no_captions` | No English caption track | retried |
| `unavailable` | Private, deleted or region-blocked | retried |
| `failed` | Unexpected error | retried |
| `skipped` | Left out for good by a person, who sets this in the file | skipped |

Only `completed` and `skipped` suppress reprocessing, so a video that
gains captions or becomes public later is picked up automatically. A save writes a
temporary file in the same directory, flushes it, and replaces the old
file in one step; if that fails, the last good manifest is left as it
was and the run stops with exit 5.

A manifest is checked each time a command reads it, and a wrong one is
refused whole, untouched (exit 6 in `sync`): a schema number this version
does not know, an entry filed under another video's ID, an unknown status,
or a value of the wrong type. Guessing at those could upload a file twice
or lose track of it. Keys this version does not know are ignored, and
manifests from before the schema number was recorded load as they are. One
thing is repaired instead: an entry marked `completed` without a Drive file
counts as failed and is done again. If the file is in the folder after all,
it is found by its video ID and not uploaded twice.

## Telling videos apart

A title cannot identify a video: two interviews can share one, and a
creator can rename a video at any time. So:

- Everything is keyed by the 11-character YouTube video ID.
- A video listed twice in a playlist is processed once.
- A renamed video keeps its file; only the name (and the header line)
  changes. A file adopted from an interrupted run is recorded under the
  title it has in Drive (its header, or its name if the header cannot
  be read), so a rename made in between is still applied.
- A video that leaves the playlist keeps its transcript. A video pulled
  from YouTube makes its transcript the only surviving copy, so removal
  is never mirrored; `delete_removed = true` is refused.
- The only command that removes anything is `dedupe`, and it only moves
  to Trash a file with the same video ID and the same transcript, word
  for word, as one the manifest tracks. The headers are not compared, so
  a note you added to a copy's header goes to Trash with it.
- A transcript you move out of its folder, or put in Trash, counts as
  missing: the next run says so and makes it again.

Each file's header records the title, video ID and URL it was made from.
Tools that work on a folder without a manifest (`bootstrap`,
`rename-to-titles`) read that header, because file names may have lost
characters (colons, slashes, question marks) on a trip through a local
file system, while the header has not. A sync rename therefore updates
the header and the name together, so the two never disagree.

## Retries and idempotent writes

- **Google API calls** are retried on 429, 5xx, Drive's rate-limit and
  quota reasons (per user, per project and daily), and network errors
  (any `OSError` from the request: an unreachable network or host, a
  dropped, refused or timed-out connection, DNS, TLS), up to five
  attempts with exponential backoff (2 s doubling to a 64 s cap) plus
  jitter. The token refresh uses the same rule for network errors.
  Other errors, such as a 403 for missing permission, a bad certificate
  or a local file error, are raised at once. A rate limit or quota that
  outlasts the retries, while uploading or renaming, stops the run with
  exit 2 before the next video, and so does a full Drive (403
  `storageQuotaExceeded`), at the first upload it refuses. Any other
  upload that still fails counts as a failed item (exit 4, retried next
  run), and a run of such failures trips the circuit breaker (exit 2). Exhausted retries of any
  temporary failure on the calls made before the first write (reading
  the folder, checking the account, listing the folder) are exit 2 as
  well: the next run is expected to work. A permanent error there is
  exit 1.
- **Uploads are not blindly retried.** Every file the tool creates
  carries its video ID as a private Drive app property. If a create call
  fails, the folder is searched for a file with that property before any
  new attempt: one match is the file (the create landed but the reply
  was lost), several stop for review, none allows another attempt only
  for a transient error.
- **Header edits on Google Docs** re-read the document on every attempt
  and work out the edit from what is there now, and they name the
  revision they were computed from, so the Docs API refuses the edit if
  the document changed in between. A retry after a lost reply finds the
  line already updated and sends nothing.
- **Caption downloads** back off longer (from 15 s) because YouTube
  throttles for longer than an API does. "Try again later" (YouTube's
  answer to a throttled session, even when it begins "Video
  unavailable") counts as throttling, not as a missing video.
- **The playlist listing** treats an HTTP 5xx or 429, or a network
  failure ("Network is unreachable", "Resource temporarily
  unavailable", a timeout), as temporary (exit 2) before it looks for
  the messages that mean the playlist itself cannot be used (exit 6),
  since "503 Service Unavailable" would otherwise read as an unavailable
  playlist.
- **The tools** (`bootstrap`, `dedupe`, `export`, `rename-to-titles`,
  `normalize-typography`, `convert-to-markdown`, `refresh`) use the same retries.
  A temporary failure that outlasts them ends the tool with one line and
  exit 2, as in `sync`. A folder or file that was not found (404) or
  that the account has no permission for (403) ends it with one line
  naming the ID, and exit 1; any other error is raised as before.
  Exhausted quota or a rate limit stops a tool at the first file that
  meets it, even inside the loop that otherwise lists a failed file and
  goes on, and `convert-to-markdown` stops at the first write a full
  Drive refuses.
- **A circuit breaker** stops the run (exit 2, or 4 when only per-video
  failures tripped it); see below.

## The circuit breaker

A run stops after 5 consecutive or 50 total counted failures. That
pattern means something systemic (expired credentials, lost network,
quota, YouTube throttling), and stopping keeps the manifest accurate
instead of filling it with failed entries. Videos with no captions, and
private, deleted, members-only, age-restricted or region-blocked videos,
are recorded as `no_captions` or `unavailable`: handled outcomes, never
failures.

Each failure is put in a category, read from the note it is recorded
with (so a manifest from an earlier version is read the same way):

| Category | Kind | Examples |
|---|---|---|
| throttled | systemic | YouTube's 429, "not a bot", "try again later" |
| network | systemic | a yt-dlp timeout, a network error, an HTTP 5xx from YouTube |
| Drive or other | systemic | an upload or styling error, a sign-in error, anything unexpected |
| premiere | per-video | "Premieres in 3 days", "This live event will begin in 2 hours" |
| yt-dlp error | per-video | any other yt-dlp error about the video |
| several files | per-video | more than one file already created for the video |

The rules:

1. A systemic failure always counts.
2. A per-video failure counts the first time. When the same video failed
   with the same category on the last run, it is recorded and logged
   ("the same as last run: not counted") but not counted, so a few
   videos that fail on every run cannot stop each run before it reaches
   the rest. The category is compared, not the message, because a
   message can change from run to run ("Premieres in 3 days", then "in 2
   days").
3. A full Drive or a quota that outlasts the retries stops the run at
   once (exit 2), whatever the breaker's count.
4. When only per-video failures tripped the breaker (every failure since
   the last success, or in the run for the 50 ceiling), the run exits 4,
   as any run with failed videos does, so a queue goes on to its next
   job, and it still mirrors renames. A systemic stop exits 2 and skips
   them.
5. The work order is unchanged: videos never tried come first, then
   failed ones, then ones known to have no captions or to be
   unavailable. Videos that fail on every run are therefore never in
   front of new ones.

## Locking

Every command that changes a folder or its manifest takes an exclusive
per-folder lock: an OS file lock (`flock` on macOS and Linux, `msvcrt` on
Windows) that the OS releases when the process exits, so a crashed run
never blocks the next one. A second run on the same folder exits 3. A
run that saves a manifest (`sync --apply`, `bootstrap --apply`) also
locks that manifest file, so two runs on different folders given the
same `--manifest` name cannot overwrite each other's records: the second
exits 3 too.
Ctrl-C ends a command with exit 130 and one line, not a traceback; the
lock is released and any half-written manifest file removed as the
command unwinds. The queue gives the job it interrupted a few seconds to
do the same before it ends it. The
lock is local: it cannot see a run on another computer, or one using a
different `YT2DRIVE_HOME`.

## Authentication

OAuth 2.0 installed-app flow with a Desktop client. The first sign-in
opens a browser and caches a refresh token per profile. After that:

- An expired access token is refreshed silently. A network failure
  during refresh is retried four times over about half a minute, then
  stops the run with exit 2. It never falls back to a browser sign-in,
  because a transient outage is not a reason to ask for new consent.
- A browser sign-in starts only in an interactive terminal (stdin and
  stdout are TTYs) and when `YT2DRIVE_NO_BROWSER` is unset. A scheduled
  run with a revoked token stops with exit 1 and says to run `yt2drive
  check-auth` from a terminal, instead of hanging on a browser nobody
  will see. A token file that cannot be read stops with exit 1 and says
  to delete it and sign in again.
- With `[auth] email` set, every command that writes checks the token's
  account first and refuses to write as anyone else.

## Caption track choice

`yt2drive/pipeline/fetch.py` asks yt-dlp for the English tracks
`en-orig,en-US,en-GB,en-.*,en` (`en-.*` is a regex for any other
regional English, such as `en-CA`). The automatic `en` track is asked
for last because YouTube often refuses it with 429, and a refused track
stops yt-dlp from fetching the rest. In the same call yt-dlp writes the
video's `subtitles` field, the tracks a person wrote, before it
downloads anything. English tracks that YouTube machine-translates from
a person's captions in another language (`en-ar`, `en-de`) are left out
with `--extractor-args youtube:skip=translated_subs`. One file is then
chosen in this order:

1. A track written by a person: `en`, `en-US`, `en-GB`, then any other
   `en-*` from A to Z. Television channels upload the closed captions
   of the broadcast, typed live: in capitals, and often with many words
   left out. Other tracks cover only the start of a video. So a person's
   track that is in capitals, or has under 80% of the words of the
   automatic one, is passed over when there is an automatic one.
2. Otherwise the automatic captions: `en-orig`, the speech as
   recognised, then `en`, then the first file by name. On a video with
   dubbed audio, or in another language, `en` can be captions
   translated into English. Such a track is never used; if it is the
   only one, the video is recorded as `no_captions`.

If a person's English track exists but its download fails, the video is
retried later instead of using the automatic captions.

Now and then YouTube sends only the first part of a track, and yt-dlp
reports success. Whole tracks end with a blank line, nearly always at
95% of the video or later. A track that does not is downloaded again, up
to twice:

- **One of the two signs alone is a doubt.** Some captions do stop early
  (music at the end, say), and a file can be written without the blank
  line. The track is used when a second download is the same, and the run
  says so.
- **Both signs together, or a track that stops inside a timing line or a
  tag, mean that it is cut.** It is never used, also when it comes back
  the same each time.

If no download can be used, the video is recorded as `failed` and tried
again on the next run. What cannot be noticed is a track cut exactly
between two captions that comes back the same twice: it looks like one
that stops early. `refresh --short` looks for those afterwards (see
[usage](usage.md#bringing-old-transcripts-up-to-date)).

If yt-dlp wrote no track list, every file is ranked as in step 2.

## Caption cleaning

YouTube's automatic captions roll: each cue shows the line already
shown and then the new line, and a ~10 ms cue between them shows the
finished line again, so naive concatenation repeats most sentences two
or three times. `yt2drive/pipeline/clean.py` parses the WebVTT into
timed cues and reads that layout: the last line of a rolling cue is
always new, so speech the speaker really repeats ("no, no") is kept, and
the lines above it are dropped only when the cue before showed them.

Inline word timings alone do not make a track rolling, because a person
can time captions too. A timed track rolls when most of its cues open
with the line already on the screen; in YouTube's own tracks, all of them
do. Other tracks keep every line of every cue, except a cue given again
with the same times and text. Live television captions, where each
cue shows the last one with a word or a line added, keep only what each
cue adds.

## Output format

Every write path builds its text in `yt2drive/pipeline/format.py`:

```text
Title: How Rivers Carve Canyons
Video ID: aBcDeFgHiJk
URL: https://www.youtube.com/watch?v=aBcDeFgHiJk
Words: 1842
Source: YouTube captions via yt-dlp
------------------------------------------------------------
Most of the canyon you see today was cut in the last five million years...
```

The body is one paragraph with no hard wrapping, because fixed-width
wrapping turns every line into its own paragraph when imported into
Google Docs. Markdown output adds YAML front matter and a heading.

**Google Docs typography.** Setting font and size alone is not enough.
Converting plain text to a Google Doc applies the default NORMAL_TEXT
style, which carries 1.15 line spacing and space after each paragraph,
and those survive a font change. All four properties are set together,
from the first character to just before the document's final newline,
which the Docs API does not allow a style range to include. Styling is
a separate step after upload, which is why `format_pending` exists.

## Testing

The tests run offline against in-memory stand-ins for YouTube, Drive and
Docs (`tests/fakes.py`), one module per area (`test_sync.py`,
`test_clean.py`, `test_lock.py`, ...). The fakes enforce the API rules that
matter (Docs are read by export, trashed files leave listings) and can be
told to fail the next call, including "the create committed but the
reply was lost", which is how the retry and recovery paths are
exercised. `test_interrupted.py` stops runs part way and runs them
again; `test_tool_failures.py` does the same for one failing file in each
maintenance tool. Line and branch coverage together is 97% (measured on
27 December 2026), and CI fails under 95%. No code is left out of the
figure but the Windows-only lock functions, marked in `lock.py`; the
Windows job runs those. `examples/demo.py` runs the real
`sync` against the same fakes, and a test checks that its output still
matches the README.

## Known limitations

Both come from reading a failure's category back from its note text;
neither loses or duplicates a transcript.

- **An outdated `yt-dlp` looks per-video.** A yt-dlp error that is not
  throttling, the network or a premiere is put in the per-video "yt-dlp
  error" category, and that includes the usual sign of an outdated
  yt-dlp ("Failed to extract any player response") or an unreadable
  browser cookie store. Such a run stops on the breaker with exit 4,
  not 2, so a queue goes on to its other jobs, and once the same videos
  have failed the same way they are not counted, so later runs try every
  one of them. If every run ends with "yt-dlp error about this video",
  update yt-dlp (`yt2drive check-auth` shows the one in use).
- **A Doc that can never be styled counts as systemic.** A styling
  failure (`format_pending`) is put in the "Drive or other" category and
  always counts, even when it is the same document failing again. Five
  Docs that the Docs API refuses to style on every run stop every run
  (exit 2) before the rename step. The run's summary lists them as
  still needing formatting; check or remove those Docs to clear it.
