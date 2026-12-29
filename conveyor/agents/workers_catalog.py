"""Compatibility alias: this module now lives in conveyor.core.workers_catalog."""
import sys

from conveyor.core import workers_catalog

sys.modules[__name__] = workers_catalog
