"""Forwards to yt2drive.pipeline.config, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import config as _module

sys.modules[__name__] = _module
