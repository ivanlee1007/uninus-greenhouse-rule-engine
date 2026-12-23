"""Rule-engine model tests — validation, serialization, engine-level checks.

Pure Python, no HA runtime (flat-import convention, same as the base
project's tests).
"""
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
import rules
from rules import (
    Action, Condition, ConditionGroup, Rule, RuleGroup, Target, ThresholdItem,
    merge_engine, parse_engine, referenced_threshold_ids, rule_lane,
    select_export, serialize_engine, validate_action, validate_condition,
    validate_engine, validate_group, validate_node, validate_rule,
    validate_target, validate_threshold,
)


def cmp_raw(sensor="sensor.x", op="gt", value=10.0, threshold_id="", entity=""):
    target = {}
    if threshold_id:
        target["threshold_id"] = threshold_id
    elif entity:
        target["entity"] = entity
    else:
        target["value"] = value
    return {"kind": "compare", "sensor": sensor, "op": op, "target": target}


def group_raw(*children, logic="all"):
    return {"logic": logic, "children": list(children)}


def act_raw(kind="cover_close", target="cover.n", **kw):
    raw = {"kind": kind, "target": target}
    raw.update(kw)
    return raw


def rule_raw(**kw):
    raw = {
        "name": "R1",
        "conditions": group_raw(cmp_raw()),
        "actions": [act_raw()],
    }
    raw.update(kw)
    return raw


class TestTarget(unittest.TestCase):
    def test_exactly_one_source(self):
        self.assertEqual(validate_target({"threshold_id": "t1"}), Target(threshold_id="t1"))
        self.assertEqual(validate_target({"entity": "number.a"}), Target(entity="number.a"))
        self.assertEqual(validate_target({"value": 3.5}), Target(value=3.5))
        self.assertEqual(validate_target({"value": "下雨中"}), Target(value="下雨中"))
        for bad in ({}, {"threshold_id": "t", "value": 1}, {"entity": "number.a", "value": 1}):
            with self.assertRaises(ValueError, msg=bad):
                validate_target(bad)

    def test_value_types(self):
        with self.assertRaises(ValueError):
            validate_target({"value": True})  # bool is not a number here
        with self.assertRaises(ValueError):
            validate_target({"value": [1]})
        with self.assertRaises(ValueError):
            validate_target({"threshold_id": ""})
        with self.assertRaises(ValueError):
            validate_target({"entity": "not-an-entity"})

    def test_integer_value_stays_numeric(self):
        t = validate_target({"value": 3})
        self.assertIsInstance(t.value, float)


class TestCondition(unittest.TestCase):
    def test_compare_valid(self):
        c = validate_condition(cmp_raw(op="ge", value=1))
        self.assertEqual(c.kind, "compare")
        self.assertEqual(c.op, "ge")
        self.assertEqual(c.target.value, 1.0)

    def test_string_target_allowed_for_any_op(self):
        # M8 parity: string values are stored for any op; the engine simply
        # never matches ordering ops against strings. Validation stays lenient
        # so M8 payloads import cleanly.
        c = validate_condition(cmp_raw(op="gt", value="下雨中"))
        self.assertEqual(c.target.value, "下雨中")

    def test_band_valid(self):
        c = validate_condition({
            "kind": "band", "sensor": "sensor.lvl", "zone": "below",
            "low": {"threshold_id": "t_lo"}, "high": {"value": 2.0},
        })
        self.assertEqual(c.kind, "band")
        self.assertEqual(c.zone, "below")
        self.assertEqual(c.low.threshold_id, "t_lo")

    def test_band_rejects_string_bound(self):
        with self.assertRaises(ValueError):
            validate_condition({
                "kind": "band", "sensor": "sensor.l", "zone": "in",
                "low": {"value": "a"}, "high": {"value": 2},
            })

    def test_band_zone_required(self):
        with self.assertRaises(ValueError):
            validate_condition({
                "kind": "band", "sensor": "sensor.l",
                "low": {"value": 1}, "high": {"value": 2},
            })

    def test_state_valid(self):
        c = validate_condition({"kind": "state", "sensor": "sensor.rain",
                                "op": "eq", "value": "下雨中"})
        self.assertEqual(c.kind, "state")
        self.assertEqual(c.value, "下雨中")

    def test_state_ops_limited(self):
        with self.assertRaises(ValueError):
            validate_condition({"kind": "state", "sensor": "sensor.rain",
                                "op": "gt", "value": "下雨中"})

    def test_state_value_must_be_string(self):
        with self.assertRaises(ValueError):
            validate_condition({"kind": "state", "sensor": "sensor.rain",
                                "op": "eq", "value": 5})

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            validate_condition({"kind": "fuzzy", "sensor": "sensor.x", "op": "gt",
                                "target": {"value": 1}})

    def test_missing_sensor(self):
        with self.assertRaises(ValueError):
            validate_condition({"kind": "compare", "sensor": "", "op": "gt",
                                "target": {"value": 1}})


