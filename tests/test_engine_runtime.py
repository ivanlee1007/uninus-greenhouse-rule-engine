"""Engine runtime pure helpers (Stage 3a) — orchestration semantics, no HA.

These pin the entry-level pass that the HA-coupled ``RuleRuntime`` shell
drives on every sensor change / timer tick: group evaluation -> fire policy
-> record shaping -> threshold resolution -> M8 import selection and
installation. Everything here is pure; the HA shell stays thin by design.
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

import engine_runtime
from engine import RuleHit, build_sensor_index, new_runtime_entry
from engine_runtime import (
    affected_groups, build_record, build_threshold_index, evaluate_entry,
    group_from_state, install_m8_import, prune_runtime, reset_group_history,
    resolve_threshold_values, runtime_views, select_m8_imports,
    serialize_hit, structural_faults, suppressed_hits,
)
from engine_store import EngineFile, GroupState
from m8_import import normalize_m8
from rules import ThresholdItem, validate_group, validate_rule


# ---- raw-dict helpers (same style as test_engine.py) ----

def cond_raw(sensor="sensor.x", op="gt", value=10.0, threshold_id="", entity=""):
    target = {}
    if threshold_id:
        target["threshold_id"] = threshold_id
    elif entity:
        target["entity"] = entity
    else:
        target["value"] = value
    return {"kind": "compare", "sensor": sensor, "op": op, "target": target}


def grp_raw(*children, logic="all"):
    return {"logic": logic, "children": list(children)}


JUDGMENT_ACTIONS = [{"kind": "fire_event", "event_type": "e"}]
CONTROL_ACTIONS = [{"kind": "cover_close", "target": "cover.north"}]


def mk_rule(conditions=None, actions=None, **kw):
    raw = {"name": "R",
           "actions": actions if actions is not None else JUDGMENT_ACTIONS}
    raw["conditions"] = (conditions if conditions is not None
                         else grp_raw(cond_raw()))
    raw.update(kw)
    return validate_rule(raw)


def mk_group(rules, gid="g1", name="G", **kw):
    return validate_group({"id": gid, "name": name, "rules": rules, **kw})


M8_RULES = [
    {
        "id": "abc123",
        "name": "強風關閉",
        "enabled": True,
        "logic": "all",
        "cooldown": 180,
        "conditions": [
            {"sensor": "sensor.wind", "op": "gt", "value": 10},
        ],
        "actions": [{"kind": "cover_close", "target": "cover.north"}],
    },
]
M8_THRESHOLDS = [
    {"id": "th_custom", "name": "自訂門檻", "value": 5.0, "unit": "m/s",
     "min": 0.0, "max": 50.0, "step": 0.5},
]


class TestRuntimeViews(unittest.TestCase):
    def test_views_from_rows(self):
        runtime = {
            "r1": {"last_fired": 900.0, "fired_count": 2, "prev": True,
                   "since": 950.0, "fired_episode": True},
        }
        prev, since, last = runtime_views(runtime)
        self.assertEqual(prev, {"r1": True})
        self.assertEqual(since, {"r1": 950.0})
        self.assertEqual(last, {"r1": 900.0})

    def test_empty_runtime(self):
        self.assertEqual(runtime_views({}), ({}, {}, {}))


class TestGroupFromState(unittest.TestCase):
    def test_conversion_carries_identity_and_rules(self):
        rule = mk_rule()
        gs = GroupState(group_id="g9", name="N", enabled=False,
                        auto_master=False, rules=[rule])
        group = group_from_state(gs)
        self.assertEqual(group.id, "g9")
        self.assertEqual(group.name, "N")
        self.assertFalse(group.enabled)
        self.assertFalse(group.auto_master)
        self.assertEqual(group.rules, [rule])


class TestEvaluateEntry(unittest.TestCase):
    def test_judgment_hit_fires_once_per_episode(self):
        group = mk_group([mk_rule(cooldown=0)], gid="g1")
        runtime: dict = {}
        passes = evaluate_entry([group], {"sensor.x": "40"}, {}, runtime, 1000.0)
        self.assertEqual(len(passes), 1)
        g, ev, fires = passes[0]
        self.assertIs(g, group)
        self.assertEqual([h.rule.id for h in fires], [ev.hits[0].rule.id])
        self.assertEqual(runtime[ev.hits[0].rule.id]["fired_count"], 1)
        # second pass, same episode: no re-fire
        _, _, fires2 = evaluate_entry([group], {"sensor.x": "40"}, {},
                                      runtime, 1010.0)[0]
        self.assertEqual(fires2, [])

    def test_control_shadow_second_rule_never_fires(self):
        r1 = mk_rule(conditions=grp_raw(cond_raw(sensor="sensor.a", value=10.0)),
                     actions=CONTROL_ACTIONS, id="r1")
        r2 = mk_rule(conditions=grp_raw(cond_raw(sensor="sensor.a", value=5.0)),
                     actions=CONTROL_ACTIONS, id="r2")
        group = mk_group([r1, r2])
        runtime: dict = {}
        _, ev, fires = evaluate_entry([group], {"sensor.a": "40"}, {},
                                      runtime, 1000.0)[0]
        self.assertEqual([h.rule.id for h in fires], ["r1"])
        shadowed = [h for h in ev.hits if h.shadowed]
        self.assertEqual([h.rule.id for h in shadowed], ["r2"])

    def test_cooldown_blocks_refire_after_rearm(self):
        group = mk_group([mk_rule(cooldown=100)])
        runtime: dict = {}
        rule_id = group.rules[0].id
        _, _, fires = evaluate_entry([group], {"sensor.x": "40"}, {},
                                     runtime, 1000.0)[0]
        self.assertEqual(len(fires), 1)
        # episode ends -> re-arm
        _, _, fires = evaluate_entry([group], {"sensor.x": "0"}, {},
                                     runtime, 1010.0)[0]
        self.assertEqual(fires, [])
        # match again within cooldown -> hit exists but cooldown_ok False
        _, ev, fires = evaluate_entry([group], {"sensor.x": "40"}, {},
                                      runtime, 1020.0)[0]
        self.assertEqual(fires, [])
        self.assertTrue(ev.hits)
        self.assertFalse(ev.hits[0].cooldown_ok)
        self.assertEqual(runtime[rule_id]["fired_count"], 1)

    def test_actuation_off_still_fires_audit(self):
        group = mk_group([mk_rule(actions=CONTROL_ACTIONS, cooldown=0)])
        runtime: dict = {}
        _, ev, fires = evaluate_entry([group], {"sensor.x": "40"}, {},
                                      runtime, 1000.0,
                                      actuation_enabled=False)[0]
        # M8 parity: bus-event/record audit is not gated by D5; only the
        # actionable flag (drive permission) is.
        self.assertFalse(ev.hits[0].actionable)
        self.assertEqual(len(fires), 1)

    def test_disabled_group_skipped(self):
        group = mk_group([mk_rule(cooldown=0)], enabled=False)
        runtime: dict = {}
        passes = evaluate_entry([group], {"sensor.x": "40"}, {}, runtime, 1000.0)
        self.assertEqual(passes, [])
        self.assertEqual(runtime, {})

    def test_level_only_pass_syncs_bookkeeping_without_firing(self):
        # Config-load / rule-save refreshes update sensor views AND edge
        # history (prev/since) but must NEVER fire or touch counters
        # (M8: config changes never surprise-fire).
        group = mk_group([mk_rule(cooldown=0)])
        runtime: dict = {}
        passes = evaluate_entry([group], {"sensor.x": "40"}, {}, runtime,
                                1000.0, apply_fire=False)
        g, ev, fires = passes[0]
        self.assertEqual(fires, [])
        self.assertTrue(ev.levels[group.rules[0].id])
        rule_id = group.rules[0].id
        self.assertIn(rule_id, runtime)          # row synced ...
        self.assertTrue(runtime[rule_id]["prev"])
        self.assertEqual(runtime[rule_id]["since"], 1000.0)
        self.assertEqual(runtime[rule_id]["fired_count"], 0)   # ... but no
        self.assertIsNone(runtime[rule_id]["last_fired"])      # fire fields
        self.assertFalse(runtime[rule_id]["fired_episode"])

    def test_levels_exposed_for_sensor_view(self):
        on = mk_rule(conditions=grp_raw(cond_raw(sensor="sensor.a", value=10.0)))
        off = mk_rule(conditions=grp_raw(cond_raw(sensor="sensor.a", value=99.0)))
        group = mk_group([on, off], gid="g1")
        _, ev, _ = evaluate_entry([group], {"sensor.a": "40"}, {}, {}, 1000.0)[0]
        rule_ids = [r.id for r in group.rules]
        self.assertEqual(ev.levels[rule_ids[0]], True)
        self.assertEqual(ev.levels[rule_ids[1]], False)


class TestPruneAndReset(unittest.TestCase):
    def test_prune_removes_dead_rows(self):
        runtime = {"r1": new_runtime_entry(), "r2": new_runtime_entry()}
        removed = prune_runtime(runtime, {"r1"})
        self.assertEqual(removed, 1)
        self.assertEqual(list(runtime), ["r1"])

    def test_reset_clears_episode_keeps_counters(self):
        from engine import new_runtime_entry
        runtime = {
            "r1": {"last_fired": 900.0, "fired_count": 3, "prev": True,
                   "since": 950.0, "fired_episode": True},
            "gone": {"last_fired": None, "fired_count": 0, "prev": None,
                     "since": None, "fired_episode": False},
        }
        rule = mk_rule(id="r1")
        other = mk_rule(id="r9")
        reset_group_history(runtime, mk_group([rule, other]))

        self.assertIsNone(runtime["r1"]["prev"])
        self.assertIsNone(runtime["r1"]["since"])
        self.assertFalse(runtime["r1"]["fired_episode"])
        # audit counters survive a toggle
        self.assertEqual(runtime["r1"]["fired_count"], 3)
        self.assertEqual(runtime["r1"]["last_fired"], 900.0)
        # rows absent from the group are untouched
        self.assertIn("gone", runtime)


class TestBuildRecord(unittest.TestCase):
    def test_record_shape(self):
        rule = validate_rule({"name": "強風", "conditions": grp_raw(cond_raw()),
                              "actions": CONTROL_ACTIONS})
        group = validate_group({"id": "g1", "name": "捲揚", "rules": [rule]})
        hit = RuleHit(rule=rule, lane="control", matched=True, edge=True,
                      qualified=True, cooldown_ok=True, actionable=False,
                      shadowed=False,
                      snapshots=({"kind": "compare", "sensor": "sensor.x",
                                  "current": 40.0, "matched": True},))
        record = build_record(group, hit, 1000.0, {"fired_count": 3})
        self.assertEqual(record["ts"], 1000.0)
        self.assertEqual(record["group_id"], "g1")
        self.assertEqual(record["group"], "捲揚")
        self.assertEqual(record["rule_id"], rule.id)
        self.assertEqual(record["rule"], "強風")
        self.assertEqual(record["lane"], "control")
        self.assertTrue(record["edge"])
        self.assertEqual(len(record["conditions"]), 1)
        self.assertEqual(record["actions"], [
            {"kind": "cover_close", "target": "cover.north",
             "status": "record-only"},
        ])
        self.assertEqual(record["fired_count"], 3)
        self.assertFalse(record["cooldown_skipped"])

    def test_judgment_record_actions(self):
        rule = validate_rule({"name": "告警", "conditions": grp_raw(cond_raw()),
                              "actions": JUDGMENT_ACTIONS})
        group = validate_group({"id": "g2", "name": "告警組", "rules": [rule]})
        hit = RuleHit(rule=rule, lane="judgment", matched=True, edge=False,
                      qualified=True, cooldown_ok=True, actionable=True,
                      shadowed=False, snapshots=())
        record = build_record(group, hit, 5.0, {"fired_count": 1})
        self.assertEqual(record["actions"], [
            {"kind": "fire_event", "target": "", "status": "record-only"},
        ])

    def test_suppressed_record_has_no_actions(self):
        # Plan §稽核: cooldown-suppressed hits are recorded too (M8 parity),
        # with an empty action list — nothing was attempted.
        rule = validate_rule({"name": "強風", "conditions": grp_raw(cond_raw()),
                              "actions": CONTROL_ACTIONS})
        group = validate_group({"id": "g1", "name": "捲揚", "rules": [rule]})
        hit = RuleHit(rule=rule, lane="control", matched=True, edge=False,
                      qualified=True, cooldown_ok=False, actionable=False,
                      shadowed=False, snapshots=())
        record = build_record(group, hit, 7.0, {"fired_count": 2},
                              cooldown_skipped=True)
        self.assertTrue(record["cooldown_skipped"])
        self.assertEqual(record["actions"], [])
        self.assertEqual(record["fired_count"], 2)


class TestResolveThresholdValues(unittest.TestCase):
    def _thresholds(self):
        return [
            ThresholdItem(id="t1", name="Stored", value=25.0),
            ThresholdItem(id="t2", name="Adopted", value=99.0,
                          entity_id="number.adopted"),
        ]

    def test_stored_and_entity_values(self):
        values = resolve_threshold_values(
            self._thresholds(), {"number.adopted": "23.5"})
        self.assertEqual(values["t1"], 25.0)
        self.assertEqual(values["t2"], 23.5)

    def test_no_reading_states_resolve_to_none(self):
        for raw in ("unavailable", "unknown", "", None, "on"):
            values = resolve_threshold_values(
                self._thresholds(), {"number.adopted": raw})
            self.assertIsNone(values["t2"], f"state {raw!r} must not resolve")

    def test_missing_entity_resolves_to_none(self):
        values = resolve_threshold_values(self._thresholds(), {})
        self.assertIsNone(values["t2"])

    def test_non_numeric_state_resolves_to_none(self):
        values = resolve_threshold_values(
            self._thresholds(), {"number.adopted": "abc"})
        self.assertIsNone(values["t2"])


class TestSuppressedHits(unittest.TestCase):
    """suppressed_hits — cooldown-blocked hits for the audit ring (M8 §稽核).

    A suppression is a hit that matched + qualified (duration gate passed) +
    was not shadowed, but the cooldown gate blocked it. Shadowed hits (the
    control firewall already produced a winner) and duration-pending hits
    (still waiting, not blocked) are never suppressions.

    M8's noise filter — log a suppression only when a side effect would
    actually have been attempted — generalized for the dual-lane model:
    judgment-lane rules with actions always qualify (their events/services
    never wait on the actuation switch); control-lane rules qualify only
    when D5 (actuation_enabled) and the group's auto_master are on.
    """

    def _pass(self, group, states, runtime, now):
        _, ev, _ = evaluate_entry([group], states, {}, runtime, now)[0]
        return ev

    def test_cooldown_blocked_hit_is_a_suppression(self):
        group = mk_group([mk_rule(cooldown=100)], gid="g1")
        runtime: dict = {}
        rid = group.rules[0].id
        # fire at t=0 ...
        self._pass(group, {"sensor.x": "40"}, runtime, 1000.0)
        # ... episode ends ...
        self._pass(group, {"sensor.x": "0"}, runtime, 1010.0)
        # ... match again within cooldown → hit, cooldown-blocked
        ev = self._pass(group, {"sensor.x": "40"}, runtime, 1020.0)
        sup = suppressed_hits(ev)
        self.assertEqual([h.rule.id for h in sup], [rid])
        self.assertFalse(sup[0].cooldown_ok)

    def test_shadowed_and_unqualified_are_not_suppressions(self):
        # first control rule cooldown-blocked → suppression candidate;
        # the second control rule is shadowed by the firewall → never one
        r1 = mk_rule(conditions=grp_raw(cond_raw(sensor="sensor.a", value=10.0)),
                     actions=CONTROL_ACTIONS, cooldown=100, id="r1")
        r2 = mk_rule(conditions=grp_raw(cond_raw(sensor="sensor.a", value=5.0)),
                     actions=CONTROL_ACTIONS, cooldown=0, id="r2")
        group = mk_group([r1, r2])
        runtime: dict = {}
        self._pass(group, {"sensor.a": "40"}, runtime, 1000.0)
        self._pass(group, {"sensor.a": "0"}, runtime, 1010.0)
        ev = self._pass(group, {"sensor.a": "40"}, runtime, 1020.0)
        self.assertEqual([h.rule.id for h in suppressed_hits(ev)], ["r1"])
        # duration-pending hit (not qualified) is not a suppression
        g2 = mk_group([mk_rule(cooldown=0, duration_seconds=60)], gid="g2")
        rt2: dict = {}
        self._pass(g2, {"sensor.x": "40"}, rt2, 1000.0)
        ev2 = self._pass(g2, {"sensor.x": "40"}, rt2, 1010.0)
        self.assertEqual(suppressed_hits(ev2), [])

    def test_m8_noise_filter_is_lane_aware(self):
        # judgment rule with actions: logged regardless of D5 (the alarm
        # side never waits on the actuation switch)
        jgroup = mk_group([mk_rule(cooldown=100)], gid="gj")  # fire_event
        jrt: dict = {}
        self._pass(jgroup, {"sensor.x": "40"}, jrt, 1000.0)
        self._pass(jgroup, {"sensor.x": "0"}, jrt, 1010.0)
        jev = self._pass(jgroup, {"sensor.x": "40"}, jrt, 1020.0)
        self.assertEqual(len(suppressed_hits(jev, actuation_enabled=False)), 1)

        # control rule: D5 off → nothing would have been attempted → not
        # logged; D5 on + auto_master on → logged
        cgroup = mk_group([mk_rule(cooldown=100, actions=CONTROL_ACTIONS)],
                          gid="gc")
        crt: dict = {}
        self._pass(cgroup, {"sensor.x": "40"}, crt, 1000.0)
        self._pass(cgroup, {"sensor.x": "0"}, crt, 1010.0)
        cev = self._pass(cgroup, {"sensor.x": "40"}, crt, 1020.0)
        self.assertEqual(suppressed_hits(cev, actuation_enabled=False), [])
        self.assertEqual(len(suppressed_hits(cev, actuation_enabled=True)), 1)

        # D5 on but the group is manual → not logged
        manual = mk_group([mk_rule(cooldown=100, actions=CONTROL_ACTIONS)],
                          gid="gm", auto_master=False)
        mrt: dict = {}
        self._pass(manual, {"sensor.x": "40"}, mrt, 1000.0)
        self._pass(manual, {"sensor.x": "0"}, mrt, 1010.0)
        mev = self._pass(manual, {"sensor.x": "40"}, mrt, 1020.0)
        self.assertEqual(
            suppressed_hits(mev, actuation_enabled=True, auto_master=False),
            [])

        # rules without actions never suppress-log (nothing to report)
        nogroup = mk_group([mk_rule(cooldown=100, actions=[])], gid="gn")
        nrt: dict = {}
        self._pass(nogroup, {"sensor.x": "40"}, nrt, 1000.0)
        self._pass(nogroup, {"sensor.x": "0"}, nrt, 1010.0)
        nev = self._pass(nogroup, {"sensor.x": "40"}, nrt, 1020.0)
        self.assertEqual(suppressed_hits(nev), [])


class TestBuildThresholdIndex(unittest.TestCase):
    def _threshold_rule(self, threshold_id, sensor="sensor.x"):
        raw = {"name": "R", "actions": JUDGMENT_ACTIONS,
               "conditions": grp_raw({"kind": "compare", "sensor": sensor,
                                      "op": "gt",
                                      "target": {"threshold_id": threshold_id}})}
        return validate_rule(raw)

    def test_index_maps_threshold_to_groups(self):
        g1 = mk_group([self._threshold_rule("t1", "sensor.a")], gid="g1")
        g2 = mk_group([self._threshold_rule("t1", "sensor.b"),
                       self._threshold_rule("t2", "sensor.c")], gid="g2")
        index = build_threshold_index([g1, g2])
        self.assertEqual(sorted(index["t1"]), ["g1", "g2"])
        self.assertEqual(index["t2"], ["g2"])

    def test_nested_groups_are_walked(self):
        leaf = {"kind": "compare", "sensor": "sensor.a", "op": "gt",
                "target": {"threshold_id": "t9"}}
        nested = {"logic": "any", "children": [leaf]}
        g = mk_group([mk_rule(conditions=nested)], gid="g1")
        self.assertEqual(build_threshold_index([g])["t9"], ["g1"])

    def test_literal_and_entity_targets_yield_no_entries(self):
        g = mk_group([mk_rule()], gid="g1")  # literal target
        self.assertEqual(build_threshold_index([g]), {})


class TestAffectedGroups(unittest.TestCase):
    """affected_groups — requirement 4 dispatch: a state change only
    re-evaluates the groups whose inputs actually moved."""

    def _setup(self):
        g1 = mk_group([mk_rule(conditions=grp_raw(cond_raw(sensor="sensor.a"))),
                       mk_rule(conditions=grp_raw({"kind": "compare", "sensor": "sensor.b",
                                                   "op": "gt",
                                                   "target": {"threshold_id": "t1"}}))],
                      gid="g1")
        g2 = mk_group([mk_rule(conditions=grp_raw(cond_raw(sensor="sensor.c")))],
                      gid="g2")
        sensor_index = build_sensor_index([g1, g2])
        threshold_index = build_threshold_index([g1, g2])
        thresholds = [ThresholdItem(id="t1", name="T", value=1.0,
                                    entity_id="number.t1")]
        return sensor_index, threshold_index, thresholds

    def test_sensor_change_dispatches_owning_groups(self):
        si, ti, th = self._setup()
        self.assertEqual(affected_groups(si, ti, th, "sensor.a"), {"g1"})
        self.assertEqual(affected_groups(si, ti, th, "sensor.c"), {"g2"})
        self.assertEqual(affected_groups(si, ti, th, "sensor.unknown"), set())

    def test_adopted_threshold_entity_dispatch(self):
        si, ti, th = self._setup()
        # number.t1 changed → the group referencing t1 re-evaluates
        self.assertEqual(affected_groups(si, ti, th, "number.t1"), {"g1"})

    def test_internal_threshold_has_no_entity_dispatch(self):
        si, ti, _ = self._setup()
        thresholds = [ThresholdItem(id="t1", name="T", value=1.0)]
        self.assertEqual(affected_groups(si, ti, thresholds, "number.t1"), set())


class TestSerializeHit(unittest.TestCase):
    """serialize_hit — the dry-run / WS response shape for one hit."""

    def _hit(self, **kw):
        from engine import RuleHit
        rule = mk_rule(actions=CONTROL_ACTIONS)
        defaults = dict(rule=rule, lane="control", matched=True, edge=False,
                        qualified=True, cooldown_ok=True, actionable=True,
                        shadowed=False,
                        snapshots=({"sensor": "sensor.x", "current": 40.0,
                                    "matched": True},))
        defaults.update(kw)
        return RuleHit(**defaults)

    def test_shape_and_would_execute(self):
        from engine_runtime import serialize_hit
        hit = self._hit()
        data = serialize_hit(hit, actuation_enabled=True, auto_master=True)
        self.assertEqual(data["rule_id"], hit.rule.id)
        self.assertEqual(data["lane"], "control")
        self.assertTrue(data["actionable"])
        self.assertTrue(data["would_execute"])
        self.assertEqual(data["actions"][0]["kind"], "cover_close")
        self.assertEqual(data["conditions"][0]["sensor"], "sensor.x")

    def test_control_lane_blocked_when_d5_off(self):
        from engine_runtime import serialize_hit
        hit = self._hit(lane="control", actionable=False)
        data = serialize_hit(hit, actuation_enabled=False, auto_master=True)
        self.assertFalse(data["would_execute"])
        # judgment lane never waits on D5
        jhit = self._hit(lane="judgment", actionable=True)
        jdata = serialize_hit(jhit, actuation_enabled=False, auto_master=False)
        self.assertTrue(jdata["would_execute"])

    def test_shadowed_hit_never_would_execute(self):
        from engine_runtime import serialize_hit
        hit = self._hit(lane="control", actionable=False, shadowed=True)
        data = serialize_hit(hit, actuation_enabled=True, auto_master=True)
        self.assertFalse(data["would_execute"])
        self.assertTrue(data["shadowed"])


class TestStructuralFaults(unittest.TestCase):
    """structural_faults — dangling references for the fault binary_sensor.

    A fault is a reference that would silently never match: a condition
    sensor that does not exist, an entity target that does not exist, a
    threshold reference with no such threshold, or an adopted threshold
    whose backing entity is gone. Deterministic (deduplicated, sorted).
    """

    def test_clean_group_has_no_faults(self):
        rule = mk_rule(conditions=grp_raw(
            cond_raw(sensor="sensor.x", threshold_id="t1")))
        group = mk_group([rule])
        thresholds = [ThresholdItem(id="t1", name="T", value=1.0)]
        self.assertEqual(
            structural_faults(group, thresholds, {"sensor.x"}), [])

    def test_missing_sensor_entity_and_threshold(self):
        r1 = mk_rule(conditions=grp_raw(
            cond_raw(sensor="sensor.gone", threshold_id="t1")))
        r2 = mk_rule(conditions=grp_raw(
            cond_raw(sensor="sensor.ok", entity="number.gone")))
        group = mk_group([r1, r2])
        faults = structural_faults(group, [], {"sensor.ok"})
        self.assertIn("sensor sensor.gone not found", faults)
        self.assertIn("threshold t1 missing", faults)
        self.assertIn("entity number.gone not found", faults)

    def test_adopted_threshold_missing_entity(self):
        rule = mk_rule(conditions=grp_raw(
            cond_raw(sensor="sensor.x", threshold_id="t2")))
        group = mk_group([rule])
        thresholds = [ThresholdItem(id="t2", name="T", value=1.0,
                                    entity_id="number.adopted")]
        self.assertEqual(
            structural_faults(group, thresholds, {"sensor.x"}),
            ["threshold t2 entity number.adopted missing"])

    def test_nested_conditions_are_walked(self):
        leaf = cond_raw(sensor="sensor.deep", op="lt", value=1.0)
        nested = {"logic": "any", "children": [grp_raw(leaf)]}
        group = mk_group([mk_rule(conditions=nested)])
        faults = structural_faults(group, [], set())
        self.assertEqual(faults, ["sensor sensor.deep not found"])


class TestSelectM8Imports(unittest.TestCase):
    def _candidates(self):
        return [
            {"entry_id": "e1", "title": "A", "rule_count": 3},
            {"entry_id": "e2", "title": "B", "rule_count": 0},
            {"entry_id": "e3", "title": "C", "rule_count": 2},
            {"entry_id": "e4", "title": "D", "rule_count": 1},
        ]

    def test_filters_imported_dismissed_and_empty(self):
        m8 = {"imported": {"e3": {"group_id": "g", "imported_at": 1.0}},
              "dismissed": ["e4"]}
        selected = select_m8_imports(self._candidates(), m8)
        self.assertEqual([c["entry_id"] for c in selected], ["e1"])

    def test_empty_section_imports_all_with_rules(self):
        selected = select_m8_imports(self._candidates(), {})
        self.assertEqual([c["entry_id"] for c in selected], ["e1", "e3", "e4"])


class TestInstallM8Import(unittest.TestCase):
    def _result(self):
        return normalize_m8(M8_RULES, M8_THRESHOLDS, group_name="捲揚因果 M8")

    def test_new_import_creates_group_marks_imported(self):
        engine_file = EngineFile()
        result = self._result()
        gs = install_m8_import(engine_file, "rc1", result, now=1234.5)
        self.assertEqual(len(engine_file.groups), 1)
        self.assertIn(gs.group_id, engine_file.groups)
        self.assertEqual(gs.name, "捲揚因果 M8")
        self.assertEqual([r.id for r in gs.rules], ["abc123"])
        self.assertEqual(len(engine_file.thresholds), 1)
        self.assertTrue(engine_file.thresholds[0].exported)
        self.assertEqual(
            engine_file.m8["imported"]["rc1"],
            {"group_id": gs.group_id, "imported_at": 1234.5},
        )

    def test_reimport_updates_existing_group_in_place(self):
        engine_file = EngineFile()
        result = self._result()
        first = install_m8_import(engine_file, "rc1", result, now=1.0)
        second_result = normalize_m8(
            M8_RULES + [dict(M8_RULES[0], id="xyz789", name="第二條")],
            M8_THRESHOLDS, group_name="捲揚因果 M8")
        second = install_m8_import(engine_file, "rc1", second_result, now=2.0)
        self.assertEqual(second.group_id, first.group_id)
        self.assertEqual(len(engine_file.groups), 1)
        self.assertEqual(
            sorted(r.id for r in engine_file.groups[first.group_id].rules),
            ["abc123", "xyz789"],
        )

    def test_threshold_merge_by_id(self):
        engine_file = EngineFile()
        engine_file.thresholds.append(
            ThresholdItem(id="th_custom", name="舊", value=1.0))
        result = self._result()
        install_m8_import(engine_file, "rc1", result, now=3.0)
        self.assertEqual(len(engine_file.thresholds), 1)
        self.assertEqual(engine_file.thresholds[0].value, 5.0)
        self.assertEqual(engine_file.thresholds[0].name, "自訂門檻")

    def test_install_clears_dismissed(self):
        engine_file = EngineFile()
        engine_file.m8["dismissed"] = ["rc1"]
        install_m8_import(engine_file, "rc1", self._result(), now=4.0)
        self.assertEqual(engine_file.m8["dismissed"], [])


if __name__ == "__main__":
    unittest.main()