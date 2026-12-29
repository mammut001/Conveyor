"""Compatibility alias: this module now lives in conveyor.core.egress_proxy."""
import sys

from conveyor.core import egress_proxy

sys.modules[__name__] = egress_proxy
