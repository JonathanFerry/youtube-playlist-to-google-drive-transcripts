# Setup

Everything needed to point the tool at your own playlist and Drive
folder. For a first look, the [offline demo](../README.md#quick-start)
needs none of this.

- [Requirements](#requirements)
- [Install](#install)
- [Where files are kept](#where-files-are-kept)
- [Google credentials](#google-credentials)
- [Configuration](#configuration)
- [More than one Google account](#more-than-one-google-account)
- [Files kept out of git](#files-kept-out-of-git)

## Requirements

- Python 3.11 or newer (the config loader uses `tomllib`).
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) on `PATH`.
- macOS, Linux or Windows. `status` and `watchdog` need `pgrep` (macOS,
  Linux) to show running processes.

`yt-dlp` is invoked as a command, not imported, and needs updating far
more often than anything else here; YouTube changes break it regularly.
Install it separately (`brew install yt-dlp`, `winget install yt-dlp` or
`pipx install yt-dlp`) so it can be upgraded on its own schedule.

## Install

From a checkout of this repository. `pip install -e .` installs the
dependencies and the `yt2drive` command into the environment; the
commands below run it by its path, so nothing needs activating.

On macOS:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
mkdir -p "$HOME/Library/Application Support/yt-playlist-transcripts"
cp config.example.toml "$HOME/Library/Application Support/yt-playlist-transcripts/config.toml"
.venv/bin/yt2drive check-auth
```

On Linux:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
mkdir -p ~/.config/yt-playlist-transcripts
cp config.example.toml ~/.config/yt-playlist-transcripts/config.toml
.venv/bin/yt2drive check-auth
```

On Windows, in PowerShell:

```powershell
py -m venv .venv
.venv\Scripts\pip install -e .
New-Item -ItemType Directory -Force "$env:APPDATA\yt-playlist-transcripts"
Copy-Item config.example.toml "$env:APPDATA\yt-playlist-transcripts\config.toml"
.venv\Scripts\yt2drive check-auth
```

Or activate the environment (`source .venv/bin/activate`, or
`.venv\Scripts\Activate.ps1` on Windows) and run plain `yt2drive`.
`python -m yt2drive <command>` is the same command, and works from the
checkout without an install once the dependencies are present.
`check-auth` will report the config as unusable until you edit it (see
[Configuration](#configuration)); that is expected at this point.

## Where files are kept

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
folder, so existing setups need no changes. `yt2drive check-auth` prints
the directories in use.

## Google credentials

1. Create a project at [console.cloud.google.com](https://console.cloud.google.com).
2. Enable the **Google Drive API** and **Google Docs API**.
3. Under **Google Auth Platform → Data Access**, add these scopes:
   `auth/drive`, `auth/documents`.
4. Under **Audience**, publish the app. Apps left in Testing mode issue
   refresh tokens that expire after seven days.
5. Under **Clients**, create an OAuth client of type **Desktop app** and
   download the JSON as `credentials.json` into the config directory.

The first command that needs Google opens a browser once to sign in, then
caches a refresh token. Tokens are saved in the config directory as
`token.json` for the `default` profile and `token-<profile>.json` for any
other, readable by your user only.

The broad `auth/drive` scope is used rather than the narrower
`drive.file` because the bootstrap reads transcripts the app did not
create. A token therefore gives full access to that account's Drive: keep
the config directory out of synced folders and backups, and revoke the
app in your Google account settings if a token leaks.

## Configuration

[`config.example.toml`](../config.example.toml) documents every key. The
ones you must set:

| Key | Meaning |
|---|---|
| `[source] playlist_url` | A public or unlisted playlist. A private one returns HTTP 403 without cookies. |
| `[destination] folder_id` | The string after `/folders/` in the Drive folder's URL. |
| `[destination] file_format` | `md` (Markdown with front matter; recommended), `txt` (the default when the key is not set), or `gdoc` (converted to a Google Doc). |

Optional: `[auth] account` and `email` (see below),
`[source] cookies_from_browser` for private playlists, `[behaviour]
sync_renames` and `rate_limit_per_minute`. `delete_removed = true` is
refused: removal from the playlist is never mirrored.

yt-dlp runs without your own yt-dlp configuration file, because options
there can hide videos or captions. If you need a proxy, set the
`HTTPS_PROXY` environment variable.

Every command checks the file before it signs in or changes anything,
and stops with one line naming the problem (exit 1):

- **Encoding.** Save it as UTF-8. A byte-order mark is fine, and so is
  the UTF-16 that Windows PowerShell 5.1 writes with `>` or `Out-File`;
  any other encoding is refused with the line of the first bad byte.
- **Spelling.** A table or key the tool does not use, such as
  `[behavior]` or `file_fromat`, is refused with the nearest real name,
  rather than ignored in favour of a default.
- **Placeholders.** The example's `YOUR_PLAYLIST_ID` and
  `YOUR_FOLDER_ID` are refused until you replace them. The same checks
  apply to `jobs.toml`.

Command-line flags (`--playlist-url`, `--folder-id`, `--file-format`,
`--account`, `--manifest`) override the file for one run. To process
several playlists in series, copy
[`jobs.example.toml`](../jobs.example.toml) to `jobs.toml` in the config
directory and run `yt2drive queue`; see [usage](usage.md#several-playlists).

## More than one Google account

Give each account a profile name (`[auth] account`) and its email
(`[auth] email`). A run, and every tool that changes Drive (`dedupe`,
`rename-to-titles`, `normalize-typography`, `convert-to-markdown`, `refresh`), then
refuses to start if the saved token belongs to a different account (exit
1, a set-up problem, for the run and the tools alike). Each profile keeps its own token, so switching is a
config change and switching back does not prompt again.

## Files kept out of git

These normally live outside the checkout (see
[Where files are kept](#where-files-are-kept)). For setups that keep them
in the repository folder, whole file types are gitignored, and only the
files that belong to the project are let through:

| Ignored | Because it can hold |
|---|---|
| `*.json`, `.env`, `*.pem`, `*.key`, `*.p12`, `.netrc` | credentials, tokens, manifests |
| `*cookies*.txt`, `*cookies*.sqlite`, `Cookies` | a signed-in browser session |
| `*.toml` except `pyproject.toml` and `*.example.toml` | your playlist and folder IDs, accounts |
| `*.txt`, `*.md`, `Markdown: *`, `*.vtt`, `*.srt` except the project's own | transcripts and captions |
| `./export`, `./refresh-backup`, `logs/`, `*.log`, `.locks/`, `ALERT.txt` | output and state of this computer |

A new `.md` or `.txt` file of the project's own needs `git add -f` or a
line in `.gitignore`.

`scripts/leak_guard.py` checks what is tracked, for files added with
`git add -f` and for private data inside other files: tokens, cookies,
playlist and folder IDs, email addresses, home folders, and transcripts
under any name. It prints where a problem is, never the text itself. CI
runs it over every version of every file, which is after a push, so on a
public repository turn on the hook that runs it before each commit too:

```bash
git config core.hooksPath .githooks
```

It finds known patterns, not every secret. Words of your own to look
for, such as a name or an account, can go in a file outside the
repository, one per line, named by `YT2DRIVE_PRIVATE_WORDS`.