class TestNodeTree(unittest.TestCase):
    def test_nested_groups(self):
        node = validate_node(group_raw(
            cmp_raw(),
            group_raw(cmp_raw(op="lt", value=5), cmp_raw(op="eq", value=7),
                      logic="any"),
        ))
        self.assertIsInstance(node, ConditionGroup)
        self.assertEqual(len(node.children), 2)
        self.assertIsInstance(node.children[1], ConditionGroup)

    def test_empty_children_rejected(self):
        with self.assertRaises(ValueError):
            validate_node(group_raw())

    def test_depth_limit(self):
        node = cmp_raw()
        for _ in range(const.MAX_CONDITION_DEPTH + 2):
            node = group_raw(node)
        with self.assertRaises(ValueError):
            validate_node(node)

    def test_bad_logic(self):
        with self.assertRaises(ValueError):
            validate_node(group_raw(cmp_raw(), logic="xor"))


class TestAction(unittest.TestCase):
    def test_actuation_requires_entity_target(self):
        a = validate_action(act_raw(kind="cover_open", target="cover.a"))
        self.assertEqual(a.kind, "cover_open")
        for bad in ("", "cover a", "COVER.A", "cover.a.b"):
            with self.assertRaises(ValueError, msg=bad):
                validate_action(act_raw(target=bad))

    def test_all_actuation_kinds(self):
        for kind in const.ACTUATION_KINDS:
            raw = act_raw(kind=kind, target="switch.a")
            if kind == "cover_set_position":
                raw["data"] = {"position": 42}
            a = validate_action(raw)
            self.assertEqual(a.kind, kind)

    def test_cover_set_position_requires_position(self):
        with self.assertRaises(ValueError):
            validate_action(act_raw(kind="cover_set_position", target="cover.a"))
        a = validate_action(act_raw(kind="cover_set_position", target="cover.a",
                                    data={"position": 50}))
        self.assertEqual(a.data["position"], 50)
        with self.assertRaises(ValueError):
            validate_action(act_raw(kind="cover_set_position", target="cover.a",
                                    data={"position": 150}))

    def test_service_call(self):
        a = validate_action({"kind": "service_call",
                             "service": "notify.persistent_notification",
                             "data": {"message": "{value} at {sensor}"}})
        self.assertEqual(a.service, "notify.persistent_notification")
        with self.assertRaises(ValueError):
            validate_action({"kind": "service_call", "service": "bad service"})
        with self.assertRaises(ValueError):
            validate_action({"kind": "service_call"})

    def test_fire_event(self):
        a = validate_action({"kind": "fire_event", "event_type": "uninus_rule_alarm",
                             "data": {"metric": "do", "direction": "low"}})
        self.assertEqual(a.event_type, "uninus_rule_alarm")
        with self.assertRaises(ValueError):
            validate_action({"kind": "fire_event", "event_type": "bad-type"})

    def test_unknown_placeholder_rejected(self):
        with self.assertRaises(ValueError):
            validate_action({"kind": "service_call", "service": "notify.x",
                             "data": {"m": "{bogus}"}})

    def test_placeholder_non_string_values_ok(self):
        a = validate_action({"kind": "fire_event", "event_type": "e",
                             "data": {"n": 5, "ok": True, "z": None}})
        self.assertEqual(a.data["n"], 5)

    def test_timing_fields(self):
        with self.assertRaises(ValueError):
            validate_action(act_raw(delay_after=-1))
        with self.assertRaises(ValueError):
            validate_action(act_raw(on_failure="retry"))
        a = validate_action(act_raw(delay_after=2.5, on_failure="continue"))
        self.assertEqual(a.delay_after, 2.5)
        self.assertEqual(a.on_failure, "continue")

    def test_unknown_kind(self):
        with self.assertRaises(ValueError):
            validate_action({"kind": "explode", "target": "switch.a"})


