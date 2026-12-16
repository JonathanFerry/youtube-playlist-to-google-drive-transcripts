"""Forwards to yt2drive.pipeline.log, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import log as _module

sys.modules[__name__] = _module
