"""Compatibility alias: this module now lives in conveyor.core.web_push."""
import sys

from conveyor.core import web_push

sys.modules[__name__] = web_push
