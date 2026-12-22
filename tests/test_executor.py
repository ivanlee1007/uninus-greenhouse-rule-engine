"""M2 executor pure core — dispatch planning, shared demand, cutoffs,
feedback verification, exclusivity. No HA imports (flat-import convention).

These tests pin the semantics the HA shell must not improvise:
- placeholder templates resolve from the hit's condition snapshots
- dispatch plans preserve rule action order and carry per-step gates
- shared demand is an OR-aggregate that never auto-re-enables after a
  restart or owner loss (water-control generalization, plan §4.4)
- max-runtime cutoff fires only while the condition still holds
- feedback verification never claims a stop it did not observe
- cross-group exclusivity: one drive target, one owning group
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

import executor
from rules import Action, Rule, validate_rule
from engine import RuleHit


def make_hit(*, snapshots=(), lane="control", edge=False, edge_direction="",
             rule=None, actionable=True, shadowed=False):
    if rule is None:
        rule = Rule(id="r1", name="規則一")
    return RuleHit(
        rule=rule, lane=lane, matched=True, edge=edge, qualified=True,
        cooldown_ok=True, actionable=actionable, shadowed=shadowed,
        snapshots=tuple(snapshots),
    )


def compare_snap(sensor="sensor.t", current=25.5, resolved=20.0,
                 target=None, op="gt", matched=True):
    if target is None:
        target = {"threshold_id": "th1"}
    return {
        "kind": "compare", "sensor": sensor, "op": op,
        "target_kind": "threshold", "target": target,
        "resolved": resolved, "current": current, "matched": matched,
    }


# Minimal valid condition for raw rule dicts (validate_rule requires one).
COND = {"kind": "compare", "sensor": "sensor.x", "op": "gt",
        "target": {"value": 1}}


class TestBuildContext(unittest.TestCase):
    def test_primary_snapshot_maps_to_context(self):
        hit = make_hit(snapshots=[compare_snap()])
        ctx = executor.build_placeholder_context(
            hit, "群組A", now_iso="2026-12-21T12:00:00+00:00",
            unit_by_threshold={"th1": "°C"})
        self.assertEqual(ctx["sensor"], "sensor.t")
        self.assertEqual(ctx["value"], 25.5)
        self.assertEqual(ctx["current"], 25.5)
        self.assertEqual(ctx["threshold"], 20.0)
        self.assertEqual(ctx["unit"], "°C")
        self.assertEqual(ctx["state"], "25.5")
        self.assertEqual(ctx["rule"], "規則一")
        self.assertEqual(ctx["group"], "群組A")
        self.assertEqual(ctx["time"], "2026-12-21T12:00:00+00:00")

    def test_edge_direction_only_on_edge_hits(self):
        rule = Rule(id="r2", name="邊界", trigger="edge", edge_direction="rising")
        on = make_hit(rule=rule, edge=True, snapshots=[compare_snap()])
        off = make_hit(rule=rule, edge=False, snapshots=[compare_snap()])
        ctx_on = executor.build_placeholder_context(on, "g", now_iso="t")
        ctx_off = executor.build_placeholder_context(off, "g", now_iso="t")
        self.assertEqual(ctx_on["direction"], "rising")
        self.assertEqual(ctx_off["direction"], "")

    def test_unit_from_threshold_id_lookup(self):
        snap = compare_snap(target={"threshold_id": "th9"})
        hit = make_hit(snapshots=[snap])
        ctx = executor.build_placeholder_context(
            hit, "g", now_iso="t", unit_by_threshold={"th9": "%"})
        self.assertEqual(ctx["unit"], "%")
        ctx2 = executor.build_placeholder_context(hit, "g", now_iso="t")
        self.assertEqual(ctx2["unit"], "")

    def test_literal_target_has_no_unit(self):
        snap = compare_snap(target={"value": 5}, resolved=5)
        hit = make_hit(snapshots=[snap])
        ctx = executor.build_placeholder_context(hit, "g", now_iso="t",
                                                 unit_by_threshold={"x": "°C"})
        self.assertEqual(ctx["unit"], "")
        self.assertEqual(ctx["threshold"], 5)

    def test_no_snapshots_is_defensive_empty(self):
        hit = make_hit(snapshots=())
        ctx = executor.build_placeholder_context(hit, "g", now_iso="t")
        self.assertEqual(ctx["sensor"], "")
        self.assertEqual(ctx["value"], "")
        self.assertEqual(ctx["state"], "")
        self.assertEqual(ctx["rule"], "規則一")
        # every declared placeholder key is always present
        from const import PLACEHOLDER_KEYS
        self.assertEqual(set(ctx), set(PLACEHOLDER_KEYS))


class TestResolvePlaceholders(unittest.TestCase):
    def setUp(self):
        self.ctx = {
            "sensor": "sensor.t", "value": 25.5, "current": 25.5,
            "threshold": 20.0, "unit": "°C", "direction": "rising",
            "state": "25.5", "rule": "規則一", "group": "群組A", "time": "t0",
        }

    def test_embedded_substitution(self):
        self.assertEqual(
            executor.resolve_placeholders("{sensor} > {threshold}{unit}", self.ctx),
            "sensor.t > 20.0°C")

    def test_whole_string_preserves_type(self):
        self.assertEqual(executor.resolve_placeholders("{value}", self.ctx), 25.5)
        self.assertIsInstance(executor.resolve_placeholders("{value}", self.ctx), float)

    def test_nested_dict_and_list(self):
        tpl = {"a": "{sensor}", "b": ["{value}", {"c": "{group}"}], "n": 7}
        out = executor.resolve_placeholders(tpl, self.ctx)
        self.assertEqual(out["a"], "sensor.t")
        self.assertEqual(out["b"][0], 25.5)
        self.assertEqual(out["b"][1]["c"], "群組A")
        self.assertEqual(out["n"], 7)

    def test_unknown_placeholder_left_as_is(self):
        # validation blocks unknown keys at save time; resolver stays defensive
        self.assertEqual(executor.resolve_placeholders("{nope}", self.ctx), "{nope}")

    def test_missing_context_key_becomes_empty(self):
        self.assertEqual(executor.resolve_placeholders("[{value}]", {}), "[]")

    def test_non_string_passthrough(self):
        for v in (7, 7.5, True, None, [1, 2], {"k": 1}):
            self.assertEqual(executor.resolve_placeholders(v, self.ctx), v)


class TestDispatchPlan(unittest.TestCase):
    def _rule(self, *actions):
        return Rule(id="r1", name="規則", actions=list(actions))

    def test_order_and_step_shape(self):
        rule = self._rule(
            Action(kind="cover_open", target="cover.a"),
            Action(kind="service_call", service="notify.persistent",
                   event_type="", data={"message": "{sensor}={value}"}),
            Action(kind="fire_event", event_type="test_event",
                   data={"v": "{value}"}),
        )
        hit = make_hit(rule=rule, snapshots=[compare_snap()])
        plan = executor.build_dispatch_plan(rule, hit, "群組", now_iso="t0")
        self.assertEqual([s["kind"] for s in plan],
                         ["cover_open", "service_call", "fire_event"])
        self.assertEqual([s["index"] for s in plan], [0, 1, 2])
        step = plan[0]
        self.assertEqual(step["target"], "cover.a")
        self.assertEqual(step["delay_after"], 0.0)
        self.assertEqual(step["on_failure"], "stop")

    def test_service_and_event_data_resolved(self):
        rule = self._rule(
            Action(kind="service_call", service="notify.persistent",
                   data={"message": "{rule} @ {time}"}),
            Action(kind="fire_event", event_type="e", data={"n": "{value}"}),
        )
        hit = make_hit(rule=rule, snapshots=[compare_snap()])
        plan = executor.build_dispatch_plan(rule, hit, "群組", now_iso="t0")
        self.assertEqual(plan[0]["data"]["message"], "規則 @ t0")
        self.assertEqual(plan[1]["data"]["n"], 25.5)

    def test_actuation_data_not_template_resolved(self):
        # cover_set_position carries a literal position; resolution must not
        # touch it (only service_call/fire_event data are templates)
        rule = self._rule(
            Action(kind="cover_set_position", target="cover.a",
                   data={"position": 42}))
        hit = make_hit(rule=rule, snapshots=[compare_snap()])
        plan = executor.build_dispatch_plan(rule, hit, "群組", now_iso="t0")
        self.assertEqual(plan[0]["data"]["position"], 42)

    def test_gates_pass_through(self):
        rule = self._rule(
            Action(kind="device_turn_on", target="switch.a", delay_after=2.5,
                   on_failure="continue"))
        hit = make_hit(rule=rule, snapshots=[compare_snap()])
        plan = executor.build_dispatch_plan(rule, hit, "群組", now_iso="t0")
        self.assertEqual(plan[0]["delay_after"], 2.5)
        self.assertEqual(plan[0]["on_failure"], "continue")

    def test_judgment_hit_still_plans(self):
        # the plan builder is gate-agnostic — D5/auto_master gating happens
        # in the shell (serialize_hit.would_execute projects it)
        rule = self._rule(Action(kind="fire_event", event_type="e",
                                 data={"s": "{sensor}"}))
        hit = make_hit(rule=rule, lane="judgment",
                       snapshots=[compare_snap()])
        plan = executor.build_dispatch_plan(rule, hit, "群組", now_iso="t0")
        self.assertEqual(len(plan), 1)


class TestStepResult(unittest.TestCase):
    def test_shape(self):
        # v0.4.2: ``target`` is always present ("" for target-less kinds
        # and entity-group steps) so record consumers can match actions
        # to entities on every dispatch path.
        r = executor.step_result(0, "cover_open", "executed")
        self.assertEqual(r, {"index": 0, "kind": "cover_open",
                             "status": "executed", "detail": "",
                             "target": ""})

    def test_target_carried(self):
        r = executor.step_result(0, "cover_close", "executed", "",
                                 "cover.shang_juan_yang_bei_1")
        self.assertEqual(r["target"], "cover.shang_juan_yang_bei_1")

    def test_failed_with_detail(self):
        r = executor.step_result(1, "service_call", "failed", "service unknown")
        self.assertEqual(r["status"], "failed")
        self.assertEqual(r["detail"], "service unknown")


class TestSharedDemand(unittest.TestCase):
    def test_any_member_hit_turns_on(self):
        out = executor.shared_demand_tick(
            {"r1": True, "r2": False}, {"demand_on": False, "armed": True,
                                        "members": []})
        self.assertTrue(out["demand_on"])
        self.assertEqual(sorted(out["state"]["members"]), ["r1"])
        self.assertIn("on", [e["kind"] for e in out["events"]])

    def test_stays_on_while_any_member_holds(self):
        out = executor.shared_demand_tick(
            {"r1": False, "r2": True}, {"demand_on": True, "armed": True,
                                        "members": ["r1"]})
        self.assertTrue(out["demand_on"])
        self.assertEqual(out["state"]["members"], ["r2"])

    def test_last_member_release_turns_off(self):
        out = executor.shared_demand_tick(
            {"r1": False}, {"demand_on": True, "armed": True, "members": ["r1"]})
        self.assertFalse(out["demand_on"])
        self.assertEqual(out["state"]["members"], [])
        self.assertIn("off", [e["kind"] for e in out["events"]])

    def test_restart_never_auto_reenables(self):
        # fresh state after a restart: armed=False — member hits are tracked
        # but the demand stays OFF until an operator re-arms it
        out = executor.shared_demand_tick(
            {"r1": True}, {"demand_on": False, "armed": False, "members": []})
        self.assertFalse(out["demand_on"])
        self.assertEqual(out["state"]["members"], ["r1"])
        self.assertIn("suppressed", [e["kind"] for e in out["events"]])

    def test_owner_loss_forces_off(self):
        # the guarded owner (or its independent non-HA cutoff) is gone —
        # the demand must not stay claimed
        out = executor.shared_demand_tick(
            {"r1": True}, {"demand_on": True, "armed": True, "members": ["r1"]},
            owner_present=False)
        self.assertFalse(out["demand_on"])
        self.assertEqual(out["state"]["members"], [])
        self.assertIn("owner_lost", [e["kind"] for e in out["events"]])

    def test_rearm_resumes_aggregation(self):
        state = {"demand_on": False, "armed": True, "members": []}
        out = executor.shared_demand_tick({"r1": True}, state)
        self.assertTrue(out["demand_on"])


class TestMaxRuntime(unittest.TestCase):
    def test_unset_never_cuts(self):
        rule = Rule(id="r", name="n", max_runtime_seconds=None)
        self.assertIsNone(executor.check_max_runtime(
            rule, on_since=100.0, now=9999.0, still_holds=True))

    def test_not_tracked_on_never_cuts(self):
        rule = Rule(id="r", name="n", max_runtime_seconds=60.0)
        self.assertIsNone(executor.check_max_runtime(
            rule, on_since=None, now=9999.0, still_holds=True))

    def test_under_limit_never_cuts(self):
        rule = Rule(id="r", name="n", max_runtime_seconds=60.0)
        self.assertIsNone(executor.check_max_runtime(
            rule, on_since=100.0, now=150.0, still_holds=True))

    def test_over_limit_and_still_holds_cuts(self):
        rule = Rule(id="r", name="n", max_runtime_seconds=60.0)
        out = executor.check_max_runtime(
            rule, on_since=100.0, now=200.0, still_holds=True)
        self.assertIsNotNone(out)
        self.assertTrue(out["cutoff"])
        self.assertEqual(out["exceeded_by"], 40.0)

    def test_over_limit_but_released_does_not_cut(self):
        # the condition no longer holds — that is a normal release, not a fault
        rule = Rule(id="r", name="n", max_runtime_seconds=60.0)
        self.assertIsNone(executor.check_max_runtime(
            rule, on_since=100.0, now=200.0, still_holds=False))


class TestFeedback(unittest.TestCase):
    def test_observed_expected_confirms(self):
        out = executor.feedback_check(expected="open", observed="open",
                                      elapsed=1.0, timeout=10.0)
        self.assertEqual(out["status"], "confirmed")

    def test_pending_within_timeout(self):
        out = executor.feedback_check(expected="open", observed=None,
                                      elapsed=2.0, timeout=10.0)
        self.assertEqual(out["status"], "pending")

    def test_unconfirmed_after_timeout(self):
        # never claim a stop that was not observed
        out = executor.feedback_check(expected="open", observed=None,
                                      elapsed=10.0, timeout=10.0)
        self.assertEqual(out["status"], "unconfirmed")

    def test_wrong_state_after_timeout_unconfirmed(self):
        out = executor.feedback_check(expected="open", observed="closed",
                                      elapsed=11.0, timeout=10.0)
        self.assertEqual(out["status"], "unconfirmed")

    def test_wrong_state_within_timeout_still_pending(self):
        out = executor.feedback_check(expected="open", observed="closed",
                                      elapsed=1.0, timeout=10.0)
        self.assertEqual(out["status"], "pending")


class TestExclusivity(unittest.TestCase):
    def _group(self, gid, *rules):
        return {"group_id": gid, "rules": list(rules)}

    def test_claims_from_actuation_actions_only(self):
        r1 = validate_rule({"id": "r1", "name": "a", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "cover_open", "target": "cover.a"},
            {"kind": "service_call", "service": "notify.persistent"},
        ]})
        r2 = validate_rule({"id": "r2", "name": "b", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "device_turn_on", "target": "switch.fan"},
        ]})
        claims = executor.target_claims([self._group("g1", r1, r2)])
        self.assertEqual(sorted(claims), ["cover.a", "switch.fan"])
        self.assertEqual(claims["cover.a"], [("g1", "r1", "cover_open")])

    def test_same_group_two_rules_no_conflict(self):
        r1 = validate_rule({"id": "r1", "name": "a", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "cover_open", "target": "cover.a"}]})
        r2 = validate_rule({"id": "r2", "name": "b", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "cover_close", "target": "cover.a"}]})
        claims = executor.target_claims([self._group("g1", r1, r2)])
        self.assertEqual(executor.find_claim_conflicts(claims), [])

    def test_cross_group_conflict_detected(self):
        r1 = validate_rule({"id": "r1", "name": "a", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "cover_open", "target": "cover.a"}]})
        r2 = validate_rule({"id": "r2", "name": "b", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "cover_open", "target": "cover.a"}]})
        claims = executor.target_claims([self._group("g1", r1),
                                         self._group("g2", r2)])
        conflicts = executor.find_claim_conflicts(claims)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["entity"], "cover.a")
        self.assertEqual(conflicts[0]["groups"], ["g1", "g2"])

    def test_shared_demand_target_claims(self):
        r1 = validate_rule({"id": "r1", "name": "a", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "shared_demand_on", "target": "switch.alarm"}]})
        claims = executor.target_claims([self._group("g1", r1)])
        self.assertIn("switch.alarm", claims)

    def test_shared_demand_cross_group_no_conflict(self):
        # M4-D: a shared_demand target claimed by several groups is the
        # M2-E aggregation, not an exclusivity conflict.
        r1 = validate_rule({"id": "r1", "name": "a", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "shared_demand_on", "target": "switch.pump"}]})
        r2 = validate_rule({"id": "r2", "name": "b", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "shared_demand_on", "target": "switch.pump"}]})
        claims = executor.target_claims([self._group("g1", r1),
                                         self._group("g2", r2)])
        self.assertEqual(executor.find_claim_conflicts(claims), [])

    def test_find_save_conflicts_shared_demand_cross_group_ok(self):
        r1 = validate_rule({"id": "r1", "name": "a", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "shared_demand_on", "target": "switch.pump"}]})
        r2 = validate_rule({"id": "r2", "name": "b", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "shared_demand_on", "target": "switch.pump"}]})
        conflicts = executor.find_save_conflicts(self._group("g1", r1),
                                                 [self._group("g2", r2)])
        self.assertEqual(conflicts, [])

    def test_find_save_conflicts_device_cross_group_conflict(self):
        # device/cover targets stay exclusive across groups (regression guard)
        r1 = validate_rule({"id": "r1", "name": "a", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "device_turn_on", "target": "switch.fan"}]})
        r2 = validate_rule({"id": "r2", "name": "b", "conditions": {"logic": "all", "children": [COND]},
                            "actions": [
            {"kind": "device_turn_on", "target": "switch.fan"}]})
        conflicts = executor.find_save_conflicts(self._group("g1", r1),
                                                 [self._group("g2", r2)])
        self.assertEqual(len(conflicts), 1)

    def test_invalid_rules_skipped_not_raised(self):
        # fault reporting is the caller's job (structural_faults); claim
        # collection must not explode on a malformed rule
        claims = executor.target_claims(
            [self._group("g1", {"id": "bad"}, object())])
        self.assertEqual(claims, {})


class TestOnOffKindClassification(unittest.TestCase):
    def test_membership(self):
        from const import ON_KINDS, OFF_KINDS, ACTUATION_KINDS
        self.assertEqual(set(ON_KINDS),
                         {"cover_open", "device_turn_on", "shared_demand_on"})
        self.assertEqual(set(OFF_KINDS),
                         {"cover_close", "device_turn_off", "shared_demand_off"})
        # every ON/OFF kind is an actuation kind
        self.assertTrue(set(ON_KINDS) | set(OFF_KINDS) <= set(ACTUATION_KINDS))


class TestServiceMapping(unittest.TestCase):
    def test_cover_kinds(self):
        from executor import service_call_for
        self.assertEqual(
            service_call_for(Action(kind="cover_open", target="cover.a")),
            ("cover", "open_cover", {"entity_id": "cover.a"}))
        self.assertEqual(
            service_call_for(Action(kind="cover_close", target="cover.a")),
            ("cover", "close_cover", {"entity_id": "cover.a"}))
        self.assertEqual(
            service_call_for(Action(kind="cover_stop", target="cover.a")),
            ("cover", "stop_cover", {"entity_id": "cover.a"}))

    def test_set_position_carries_position(self):
        from executor import service_call_for
        a = Action(kind="cover_set_position", target="cover.a",
                   data={"position": 42})
        self.assertEqual(
            service_call_for(a),
            ("cover", "set_cover_position",
             {"entity_id": "cover.a", "position": 42}))

    def test_device_kinds(self):
        from executor import service_call_for
        self.assertEqual(
            service_call_for(Action(kind="device_turn_on", target="switch.a")),
            ("homeassistant", "turn_on", {"entity_id": "switch.a"}))
        self.assertEqual(
            service_call_for(Action(kind="device_turn_off", target="switch.a")),
            ("homeassistant", "turn_off", {"entity_id": "switch.a"}))
        self.assertEqual(
            service_call_for(Action(kind="device_toggle", target="switch.a")),
            ("homeassistant", "toggle", {"entity_id": "switch.a"}))

    def test_shared_demand_maps_to_target_switch(self):
        from executor import service_call_for
        self.assertEqual(
            service_call_for(Action(kind="shared_demand_on",
                                    target="switch.alarm")),
            ("homeassistant", "turn_on", {"entity_id": "switch.alarm"}))
        self.assertEqual(
            service_call_for(Action(kind="shared_demand_off",
                                    target="switch.alarm")),
            ("homeassistant", "turn_off", {"entity_id": "switch.alarm"}))

    def test_service_call_splits_domain(self):
        from executor import service_call_for
        a = Action(kind="service_call", service="notify.persistent",
                   data={"message": "hi"})
        self.assertEqual(service_call_for(a),
                         ("notify", "persistent", {"message": "hi"}))

    def test_fire_event_is_not_a_service(self):
        from executor import service_call_for
        a = Action(kind="fire_event", event_type="test_event", data={"a": 1})
        self.assertIsNone(service_call_for(a))


class TestFeedbackStates(unittest.TestCase):
    def test_deterministic_kinds(self):
        from executor import expected_feedback_state
        self.assertEqual(expected_feedback_state("cover_open"), "open")
        self.assertEqual(expected_feedback_state("cover_close"), "closed")
        self.assertEqual(expected_feedback_state("device_turn_on"), "on")
        self.assertEqual(expected_feedback_state("device_turn_off"), "off")
        self.assertEqual(expected_feedback_state("shared_demand_on"), "on")
        self.assertEqual(expected_feedback_state("shared_demand_off"), "off")

    def test_non_deterministic_kinds_skip_feedback(self):
        from executor import expected_feedback_state
        for kind in ("cover_stop", "cover_set_position", "device_toggle",
                     "service_call", "fire_event"):
            self.assertIsNone(expected_feedback_state(kind))


class TestCutoffCall(unittest.TestCase):
    def test_on_kinds_get_reverse_commands(self):
        from executor import cutoff_call_for
        self.assertEqual(
            cutoff_call_for(Action(kind="cover_open", target="cover.a")),
            ("cover", "stop_cover", {"entity_id": "cover.a"}))
        self.assertEqual(
            cutoff_call_for(Action(kind="device_turn_on", target="switch.a")),
            ("homeassistant", "turn_off", {"entity_id": "switch.a"}))
        self.assertEqual(
            cutoff_call_for(Action(kind="shared_demand_on",
                                   target="switch.alarm")),
            ("homeassistant", "turn_off", {"entity_id": "switch.alarm"}))

    def test_off_kinds_have_no_cutoff(self):
        from executor import cutoff_call_for
        self.assertIsNone(
            cutoff_call_for(Action(kind="cover_close", target="cover.a")))
        self.assertIsNone(
            cutoff_call_for(Action(kind="device_turn_off", target="switch.a")))


class TestSaveConflicts(unittest.TestCase):
    def _rules_claiming(self, *entities):
        return [
            validate_rule({
                "id": f"r{i}", "name": f"r{i}",
                "conditions": {"logic": "all", "children": [COND]},
                "actions": [{"kind": "cover_open", "target": e}],
            })
            for i, e in enumerate(entities)
        ]

    def test_conflict_between_groups(self):
        incoming = {"group_id": "g1", "rules": self._rules_claiming("cover.a")}
        others = [{"group_id": "g2", "rules": self._rules_claiming("cover.a")}]
        conflicts = executor.find_save_conflicts(incoming, others)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["entity"], "cover.a")
        self.assertEqual(conflicts[0]["groups"], ["g1", "g2"])

    def test_upsert_of_same_group_never_conflicts(self):
        incoming = {"group_id": "g1", "rules": self._rules_claiming("cover.a")}
        others = [{"group_id": "g1", "rules": self._rules_claiming("cover.a")}]
        self.assertEqual(executor.find_save_conflicts(incoming, others), [])

    def test_no_overlap_no_conflict(self):
        incoming = {"group_id": "g1", "rules": self._rules_claiming("cover.a")}
        others = [{"group_id": "g2", "rules": self._rules_claiming("cover.b")}]
        self.assertEqual(executor.find_save_conflicts(incoming, others), [])

    def test_rulegroup_id_fallback(self):
        # target_claims must read .id when .group_id is absent (RuleGroup)
        from rules import RuleGroup
        rg = RuleGroup(id="g1", name="群組",
                       rules=self._rules_claiming("cover.a"))
        claims = executor.target_claims([rg])
        self.assertEqual(claims["cover.a"], [("g1", "r0", "cover_open")])
        others = [{"group_id": "g2", "rules": self._rules_claiming("cover.a")}]
        conflicts = executor.find_save_conflicts(rg, others)
        self.assertEqual(len(conflicts), 1)

    def test_invalid_existing_skipped(self):
        incoming = {"group_id": "g1", "rules": self._rules_claiming("cover.a")}
        others = [{"group_id": "g2", "rules": [{"bad": "rule"}]}]
        self.assertEqual(executor.find_save_conflicts(incoming, others), [])

    def test_format_message_names_groups(self):
        conflicts = [{
            "entity": "cover.a", "groups": ["g1", "g2"],
            "incoming_claims": [], "other_claims": [],
        }]
        msg = executor.format_claim_conflicts(
            conflicts, {"g1": "alpha", "g2": "beta"})
        self.assertIn("cover.a", msg)
        self.assertIn("alpha", msg)
        self.assertIn("beta", msg)


class TestDemandUniqueId(unittest.TestCase):
    def test_stable_and_distinct(self):
        a = executor.demand_unique_id("entry-1", "cover.x")
        self.assertEqual(a, executor.demand_unique_id("entry-1", "cover.x"))
        self.assertNotEqual(a, executor.demand_unique_id("entry-2", "cover.x"))
        self.assertNotEqual(a, executor.demand_unique_id("entry-1", "cover.y"))
        self.assertEqual(len(a), 32)


class TestDemandDriveService(unittest.TestCase):
    def test_cover_targets_use_cover_domain(self):
        self.assertEqual(
            executor.demand_drive_service("cover.x", "on"), ("cover", "open_cover"))
        self.assertEqual(
            executor.demand_drive_service("cover.x", "off"), ("cover", "close_cover"))

    def test_other_targets_use_homeassistant(self):
        self.assertEqual(
            executor.demand_drive_service("input_boolean.x", "on"),
            ("homeassistant", "turn_on"))
        self.assertEqual(
            executor.demand_drive_service("switch.x", "off"),
            ("homeassistant", "turn_off"))


class TestDispatchGroupPlan(unittest.TestCase):
    """Entity-group actions expand in the PURE plan builder (decision ★3:
    one action = one step, members ride inside the step; the shell drives
    them one by one)."""

    def _rule(self, *actions):
        return Rule(id="r1", name="規則", actions=list(actions))

    def _hit(self, rule):
        return make_hit(rule=rule, snapshots=[compare_snap()])

    def test_group_action_carries_members_in_step(self):
        rule = self._rule(Action(kind="cover_close", group="g1"))
        plan = executor.build_dispatch_plan(
            rule, self._hit(rule), "群組", now_iso="t0",
            entity_groups={"g1": {"id": "g1", "name": "全部上捲揚",
                                  "members": ["cover.a", "cover.b"]}})
        self.assertEqual(len(plan), 1)      # 一個 action = 一個 step
        step = plan[0]
        self.assertEqual(step["target"], "")
        self.assertEqual(step["kind"], "cover_close")
        self.assertEqual(step["group"]["id"], "g1")
        self.assertEqual(step["group"]["name"], "全部上捲揚")
        self.assertEqual(step["group"]["members"], ["cover.a", "cover.b"])
        self.assertEqual(step["group"]["member_count"], 2)
        self.assertEqual(step["on_failure"], "stop")

    def test_unknown_group_fails_fast(self):
        rule = self._rule(Action(kind="cover_close", group="nope"))
        with self.assertRaises(ValueError):
            executor.build_dispatch_plan(
                rule, self._hit(rule), "群組", now_iso="t0",
                entity_groups={"g1": {"id": "g1", "name": "x",
                                      "members": []}})

    def test_single_target_step_unchanged(self):
        rule = self._rule(Action(kind="cover_close", target="cover.a"))
        plan = executor.build_dispatch_plan(
            rule, self._hit(rule), "群組", now_iso="t0", entity_groups={})
        self.assertEqual(plan[0]["target"], "cover.a")
        self.assertNotIn("group", plan[0])

    def test_empty_group_zero_members(self):
        rule = self._rule(Action(kind="device_turn_on", group="g1"))
        plan = executor.build_dispatch_plan(
            rule, self._hit(rule), "群組", now_iso="t0",
            entity_groups={"g1": {"id": "g1", "name": "空群組",
                                  "members": []}})
        self.assertEqual(plan[0]["group"]["member_count"], 0)
        self.assertEqual(plan[0]["group"]["members"], [])

    def test_legacy_call_without_entity_groups_kwarg(self):
        rule = self._rule(Action(kind="cover_close", target="cover.a"))
        plan = executor.build_dispatch_plan(
            rule, self._hit(rule), "群組", now_iso="t0")
        self.assertEqual(plan[0]["target"], "cover.a")


class TestExclusivityGroups(unittest.TestCase):
    """Decision ★2 sibling: the one-target-one-group gate holds PER
    MEMBER — a group action claims every member entity for its rule
    group, so two rule groups can never fight over the same physical
    entity through different group references."""

    EGS = {"g1": {"id": "g1", "name": "全部上捲揚",
                  "members": ["cover.a", "cover.b"]}}

    def _group(self, gid, *rules):
        return {"group_id": gid, "rules": list(rules)}

    def _rule(self, rid, actions):
        return validate_rule({
            "id": rid, "name": rid,
            "conditions": {"logic": "all", "children": [COND]},
            "actions": actions})

    def test_group_action_claims_every_member(self):
        r = self._rule("r1", [{"kind": "cover_close", "group": "g1"}])
        claims = executor.target_claims(
            [self._group("gx1", r)], entity_groups=self.EGS)
        self.assertEqual(sorted(claims), ["cover.a", "cover.b"])
        self.assertEqual(claims["cover.a"], [("gx1", "r1", "cover_close")])

    def test_group_member_cross_group_conflict(self):
        r1 = self._rule("r1", [{"kind": "cover_close", "group": "g1"}])
        r2 = self._rule("r2", [{"kind": "cover_open", "target": "cover.a"}])
        claims = executor.target_claims(
            [self._group("gx1", r1), self._group("gx2", r2)],
            entity_groups=self.EGS)
        conflicts = executor.find_claim_conflicts(claims)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["entity"], "cover.a")

    def test_same_group_group_plus_direct_no_conflict(self):
        r1 = self._rule("r1", [{"kind": "cover_close", "group": "g1"},
                               {"kind": "cover_open", "target": "cover.a"}])
        claims = executor.target_claims(
            [self._group("gx1", r1)], entity_groups=self.EGS)
        self.assertEqual(executor.find_claim_conflicts(claims), [])

    def test_unknown_group_contributes_no_claims(self):
        # Defensive only — the runtime save path rejects unknown group
        # references BEFORE claims are collected.
        r = self._rule("r1", [{"kind": "cover_close", "group": "nope"}])
        claims = executor.target_claims(
            [self._group("gx1", r)], entity_groups=self.EGS)
        self.assertEqual(claims, {})

    def test_find_save_conflicts_via_group_member(self):
        incoming = self._group(
            "gx1", self._rule("r1", [{"kind": "cover_close", "group": "g1"}]))
        existing = [self._group(
            "gx2", self._rule("r2", [{"kind": "cover_open",
                                      "target": "cover.a"}]))]
        conflicts = executor.find_save_conflicts(
            incoming, existing, entity_groups=self.EGS)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["entity"], "cover.a")
        # Disjoint member sets stay clean.
        existing2 = [self._group(
            "gx2", self._rule("r2", [{"kind": "cover_open",
                                      "target": "cover.z"}]))]
        self.assertEqual(
            executor.find_save_conflicts(incoming, existing2,
                                         entity_groups=self.EGS), [])

    def test_legacy_call_without_entity_groups_unchanged(self):
        r = self._rule("r1", [{"kind": "cover_close", "group": "g1"}])
        claims = executor.target_claims([self._group("gx1", r)])
        self.assertEqual(claims, {})


class TestFeedbackAggregate(unittest.TestCase):
    """Decision ★2: a group's feedback verdict is confirmed only when
    EVERY member confirmed (the shell awaits per member, sequentially)."""

    def test_all_confirmed(self):
        self.assertEqual(
            executor.feedback_aggregate(["confirmed", "confirmed"]),
            "confirmed")

    def test_any_unconfirmed_is_unconfirmed(self):
        self.assertEqual(
            executor.feedback_aggregate(["confirmed", "unconfirmed"]),
            "unconfirmed")
        self.assertEqual(
            executor.feedback_aggregate(["unconfirmed", "unconfirmed"]),
            "unconfirmed")

    def test_pending_when_mixed_without_unconfirmed(self):
        self.assertEqual(
            executor.feedback_aggregate(["confirmed", "pending"]),
            "pending")

    def test_empty_is_blank(self):
        self.assertEqual(executor.feedback_aggregate([]), "")

    def test_falsy_entries_ignored(self):
        self.assertEqual(
            executor.feedback_aggregate(["confirmed", None, ""]),
            "confirmed")


class TestRunMarkers(unittest.TestCase):
    """Per-member run markers (decision ★10): the cutoff sweep must see
    every tracked member, and legacy single-marker rows (persisted
    before entity groups) migrate into the same view."""

    def test_legacy_row_migrates_into_view(self):
        row = {"on_since": 100.0, "on_target": "cover.a",
               "on_kind": "cover_open"}
        self.assertEqual(
            executor.run_marker_entries(row),
            {"cover.a": {"on_since": 100.0, "on_kind": "cover_open"}})

    def test_per_member_set_and_view(self):
        row = {}
        executor.run_marker_set(row, "cover.a", "cover_open", 100.0)
        executor.run_marker_set(row, "cover.b", "cover_open", 101.0)
        entries = executor.run_marker_entries(row)
        self.assertEqual(sorted(entries), ["cover.a", "cover.b"])
        self.assertEqual(entries["cover.a"]["on_kind"], "cover_open")
        self.assertEqual(entries["cover.b"]["on_since"], 101.0)

    def test_mixed_legacy_and_members_view(self):
        row = {"on_since": 99.0, "on_target": "switch.fan",
               "on_kind": "device_turn_on",
               "on_members": {"cover.a": {"on_since": 100.0,
                                           "on_kind": "cover_open"}}}
        entries = executor.run_marker_entries(row)
        self.assertEqual(sorted(entries), ["cover.a", "switch.fan"])

    def test_clear_one_member(self):
        row = {"on_members": {
            "cover.a": {"on_since": 1.0, "on_kind": "cover_open"},
            "cover.b": {"on_since": 2.0, "on_kind": "cover_open"}}}
        executor.run_marker_clear(row, "cover.a")
        self.assertEqual(sorted(row["on_members"]), ["cover.b"])
        executor.run_marker_clear(row, "cover.b")
        self.assertNotIn("on_members", row)

    def test_clear_all_includes_legacy_keys(self):
        row = {"on_since": 1.0, "on_target": "cover.a",
               "on_kind": "cover_open",
               "on_members": {"cover.a": {"on_since": 1.0,
                                           "on_kind": "cover_open"}}}
        executor.run_marker_clear(row)
        self.assertEqual(row, {})

    def test_garbage_members_dropped_in_view(self):
        row = {"on_members": {
            "cover.a": "junk",
            "cover.b": {"on_since": "x", "on_kind": "cover_open"},
            7: {"on_since": 1.0, "on_kind": "cover_open"}}}
        self.assertEqual(executor.run_marker_entries(row), {})


class TestGroupStepOutcome(unittest.TestCase):
    """Decision ★1／★3／★6 aggregation semantics — extracted pure so the
    group verdict never depends on a field-injectable failure."""

    def _m(self, target, status, detail="", feedback=None):
        r = executor.step_result(0, "cover_close", status, detail)
        r["target"] = target
        if feedback:
            r["feedback"] = feedback
        return r

    def test_all_executed_confirmed(self):
        members = [self._m("cover.a", "executed", feedback="confirmed"),
                   self._m("cover.b", "executed", feedback="confirmed")]
        out = executor.group_step_outcome(0, "cover_close", "群組", members)
        self.assertEqual(out["status"], "executed")
        self.assertEqual(out["detail"], "entity group '群組' 2/2")
        self.assertEqual(out["feedback"], "confirmed")
        self.assertEqual(len(out["members"]), 2)

    def test_any_failed_makes_group_failed_with_detail(self):
        members = [self._m("cover.a", "executed"),
                   self._m("cover.b", "failed", "boom"),
                   self._m("cover.c", "skipped", "sequence aborted")]
        out = executor.group_step_outcome(1, "cover_close", "g", members)
        self.assertEqual(out["status"], "failed")
        self.assertIn("1/3", out["detail"])
        self.assertIn("cover.b: boom", out["detail"])
        self.assertEqual(out["index"], 1)
        self.assertNotIn("feedback", out)

    def test_unconfirmed_member_verdict_unconfirmed(self):
        members = [self._m("cover.a", "executed", feedback="confirmed"),
                   self._m("cover.b", "executed", feedback="unconfirmed")]
        out = executor.group_step_outcome(0, "cover_close", "g", members)
        self.assertEqual(out["status"], "executed")      # calls succeeded
        self.assertEqual(out["feedback"], "unconfirmed")  # ★2: all must confirm

    def test_all_skipped_without_failure(self):
        members = [self._m("cover.a", "skipped", "sequence aborted")]
        out = executor.group_step_outcome(0, "cover_close", "g", members)
        self.assertEqual(out["status"], "skipped")

    def test_empty_members_skipped(self):
        out = executor.group_step_outcome(0, "cover_close", "g", [])
        self.assertEqual(out["status"], "skipped")
        self.assertEqual(out["detail"], "entity group 'g' 0/0")


if __name__ == "__main__":
    unittest.main()