"""Compatibility alias: this module now lives in conveyor.web.voice_web."""
import sys

from conveyor.web import voice_web

sys.modules[__name__] = voice_web
