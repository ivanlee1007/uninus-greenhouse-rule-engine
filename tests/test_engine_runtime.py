"""Engine runtime pure helpers (Stage 3a) — orchestration semantics, no HA.

These pin the entry-level pass that the HA-coupled ``RuleRuntime`` shell
drives on every sensor change / timer tick: group evaluation -> fire policy
-> record shaping -> threshold resolution. Everything here is pure; the HA
shell stays thin by design.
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
    group_from_state, prune_runtime, reset_group_history,
    resolve_threshold_values, runtime_views,
    serialize_hit, structural_faults, suppressed_hits,
)
from engine_store import GroupState, append_record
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

    def test_reassert_entry_option_passthrough(self):
        # CONTROL_ACTIONS = cover_close → cover.north; the state map carries it
        rule = mk_rule(conditions=grp_raw(cond_raw(sensor="sensor.x", value=10.0)),
                       actions=CONTROL_ACTIONS, cooldown=0, id="r1")
        group = mk_group([rule])
        runtime: dict = {}
        evaluate_entry([group], {"sensor.x": "40", "cover.north": "closed"},
                       {}, runtime, 1000.0)
        self.assertEqual(runtime["r1"]["fired_count"], 1)
        # target settled in the WRONG state (manually opened): the default ON
        # re-asserts the latched rule
        _, _, fires = evaluate_entry(
            [group], {"sensor.x": "40", "cover.north": "open"},
            {}, runtime, 1010.0)[0]
        self.assertEqual([h.rule.id for h in fires], ["r1"])
        # option OFF: the same divergence stays silent (v0.12.0 behavior)
        runtime2: dict = {}
        evaluate_entry([group], {"sensor.x": "40", "cover.north": "closed"},
                       {}, runtime2, 1000.0)
        _, _, fires = evaluate_entry(
            [group], {"sensor.x": "40", "cover.north": "open"},
            {}, runtime2, 1010.0, reassert_enabled=False)[0]
        self.assertEqual(fires, [])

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

    def test_judgment_hit_stays_actionable_with_d5_off(self):
        # v0.7.1 dispatch gate: judgment-lane hits (no actuation kinds)
        # keep actionable=True with D5 off — their service/event actions
        # must still dispatch (MANUAL §2.2: 研判類動作不受 D5 閘控).
        group = mk_group([mk_rule(actions=JUDGMENT_ACTIONS, cooldown=0)])
        runtime: dict = {}
        _, ev, fires = evaluate_entry([group], {"sensor.x": "40"}, {},
                                      runtime, 1000.0,
                                      actuation_enabled=False)[0]
        self.assertEqual(len(fires), 1)
        self.assertEqual(fires[0].lane, "judgment")
        self.assertTrue(fires[0].actionable)

    def test_control_hit_not_actionable_when_group_manual(self):
        # v0.7.1 dispatch gate: group auto_master off (manual pause) →
        # the control hit still audits (fires) but loses drive permission.
        group = mk_group([mk_rule(actions=CONTROL_ACTIONS, cooldown=0)],
                         auto_master=False)
        runtime: dict = {}
        _, ev, fires = evaluate_entry([group], {"sensor.x": "40"}, {},
                                      runtime, 1000.0)[0]
        self.assertEqual(len(fires), 1)
        self.assertFalse(fires[0].actionable)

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

    def test_entity_groups_forwarded_for_per_target_firewall(self):
        # v0.7.0: evaluate_entry forwards the storage entity-group map so
        # group actions expand to members — disjoint members both fire,
        # a shared member shadows the later rule.
        r1 = mk_rule(id="r1", cooldown=0,
                     actions=[{"kind": "cover_close", "group": "eg1"}])
        r2 = mk_rule(id="r2", cooldown=0,
                     actions=[{"kind": "cover_close", "group": "eg2"}])
        group = mk_group([r1, r2])
        eg = {"eg1": {"id": "eg1", "name": "1", "members": ["cover.a"]},
              "eg2": {"id": "eg2", "name": "2", "members": ["cover.b"]}}
        runtime: dict = {}
        _, ev, fires = evaluate_entry([group], {"sensor.x": "40"}, {},
                                      runtime, 1000.0, entity_groups=eg)[0]
        self.assertEqual([h.rule.id for h in fires], ["r1", "r2"])
        self.assertFalse(any(h.shadowed for h in ev.hits))
        # Same member claimed by both rules of the group → later rule
        # shadowed (per-target firewall, not per-group).
        eg_share = {"eg1": {"id": "eg1", "name": "1", "members": ["cover.a"]},
                    "eg2": {"id": "eg2", "name": "2", "members": ["cover.a"]}}
        runtime2: dict = {}
        _, ev2, fires2 = evaluate_entry([group], {"sensor.x": "40"}, {},
                                        runtime2, 1000.0,
                                        entity_groups=eg_share)[0]
        self.assertEqual([h.rule.id for h in fires2], ["r1"])
        self.assertEqual([h.rule.id for h in ev2.hits if h.shadowed], ["r2"])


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

    def test_fired_episode_suppression_filtered_with_runtime(self):
        # v0.4.2 farm-flood fix: a level rule fires, the episode keeps
        # matching, and every subsequent cooldown-blocked tick used to
        # append a "cooldown skipped" record. With the runtime rows handed
        # in, a hit whose episode ALREADY fired is latch-blocked regardless
        # of cooldown → not a suppression candidate (no misattribution, no
        # per-tick flood). The legacy no-runtime call is unchanged.
        group = mk_group([mk_rule(cooldown=100)], gid="g1")
        runtime: dict = {}
        rid = group.rules[0].id
        # fire at t=1000 → episode latches (fired_episode=True)
        self._pass(group, {"sensor.x": "40"}, runtime, 1000.0)
        self.assertTrue(runtime[rid]["fired_episode"])
        # still matching at t=1010, within cooldown → cooldown-blocked hit,
        # but the episode already fired
        ev = self._pass(group, {"sensor.x": "40"}, runtime, 1010.0)
        # without runtime (legacy behaviour) it is still a candidate
        self.assertEqual([h.rule.id for h in suppressed_hits(ev)], [rid])
        # with runtime the fired-episode latch filters it out
        self.assertEqual(suppressed_hits(ev, runtime=runtime), [])

    def test_fresh_episode_cooldown_block_qualifies_with_runtime(self):
        # A NEW episode (previous one ended on non-match) blocked by
        # cooldown is the legitimate suppression: cooldown is the only
        # thing between the hit and a fire. The runtime filter keeps it.
        group = mk_group([mk_rule(cooldown=100)], gid="g1")
        runtime: dict = {}
        rid = group.rules[0].id
        self._pass(group, {"sensor.x": "40"}, runtime, 1000.0)  # fire+latch
        self._pass(group, {"sensor.x": "0"}, runtime, 1010.0)   # episode ends
        self.assertFalse(runtime[rid]["fired_episode"])         # re-armed
        ev = self._pass(group, {"sensor.x": "40"}, runtime, 1020.0)
        self.assertEqual(
            [h.rule.id for h in suppressed_hits(ev, runtime=runtime)], [rid])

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


class TestEntityGroupReferences(unittest.TestCase):
    """Decision ★2 sibling + save-time reference gate (pure helpers):
    the delete guard lists every referencing rule, and the save path
    refuses groups whose actions point at entity groups that do not
    exist."""

    GROUP_ACTION = [{"kind": "cover_close", "group": "eg1"}]

    def test_references_listed_with_names(self):
        rule = mk_rule(actions=self.GROUP_ACTION, id="r1", name="規則一")
        grp = mk_group([rule], gid="gx", name="群組X")
        refs = engine_runtime.entity_group_references([grp], "eg1")
        self.assertEqual(refs, [("群組X", "規則一")])

    def test_no_references_empty(self):
        rule = mk_rule(actions=CONTROL_ACTIONS, id="r1", name="r")
        grp = mk_group([rule], gid="gx", name="G")
        self.assertEqual(
            engine_runtime.entity_group_references([grp], "eg1"), [])

    def test_references_accepts_groupstate_like(self):
        # The delete guard iterates storage GroupState objects.
        rule = mk_rule(actions=self.GROUP_ACTION, id="r1", name="規則一")
        gs = GroupState(group_id="gx", name="群組X", rules=[rule])
        refs = engine_runtime.entity_group_references([gs], "eg1")
        self.assertEqual(refs, [("群組X", "規則一")])

    def test_check_refs_passes_when_resolved(self):
        rule = mk_rule(actions=self.GROUP_ACTION, id="r1")
        grp = mk_group([rule], gid="gx")
        engine_runtime.check_entity_group_refs(grp, {"eg1": {"id": "eg1"}})

    def test_check_refs_raises_listing_offenders(self):
        rule = mk_rule(actions=self.GROUP_ACTION, id="r1", name="規則一")
        grp = mk_group([rule], gid="gx", name="群組X")
        with self.assertRaises(engine_runtime.UnknownEntityGroupError):
            engine_runtime.check_entity_group_refs(grp, {})
        # None skips the gate (defensive; save paths pass the file map).
        engine_runtime.check_entity_group_refs(grp, None)

    def test_unknown_error_is_value_error(self):
        self.assertTrue(issubclass(
            engine_runtime.UnknownEntityGroupError, ValueError))


class TestStructuralFaultsEntityGroups(unittest.TestCase):
    def test_missing_group_reference_faults(self):
        rule = mk_rule(actions=[{"kind": "cover_close", "group": "gone"}],
                       id="r1")
        grp = mk_group([rule])
        faults = engine_runtime.structural_faults(
            grp, [], {"sensor.x"}, {"other": {"id": "other"}})
        self.assertIn("entity group gone missing", faults)

    def test_present_group_reference_no_fault(self):
        rule = mk_rule(actions=[{"kind": "cover_close", "group": "eg1"}],
                       id="r1")
        grp = mk_group([rule])
        faults = engine_runtime.structural_faults(
            grp, [], {"sensor.x"}, {"eg1": {"id": "eg1"}})
        self.assertNotIn("entity group eg1 missing", faults)

    def test_legacy_three_arg_call_unchanged(self):
        rule = mk_rule(actions=[{"kind": "cover_close", "group": "gone"}],
                       id="r1")
        grp = mk_group([rule])
        faults = engine_runtime.structural_faults(grp, [], {"sensor.x"})
        self.assertNotIn("entity group gone missing", faults)


class TestPreImportSnapshot(unittest.TestCase):
    """v0.10.0: a ``replace`` import snapshots the current state BEFORE
    mutating (an accidental replace is otherwise unrecoverable —
    production incident 2026-12-25); ``merge`` is the routine upsert and
    must not consume backup-rotation slots."""

    def test_snapshot_policy(self):
        fn = getattr(engine_runtime, "pre_import_snapshot", None)
        self.assertIsNotNone(fn, "engine_runtime.pre_import_snapshot missing")
        for mode, expected in (("replace", True), ("merge", False),
                               (None, True), ("", True)):
            self.assertEqual(fn(mode), expected, f"mode={mode!r}")


class TestBuildOpRecord(unittest.TestCase):
    """v0.11.0: pure shaping of one operation-audit entry."""

    def test_full_shape(self):
        fn = getattr(engine_runtime, "build_op_record", None)
        self.assertIsNotNone(fn, "engine_runtime.build_op_record missing")
        rec = fn(1234.5, "engine_import", "error", error="claim_conflict",
                 user_id="u1", user_name="ivan", card_version="0.25.0",
                 detail={"mode": "replace"})
        self.assertEqual(rec, {
            "ts": 1234.5, "op": "engine_import", "result": "error",
            "error": "claim_conflict", "user_id": "u1", "user_name": "ivan",
            "card_version": "0.25.0", "detail": {"mode": "replace"}})

    def test_defaults_are_empty(self):
        fn = getattr(engine_runtime, "build_op_record", None)
        self.assertIsNotNone(fn, "engine_runtime.build_op_record missing")
        rec = fn(1.0, "group_save", "ok")
        self.assertEqual(rec["error"], "")
        self.assertEqual(rec["user_id"], "")
        self.assertEqual(rec["user_name"], "")
        self.assertEqual(rec["card_version"], "")
        self.assertEqual(rec["detail"], {})
        self.assertEqual(rec["ts"], 1.0)


class TestRecordKind(unittest.TestCase):
    """v0.14.0 — every ring-buffer record carries its deviation class:
    fire / reassert / gated / cooldown_skip (cutoff stays structural —
    the executor appends it to the stored record after dispatch)."""

    def _group(self):
        rule = mk_rule(conditions=grp_raw(cond_raw(sensor="sensor.x", value=10.0)),
                       actions=CONTROL_ACTIONS, cooldown=0, id="r1")
        return mk_group([rule])

    def _fire(self, group, states, runtime, now, **evkw):
        _, _, fires = evaluate_entry([group], states, {}, runtime, now, **evkw)[0]
        return [build_record(group, h, now, runtime.get(h.rule.id))
                for h in fires]

    def test_kinds_fire_reassert_gated_cooldown(self):
        g = self._group()
        rt: dict = {}
        # plain fire — target consistent with cover_close ("closed")
        recs = self._fire(g, {"sensor.x": "40", "cover.north": "closed"},
                          rt, 1000.0)
        self.assertEqual([r["record_kind"] for r in recs], ["fire"])
        # target manually opened → the re-assertion fire is marked
        recs = self._fire(g, {"sensor.x": "40", "cover.north": "open"},
                          rt, 1100.0)
        self.assertEqual([r["record_kind"] for r in recs], ["reassert"])
        # D5 off → the control fire stays record-only → "gated"
        g2 = self._group()
        rt2: dict = {}
        recs = self._fire(g2, {"sensor.x": "40", "cover.north": "closed"},
                          rt2, 1000.0, actuation_enabled=False)
        self.assertEqual([r["record_kind"] for r in recs], ["gated"])
        # a suppressed hit carries its own kind
        sup = build_record(g, RuleHit(rule=g.rules[0]), 1200.0, {},
                           cooldown_skipped=True)
        self.assertEqual(sup["record_kind"], "cooldown_skip")

    def test_first_fire_diverged_is_plain_fire(self):
        # divergence alone does NOT mark a record — only a latch bypass does
        g = self._group()
        rt: dict = {}
        recs = self._fire(g, {"sensor.x": "40", "cover.north": "open"},
                          rt, 1000.0)
        self.assertEqual([r["record_kind"] for r in recs], ["fire"])
        self.assertTrue(rt["r1"]["fired_episode"])

    def test_aggregation_never_folds_across_kinds(self):
        g = self._group()
        base = {"ts": 1000.0, "group_id": g.id, "group": g.name,
                "rule_id": g.rules[0].id, "rule": g.rules[0].name,
                "lane": "control", "edge": False, "cooldown_skipped": False,
                "conditions": [], "actions": [], "fired_count": 1}
        records: list = []
        # append_record appends in place AND returns the stored entry —
        # wrapping it in records.append() would double-append
        append_record(records, dict(base, record_kind="fire"))
        # different kind, everything else identical → separate entries
        append_record(records, dict(base, record_kind="reassert", fired_count=2))
        self.assertEqual(len(records), 2)
        # same kind + content within the window → folds (repeat_count)
        stored = append_record(
            records, dict(base, record_kind="reassert", fired_count=3))
        self.assertEqual(len(records), 2)
        self.assertEqual(stored["repeat_count"], 2)


if __name__ == "__main__":
    unittest.main()