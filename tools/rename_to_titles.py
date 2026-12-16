"""Forwards to yt2drive.tools.rename_to_titles, for python -m tools.rename_to_titles
or python tools/rename_to_titles.py in a checkout."""

import sys

if not __package__:  # run as a file, so the checkout is not on sys.path yet
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from yt2drive.tools import rename_to_titles as _module  # noqa: E402

if __name__ == "__main__":
    sys.exit(_module.main())
sys.modules[__name__] = _module
