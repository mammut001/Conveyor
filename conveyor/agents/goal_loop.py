"""Compatibility alias: this module now lives in conveyor.automation.goal_loop."""
import sys

from conveyor.automation import goal_loop

sys.modules[__name__] = goal_loop
