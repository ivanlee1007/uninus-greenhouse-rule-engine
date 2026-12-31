"""Engine evaluation tests — conditions, triggers, dual-lane group eval.

Pure Python, no HA runtime. Semantics pinned here are the ones the four
source projects depend on (M8 no-reading safety, water hysteresis band,
fan asymmetric logic, nutrient-tank edges).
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
import engine
import rules
from engine import (
    apply_fire_policy, build_sensor_index, cooldown_expired,
    duration_qualified, edge_fires, evaluate_condition, evaluate_group,
    evaluate_node, group_sensors, new_runtime_entry, resolve_target,
    rule_level_match, targets_diverged,
)
from rules import (
    Condition, ConditionGroup, Target,
    validate_condition, validate_group, validate_rule,
)


# ---- raw-dict helpers (rule construction goes through validation) ----

def cond_raw(sensor="sensor.x", op="gt", value=10.0, threshold_id="", entity=""):
    target = {}
    if threshold_id:
        target["threshold_id"] = threshold_id
    elif entity:
        target["entity"] = entity
    else:
        target["value"] = value
    return {"kind": "compare", "sensor": sensor, "op": op, "target": target}


def band_raw(sensor="sensor.lvl", zone="below", low=1.0, high=2.0):
    return {"kind": "band", "sensor": sensor, "zone": zone,
            "low": {"value": low}, "high": {"value": high}}


def state_raw(sensor="sensor.rain", op="eq", value="下雨中"):
    return {"kind": "state", "sensor": sensor, "op": op, "value": value}


def grp_raw(*children, logic="all"):
    return {"logic": logic, "children": list(children)}


def mk_rule(conditions=None, actions=None, **kw):
    raw = {"name": "R",
           "actions": actions if actions is not None else [
               {"kind": "fire_event", "event_type": "e"}]}
    if conditions is None:
        raw["conditions"] = grp_raw(cond_raw())
    elif isinstance(conditions, dict):
        raw["conditions"] = conditions
    else:
        raw["conditions"] = grp_raw(*conditions)
    raw.update(kw)
    return validate_rule(raw)


# ---- object helpers (evaluate_* take constructed nodes) ----

def cond(**kw):
    return validate_condition(cond_raw(**kw))


def band(zone="below", sensor="sensor.lvl", low=1.0, high=2.0):
    return validate_condition(band_raw(sensor=sensor, zone=zone, low=low, high=high))


def state_c(op="eq", sensor="sensor.rain", value="下雨中"):
    return validate_condition(state_raw(sensor=sensor, op=op, value=value))


def grp(*children, logic="all"):
    return ConditionGroup(logic=logic, children=list(children))


class TestResolveTarget(unittest.TestCase):
    def test_literal(self):
        self.assertEqual(resolve_target(Target(value=5.0), {}, {}), 5.0)
        self.assertEqual(resolve_target(Target(value="a"), {}, {}), "a")

    def test_threshold(self):
        self.assertEqual(resolve_target(Target(threshold_id="t"), {}, {"t": 7.0}), 7.0)
        self.assertIsNone(resolve_target(Target(threshold_id="missing"), {}, {"t": 1.0}))

    def test_entity(self):
        states = {"number.a": "12.5", "number.b": "unavailable",
                  "number.c": "not-a-number"}
        self.assertEqual(resolve_target(Target(entity="number.a"), states, {}), 12.5)
        self.assertIsNone(resolve_target(Target(entity="number.b"), states, {}))
        self.assertIsNone(resolve_target(Target(entity="number.c"), states, {}))
        self.assertIsNone(resolve_target(Target(entity="number.missing"), states, {}))

    def test_string_entity_value_never_numeric(self):
        states = {"sensor.s": "下雨中"}
        self.assertIsNone(resolve_target(Target(entity="sensor.s"), states, {}))


class TestCompareCondition(unittest.TestCase):
    def test_numeric_ops(self):
        self.assertTrue(evaluate_condition(cond(op="gt"), {"sensor.x": "10.5"}, {})[0])
        self.assertFalse(evaluate_condition(cond(op="gt"), {"sensor.x": "10.0"}, {})[0])
        self.assertTrue(evaluate_condition(cond(op="ge"), {"sensor.x": "10.0"}, {})[0])
        self.assertTrue(evaluate_condition(cond(op="lt", value=11), {"sensor.x": "10.5"}, {})[0])
        self.assertTrue(evaluate_condition(cond(op="le", value=10), {"sensor.x": "10.0"}, {})[0])
        self.assertTrue(evaluate_condition(cond(op="eq"), {"sensor.x": "10.0"}, {})[0])
        self.assertTrue(evaluate_condition(cond(op="ne"), {"sensor.x": "10.5"}, {})[0])

    def test_no_reading_never_matches(self):
        for current in (None, "", "unknown", "unavailable", "none"):
            matched, _ = evaluate_condition(cond(), {"sensor.x": current}, {})
            self.assertFalse(matched, current)
        self.assertFalse(evaluate_condition(cond(), {}, {})[0])

    def test_string_equality(self):
        c = cond(op="eq", value="下雨中")
        self.assertTrue(evaluate_condition(c, {"sensor.x": "下雨中"}, {})[0])
        self.assertFalse(evaluate_condition(c, {"sensor.x": "沒下雨"}, {})[0])
        c_ne = cond(op="ne", value="下雨中")
        self.assertTrue(evaluate_condition(c_ne, {"sensor.x": "沒下雨"}, {})[0])

    def test_ordering_op_vs_string_never_matches(self):
        # M8 parity: ordering ops over string targets never match
        c = cond(op="gt", value="下雨中")
        self.assertFalse(evaluate_condition(c, {"sensor.x": "沒下雨"}, {})[0])
        self.assertFalse(evaluate_condition(c, {"sensor.x": "99"}, {})[0])

    def test_non_numeric_state_vs_numeric(self):
        self.assertFalse(evaluate_condition(cond(op="gt"), {"sensor.x": "下雨中"}, {})[0])

    def test_threshold_resolution(self):
        c = cond(op="gt", threshold_id="th")
        self.assertTrue(evaluate_condition(c, {"sensor.x": "11"}, {"th": 10.0})[0])
        self.assertFalse(evaluate_condition(c, {"sensor.x": "9"}, {"th": 10.0})[0])
        self.assertFalse(evaluate_condition(c, {"sensor.x": "99"}, {})[0])

    def test_entity_target(self):
        c = cond(op="lt", entity="number.th")
        states = {"sensor.x": "5", "number.th": "10"}
        self.assertTrue(evaluate_condition(c, states, {})[0])
        states2 = dict(states, **{"number.th": "unavailable"})
        self.assertFalse(evaluate_condition(c, states2, {})[0])

    def test_snapshot_shape(self):
        _, snaps = evaluate_condition(cond(op="gt", threshold_id="th"),
                                      {"sensor.x": "11"}, {"th": 10.0})
        self.assertEqual(len(snaps), 1)
        s = snaps[0]
        for key in ("sensor", "op", "target_kind", "target", "resolved",
                    "current", "matched"):
            self.assertIn(key, s)
        self.assertEqual(s["matched"], True)
        self.assertEqual(s["resolved"], 10.0)


class TestBandCondition(unittest.TestCase):
    def test_zones(self):
        self.assertTrue(evaluate_condition(band(zone="below"), {"sensor.lvl": "0.5"}, {})[0])
        self.assertFalse(evaluate_condition(band(zone="below"), {"sensor.lvl": "1.5"}, {})[0])
        self.assertTrue(evaluate_condition(band(zone="in"), {"sensor.lvl": "1.5"}, {})[0])
        self.assertTrue(evaluate_condition(band(zone="above"), {"sensor.lvl": "2.5"}, {})[0])
        self.assertFalse(evaluate_condition(band(zone="above"), {"sensor.lvl": "2.0"}, {})[0])

    def test_boundary_strictness(self):
        # below = strictly less than low; above = strictly greater than high;
        # in = [low, high] inclusive. Pinned so water/shade migrations agree.
        self.assertFalse(evaluate_condition(band(zone="below", low=1.0), {"sensor.lvl": "1.0"}, {})[0])
        self.assertTrue(evaluate_condition(band(zone="in", low=1.0), {"sensor.lvl": "1.0"}, {})[0])
        self.assertTrue(evaluate_condition(band(zone="in", low=1.0), {"sensor.lvl": "2.0"}, {})[0])
        self.assertFalse(evaluate_condition(band(zone="above", high=2.0), {"sensor.lvl": "2.0"}, {})[0])

    def test_order_independent_bounds(self):
        # shade model.js thresholdBounds pattern: swapped bounds render the same
        a = evaluate_condition(band(zone="below", low=2.0, high=1.0), {"sensor.lvl": "0.5"}, {})[0]
        b = evaluate_condition(band(zone="below", low=1.0, high=2.0), {"sensor.lvl": "0.5"}, {})[0]
        self.assertEqual(a, b)
        self.assertTrue(a)

    def test_water_refill_semantics(self):
        below = band(zone="below", low=1.0, high=2.0)
        above = band(zone="above", low=1.0, high=2.0)
        self.assertTrue(evaluate_condition(below, {"sensor.lvl": "0.4"}, {})[0])
        self.assertFalse(evaluate_condition(above, {"sensor.lvl": "0.4"}, {})[0])
        self.assertTrue(evaluate_condition(above, {"sensor.lvl": "2.5"}, {})[0])
        self.assertFalse(evaluate_condition(below, {"sensor.lvl": "2.5"}, {})[0])

    def test_no_reading_and_unresolvable(self):
        for current in (None, "", "unknown", "unavailable"):
            self.assertFalse(evaluate_condition(band(), {"sensor.lvl": current}, {})[0])
        c2 = validate_condition({"kind": "band", "sensor": "sensor.lvl", "zone": "below",
                                 "low": {"threshold_id": "missing"}, "high": {"value": 2.0}})
        self.assertFalse(evaluate_condition(c2, {"sensor.lvl": "0.5"}, {})[0])

    def test_snapshot_includes_zone(self):
        _, snaps = evaluate_condition(band(zone="above"), {"sensor.lvl": "3"}, {})
        self.assertEqual(snaps[0]["kind"], "band")
        self.assertEqual(snaps[0]["zone"], "above")
        self.assertEqual(snaps[0]["matched"], True)


class TestStateCondition(unittest.TestCase):
    def test_eq_ne(self):
        self.assertTrue(evaluate_condition(state_c(), {"sensor.rain": "下雨中"}, {})[0])
        self.assertFalse(evaluate_condition(state_c(), {"sensor.rain": "沒下雨"}, {})[0])
        self.assertTrue(evaluate_condition(state_c(op="ne"), {"sensor.rain": "沒下雨"}, {})[0])

    def test_no_reading(self):
        for current in (None, "", "unknown", "unavailable"):
            self.assertFalse(evaluate_condition(state_c(), {"sensor.rain": current}, {})[0])

    def test_binary_on_off(self):
        c = validate_condition({"kind": "state", "sensor": "binary_sensor.x",
                                "op": "eq", "value": "on"})
        self.assertTrue(evaluate_condition(c, {"binary_sensor.x": "on"}, {})[0])
        self.assertFalse(evaluate_condition(c, {"binary_sensor.x": "off"}, {})[0])


class TestNodeEvaluation(unittest.TestCase):
    def test_all_any(self):
        a, b = cond(value=1), cond(op="lt", value=0)
        self.assertFalse(evaluate_node(grp(a, b), {"sensor.x": "5"}, {})[0])
        self.assertTrue(evaluate_node(grp(a, b, logic="any"), {"sensor.x": "5"}, {})[0])
        self.assertTrue(evaluate_node(grp(a), {"sensor.x": "5"}, {})[0])

    def test_nested(self):
        # (t>29 OR h>93) — fan-style OR inside a tree
        nested = grp(cond(sensor="sensor.t", op="gt", value=29),
                     cond(sensor="sensor.h", op="gt", value=93),
                     logic="any")
        self.assertTrue(evaluate_node(nested, {"sensor.t": "20", "sensor.h": "95"}, {})[0])
        self.assertFalse(evaluate_node(nested, {"sensor.t": "20", "sensor.h": "50"}, {})[0])

    def test_nested_group_child(self):
        nested = grp(cond(value=1),
                     grp(cond(op="lt", value=0), cond(op="eq", value=5), logic="any"),
                     logic="all")
        # sensor.x=5: first cond (5>1) True; inner any: (5<0)F or (5==5)T -> T
        self.assertTrue(evaluate_node(nested, {"sensor.x": "5"}, {})[0])
        # sensor.x=0.5: first cond False -> all False
        self.assertFalse(evaluate_node(nested, {"sensor.x": "0.5"}, {})[0])

    def test_empty_group_never_matches(self):
        matched, snaps = evaluate_node(grp(), {"sensor.x": "99"}, {})
        self.assertFalse(matched)
        self.assertEqual(snaps, [])

    def test_snapshots_flattened(self):
        _, snaps = evaluate_node(grp(cond(value=1), cond(op="lt", value=0)),
                                 {"sensor.x": "5"}, {})
        self.assertEqual(len(snaps), 2)


class TestRuleLevelMatch(unittest.TestCase):
    def test_fan_asymmetric_two_rules(self):
        # fan semantics as TWO ordered rules under first-match (design §4.2)
        on_rule = mk_rule(conditions=grp_raw(
            cond_raw(sensor="sensor.t", op="gt", value=29),
            cond_raw(sensor="sensor.h", op="gt", value=93), logic="any"),
            actions=[{"kind": "device_turn_on", "target": "fan.a"}])
        off_rule = mk_rule(conditions=grp_raw(
            cond_raw(sensor="sensor.t", op="le", value=25),
            cond_raw(sensor="sensor.h", op="le", value=81)),
            actions=[{"kind": "device_turn_off", "target": "fan.a"}])
        hot = {"sensor.t": "31", "sensor.h": "50"}
        self.assertTrue(rule_level_match(on_rule, hot, {})[0])
        self.assertFalse(rule_level_match(off_rule, hot, {})[0])
        cool = {"sensor.t": "24", "sensor.h": "50"}
        self.assertFalse(rule_level_match(on_rule, cool, {})[0])
        self.assertTrue(rule_level_match(off_rule, cool, {})[0])
        mid = {"sensor.t": "27", "sensor.h": "85"}
        self.assertFalse(rule_level_match(on_rule, mid, {})[0])
        self.assertFalse(rule_level_match(off_rule, mid, {})[0])


class TestEdgeAndTiming(unittest.TestCase):
    def test_edge_fires(self):
        self.assertTrue(edge_fires(False, True, "rising"))
        self.assertFalse(edge_fires(True, True, "rising"))
        self.assertFalse(edge_fires(None, True, "rising"))   # unknown history: no fire
        self.assertTrue(edge_fires(True, False, "falling"))
        self.assertFalse(edge_fires(False, False, "falling"))
        self.assertFalse(edge_fires(None, False, "falling"))

    def test_duration_qualified(self):
        self.assertTrue(duration_qualified(None, 100.0, 0))      # 0 = immediate
        self.assertFalse(duration_qualified(None, 100.0, 30))    # never seen
        self.assertFalse(duration_qualified(90.0, 100.0, 30))    # only 10s held
        self.assertTrue(duration_qualified(70.0, 100.0, 30))     # exactly 30s
        self.assertTrue(duration_qualified(50.0, 100.0, 30))

    def test_cooldown_expired(self):
        self.assertTrue(cooldown_expired(None, 180, 1000.0))
        self.assertFalse(cooldown_expired(900.0, 180, 1000.0))
        self.assertTrue(cooldown_expired(820.0, 180, 1000.0))


class TestGroupSensors(unittest.TestCase):
    def test_collects_condition_sensors_and_entity_targets(self):
        rule = mk_rule(conditions=[
            cond_raw(sensor="sensor.a", value=1),
            cond_raw(sensor="sensor.b", entity="number.th", op="gt"),
            state_raw(sensor="sensor.c"),
            band_raw(sensor="sensor.d"),
        ])
        g = validate_group({"id": "g", "name": "G", "rules": [rule]})
        sensors = group_sensors(g)
        self.assertEqual(sensors, {"sensor.a", "sensor.b", "number.th",
                                   "sensor.c", "sensor.d"})

    def test_sensor_index(self):
        r1 = mk_rule(id="r1", conditions=[cond_raw(sensor="sensor.shared")])
        r2 = mk_rule(id="r2", conditions=[cond_raw(sensor="sensor.other")])
        ga = validate_group({"id": "ga", "name": "A", "rules": [r1]})
        gb = validate_group({"id": "gb", "name": "B", "rules": [r1, r2]})
        idx = build_sensor_index([ga, gb])
        self.assertEqual(set(idx["sensor.shared"]), {"ga", "gb"})
        self.assertEqual(set(idx["sensor.other"]), {"gb"})


class TestEvaluateGroupDualLane(unittest.TestCase):
    def _group(self):
        drive_on = mk_rule(id="r_on", name="開",
                           conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=29)),
                           actions=[{"kind": "device_turn_on", "target": "fan.a"}])
        drive_off = mk_rule(id="r_off", name="關",
                            conditions=grp_raw(cond_raw(sensor="sensor.t", op="le", value=25)),
                            actions=[{"kind": "device_turn_off", "target": "fan.a"}])
        alarm = mk_rule(id="r_alarm", name="警報",
                        conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=35)),
                        actions=[{"kind": "fire_event", "event_type": "heat_alarm"}])
        return validate_group({"id": "g", "name": "風扇",
                               "rules": [drive_on, drive_off, alarm]})

    def test_control_lane_first_match(self):
        g = self._group()
        ev = evaluate_group(g, {"sensor.t": "30"}, {})
        control = [h for h in ev.hits if h.lane == "control"]
        self.assertEqual(len(control), 1)
        self.assertEqual(control[0].rule.id, "r_on")
        self.assertTrue(control[0].actionable)
        self.assertEqual(ev.control_hit.rule.id, "r_on")

    def test_judgment_lane_evaluate_all(self):
        g = self._group()
        ev = evaluate_group(g, {"sensor.t": "40"}, {})
        judgment = [h for h in ev.hits if h.lane == "judgment"]
        self.assertEqual(len(judgment), 1)
        self.assertEqual(judgment[0].rule.id, "r_alarm")
        self.assertTrue(judgment[0].actionable)
        self.assertEqual(ev.control_hit.rule.id, "r_on")

    def test_first_match_stops_control_chain(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r1", conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=29)),
                    actions=[{"kind": "device_turn_on", "target": "fan.a"}]),
            mk_rule(id="r2", conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=25)),
                    actions=[{"kind": "device_turn_off", "target": "fan.a"}]),
        ]})
        ev = evaluate_group(g, {"sensor.t": "30"}, {}, actuation_enabled=True)
        controls = [h for h in ev.hits if h.lane == "control"]
        self.assertEqual(len(controls), 2)
        self.assertTrue(controls[0].actionable)
        self.assertFalse(controls[1].actionable)
        self.assertTrue(controls[1].shadowed)

    def test_actuation_disabled_judgment_still_actionable(self):
        g = self._group()
        ev = evaluate_group(g, {"sensor.t": "40"}, {}, actuation_enabled=False)
        control = [h for h in ev.hits if h.lane == "control"][0]
        judgment = [h for h in ev.hits if h.lane == "judgment"][0]
        self.assertFalse(control.actionable)   # D5 off: no device drive
        self.assertTrue(control.matched)       # but still reported
        self.assertTrue(judgment.actionable)   # judgment side unaffected

    def test_manual_master_pauses_control_only(self):
        g = self._group()
        g.auto_master = False
        ev = evaluate_group(g, {"sensor.t": "40"}, {}, actuation_enabled=True)
        control = [h for h in ev.hits if h.lane == "control"][0]
        judgment = [h for h in ev.hits if h.lane == "judgment"][0]
        self.assertFalse(control.actionable)
        self.assertTrue(judgment.actionable)

    def test_disabled_group_evaluates_nothing(self):
        g = self._group()
        g.enabled = False
        ev = evaluate_group(g, {"sensor.t": "40"}, {})
        self.assertEqual(ev.hits, ())
        self.assertIsNone(ev.control_hit)

    def test_disabled_rule_skipped(self):
        g = self._group()
        g.rules[2].enabled = False
        ev = evaluate_group(g, {"sensor.t": "40"}, {})
        ids = {h.rule.id for h in ev.hits}
        self.assertNotIn("r_alarm", ids)

    def test_cooldown_gates_actionability_not_match(self):
        g = self._group()
        ev = evaluate_group(g, {"sensor.t": "40"}, {},
                            actuation_enabled=True,
                            last_fired={"r_alarm": 99.0}, now=100.0)
        judgment = [h for h in ev.hits if h.lane == "judgment"][0]
        self.assertTrue(judgment.matched)
        self.assertFalse(judgment.cooldown_ok)
        self.assertFalse(judgment.actionable)

    def test_duration_gate(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_d", duration_seconds=30,
                    conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=29)),
                    actions=[{"kind": "device_turn_on", "target": "fan.a"}]),
        ]})
        ev = evaluate_group(g, {"sensor.t": "40"}, {}, actuation_enabled=True,
                            duration_since={"r_d": 90.0}, now=100.0)
        hit = ev.hits[0]
        self.assertTrue(hit.matched)
        self.assertFalse(hit.qualified)
        self.assertFalse(hit.actionable)
        ev2 = evaluate_group(g, {"sensor.t": "40"}, {}, actuation_enabled=True,
                             duration_since={"r_d": 50.0}, now=100.0)
        self.assertTrue(ev2.hits[0].qualified)
        self.assertTrue(ev2.hits[0].actionable)

    def test_edge_trigger_rule(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_e", trigger="edge", edge_direction="rising",
                    conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=35)),
                    actions=[{"kind": "fire_event", "event_type": "heat_alarm"}]),
        ]})
        # level matches but no rising edge (prev True): not a hit
        ev = evaluate_group(g, {"sensor.t": "40"}, {}, prev={"r_e": True})
        self.assertEqual(ev.hits, ())
        # rising edge: prev False, now matching
        ev2 = evaluate_group(g, {"sensor.t": "40"}, {}, prev={"r_e": False})
        self.assertEqual(len(ev2.hits), 1)
        self.assertTrue(ev2.hits[0].edge)
        self.assertTrue(ev2.hits[0].actionable)
        # falling edge does not fire a rising rule
        ev3 = evaluate_group(g, {"sensor.t": "30"}, {}, prev={"r_e": False})
        self.assertEqual(ev3.hits, ())

    def test_snapshots_on_hits(self):
        g = self._group()
        ev = evaluate_group(g, {"sensor.t": "40"}, {})
        self.assertTrue(ev.hits)
        for hit in ev.hits:
            self.assertTrue(hit.snapshots)
            self.assertTrue(all("matched" in s for s in hit.snapshots))

    def test_no_reading_never_drives(self):
        g = self._group()
        ev = evaluate_group(g, {"sensor.t": "unavailable"}, {})
        self.assertEqual(ev.hits, ())
        self.assertIsNone(ev.control_hit)


class TestGroupEvaluationLevels(unittest.TestCase):
    """``GroupEvaluation.levels`` — per-rule level-match bookkeeping feed."""

    def _group(self):
        drive_on = mk_rule(id="r_on", name="開",
                           conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=29)),
                           actions=[{"kind": "device_turn_on", "target": "fan.a"}])
        alarm = mk_rule(id="r_alarm", name="警報",
                        conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=35)),
                        actions=[{"kind": "fire_event", "event_type": "heat_alarm"}])
        return validate_group({"id": "g", "name": "風扇", "rules": [drive_on, alarm]})

    def test_levels_populated(self):
        g = self._group()
        ev = evaluate_group(g, {"sensor.t": "40"}, {})
        self.assertEqual(ev.levels, {"r_on": True, "r_alarm": True})

    def test_levels_false_when_unmatched(self):
        g = self._group()
        ev = evaluate_group(g, {"sensor.t": "20"}, {})
        self.assertEqual(ev.levels, {"r_on": False, "r_alarm": False})

    def test_disabled_group_has_no_levels(self):
        g = self._group()
        g.enabled = False
        ev = evaluate_group(g, {"sensor.t": "40"}, {})
        self.assertEqual(ev.levels, {})

    def test_disabled_rule_absent_from_levels(self):
        g = self._group()
        g.rules[1].enabled = False
        ev = evaluate_group(g, {"sensor.t": "40"}, {})
        self.assertNotIn("r_alarm", ev.levels)
        self.assertIn("r_on", ev.levels)


class TestFirePolicy(unittest.TestCase):
    """apply_fire_policy — once-per-episode firing + runtime bookkeeping.

    Fire = hit + qualified (duration) + cooldown-expired + not shadowed +
    not already fired for the current match episode. Level rules re-arm when
    they stop matching; edge rules fire once per transition (edge_fires
    guarantees transition-only hits). Bookkeeping (prev/since/fired_episode/
    last_fired/fired_count) is mutated in place — the runtime persists it.
    """

    def _judgment_group(self, **kw):
        return validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r1", name="規則", cooldown=0, **kw,
                    conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=29)),
                    actions=[{"kind": "fire_event", "event_type": "e"}]),
        ]})

    def _run(self, runtime, group, states, now, **evkw):
        """One runtime evaluation pass: build engine views → evaluate → fire policy."""
        prev = {rid: rt.get("prev") for rid, rt in runtime.items()}
        since = {rid: rt.get("since") for rid, rt in runtime.items()}
        last = {rid: rt.get("last_fired") for rid, rt in runtime.items()}
        ev = evaluate_group(group, states, {}, prev=prev, duration_since=since,
                            now=now, last_fired=last, **evkw)
        return ev, apply_fire_policy(ev, runtime, now)

    def test_duration_delays_fire_then_fires_once_per_episode(self):
        g = self._judgment_group(duration_seconds=30)
        rt: dict = {}
        _, fires = self._run(rt, g, {"sensor.t": "40"}, 1000.0)
        self.assertEqual(fires, [])                       # episode just started
        self.assertEqual(rt["r1"]["since"], 1000.0)
        _, fires = self._run(rt, g, {"sensor.t": "40"}, 1020.0)
        self.assertEqual(fires, [])                       # only 20 s held
        _, fires = self._run(rt, g, {"sensor.t": "40"}, 1031.0)
        self.assertEqual([h.rule.id for h in fires], ["r1"])   # 31 s >= 30 → fire
        self.assertTrue(rt["r1"]["fired_episode"])
        self.assertEqual(rt["r1"]["fired_count"], 1)
        self.assertEqual(rt["r1"]["last_fired"], 1031.0)
        _, fires = self._run(rt, g, {"sensor.t": "40"}, 1100.0)
        self.assertEqual(fires, [])                       # same episode: no re-fire

    def test_rearm_on_non_match(self):
        g = self._judgment_group(duration_seconds=0)
        rt: dict = {}
        _, fires = self._run(rt, g, {"sensor.t": "40"}, 1000.0)
        self.assertEqual(len(fires), 1)
        _, fires = self._run(rt, g, {"sensor.t": "20"}, 1010.0)   # non-match
        self.assertEqual(fires, [])
        self.assertIsNone(rt["r1"]["since"])
        self.assertIs(rt["r1"]["prev"], False)
        self.assertFalse(rt["r1"]["fired_episode"])
        _, fires = self._run(rt, g, {"sensor.t": "40"}, 1020.0)   # new episode
        self.assertEqual(len(fires), 1)
        self.assertEqual(rt["r1"]["fired_count"], 2)

    def test_cooldown_gates_refire_after_rearm(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r1", cooldown=180,
                    conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=29)),
                    actions=[{"kind": "fire_event", "event_type": "e"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40"}, 1000.0)      # fires
        self._run(rt, g, {"sensor.t": "20"}, 1010.0)      # re-arm
        _, fires = self._run(rt, g, {"sensor.t": "40"}, 1100.0)
        self.assertEqual(fires, [])                        # 100 s < 180 cooldown
        self.assertFalse(rt["r1"]["fired_episode"])        # fire still pending
        _, fires = self._run(rt, g, {"sensor.t": "40"}, 1200.0)
        self.assertEqual(len(fires), 1)                    # 200 s >= 180 → fires

    def test_shadowed_control_hit_never_fires(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r1", cooldown=0,
                    conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=29)),
                    actions=[{"kind": "device_turn_on", "target": "fan.a"}]),
            mk_rule(id="r2", cooldown=0,
                    conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=25)),
                    actions=[{"kind": "device_turn_off", "target": "fan.a"}]),
        ]})
        rt: dict = {}
        ev, fires = self._run(rt, g, {"sensor.t": "30"}, 1000.0)
        self.assertEqual([h.rule.id for h in ev.hits], ["r1", "r2"])
        self.assertEqual([h.rule.id for h in fires], ["r1"])   # r2 shadowed
        self.assertFalse(rt["r2"]["fired_episode"])

    def test_judgment_hit_fires_alongside_control(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_on", cooldown=0,
                    conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=29)),
                    actions=[{"kind": "device_turn_on", "target": "fan.a"}]),
            mk_rule(id="r_alarm", cooldown=0,
                    conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=35)),
                    actions=[{"kind": "fire_event", "event_type": "e"}]),
        ]})
        rt: dict = {}
        _, fires = self._run(rt, g, {"sensor.t": "40"}, 1000.0)
        self.assertEqual([h.rule.id for h in fires], ["r_on", "r_alarm"])

    def test_edge_rule_fires_on_transition(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_e", trigger="edge", edge_direction="rising", cooldown=0,
                    conditions=grp_raw(cond_raw(sensor="sensor.t", op="gt", value=35)),
                    actions=[{"kind": "fire_event", "event_type": "e"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40"}, 1000.0)      # first sight: no history
        self.assertIs(rt["r_e"]["prev"], True)
        self._run(rt, g, {"sensor.t": "40"}, 1010.0)      # still matched: no edge
        self._run(rt, g, {"sensor.t": "20"}, 1020.0)      # falls below
        _, fires = self._run(rt, g, {"sensor.t": "40"}, 1030.0)   # rising edge
        self.assertEqual([h.rule.id for h in fires], ["r_e"])
        self.assertTrue(fires[0].edge)

    def test_absent_rules_leave_bookkeeping_untouched(self):
        g = validate_group({"id": "g", "name": "G", "rules": []})
        rt = {"old": new_runtime_entry()}
        ev = evaluate_group(g, {"sensor.t": "40"}, {})
        fires = apply_fire_policy(ev, rt, 1000.0)
        self.assertEqual(fires, [])
        self.assertEqual(rt, {"old": new_runtime_entry()})

    def test_new_runtime_entry_shape(self):
        rt = new_runtime_entry()
        self.assertEqual(rt, {"last_fired": None, "fired_count": 0,
                              "prev": None, "since": None,
                              "fired_episode": False})


class TestPerTargetFirewall(unittest.TestCase):
    """v0.7.0 per-target control firewall — disjoint drive targets all win
    and fire in the same pass; overlapping targets still resolve
    first-match (no conflicting command pair can fire)."""

    EG = {
        "eg1": {"id": "eg1", "name": "一區", "members": ["cover.a", "cover.b"]},
        "eg2": {"id": "eg2", "name": "三區", "members": ["cover.c"]},
    }

    def _ctrl(self, rid, target="", group="", cooldown=0, **kw):
        action = {"kind": "cover_close"}
        if group:
            action["group"] = group
        else:
            action["target"] = target
        return mk_rule(id=rid, cooldown=cooldown,
                       conditions=grp_raw(
                           cond_raw(sensor="sensor.t", op="lt", value=20.0)),
                       actions=[action], **kw)

    def test_disjoint_targets_both_actionable_and_fire(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", target="cover.a"),
            self._ctrl("r2", target="cover.c"),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True)
        controls = [h for h in ev.hits if h.lane == "control"]
        self.assertEqual([h.rule.id for h in controls], ["r1", "r2"])
        self.assertTrue(all(h.actionable for h in controls))
        self.assertFalse(any(h.shadowed for h in controls))
        rt: dict = {}
        fires = apply_fire_policy(ev, rt, 1000.0)
        self.assertEqual([h.rule.id for h in fires], ["r1", "r2"])

    def test_same_target_second_still_shadowed(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", target="cover.a"),
            self._ctrl("r2", target="cover.a"),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True)
        controls = [h for h in ev.hits if h.lane == "control"]
        self.assertTrue(controls[0].actionable)
        self.assertTrue(controls[1].shadowed)
        self.assertFalse(controls[1].actionable)
        rt: dict = {}
        fires = apply_fire_policy(ev, rt, 1000.0)
        self.assertEqual([h.rule.id for h in fires], ["r1"])

    def test_entity_group_overlap_shadows(self):
        eg = {"eg1": {"id": "eg1", "name": "1", "members": ["cover.a", "cover.b"]},
              "eg2": {"id": "eg2", "name": "2", "members": ["cover.b", "cover.c"]}}
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", group="eg1"),
            self._ctrl("r2", group="eg2"),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True,
                            entity_groups=eg)
        controls = [h for h in ev.hits if h.lane == "control"]
        self.assertFalse(controls[0].shadowed)
        self.assertTrue(controls[1].shadowed)   # cover.b overlap

    def test_entity_group_disjoint_both_fire(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", group="eg1"),
            self._ctrl("r2", group="eg2"),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True,
                            entity_groups=self.EG)
        controls = [h for h in ev.hits if h.lane == "control"]
        self.assertTrue(all(h.actionable and not h.shadowed for h in controls))
        rt: dict = {}
        fires = apply_fire_policy(ev, rt, 1000.0)
        self.assertEqual([h.rule.id for h in fires], ["r1", "r2"])

    def test_group_member_vs_direct_target_overlap(self):
        # eg1 claims {cover.a, cover.b}; r2 on cover.b overlaps, r3 on
        # cover.c is disjoint and still wins.
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", group="eg1"),
            self._ctrl("r2", target="cover.b"),
            self._ctrl("r3", target="cover.c"),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True,
                            entity_groups=self.EG)
        by_id = {h.rule.id: h for h in ev.hits}
        self.assertFalse(by_id["r1"].shadowed)
        self.assertTrue(by_id["r2"].shadowed)
        self.assertFalse(by_id["r3"].shadowed)

    def test_partial_overlap_shadows_whole_later_rule(self):
        # A rule is shadowed as a unit when ANY of its targets overlaps —
        # the later rule never partially drives.
        eg = {"ega": {"id": "ega", "name": "A", "members": ["cover.a"]},
              "egb": {"id": "egb", "name": "B",
                      "members": ["cover.a", "cover.b"]}}
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", group="ega"),
            self._ctrl("r2", group="egb"),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True,
                            entity_groups=eg)
        by_id = {h.rule.id: h for h in ev.hits}
        self.assertFalse(by_id["r1"].shadowed)
        self.assertTrue(by_id["r2"].shadowed)

    def test_dangling_group_reference_claims_id_token(self):
        # Unresolvable group references fall back to a group:<id> token:
        # two rules on the SAME dangling reference still overlap.
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", group="gone"),
            self._ctrl("r2", group="gone"),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True,
                            entity_groups={})
        controls = [h for h in ev.hits if h.lane == "control"]
        self.assertFalse(controls[0].shadowed)
        self.assertTrue(controls[1].shadowed)

    def test_empty_entity_group_claims_nothing(self):
        # An EXISTING group with zero members drives nothing (decision
        # ★6 honest skip) — it claims no targets and never shadows.
        eg = {"eg0": {"id": "eg0", "name": "empty", "members": []}}
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", group="eg0"),
            self._ctrl("r2", target="cover.a"),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True,
                            entity_groups=eg)
        by_id = {h.rule.id: h for h in ev.hits}
        self.assertFalse(by_id["r1"].shadowed)
        self.assertFalse(by_id["r2"].shadowed)

    def test_missing_map_falls_back_to_group_id_token(self):
        # entity_groups=None: same-id references overlap, different ids do
        # not (documented degradation for callers without the storage map).
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", group="eg1"),
            self._ctrl("r2", group="eg1"),
            self._ctrl("r3", group="eg2"),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True)
        by_id = {h.rule.id: h for h in ev.hits}
        self.assertFalse(by_id["r1"].shadowed)
        self.assertTrue(by_id["r2"].shadowed)
        self.assertFalse(by_id["r3"].shadowed)

    def test_matched_but_gated_rule_still_holds_its_targets(self):
        # Match-level claiming (old semantics preserved): r1 is in cooldown
        # so it cannot fire, but it still shadows r2 on the same target;
        # r3 on a disjoint target fires.
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", target="cover.a", cooldown=60),
            self._ctrl("r2", target="cover.a"),
            self._ctrl("r3", target="cover.c"),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True,
                            last_fired={"r1": 990.0}, now=1000.0)
        by_id = {h.rule.id: h for h in ev.hits}
        self.assertFalse(by_id["r1"].cooldown_ok)
        self.assertFalse(by_id["r1"].actionable)
        self.assertTrue(by_id["r2"].shadowed)
        self.assertTrue(by_id["r3"].actionable)
        rt: dict = {}
        fires = apply_fire_policy(ev, rt, 1000.0)
        self.assertEqual([h.rule.id for h in fires], ["r3"])

    def test_judgment_lane_never_shadowed(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            self._ctrl("r1", target="cover.a"),
            mk_rule(id="r_j", cooldown=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.t", op="lt", value=20.0)),
                    actions=[{"kind": "fire_event", "event_type": "e"}]),
        ]})
        ev = evaluate_group(g, {"sensor.t": "18"}, {}, actuation_enabled=True)
        by_id = {h.rule.id: h for h in ev.hits}
        self.assertFalse(by_id["r_j"].shadowed)
        self.assertTrue(by_id["r_j"].actionable)


class TestEdgeDurationInvariant(unittest.TestCase):
    """Edge rules fire once per transition — a duration gate would silently
    never fire (the transition is consumed while waiting), so validation
    rejects trigger=edge with duration_seconds > 0. Use cooldown for repeat
    limiting."""

    def test_edge_with_duration_rejected(self):
        with self.assertRaises(ValueError):
            mk_rule(trigger="edge", edge_direction="rising", duration_seconds=5)

    def test_edge_with_zero_duration_ok(self):
        r = mk_rule(trigger="edge", edge_direction="rising", duration_seconds=0)
        self.assertEqual(r.duration_seconds, 0.0)


# ---- v0.9.0: attribute conditions (cover position etc.) ----

def attr_raw(sensor="cover.x", attr="position", op="lt", value=50.0,
             threshold_id="", entity=""):
    if threshold_id:
        target = {"threshold_id": threshold_id}
    elif entity:
        target = {"entity": entity}
    else:
        target = {"value": value}
    return {"kind": "attribute", "sensor": sensor, "attr": attr,
            "op": op, "target": target}


class TestAttributeCondition(unittest.TestCase):
    """v0.9.0: numeric-attribute conditions (decision B: threshold/literal
    numeric targets only; a missing attribute fails safe to no-match)."""

    def test_validation_accepts_numeric_targets(self):
        c = validate_condition(attr_raw())
        self.assertEqual(c.kind, "attribute")
        self.assertEqual(c.attr, "position")
        c2 = validate_condition(attr_raw(value=0, threshold_id="th"))
        self.assertEqual(c2.target.threshold_id, "th")

    def test_validation_rejections(self):
        with self.assertRaises(ValueError):
            validate_condition(attr_raw(attr=""))
        with self.assertRaises(ValueError):  # decision B: no entity targets
            validate_condition(attr_raw(entity="number.x"))
        with self.assertRaises(ValueError):  # numeric targets only
            validate_condition(attr_raw(value="50"))
        with self.assertRaises(ValueError):
            validate_condition(attr_raw(op="besides"))

    def test_eval_numeric_attribute(self):
        c = validate_condition(attr_raw(op="lt", value=50.0))
        states = {"cover.x": "open"}
        matched, snaps = evaluate_condition(
            c, states, {}, {"cover.x": {"position": 30}})
        self.assertTrue(matched)
        self.assertEqual(snaps[0]["current"], 30)
        self.assertEqual(snaps[0]["attr"], "position")
        self.assertFalse(evaluate_condition(
            c, states, {}, {"cover.x": {"position": 80}})[0])
        c_ge = validate_condition(attr_raw(op="ge", value=50.0))
        self.assertTrue(evaluate_condition(
            c_ge, states, {}, {"cover.x": {"position": 50}})[0])

    def test_missing_or_non_numeric_fails_safe(self):
        c = validate_condition(attr_raw(op="lt", value=50.0))
        states = {"cover.x": "open"}
        self.assertFalse(evaluate_condition(c, states, {})[0])
        self.assertFalse(evaluate_condition(c, states, {}, {})[0])
        self.assertFalse(evaluate_condition(c, states, {}, {"cover.x": {}})[0])
        self.assertFalse(evaluate_condition(
            c, states, {}, {"cover.x": {"position": None}})[0])
        self.assertFalse(evaluate_condition(
            c, states, {}, {"cover.x": {"position": "half"}})[0])
        self.assertFalse(evaluate_condition(
            c, states, {}, {"other.x": {"position": 10}})[0])

    def test_state_string_is_irrelevant(self):
        # A cover's STATE never feeds the attribute path.
        c = validate_condition(attr_raw(op="lt", value=50.0))
        attrs = {"cover.x": {"position": 30}}
        for st in ("open", "closed", "opening", "closing", None):
            matched, _ = evaluate_condition(c, {"cover.x": st}, {}, attrs)
            self.assertTrue(matched, st)

    def test_threshold_resolution(self):
        c = validate_condition(attr_raw(op="lt", threshold_id="th"))
        states = {"cover.x": "open"}
        attrs = {"cover.x": {"position": 30}}
        self.assertTrue(evaluate_condition(c, states, {"th": 50.0}, attrs)[0])
        self.assertFalse(evaluate_condition(c, states, {"th": 10.0}, attrs)[0])
        self.assertFalse(evaluate_condition(c, states, {}, attrs)[0])

    def test_serialize_roundtrip(self):
        c = validate_condition(attr_raw())
        raw = rules.serialize_condition(c)
        self.assertEqual(raw["kind"], "attribute")
        self.assertEqual(raw["attr"], "position")
        self.assertEqual(raw["target"]["value"], 50.0)
        c2 = validate_condition(raw)
        self.assertEqual((c2.kind, c2.attr, c2.op), (c.kind, c.attr, c.op))

    def test_tree_plumbs_attrs(self):
        rule = mk_rule(conditions=[attr_raw(op="lt", value=50.0)])
        states = {"cover.x": "open"}
        attrs = {"cover.x": {"position": 30}}
        matched, _ = rule_level_match(rule, states, {}, attrs)
        self.assertTrue(matched)
        self.assertFalse(rule_level_match(rule, states, {})[0])
        # nested group, any-logic: the attribute match alone qualifies
        rule2 = mk_rule(conditions=grp_raw(
            grp_raw(attr_raw(op="lt", value=50.0)),
            cond_raw(sensor="sensor.x", op="gt", value=10.0),
            logic="any"))
        matched2, _ = rule_level_match(
            rule2, {"cover.x": "open", "sensor.x": "5"}, {}, attrs)
        self.assertTrue(matched2)

    def test_group_sensors_includes_attribute_sensor(self):
        rule = mk_rule(conditions=[attr_raw(sensor="cover.z", op="lt", value=1)])
        g = validate_group({"id": "g", "name": "G", "rules": [rule]})
        self.assertIn("cover.z", group_sensors(g))

    def test_evaluate_group_end_to_end(self):
        rule = mk_rule(id="r_att", conditions=[
            attr_raw(sensor="cover.x", op="lt", value=50.0)],
            actions=[{"kind": "fire_event", "event_type": "e"}])
        g = validate_group({"id": "g", "name": "G", "rules": [rule]})
        ev = evaluate_group(g, {"cover.x": "open"}, {},
                            attrs={"cover.x": {"position": 30}})
        self.assertEqual(len(ev.hits), 1)
        ev2 = evaluate_group(g, {"cover.x": "open"}, {})
        self.assertEqual(len(ev2.hits), 0)


class TestOpposingFireEpisodeReset(unittest.TestCase):
    """v0.12.0 — a FIRED control rule resets the latched episodes of
    opposite-polarity rivals on overlapping drive targets (the 2026-12-31
    production incident: a rain-close fire latched every zone-open episode
    shut for 17+ hours while the open condition stayed continuously true)."""

    EG = {
        "eg_all": {"id": "eg_all", "name": "全部",
                   "members": ["cover.a", "cover.b", "cover.c"]},
        "eg_z3": {"id": "eg_z3", "name": "3區", "members": ["cover.c"]},
    }

    def _group(self):
        return validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_close", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(state_raw()),
                    actions=[{"kind": "cover_close", "group": "eg_all"}]),
            mk_rule(id="r_open", cooldown=0, duration_seconds=180,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.h3", op="ge", value=70.0)),
                    actions=[{"kind": "cover_open", "group": "eg_z3"}]),
        ]})

    def _run(self, runtime, group, states, now, eg=None, **evkw):
        prev = {rid: rt.get("prev") for rid, rt in runtime.items()}
        since = {rid: rt.get("since") for rid, rt in runtime.items()}
        last = {rid: rt.get("last_fired") for rid, rt in runtime.items()}
        ev = evaluate_group(group, states, {}, prev=prev, duration_since=since,
                            now=now, last_fired=last,
                            entity_groups=eg if eg is not None else self.EG,
                            **evkw)
        return ev, apply_fire_policy(ev, runtime, now)

    def test_request_polarities(self):
        r_open = mk_rule(actions=[{"kind": "cover_open", "target": "cover.a"}])
        r_mix = mk_rule(actions=[{"kind": "cover_open", "target": "cover.a"},
                                 {"kind": "cover_close", "target": "cover.b"}])
        r_neutral = mk_rule(actions=[{"kind": "cover_stop", "target": "cover.a"}])
        r_demand = mk_rule(actions=[{"kind": "shared_demand_on",
                                     "target": "pump.a"}])
        self.assertEqual(engine.request_polarities(r_open), frozenset({"open"}))
        self.assertEqual(engine.request_polarities(r_mix),
                         frozenset({"open", "close"}))
        self.assertEqual(engine.request_polarities(r_neutral), frozenset())
        self.assertEqual(engine.request_polarities(r_demand), frozenset())

    def test_fired_closer_resets_latched_opener(self):
        g = self._group()
        rt: dict = {}
        ev, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"},
                              1000.0)
        self.assertEqual(fires, [])                             # pending duration
        _, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"},
                             1200.0)
        self.assertEqual([h.rule.id for h in fires], ["r_open"])  # 200 s ≥ 180
        self.assertTrue(rt["r_open"]["fired_episode"])            # latched
        ev, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "下雨中"},
                              1300.0)
        self.assertEqual([h.rule.id for h in fires], ["r_close"])  # rain fires
        self.assertEqual(ev.episode_resets, (("r_close", "r_open"),))
        self.assertIsNone(rt["r_open"]["since"])                   # released…
        self.assertFalse(rt["r_open"]["fired_episode"])
        _, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "下雨中"},
                             1400.0)
        self.assertEqual(fires, [])                               # shadowed
        self.assertFalse(rt["r_open"]["fired_episode"])
        _, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"},
                             1500.0)
        self.assertEqual(fires, [])                               # re-qualifying
        ev, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"},
                              1650.0)
        self.assertEqual([h.rule.id for h in fires], ["r_open"])  # re-asserts
        self.assertEqual(rt["r_open"]["fired_count"], 2)
        self.assertEqual(rt["r_open"]["last_fired"], 1650.0)

    def test_matched_but_unfired_closer_does_not_reset(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_close", cooldown=0, duration_seconds=300,
                    conditions=grp_raw(state_raw()),
                    actions=[{"kind": "cover_close", "group": "eg_all"}]),
            mk_rule(id="r_open", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.h3", op="ge", value=70.0)),
                    actions=[{"kind": "cover_open", "group": "eg_z3"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"}, 1000.0)
        self.assertTrue(rt["r_open"]["fired_episode"])
        self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "下雨中"}, 1100.0)
        # r_close matched + claimed, but duration 300 pending → never fired
        self.assertFalse(rt["r_close"]["fired_episode"])
        self.assertTrue(rt["r_open"]["fired_episode"])      # episode untouched
        self.assertEqual(rt["r_open"]["since"], 1000.0)
        _, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"},
                             1200.0)
        self.assertEqual(fires, [])                         # rain stopped early
        self.assertTrue(rt["r_open"]["fired_episode"])      # stays latched

    def test_disjoint_targets_no_reset(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_close", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(state_raw()),
                    actions=[{"kind": "cover_close", "group": "eg_all"}]),
            mk_rule(id="r_open", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.h3", op="ge", value=70.0)),
                    actions=[{"kind": "cover_open", "target": "cover.z"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"}, 1000.0)
        self.assertTrue(rt["r_open"]["fired_episode"])
        ev, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "下雨中"},
                              1100.0)
        self.assertEqual([h.rule.id for h in fires], ["r_close"])
        self.assertEqual(ev.episode_resets, ())             # {a,b,c} ∩ {z} = ∅
        self.assertTrue(rt["r_open"]["fired_episode"])

    def test_same_polarity_no_reset(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_open1", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.h3", op="ge", value=70.0)),
                    actions=[{"kind": "cover_open", "group": "eg_z3"}]),
            mk_rule(id="r_open2", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.t3", op="ge", value=26.0)),
                    actions=[{"kind": "cover_open", "target": "cover.c"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.h3": "50", "sensor.t3": "30"}, 1000.0)
        self.assertEqual(rt["r_open2"]["fired_count"], 1)   # latches on cover.c
        ev, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.t3": "30"},
                              1100.0)
        self.assertEqual([h.rule.id for h in fires], ["r_open1"])
        self.assertEqual(ev.episode_resets, ())             # open↔open: no pair
        self.assertTrue(rt["r_open2"]["fired_episode"])     # stays latched

    def test_shadowed_closer_does_not_reset(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r1", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(cond_raw(sensor="sensor.w", op="gt",
                                                value=10.0)),
                    actions=[{"kind": "cover_close", "target": "cover.x"}]),
            mk_rule(id="r2", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(cond_raw(sensor="sensor.v", op="gt",
                                                value=10.0)),
                    actions=[{"kind": "cover_close", "target": "cover.x"},
                             {"kind": "cover_close", "target": "cover.y"}]),
            mk_rule(id="r3", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.h3", op="ge", value=70.0)),
                    actions=[{"kind": "cover_open", "target": "cover.y"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.w": "5", "sensor.v": "5", "sensor.h3": "80"},
                  1000.0)
        self.assertTrue(rt["r3"]["fired_episode"])           # r3 latches on y
        ev, fires = self._run(rt, g, {"sensor.w": "20", "sensor.v": "20",
                                      "sensor.h3": "80"}, 1100.0)
        # r1 claims cover.x → fires; r2 matches but is SHADOWED (x overlap)
        self.assertEqual([h.rule.id for h in fires], ["r1"])
        # r3 (non-shadowed opener) legitimately pairs as a FUTURE interrupter
        # of r2 — but r2 is shadowed, so it never claims and never generates
        # a pair: the protected direction is (r2 → r3), which must be absent.
        self.assertFalse(any(c == "r2" for c, _ in ev.episode_resets))
        self.assertTrue(rt["r3"]["fired_episode"])           # shadowed r2 no reset

    def test_judgment_rival_never_reset(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_close", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(state_raw()),
                    actions=[{"kind": "cover_close", "group": "eg_all"}]),
            mk_rule(id="r_alarm", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.h3", op="ge", value=70.0)),
                    actions=[{"kind": "fire_event", "event_type": "e"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"}, 1000.0)
        self.assertTrue(rt["r_alarm"]["fired_episode"])
        ev, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "下雨中"},
                              1100.0)
        self.assertEqual(ev.episode_resets, ())             # judgment: no polarity
        self.assertTrue(rt["r_alarm"]["fired_episode"])
        self.assertEqual(rt["r_alarm"]["since"], 1000.0)

    def test_device_polarity_pair_resets(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_off", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(state_raw()),
                    actions=[{"kind": "device_turn_off", "target": "fan.a"}]),
            mk_rule(id="r_on", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.h3", op="ge", value=70.0)),
                    actions=[{"kind": "device_turn_on", "target": "fan.a"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"}, 1000.0)
        self.assertEqual(rt["r_on"]["fired_count"], 1)
        self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "下雨中"}, 1100.0)
        self.assertFalse(rt["r_on"]["fired_episode"])       # r_off fired → released
        self.assertIsNone(rt["r_on"]["since"])
        self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"}, 1200.0)
        self.assertEqual(rt["r_on"]["fired_count"], 2)      # re-asserts

    def test_entity_group_expansion_overlaps_direct_target(self):
        eg = {"eg1": {"id": "eg1", "name": "1",
                      "members": ["cover.a", "cover.b"]}}
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_close", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(state_raw()),
                    actions=[{"kind": "cover_close", "group": "eg1"}]),
            mk_rule(id="r_open", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.h3", op="ge", value=70.0)),
                    actions=[{"kind": "cover_open", "target": "cover.b"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"}, 1000.0,
                  eg=eg)
        self.assertTrue(rt["r_open"]["fired_episode"])
        ev, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "下雨中"},
                              1100.0, eg=eg)
        self.assertEqual([h.rule.id for h in fires], ["r_close"])
        self.assertEqual(ev.episode_resets, (("r_close", "r_open"),))
        self.assertFalse(rt["r_open"]["fired_episode"])     # members ∋ cover.b

    def test_refresh_path_never_resets(self):
        g = self._group()
        rt: dict = {}
        self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"}, 1000.0)
        self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "沒下雨"}, 1200.0)
        self.assertTrue(rt["r_open"]["fired_episode"])
        prev = {rid: row.get("prev") for rid, row in rt.items()}
        since = {rid: row.get("since") for rid, row in rt.items()}
        last = {rid: row.get("last_fired") for rid, row in rt.items()}
        ev = evaluate_group(g, {"sensor.h3": "80", "sensor.rain": "下雨中"}, {},
                            prev=prev, duration_since=since, now=1300.0,
                            last_fired=last, entity_groups=self.EG)
        self.assertEqual(ev.episode_resets, (("r_close", "r_open"),))
        fires = apply_fire_policy(ev, rt, 1300.0, fire=False)  # config refresh
        self.assertEqual(fires, [])
        self.assertTrue(rt["r_open"]["fired_episode"])      # untouched
        self.assertEqual(rt["r_open"]["since"], 1000.0)     # episode anchor kept

    def test_fired_opener_releases_shadowed_latched_closer(self):
        # chain order flipped: the OPEN rule sits earlier — it fires while the
        # closer stays matched (shadowed); the closer's latched episode is
        # released so it re-asserts (closes) once the opener's condition drops.
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_open", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.h3", op="ge", value=70.0)),
                    actions=[{"kind": "cover_open", "group": "eg_z3"}]),
            mk_rule(id="r_close", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(state_raw()),
                    actions=[{"kind": "cover_close", "group": "eg_z3"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.h3": "50", "sensor.rain": "下雨中"}, 1000.0)
        self.assertEqual(rt["r_close"]["fired_count"], 1)   # closer fires+latches
        ev, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "下雨中"},
                              1100.0)
        self.assertEqual([h.rule.id for h in fires], ["r_open"])
        self.assertEqual(ev.episode_resets, (("r_open", "r_close"),))
        self.assertFalse(rt["r_close"]["fired_episode"])    # released while shadowed
        _, fires = self._run(rt, g, {"sensor.h3": "80", "sensor.rain": "下雨中"},
                             1200.0)
        self.assertEqual(fires, [])                         # shadowed: stays quiet
        ev, fires = self._run(rt, g, {"sensor.h3": "50", "sensor.rain": "下雨中"},
                              1300.0)
        self.assertEqual([h.rule.id for h in fires], ["r_close"])  # re-asserts


class TestStateAwareReassertion(unittest.TestCase):
    """v0.13.0 — a latched control rule whose drive target sits in the
    settled WRONG state re-asserts (an ordinary fire bounded by the same
    duration/cooldown/firewall gates), so a manual or legacy intervention
    does not permanently defeat the rule's intent."""

    def _run(self, runtime, group, states, now, eg=None, **evkw):
        prev = {rid: rt.get("prev") for rid, rt in runtime.items()}
        since = {rid: rt.get("since") for rid, rt in runtime.items()}
        last = {rid: rt.get("last_fired") for rid, rt in runtime.items()}
        ev = evaluate_group(group, states, {}, prev=prev, duration_since=since,
                            now=now, last_fired=last, entity_groups=eg, **evkw)
        return ev, apply_fire_policy(ev, runtime, now)

    def _open_rule(self, rid="r_open", kind="cover_open", target="cover.a",
                   cooldown=0, duration=0, group=""):
        action = {"kind": kind}
        if group:
            action["group"] = group
        else:
            action["target"] = target
        return mk_rule(id=rid, cooldown=cooldown, duration_seconds=duration,
                       conditions=grp_raw(
                           cond_raw(sensor="sensor.t", op="gt", value=29.0)),
                       actions=[action])

    def test_latched_rule_reasserts_when_diverged(self):
        g = validate_group({"id": "g", "name": "G",
                            "rules": [self._open_rule()]})
        rt: dict = {}
        _, fires = self._run(rt, g, {"sensor.t": "40", "cover.a": "open"},
                             1000.0)
        self.assertEqual([h.rule.id for h in fires], ["r_open"])  # normal fire
        self.assertTrue(rt["r_open"]["fired_episode"])
        _, fires = self._run(rt, g, {"sensor.t": "40", "cover.a": "open"},
                             1010.0)
        self.assertEqual(fires, [])                               # consistent
        ev, fires = self._run(rt, g, {"sensor.t": "40", "cover.a": "closed"},
                              1020.0)
        self.assertTrue(ev.hits[0].reassert)                      # diverged
        self.assertEqual([h.rule.id for h in fires], ["r_open"])  # re-asserted
        self.assertEqual(rt["r_open"]["fired_count"], 2)
        self.assertEqual(rt["r_open"]["last_fired"], 1020.0)

    def test_no_reassert_while_cover_moving(self):
        g = validate_group({"id": "g", "name": "G",
                            "rules": [self._open_rule()]})
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40", "cover.a": "open"}, 1000.0)
        for state in ("opening", "closing"):
            _, fires = self._run(rt, g, {"sensor.t": "40", "cover.a": state},
                                 1010.0)
            self.assertEqual(fires, [])                           # in transit

    def test_no_reassert_on_no_reading(self):
        g = validate_group({"id": "g", "name": "G",
                            "rules": [self._open_rule()]})
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40", "cover.a": "open"}, 1000.0)
        for states in ({"sensor.t": "40", "cover.a": "unavailable"},
                       {"sensor.t": "40", "cover.a": "unknown"},
                       {"sensor.t": "40", "cover.a": ""},
                       {"sensor.t": "40"}):                       # missing key
            _, fires = self._run(rt, g, states, 1010.0)
            self.assertEqual(fires, [])                           # fail-safe

    def test_reassert_respects_cooldown(self):
        g = validate_group({"id": "g", "name": "G",
                            "rules": [self._open_rule(cooldown=300)]})
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40", "cover.a": "open"}, 1000.0)
        _, fires = self._run(rt, g, {"sensor.t": "40", "cover.a": "closed"},
                             1100.0)
        self.assertEqual(fires, [])                               # within cooldown
        _, fires = self._run(rt, g, {"sensor.t": "40", "cover.a": "closed"},
                             1300.0)
        self.assertEqual([h.rule.id for h in fires], ["r_open"])  # 300 s elapsed

    def test_reassert_disabled_by_option(self):
        g = validate_group({"id": "g", "name": "G",
                            "rules": [self._open_rule()]})
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40", "cover.a": "open"}, 1000.0)
        ev, fires = self._run(rt, g, {"sensor.t": "40", "cover.a": "closed"},
                              1010.0, reassert_enabled=False)
        self.assertFalse(ev.hits[0].reassert)                     # check off
        self.assertEqual(fires, [])                               # v0.12.0 behavior

    def test_shadowed_opener_does_not_reassert(self):
        eg = {"eg1": {"id": "eg1", "name": "1", "members": ["cover.a"]}}
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_close", cooldown=0, duration_seconds=300,
                    conditions=grp_raw(state_raw()),
                    actions=[{"kind": "cover_close", "group": "eg1"}]),
            mk_rule(id="r_open", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.t", op="gt", value=29.0)),
                    actions=[{"kind": "cover_open", "group": "eg1"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40", "sensor.rain": "沒下雨",
                          "cover.a": "open"}, 1000.0, eg=eg)
        self.assertTrue(rt["r_open"]["fired_episode"])
        # rain starts (closer matches + claims, duration pending) and the
        # cover is closed manually → opener diverged but SHADOWED
        _, fires = self._run(rt, g, {"sensor.t": "40", "sensor.rain": "下雨中",
                                     "cover.a": "closed"}, 1010.0, eg=eg)
        self.assertEqual(fires, [])
        self.assertTrue(rt["r_open"]["fired_episode"])            # still latched

    def test_matched_closer_reasserts_on_manual_open(self):
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_close", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(state_raw()),
                    actions=[{"kind": "cover_close", "target": "cover.a"}]),
        ]})
        rt: dict = {}
        _, fires = self._run(rt, g, {"sensor.rain": "下雨中",
                                     "cover.a": "closed"}, 1000.0)
        self.assertEqual([h.rule.id for h in fires], ["r_close"])
        # cover manually opened while the rain keeps demanding closed
        ev, fires = self._run(rt, g, {"sensor.rain": "下雨中",
                                      "cover.a": "open"}, 1010.0)
        self.assertTrue(ev.hits[0].reassert)
        self.assertEqual([h.rule.id for h in fires], ["r_close"])  # closes again
        self.assertEqual(rt["r_close"]["fired_count"], 2)

    def test_group_action_any_member_diverged(self):
        eg = {"eg1": {"id": "eg1", "name": "1",
                      "members": ["cover.a", "cover.b"]}}
        g = validate_group({"id": "g", "name": "G",
                            "rules": [self._open_rule(group="eg1")]})
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40", "cover.a": "open",
                          "cover.b": "open"}, 1000.0, eg=eg)
        _, fires = self._run(rt, g, {"sensor.t": "40", "cover.a": "open",
                                     "cover.b": "closed"}, 1010.0, eg=eg)
        self.assertEqual([h.rule.id for h in fires], ["r_open"])  # any member
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40", "cover.a": "open",
                          "cover.b": "open"}, 1000.0, eg=eg)
        _, fires = self._run(rt, g, {"sensor.t": "40", "cover.a": "open",
                                     "cover.b": "open"}, 1010.0, eg=eg)
        self.assertEqual(fires, [])                               # consistent

    def test_device_kind_divergence(self):
        g = validate_group({"id": "g", "name": "G",
                            "rules": [self._open_rule(kind="device_turn_on",
                                                      target="fan.a")]})
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40", "fan.a": "on"}, 1000.0)
        _, fires = self._run(rt, g, {"sensor.t": "40", "fan.a": "on"}, 1010.0)
        self.assertEqual(fires, [])
        _, fires = self._run(rt, g, {"sensor.t": "40", "fan.a": "off"}, 1020.0)
        self.assertEqual([h.rule.id for h in fires], ["r_open"])

    def test_neutral_kinds_never_reassert(self):
        cases = [
            ({"kind": "cover_stop", "target": "cover.a"}, "cover.a", "closed"),
            ({"kind": "cover_set_position", "target": "cover.a",
              "data": {"position": 50}}, "cover.a", "closed"),
            ({"kind": "device_toggle", "target": "fan.a"}, "fan.a", "off"),
            ({"kind": "shared_demand_on", "target": "pump.a"}, "pump.a", "off"),
        ]
        for action, ent, state in cases:
            g = validate_group({"id": "g", "name": "G", "rules": [
                mk_rule(id="r_x", cooldown=0, duration_seconds=0,
                        conditions=grp_raw(
                            cond_raw(sensor="sensor.t", op="gt", value=29.0)),
                        actions=[action]),
            ]})
            rt: dict = {}
            self._run(rt, g, {"sensor.t": "40", ent: state}, 1000.0)
            self.assertTrue(rt["r_x"]["fired_episode"])
            _, fires = self._run(rt, g, {"sensor.t": "40", ent: state}, 1010.0)
            self.assertEqual(fires, [], action["kind"])
        # judgment-lane rule: no actuation target at all
        g = validate_group({"id": "g", "name": "G", "rules": [
            mk_rule(id="r_j", cooldown=0, duration_seconds=0,
                    conditions=grp_raw(
                        cond_raw(sensor="sensor.t", op="gt", value=29.0)),
                    actions=[{"kind": "fire_event", "event_type": "e"}]),
        ]})
        rt: dict = {}
        self._run(rt, g, {"sensor.t": "40"}, 1000.0)
        ev, fires = self._run(rt, g, {"sensor.t": "40"}, 1010.0)
        self.assertFalse(ev.hits[0].reassert)
        self.assertEqual(fires, [])

    def test_unfired_diverged_rule_fires_normally(self):
        g = validate_group({"id": "g", "name": "G",
                            "rules": [self._open_rule()]})
        rt: dict = {}
        _, fires = self._run(rt, g, {"sensor.t": "40", "cover.a": "closed"},
                             1000.0)
        self.assertEqual([h.rule.id for h in fires], ["r_open"])  # first fire
        self.assertEqual(rt["r_open"]["fired_count"], 1)

    def test_targets_diverged_unit(self):
        rule = self._open_rule(group="eg1")
        eg = {"eg1": {"id": "eg1", "name": "1",
                      "members": ["cover.a", "cover.b"]}}
        self.assertTrue(targets_diverged(rule, {"cover.a": "open",
                                                "cover.b": "closed"}, eg))
        self.assertFalse(targets_diverged(rule, {"cover.a": "open",
                                                 "cover.b": "open"}, eg))
        self.assertFalse(targets_diverged(rule, {}, None))        # dangling


if __name__ == "__main__":
    unittest.main()