class TestRule(unittest.TestCase):
    def test_minimal_rule(self):
        r = validate_rule(rule_raw())
        self.assertTrue(r.id)  # auto-generated
        self.assertTrue(r.enabled)
        self.assertEqual(r.trigger, "level")
        self.assertEqual(r.cooldown, const.DEFAULT_RULE_COOLDOWN)

    def test_name_required(self):
        with self.assertRaises(ValueError):
            validate_rule(rule_raw(name=""))

    def test_conditions_required(self):
        raw = rule_raw()
        raw.pop("conditions")
        with self.assertRaises(ValueError):
            validate_rule(raw)

    def test_conditions_must_be_group_node(self):
        raw = rule_raw()
        raw["conditions"] = cmp_raw()  # bare condition, not a group
        with self.assertRaises(ValueError):
            validate_rule(raw)

    def test_edge_trigger_requires_direction(self):
        with self.assertRaises(ValueError):
            validate_rule(rule_raw(trigger="edge"))
        r = validate_rule(rule_raw(trigger="edge", edge_direction="rising"))
        self.assertEqual(r.edge_direction, "rising")

    def test_level_trigger_rejects_direction(self):
        with self.assertRaises(ValueError):
            validate_rule(rule_raw(trigger="level", edge_direction="rising"))

    def test_cooldown_clamped_like_m8(self):
        r = validate_rule(rule_raw(cooldown=-5))
        self.assertEqual(r.cooldown, 0)
        with self.assertRaises(ValueError):
            validate_rule(rule_raw(cooldown=True))
        with self.assertRaises(ValueError):
            validate_rule(rule_raw(cooldown="x"))

    def test_duration(self):
        r = validate_rule(rule_raw(duration_seconds=30))
        self.assertEqual(r.duration_seconds, 30.0)
        with self.assertRaises(ValueError):
            validate_rule(rule_raw(duration_seconds=-1))

    def test_max_runtime_requires_actuation(self):
        # cover_close IS an actuation kind, so max_runtime is allowed there:
        r = validate_rule(rule_raw(max_runtime_seconds=60))
        self.assertEqual(r.max_runtime_seconds, 60.0)
        # a judgment-only rule must NOT carry max_runtime:
        with self.assertRaises(ValueError):
            validate_rule(rule_raw(
                actions=[{"kind": "fire_event", "event_type": "e"}],
                max_runtime_seconds=60))
        r = validate_rule(rule_raw(actions=[{"kind": "fire_event", "event_type": "e"}]))
        self.assertEqual(rule_lane(r), "judgment")
        r2 = validate_rule(rule_raw())
        self.assertEqual(rule_lane(r2), "control")

    def test_max_runtime_positive(self):
        with self.assertRaises(ValueError):
            validate_rule(rule_raw(max_runtime_seconds=0))

    def test_source_loss(self):
        with self.assertRaises(ValueError):
            validate_rule(rule_raw(source_loss="pray"))
        r = validate_rule(rule_raw(source_loss="alarm"))
        self.assertEqual(r.source_loss, "alarm")

    def test_lane_classification(self):
        self.assertEqual(rule_lane(validate_rule(rule_raw())), "control")
        judgment = validate_rule(rule_raw(actions=[
            {"kind": "fire_event", "event_type": "e"},
            {"kind": "service_call", "service": "notify.x"},
        ]))
        self.assertEqual(rule_lane(judgment), "judgment")
        mixed = validate_rule(rule_raw(actions=[
            {"kind": "fire_event", "event_type": "e"}, act_raw()],
        ))
        self.assertEqual(rule_lane(mixed), "control")


