"""Each personal tool module lists its tools in TOOLS; the registry has to collect every table."""
from __future__ import annotations

import importlib
import pkgutil
import unittest

import personal_tools
from personal_tools import registry


class PersonalToolRegistryTests(unittest.TestCase):
    def test_every_table_reaches_the_registry_and_no_name_is_used_twice(self) -> None:
        listed = [
            tool.name
            for module in pkgutil.iter_modules(personal_tools.__path__)
            for tool in getattr(importlib.import_module(f"personal_tools.{module.name}"), "TOOLS", ())
        ]
        collected = [tool.name for tool in registry._TOOLS]
        self.assertGreater(len(listed), 100)
        self.assertEqual(sorted(set(listed) - set(collected)), [], "add the module's TOOLS to personal_tools/registry.py")
        self.assertEqual(len(collected), len(set(collected)), "two tools share a name")


if __name__ == "__main__":
    unittest.main()
