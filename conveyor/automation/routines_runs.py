"""Compatibility alias: this module now lives in conveyor.core.routines_runs."""
import sys

from conveyor.core import routines_runs

sys.modules[__name__] = routines_runs
