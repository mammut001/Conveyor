"""Compatibility alias: this module now lives in conveyor.core.agent_events."""
import sys

from conveyor.core import agent_events

sys.modules[__name__] = agent_events
