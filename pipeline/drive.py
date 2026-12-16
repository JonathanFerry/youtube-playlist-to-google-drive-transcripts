"""Forwards to yt2drive.pipeline.drive, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import drive as _module

sys.modules[__name__] = _module
