"""Compatibility alias: this module now lives in conveyor.core.pi_models."""
import sys

from conveyor.core import pi_models

sys.modules[__name__] = pi_models
