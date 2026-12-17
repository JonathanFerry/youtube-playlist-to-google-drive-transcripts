"""
paths.py - where configuration, credentials and state are kept.

CONFIG_DIR holds config.toml, jobs.toml, credentials.json and the token
files. STATE_DIR holds the manifests and the lock files. Both are outside
the code checkout, so a copy or zip of the repository carries no tokens:

  YT2DRIVE_HOME set     both are that directory
  existing setup        both are the repository folder, when it is a
                        source checkout (pyproject.toml or .git) that
                        already holds config.toml, jobs.toml,
                        credentials.json, a token or manifest.json
                        (installs from before this layout keep working)
  otherwise             the per-user directories:
                          macOS    ~/Library/Application Support/<APP>
                          Windows  %APPDATA%\\<APP>
                          Linux    $XDG_CONFIG_HOME/<APP> (~/.config/<APP>)
                                   $XDG_STATE_HOME/<APP> (~/.local/state/<APP>)

Nothing is created on import; directories are made when first written.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP = "yt-playlist-transcripts"
# The code checkout (the folder holding the yt2drive package).
REPO = Path(__file__).resolve().parents[2]
LEGACY_FILES = ("config.toml", "jobs.toml", "credentials.json", "token.json", "manifest.json")


def _is_checkout(repo: Path) -> bool:
    """A source checkout, not site-packages after a regular pip install."""
    return (repo / "pyproject.toml").exists() or (repo / ".git").exists()


def _uses_repo_folder(repo: Path) -> bool:
    if not _is_checkout(repo):
        return False
    return any((repo / name).exists() for name in LEGACY_FILES) or any(repo.glob("token-*.json"))


def _user_dirs() -> tuple[Path, Path]:
    if os.name == "nt":
        # APPDATA first: Path.home() fails when USERPROFILE is unset.
        appdata = os.environ.get("APPDATA")
        d = (Path(appdata) if appdata else Path.home() / "AppData" / "Roaming") / APP
        return d, d
    home = Path.home()
    if sys.platform == "darwin":
        d = home / "Library" / "Application Support" / APP
        return d, d
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / APP
    state = Path(os.environ.get("XDG_STATE_HOME") or home / ".local" / "state") / APP
    return config, state


def resolve(repo: Path = REPO) -> tuple[Path, Path]:
    """(CONFIG_DIR, STATE_DIR) by the rules in the module docstring."""
    override = os.environ.get("YT2DRIVE_HOME", "").strip()
    if override:
        d = Path(override).expanduser()
        return d, d
    if _uses_repo_folder(repo):
        return repo, repo
    return _user_dirs()


CONFIG_DIR, STATE_DIR = resolve()


def ensure_dir(path: Path, private: bool = False) -> Path:
    """Create a directory if missing; private ones are readable by this user only."""
    path.mkdir(mode=0o700 if private else 0o777, parents=True, exist_ok=True)
    return path
