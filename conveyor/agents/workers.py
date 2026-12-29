"""Compatibility alias: this module now lives in conveyor.core.workers."""
import sys

from conveyor.core import workers

sys.modules[__name__] = workers
