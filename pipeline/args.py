"""Forwards to yt2drive.pipeline.args, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import args as _module

sys.modules[__name__] = _module
