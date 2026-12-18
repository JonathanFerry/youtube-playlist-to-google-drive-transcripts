"""
exits.py - the exit statuses every yt2drive command uses.

One definition, so sync, the queue, the tools and the sign-in code cannot
drift apart. What each status means for a given command is in that
command's --help and in docs/usage.md.
"""

EXIT_OK = 0
EXIT_START = 1  # could not start: command line, config, sign-in, account check, yt-dlp
EXIT_STOPPED = 2  # stopped early, systemic: breaker, quota, throttling, network; try again later
EXIT_LOCKED = 3  # another run holds this folder or manifest
EXIT_PARTIAL = 4  # some items failed (retried next run), or per-video failures stopped it
EXIT_UNSAVED = 5  # the manifest could not be saved
EXIT_UNUSABLE = 6  # this playlist, folder or manifest cannot be used
EXIT_INTERRUPTED = 130  # Ctrl-C: 128 + SIGINT, as shells report it
