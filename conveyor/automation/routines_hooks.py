"""Compatibility alias: this module now lives in conveyor.core.routines_hooks."""
import sys

from conveyor.core import routines_hooks

sys.modules[__name__] = routines_hooks
