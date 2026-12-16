"""Forwards to yt2drive.tools.check_auth, for python -m tools.check_auth
or python tools/check_auth.py in a checkout."""

import sys

if not __package__:  # run as a file, so the checkout is not on sys.path yet
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from yt2drive.tools import check_auth as _module  # noqa: E402

if __name__ == "__main__":
    sys.exit(_module.main())
sys.modules[__name__] = _module
