"""Purity guard: the engine core must never import Home Assistant."""
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
COMP = os.path.abspath(
    os.path.join(HERE, "..", "custom_components", "uninus_greenhouse_rule_engine")
)

MODULES = ["const.py", "rules.py", "engine.py", "m8_import.py", "executor.py"]
HA_IMPORT = re.compile(r"^\s*(?:from|import)\s+homeassistant\b", re.M)


class TestPurity(unittest.TestCase):
    def test_no_homeassistant_imports(self):
        for name in MODULES:
            path = os.path.join(COMP, name)
            with open(path, encoding="utf-8") as f:
                src = f.read()
            self.assertIsNone(HA_IMPORT.search(src), f"{name} imports homeassistant")


if __name__ == "__main__":
    unittest.main()
