"""Compatibility alias: this module now lives in conveyor.core.approval_relay_notifiers."""
import sys

from conveyor.core import approval_relay_notifiers

sys.modules[__name__] = approval_relay_notifiers
