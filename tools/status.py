"""python -m tools.status in a checkout: forwards to yt2drive.tools."""

import sys

from yt2drive.tools import status as _module

if __name__ == "__main__":
    sys.exit(_module.main())
sys.modules[__name__] = _module
