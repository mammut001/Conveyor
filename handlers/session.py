"""Compatibility alias: this module now lives in conveyor.agents.chat_session."""
import sys

from conveyor.agents import chat_session

sys.modules[__name__] = chat_session
