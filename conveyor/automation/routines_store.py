"""Compatibility alias: this module now lives in conveyor.core.routines_store."""
import sys

from conveyor.core import routines_store

sys.modules[__name__] = routines_store
