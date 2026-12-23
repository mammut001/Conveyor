"""Compatibility alias: the Web Console secret store now lives in conveyor.core."""
import sys

from conveyor.core import secret_store

sys.modules[__name__] = secret_store
