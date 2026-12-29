"""Compatibility alias: this module now lives in conveyor.core.workers_probe."""
import sys

from conveyor.core import workers_probe

sys.modules[__name__] = workers_probe
