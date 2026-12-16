"""Forwards to yt2drive.pipeline.resilience, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import resilience as _module

sys.modules[__name__] = _module
