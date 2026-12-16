"""Forwards to yt2drive.pipeline.manifest, for scripts run from a checkout."""

import sys

from yt2drive.pipeline import manifest as _module

sys.modules[__name__] = _module