class TestGroup(unittest.TestCase):
    def test_minimal_group(self):
        g = validate_group({"name": "風扇", "rules": [rule_raw()]})
        self.assertTrue(g.id)
        self.assertTrue(g.auto_master)
        self.assertEqual(len(g.rules), 1)

    def test_locked_flag_roundtrip(self):
        # v0.7.3: group lock flag persists across validate→serialize→validate
        g = validate_group({"name": "G", "rules": []})
        self.assertFalse(g.locked)
        self.assertFalse(rules.serialize_group(g)["locked"])
        locked = validate_group({"name": "G", "locked": True, "rules": []})
        self.assertTrue(locked.locked)
        self.assertTrue(rules.serialize_group(locked)["locked"])
        again = validate_group(rules.serialize_group(locked))
        self.assertTrue(again.locked)

    def test_name_required(self):
        with self.assertRaises(ValueError):
            validate_group({"rules": []})

    def test_rules_validated(self):
        with self.assertRaises(ValueError):
            validate_group({"name": "G", "rules": [{"name": ""}]})


class TestThreshold(unittest.TestCase):
    def test_m8_parity(self):
        t = validate_threshold({"id": "t1", "name": "風速", "value": 10})
        self.assertEqual(t.value, 10.0)
        self.assertEqual(t.min_value, const.WIDE_MIN)
        self.assertFalse(t.exported)  # decision 2: default NOT exported
        with self.assertRaises(ValueError):
            validate_threshold({"id": "t1", "name": "", "value": 1})
        with self.assertRaises(ValueError):
            validate_threshold({"id": "t1", "name": "x"})
        with self.assertRaises(ValueError):
            validate_threshold({"id": "t1", "name": "x", "value": 1,
                                "min": 5, "max": 2})
        with self.assertRaises(ValueError):
            validate_threshold({"id": "t1", "name": "x", "value": 1, "step": 0})
        with self.assertRaises(ValueError):
            validate_threshold({"id": "builtin:th_up_wind", "name": "x", "value": 1})
        with self.assertRaises(ValueError):
            validate_threshold({"id": "t1", "name": "x", "value": True})

    def test_export_fields(self):
        t = validate_threshold({"id": "t1", "name": "x", "value": 1,
                                "exported": True, "entity_id": "number.t1"})
        self.assertTrue(t.exported)
        self.assertEqual(t.entity_id, "number.t1")
        with self.assertRaises(ValueError):
            validate_threshold({"id": "t1", "name": "x", "value": 1,
                                "entity_id": "bad id"})
        bounded = validate_threshold({"id": "t2", "name": "y", "value": 1,
                                      "min": 0, "max": 100})
        self.assertEqual(bounded.clamp(99999), 100)
        self.assertEqual(bounded.clamp(-5), 0)
        self.assertEqual(t.clamp(99999), 99999)  # wide bounds: unchanged

    def test_auto_id(self):
        t = validate_threshold({"name": "x", "value": 1})
        self.assertTrue(t.id)


class TestValidateEngine(unittest.TestCase):
    def test_duplicate_ids_rejected(self):
        g1 = validate_group({"id": "g", "name": "A", "rules": [rule_raw(id="r")]})
        g2 = validate_group({"id": "g", "name": "B", "rules": []})
        with self.assertRaises(ValueError):
            validate_engine([g1, g2], [])
        g3 = validate_group({"id": "g1", "name": "A", "rules": [rule_raw(id="r")]})
        g4 = validate_group({"id": "g2", "name": "B", "rules": [rule_raw(id="r")]})
        with self.assertRaises(ValueError):
            validate_engine([g3, g4], [])
        t = validate_threshold({"id": "t", "name": "x", "value": 1})
        with self.assertRaises(ValueError):
            validate_engine([], [t, validate_threshold({"id": "t", "name": "y", "value": 2})])

    def test_actuation_target_exclusive_across_groups(self):
        ga = validate_group({"id": "ga", "name": "A",
                             "rules": [rule_raw(actions=[act_raw(target="cover.x")])]})
        gb = validate_group({"id": "gb", "name": "B",
                             "rules": [rule_raw(actions=[act_raw(target="cover.x")])]})
        with self.assertRaises(ValueError):
            validate_engine([ga, gb], [])

    def test_same_target_within_group_ok(self):
        g = validate_group({"id": "g", "name": "A", "rules": [
            rule_raw(id="r1", actions=[act_raw(target="cover.x")]),
            rule_raw(id="r2", actions=[act_raw(target="cover.x")]),
        ]})
        validate_engine([g], [])  # must not raise

    def test_judgment_targets_not_exclusive(self):
        ev = {"kind": "fire_event", "event_type": "e"}
        ga = validate_group({"id": "ga", "name": "A", "rules": [rule_raw(actions=[ev])]})
        gb = validate_group({"id": "gb", "name": "B", "rules": [rule_raw(actions=[ev])]})
        validate_engine([ga, gb], [])  # same event type across groups is fine

    def test_shared_demand_target_not_exclusive_across_groups(self):
        # M4-D: shared_demand targets are multi-group by design (M2-E
        # aggregation; e.g. irrigation zones sharing one pump). Device and
        # cover targets stay exclusive (test_actuation_target_exclusive).
        def sd_group(gid, name):
            return validate_group({"id": gid, "name": name, "rules": [
                rule_raw(actions=[act_raw(kind="shared_demand_on",
                                          target="switch.pump")])]})
        validate_engine([sd_group("ga", "A"), sd_group("gb", "B")], [])


