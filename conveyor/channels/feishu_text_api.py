"""Compatibility alias: this module now lives in conveyor.core.feishu_text_api."""
import sys

from conveyor.core import feishu_text_api

sys.modules[__name__] = feishu_text_api
