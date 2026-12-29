"""Compatibility alias: this module now lives in conveyor.core.egress_policy."""
import sys

from conveyor.core import egress_policy

sys.modules[__name__] = egress_policy
