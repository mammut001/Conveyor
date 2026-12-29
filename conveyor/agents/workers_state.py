"""Compatibility alias: this module now lives in conveyor.core.workers_state."""
import sys

from conveyor.core import workers_state

sys.modules[__name__] = workers_state
