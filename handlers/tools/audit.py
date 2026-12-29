"""Compatibility alias: this module now lives in conveyor.core.tool_audit."""
import sys

from conveyor.core import tool_audit

sys.modules[__name__] = tool_audit
