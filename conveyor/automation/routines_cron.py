"""Compatibility alias: this module now lives in conveyor.core.routines_cron."""
import sys

from conveyor.core import routines_cron

sys.modules[__name__] = routines_cron
