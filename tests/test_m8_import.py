"""M8 normalization-import tests (decision 1) — pure, no HA."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
COMP = os.path.abspath(
    os.path.join(HERE, "..", "custom_components", "uninus_greenhouse_rule_engine")
)
if COMP not in sys.path:
    sys.path.insert(0, COMP)

import const
import m8_import
import rules
from m8_import import normalize_m8
from rules import parse_engine, serialize_engine, validate_engine

# A realistic M8 payload (rollup-causal rules_store v2 shape).
M8_RULES = [
    {
        "id": "abc123",
        "name": "強風關閉",
        "enabled": True,
        "logic": "all",
        "cooldown": 180,
        "conditions": [
            {"sensor": "sensor.wind", "op": "gt", "threshold_id": "builtin:th_up_wind"},
            {"sensor": "sensor.rain", "op": "eq", "value": "下雨中"},
        ],
        "actions": [{"kind": "cover_close", "target": "cover.north"}],
    },
    {
        "id": "def456",
        "name": "低溫封鎖",
        "enabled": False,
        "logic": "any",
        "cooldown": 60,
        "conditions": [
            {"sensor": "sensor.temp", "op": "lt", "value": 5},
            {"sensor": "sensor.humd", "op": "gt", "threshold_id": "custom_th"},
        ],
        "actions": [{"kind": "cover_stop", "target": "cover.south"}],
    },
]
M8_THRESHOLDS = [
    {"id": "custom_th", "name": "濕度上限", "unit": "%", "value": 90,
     "min": 0, "max": 100, "step": 1},
]
BUILTIN_ENTITIES = {"th_up_wind": "number.ce_shi_up_wind"}


class TestNormalizeM8(unittest.TestCase):
    def test_basic_shape(self):
        result = normalize_m8(M8_RULES, M8_THRESHOLDS,
                              builtin_entities=BUILTIN_ENTITIES)
        self.assertEqual(len(result.groups), 1)
        g = result.groups[0]
        self.assertEqual(len(g.rules), 2)
        r1 = g.rules[0]
        self.assertEqual(r1.id, "abc123")          # stable ids preserved
        self.assertEqual(r1.name, "強風關閉")
        self.assertEqual(r1.cooldown, 180)
        self.assertFalse(g.rules[1].enabled)        # enabled carried
        self.assertEqual(g.rules[1].cooldown, 60)

    def test_conditions_normalized(self):
        result = normalize_m8(M8_RULES, M8_THRESHOLDS,
                              builtin_entities=BUILTIN_ENTITIES)
        conds = result.groups[0].rules[0].conditions.children
        self.assertEqual(len(conds), 2)
        self.assertEqual(conds[0].kind, "compare")
        self.assertEqual(conds[0].op, "gt")
        # builtin threshold mapped to its number entity
        self.assertEqual(conds[0].target.entity, "number.ce_shi_up_wind")
        # string literal condition carried as literal
        self.assertEqual(conds[1].target.value, "下雨中")
        # logic all/any carried onto the root group
        self.assertEqual(result.groups[0].rules[0].conditions.logic, "all")
        self.assertEqual(result.groups[0].rules[1].conditions.logic, "any")

    def test_actions_normalized(self):
        result = normalize_m8(M8_RULES, M8_THRESHOLDS,
                              builtin_entities=BUILTIN_ENTITIES)
        acts = result.groups[0].rules[0].actions
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0].kind, "cover_close")
        self.assertEqual(acts[0].target, "cover.north")

    def test_thresholds_imported_exported(self):
        result = normalize_m8(M8_RULES, M8_THRESHOLDS)
        self.assertEqual(len(result.thresholds), 1)
        t = result.thresholds[0]
        self.assertEqual(t.id, "custom_th")
        self.assertEqual(t.value, 90.0)
        self.assertTrue(t.exported)   # M8 thresholds keep their number entities

    def test_unmapped_builtin_warns_and_never_matches(self):
        result = normalize_m8(M8_RULES, M8_THRESHOLDS, builtin_entities={})
        self.assertTrue(result.warnings)
        conds = result.groups[0].rules[0].conditions.children
        # builtin left as an unresolvable threshold ref (never matches at eval)
        self.assertEqual(conds[0].target.threshold_id, "builtin:th_up_wind")

    def test_dangling_threshold_ref_warns(self):
        bad = [{"id": "x", "name": "X", "logic": "all", "cooldown": 0,
                "conditions": [{"sensor": "sensor.a", "op": "gt",
                                "threshold_id": "ghost"}],
                "actions": []}]
        result = normalize_m8(bad, [])
        self.assertTrue(any("ghost" in w for w in result.warnings))

    def test_invalid_rule_skipped_with_warning(self):
        bad = [{"id": "y", "name": "", "logic": "all", "cooldown": 0,
                "conditions": [{"sensor": "sensor.a", "op": "gt", "value": 1}],
                "actions": []}]
        result = normalize_m8(bad, [])
        self.assertEqual(list(result.groups[0].rules), [])
        self.assertTrue(result.warnings)

    def test_result_passes_engine_validation(self):
        result = normalize_m8(M8_RULES, M8_THRESHOLDS,
                              builtin_entities=BUILTIN_ENTITIES)
        validate_engine(list(result.groups), list(result.thresholds))  # must not raise

    def test_round_trip_through_storage(self):
        result = normalize_m8(M8_RULES, M8_THRESHOLDS,
                              builtin_entities=BUILTIN_ENTITIES)
        env = serialize_engine(list(result.groups), list(result.thresholds))
        groups2, thresholds2 = parse_engine(env)
        self.assertEqual(groups2, list(result.groups))
        self.assertEqual(thresholds2, list(result.thresholds))

    def test_empty_input(self):
        result = normalize_m8([], [])
        self.assertEqual(len(result.groups), 1)
        self.assertEqual(list(result.groups[0].rules), [])
        self.assertEqual(result.thresholds, ())

    def test_group_naming(self):
        result = normalize_m8([], [], group_name="捲揚因果", group_id="g-m8")
        self.assertEqual(result.groups[0].name, "捲揚因果")
        self.assertEqual(result.groups[0].id, "g-m8")


if __name__ == "__main__":
    unittest.main()
