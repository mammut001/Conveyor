"""Compatibility alias: this module now lives in conveyor.core.tool_registry."""
import sys

from conveyor.core import tool_registry

sys.modules[__name__] = tool_registry
