"""Forwards to yt2drive.pipeline.clean, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import clean as _module

sys.modules[__name__] = _module
