"""Forwards to yt2drive.pipeline.format, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import format as _module

sys.modules[__name__] = _module
