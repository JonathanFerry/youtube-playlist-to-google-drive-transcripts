"""Forwards to yt2drive.pipeline.lock, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import lock as _module

sys.modules[__name__] = _module
