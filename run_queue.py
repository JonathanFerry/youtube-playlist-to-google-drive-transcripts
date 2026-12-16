"""python run_queue.py [args], from a code checkout, is yt2drive queue [args]."""

import sys

from yt2drive import queue as _module

if __name__ == "__main__":
    sys.exit(_module.main())
sys.modules[__name__] = _module
