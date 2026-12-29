"""Compatibility alias: this module now lives in conveyor.core.job_metadata."""
import sys

from conveyor.core import job_metadata

sys.modules[__name__] = job_metadata
