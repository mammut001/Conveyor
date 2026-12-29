"""The tool table with the built-in tools in it.

The table itself lives in conveyor.core.tool_registry and starts empty; the
built-in tools are added when the handlers.tools package loads. Code that looks
a tool up (get_tool, TOOL_REGISTRY, requires_confirmation) must import from
here, which loads the package first. Code that only needs a type can import
conveyor.core directly.
"""
import sys

from conveyor.core import tool_registry

sys.modules[__name__] = tool_registry
