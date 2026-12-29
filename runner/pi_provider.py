"""Compatibility alias: this module now lives in conveyor.core.pi_provider."""
import sys

from conveyor.core import pi_provider

sys.modules[__name__] = pi_provider
