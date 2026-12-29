"""Compatibility alias: this module now lives in conveyor.core.egress_host_rules."""
import sys

from conveyor.core import egress_host_rules

sys.modules[__name__] = egress_host_rules
