"""Compatibility alias: this module now lives in conveyor.core.tool_confirm."""
import sys

from conveyor.core import tool_confirm

sys.modules[__name__] = tool_confirm
