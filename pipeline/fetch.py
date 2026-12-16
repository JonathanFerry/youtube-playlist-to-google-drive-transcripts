"""Forwards to yt2drive.pipeline.fetch, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import fetch as _module

sys.modules[__name__] = _module