class TestSerialization(unittest.TestCase):
    def _sample(self):
        groups = [validate_group({
            "id": "g1", "name": "遮陰", "rules": [
                rule_raw(
                    id="r1", name="強光關閉",
                    conditions=group_raw(
                        cmp_raw(sensor="sensor.lux", op="gt", threshold_id="th_lux"),
                        group_raw(cmp_raw(sensor="sensor.t", op="ge", value=30),
                                  cmp_raw(sensor="sensor.rain", op="eq", value="下雨中"),
                                  logic="any"),
                        cmp_raw(sensor="sensor.w", op="lt", entity="number.wind_th"),
                    ),
                    actions=[
                        act_raw(kind="cover_close", target="cover.n"),
                        {"kind": "service_call", "service": "notify.x",
                         "data": {"m": "{value}"}},
                    ],
                    cooldown=60, duration_seconds=0,
                    trigger="edge", edge_direction="rising",
                    max_runtime_seconds=300, source_loss="alarm",
                ),
                rule_raw(id="r2", name="審計", duration_seconds=45,
                         actions=[{"kind": "fire_event",
                                   "event_type": "e"}]),
            ],
        })]
        thresholds = [
            validate_threshold({"id": "th_lux", "name": "光照", "value": 24000,
                                "unit": "lx", "min": 0, "max": 120000, "step": 100,
                                "exported": True, "entity_id": "number.th_lux"}),
            validate_threshold({"id": "th2", "name": "內部", "value": 5}),
        ]
        return groups, thresholds

    def test_round_trip(self):
        groups, thresholds = self._sample()
        env = serialize_engine(groups, thresholds, exported_at=123.0,
                               source_entry="測試溫室")
        self.assertEqual(env["format"], const.ENGINE_FORMAT)
        self.assertEqual(env["version"], const.ENGINE_VERSION)
        g2, t2 = parse_engine(env)
        self.assertEqual(g2, groups)
        self.assertEqual(t2, thresholds)
        # re-serialization is byte-stable
        self.assertEqual(serialize_engine(g2, t2, exported_at=123.0,
                                          source_entry="測試溫室"), env)

    def test_defaults_round_trip(self):
        groups = [validate_group({"name": "G", "rules": [rule_raw()]})]
        env = serialize_engine(groups, [])
        g2, t2 = parse_engine(env)
        self.assertEqual(g2, groups)
        self.assertEqual(t2, [])

    def test_parse_rejects_bad_version(self):
        groups, thresholds = self._sample()
        env = serialize_engine(groups, thresholds)
        env["version"] = 99
        with self.assertRaises(ValueError):
            parse_engine(env)

    def test_parse_rejects_bad_format(self):
        env = serialize_engine([], [])
        env["format"] = "other.rules"
        with self.assertRaises(ValueError):
            parse_engine(env)

    def test_parse_validates_content(self):
        env = serialize_engine([], [])
        env["groups"] = [{"name": "", "rules": []}]
        with self.assertRaises(ValueError):
            parse_engine(env)

