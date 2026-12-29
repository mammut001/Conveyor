"""Compatibility alias: this module now lives in conveyor.core.worker_usage."""
import sys

from conveyor.core import worker_usage

sys.modules[__name__] = worker_usage
