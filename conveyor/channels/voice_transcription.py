"""Compatibility alias: this module now lives in conveyor.core.voice_transcription."""
import sys

from conveyor.core import voice_transcription

sys.modules[__name__] = voice_transcription