class TestSelectExport(unittest.TestCase):
    def _fixture(self):
        groups, thresholds = self._sample_groups_thresholds()
        return groups, thresholds

    def _sample_groups_thresholds(self):
        # Reuse the envelope fixture shape: _sample lives on TestSerializeEngine.
        return TestSerialization()._sample()

    def test_full_export_is_not_partial(self):
        groups, thresholds = self._fixture()
        g, t, partial = select_export(groups, thresholds)
        self.assertEqual(g, groups)
        self.assertEqual(t, thresholds)
        self.assertFalse(partial)

    def test_group_filter(self):
        groups, thresholds = self._fixture()
        g, t, partial = select_export(groups, thresholds, group_ids=[groups[0].id])
        self.assertEqual(g, [groups[0]])
        self.assertTrue(partial)

    def test_threshold_referenced_only_counts_selected_groups(self):
        groups, thresholds = self._fixture()
        # th_lux is referenced by the sample group; th2 is not.
        g, t, partial = select_export(
            groups, thresholds, threshold_mode="referenced")
        self.assertEqual([x.id for x in t], ["th_lux"])
        self.assertTrue(partial)

    def test_threshold_none_and_selected(self):
        groups, thresholds = self._fixture()
        self.assertEqual(select_export(groups, thresholds, threshold_mode="none")[1], [])
        got = select_export(groups, thresholds, threshold_mode="selected",
                            threshold_ids=["th2"])[1]
        self.assertEqual([x.id for x in got], ["th2"])

    def test_bad_threshold_mode_rejected(self):
        with self.assertRaises(ValueError):
            select_export([], [], threshold_mode="weird")

    def test_partial_envelope_flagged(self):
        groups, thresholds = self._fixture()
        g, t, partial = select_export(groups, thresholds, group_ids=[groups[0].id])
        env = serialize_engine(g, t, partial=partial,
                               scope={"group_ids": [groups[0].id], "threshold_mode": "all"})
        self.assertTrue(env["partial"])
        self.assertEqual(env["scope"]["group_ids"], [groups[0].id])
        # parse tolerates the extra envelope keys
        parse_engine(env)


class TestMergeEngine(unittest.TestCase):
    def test_upsert_by_id_preserves_order_and_appends_new(self):
        cur_g = [RuleGroup(id="g1", name="A", enabled=True, auto_master=True, rules=[]),
                 RuleGroup(id="g2", name="B", enabled=True, auto_master=True, rules=[])]
        cur_t = [ThresholdItem(id="th1", name="甲", value=1.0, min_value=0.0,
                               max_value=10.0, step=1.0)]
        new_g = [RuleGroup(id="g2", name="B-新", enabled=False, auto_master=False, rules=[]),
                 RuleGroup(id="g3", name="C", enabled=True, auto_master=True, rules=[])]
        new_t = [ThresholdItem(id="th1", name="甲-新", value=2.0, min_value=0.0,
                               max_value=10.0, step=1.0),
                 ThresholdItem(id="th2", name="乙", value=3.0, min_value=0.0,
                               max_value=10.0, step=1.0)]
        groups, thresholds = merge_engine(cur_g, cur_t, new_g, new_t)
        self.assertEqual([g.id for g in groups], ["g1", "g2", "g3"])
        self.assertEqual(groups[1].name, "B-新")
        self.assertEqual([t.id for t in thresholds], ["th1", "th2"])
        self.assertEqual(thresholds[0].value, 2.0)


class TestEntityGroup(unittest.TestCase):
    def test_validate_ok_dedupe_and_order(self):
        g = rules.validate_entity_group(
            {"id": "g1", "name": "全部上捲揚",
             "members": ["cover.a", "cover.b", "cover.a"]})
        self.assertEqual(g.id, "g1")
        self.assertEqual(g.name, "全部上捲揚")
        self.assertEqual(g.members, ("cover.a", "cover.b"))

    def test_validate_rejects_bad_shapes(self):
        for bad in (
            "junk",
            {"id": "", "name": "x", "members": []},
            {"id": "Bad ID", "name": "x", "members": []},
            {"id": "g1", "name": "   ", "members": []},
            {"id": "g1", "name": "x", "members": "cover.a"},
            {"id": "g1", "name": "x", "members": ["not an entity"]},
            {"id": "g1", "name": "x", "members": [None]},
        ):
            with self.assertRaises(ValueError, msg=repr(bad)):
                rules.validate_entity_group(bad)

    def test_empty_members_allowed(self):
        # 決策★6：空群組是合法設定——執行時記 no-members、不驅動。
        g = rules.validate_entity_group({"id": "g1", "name": "x",
                                         "members": []})
        self.assertEqual(g.members, ())

    def test_passthrough_and_missing_members(self):
        g = rules.EntityGroup(id="g1", name="x", members=())
        self.assertIs(rules.validate_entity_group(g), g)
        g2 = rules.validate_entity_group({"id": "g1", "name": "x"})
        self.assertEqual(g2.members, ())

    def test_serialize_roundtrip(self):
        expected = {"id": "g1", "name": "x", "members": ["switch.a"]}
        g = rules.validate_entity_group(
            {"id": "g1", "name": "x", "members": ["switch.a"]})
        self.assertEqual(rules.serialize_entity_group(g), expected)
        # dict（儲存列）输入也接受
        self.assertEqual(rules.serialize_entity_group(dict(expected)),
                         expected)


