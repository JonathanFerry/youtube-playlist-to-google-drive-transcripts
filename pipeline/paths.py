"""Forwards to yt2drive.pipeline.paths, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import paths as _module

sys.modules[__name__] = _module