class TestActionGroup(unittest.TestCase):
    def test_group_xor_target_actuation(self):
        a = rules.validate_action({"kind": "cover_close", "group": "g1"})
        self.assertEqual(a.group, "g1")
        self.assertEqual(a.target, "")
        with self.assertRaises(ValueError):
            rules.validate_action({"kind": "cover_close",
                                   "target": "cover.a", "group": "g1"})
        with self.assertRaises(ValueError):
            rules.validate_action({"kind": "cover_close"})

    def test_group_rejected_for_non_actuation(self):
        with self.assertRaises(ValueError):
            rules.validate_action({"kind": "fire_event",
                                   "event_type": "test_event", "group": "g1"})
        with self.assertRaises(ValueError):
            rules.validate_action({"kind": "service_call",
                                   "service": "notify.persistent",
                                   "group": "g1"})

    def test_group_bad_id_rejected(self):
        with self.assertRaises(ValueError):
            rules.validate_action({"kind": "cover_close", "group": "Bad ID!"})

    def test_group_serialize_roundtrip(self):
        a = rules.validate_action({"kind": "device_turn_on", "group": "g1"})
        self.assertEqual(rules.serialize_action(a)["group"], "g1")
        b = rules.validate_action({"kind": "cover_close", "target": "cover.a"})
        self.assertNotIn("group", rules.serialize_action(b))

    def test_action_object_passthrough(self):
        a = rules.Action(kind="cover_close", group="g1")
        self.assertIs(rules.validate_action(a), a)

    def test_group_rejected_for_shared_demand(self):
        # The OR-aggregate owns its demand target — a group fan-out on a
        # shared-demand kind would register an empty target and bypass
        # the aggregate semantics, so validation refuses it explicitly.
        for kind in ("shared_demand_on", "shared_demand_off"):
            with self.assertRaises(ValueError):
                rules.validate_action({"kind": kind, "group": "g1"})


class TestMergeEntityGroups(unittest.TestCase):
    """Decision ★7: exports always carry the FULL entity_groups section;
    imports merge by id (incoming wins) and validate every incoming row
    BEFORE the caller mutates anything."""

    def test_merge_by_id_incoming_wins(self):
        existing = {
            "g1": {"id": "g1", "name": "old", "members": ["cover.a"]},
            "g2": {"id": "g2", "name": "keep", "members": ["switch.b"]},
        }
        out = rules.merge_entity_groups(existing, [
            {"id": "g1", "name": "new", "members": ["cover.z"]}])
        self.assertEqual(out["g1"], {"id": "g1", "name": "new",
                                     "members": ["cover.z"]})
        self.assertEqual(out["g2"]["name"], "keep")

    def test_incoming_dict_form(self):
        out = rules.merge_entity_groups(
            {}, {"g9": {"id": "g9", "name": "x", "members": []}})
        self.assertEqual(out["g9"]["id"], "g9")

    def test_invalid_incoming_raises(self):
        with self.assertRaises(ValueError):
            rules.merge_entity_groups({}, [{"id": "g1", "name": "",
                                            "members": []}])

    def test_junk_existing_dropped(self):
        out = rules.merge_entity_groups({"bad": "junk", "g1": "also-junk"},
                                        [])
        self.assertEqual(out, {})

    def test_existing_row_without_id_gets_gid(self):
        out = rules.merge_entity_groups(
            {"g5": {"name": "x", "members": ["switch.a"]}}, [])
        self.assertEqual(out["g5"], {"id": "g5", "name": "x",
                                     "members": ["switch.a"]})


if __name__ == "__main__":
    unittest.main()
