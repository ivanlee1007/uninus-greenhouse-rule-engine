"""M2-E shared-demand wiring — pure-core tests (TDD: written before impl).

The demand state machine is deterministic enough to unit-test without HA:
- demand_members: discovery (shared_demand_on members by target; off is the
  forced-off + disarm surface, NOT a member)
- demand_step: the gating freeze + transition derivation over
  shared_demand_tick
- disarm / restart-disarm / rearm state helpers (the three lifecycle
  entry points: forced off, boot, operator)
- the full restart → reconcile → re-arm lifecycle composition
- storage round-trip for the new ``demands`` section (version 2, lenient
  parsing, v1-file backward compatibility)

The HA-shell glue (service calls, bus events, persistence) follows the
family pattern: verified on .223, not unit-tested here.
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
from engine_store import (
    ENGINE_STORAGE_VERSION,
    EngineFile,
    GroupState,
    parse_file,
    serialize_file,
)
from rules import Action, Rule, RuleGroup


def demand_rule(rid, kind="shared_demand_on", target="switch.alarm", enabled=True):
    return Rule(
        id=rid, name=rid, enabled=enabled,
        actions=[Action(kind=kind, target=target)],
    )


class TestDemandMembers(unittest.TestCase):
    def test_shared_demand_on_is_a_member(self):
        g = RuleGroup(id="g1", name="G1", rules=[demand_rule("r1")])
        self.assertEqual(
            executor.demand_members([g]), {"switch.alarm": [("g1", "r1")]}
        )

    def test_shared_demand_off_is_not_a_member(self):
        # shared_demand_off is the forced-off + disarm surface, not an
        # aggregate member (plan §4.4: the aggregate owns the target).
        g = RuleGroup(
            id="g1", name="G1",
            rules=[demand_rule("r1", kind="shared_demand_off")],
        )
        self.assertEqual(executor.demand_members([g]), {})

    def test_multiple_members_same_target(self):
        g = RuleGroup(
            id="g1", name="G1", rules=[demand_rule("r1"), demand_rule("r2")]
        )
        self.assertEqual(
            executor.demand_members([g])["switch.alarm"],
            [("g1", "r1"), ("g1", "r2")],
        )

    def test_multiple_targets_separate(self):
        g = RuleGroup(
            id="g1", name="G1",
            rules=[demand_rule("r1"), demand_rule("r2", target="switch.b")],
        )
        members = executor.demand_members([g])
        self.assertEqual(sorted(members), ["switch.alarm", "switch.b"])

    def test_malformed_rules_skipped_not_raised(self):
        g = {"group_id": "g1", "rules": [{"id": "bad"}, demand_rule("r1")]}
        members = executor.demand_members([g])
        self.assertEqual(members.get("switch.alarm"), [("g1", "r1")])

    def test_groupstate_shape(self):
        gs = GroupState(group_id="g1", name="G1", rules=[demand_rule("r1")])
        self.assertEqual(
            executor.demand_members([gs]), {"switch.alarm": [("g1", "r1")]}
        )

    def test_action_without_target_skipped(self):
        g = RuleGroup(id="g1", name="G1", rules=[demand_rule("r1", target="")])
        self.assertEqual(executor.demand_members([g]), {})


class TestDemandStep(unittest.TestCase):
    def test_gated_freezes_everything(self):
        state = {"demand_on": True, "armed": True, "members": ["r1"]}
        out = executor.demand_step({"r1": True}, state, gated=True)
        self.assertFalse(out["applied"])
        self.assertIsNone(out["transition"])
        self.assertEqual(out["events"], [])
        self.assertEqual(out["state"], state)  # frozen — no change at all

    def test_member_hold_turns_on(self):
        out = executor.demand_step(
            {"r1": True},
            {"demand_on": False, "armed": True, "members": []},
            gated=False,
        )
        self.assertTrue(out["applied"])
        self.assertEqual(out["transition"], "on")
        self.assertTrue(out["state"]["demand_on"])
        self.assertEqual(out["state"]["members"], ["r1"])
        self.assertIn("on", [e["kind"] for e in out["events"]])

    def test_last_release_turns_off(self):
        out = executor.demand_step(
            {"r1": False},
            {"demand_on": True, "armed": True, "members": ["r1"]},
            gated=False,
        )
        self.assertEqual(out["transition"], "off")
        self.assertFalse(out["state"]["demand_on"])
        self.assertIn("off", [e["kind"] for e in out["events"]])

    def test_disarmed_tracks_but_stays_off(self):
        state = {"demand_on": False, "armed": False, "members": []}
        out = executor.demand_step({"r1": True}, state, gated=False)
        # prev off → new off: no transition (no service call), but the
        # member is TRACKED and one suppressed audit event fires
        self.assertIsNone(out["transition"])
        self.assertFalse(out["state"]["demand_on"])
        self.assertEqual(out["state"]["members"], ["r1"])
        suppressed = [e for e in out["events"] if e["kind"] == "suppressed"]
        self.assertEqual(len(suppressed), 1)
        # the suppressed report fires ONCE per disarmed episode
        out2 = executor.demand_step({"r1": True}, out["state"], gated=False)
        self.assertEqual(
            [e for e in out2["events"] if e["kind"] == "suppressed"], []
        )

    def test_owner_lost_forces_off(self):
        out = executor.demand_step(
            {"r1": True},
            {"demand_on": True, "armed": True, "members": ["r1"]},
            gated=False,
            owner_present=False,
        )
        self.assertEqual(out["transition"], "off")
        self.assertIn("owner_lost", [e["kind"] for e in out["events"]])

    def test_quiet_when_nothing_changes(self):
        out = executor.demand_step(
            {"r1": False},
            {"demand_on": False, "armed": True, "members": []},
            gated=False,
        )
        self.assertIsNone(out["transition"])
        self.assertEqual(out["events"], [])


class TestStateHelpers(unittest.TestCase):
    def test_disarm_forces_off_keeps_members(self):
        out = executor.disarm_demand_state(
            {"demand_on": True, "armed": True, "members": ["r1"],
             "suppressed_reported": True}
        )
        self.assertEqual(
            out,
            {"demand_on": False, "armed": False, "members": ["r1"],
             "suppressed_reported": False},
        )

    def test_restart_disarm_keeps_baseline(self):
        # boot disarm: armed=False but the demand_on baseline is KEPT so
        # the first gated tick reconciles the target exactly once
        out = executor.restart_disarm_state(
            {"demand_on": True, "armed": True, "members": ["r1"],
             "suppressed_reported": True}
        )
        self.assertFalse(out["armed"])
        self.assertTrue(out["demand_on"])
        self.assertTrue(out["suppressed_reported"])

    def test_rearm_keeps_rest(self):
        out = executor.rearm_demand_state(
            {"demand_on": False, "armed": False, "members": ["r1"],
             "suppressed_reported": True}
        )
        self.assertTrue(out["armed"])
        self.assertEqual(out["members"], ["r1"])
        self.assertTrue(out["suppressed_reported"])

    def test_helpers_tolerate_missing_state(self):
        self.assertFalse(executor.disarm_demand_state(None)["armed"])
        self.assertFalse(executor.restart_disarm_state({})["demand_on"])
        self.assertTrue(executor.rearm_demand_state({})["armed"])


class TestDemandLifecycle(unittest.TestCase):
    def test_restart_reconcile_then_rearm(self):
        # The engine had the demand ON; a restart disarms but keeps the
        # baseline → the first gated tick ends the run exactly once…
        state = {"demand_on": True, "armed": True, "members": ["r1"]}
        state = executor.restart_disarm_state(state)
        out = executor.demand_step({"r1": True}, state, gated=False)
        self.assertEqual(out["transition"], "off")
        state = out["state"]
        # …and never repeats while disarmed (no auto re-enable, no loops)
        out = executor.demand_step({"r1": True}, state, gated=False)
        self.assertIsNone(out["transition"])
        # The operator re-arms → aggregation resumes → ON again.
        state = executor.rearm_demand_state(state)
        out = executor.demand_step({"r1": True}, state, gated=False)
        self.assertEqual(out["transition"], "on")
        self.assertTrue(out["state"]["demand_on"])


class TestDemandStore(unittest.TestCase):
    def test_version_bumped_for_demands_section(self):
        # v2 added ``demands``; v3 added ``entity_groups``; v4 added
        # ``ops`` (operation-audit ring, v0.11.0) — the constant tracks
        # the CURRENT storage version, lenient parsing covers older.
        self.assertEqual(ENGINE_STORAGE_VERSION, 4)

    def test_demands_round_trip(self):
        ef = EngineFile(
            demands={
                "switch.alarm": {
                    "demand_on": True, "armed": True,
                    "members": ["r1"], "suppressed_reported": False,
                }
            }
        )
        back = parse_file(serialize_file(ef))
        self.assertEqual(back.demands, ef.demands)

    def test_v1_file_without_demands_section(self):
        ef = parse_file(
            {"version": 1, "groups": {}, "thresholds": [], "runtime": {},
             "records": [], "m8": {}}
        )
        self.assertEqual(ef.demands, {})

    def test_junk_demand_rows_dropped_leniently(self):
        ef = parse_file(
            {
                "demands": {
                    "switch.x": "junk",
                    "switch.y": {
                        "demand_on": True, "armed": False,
                        "members": ["r1", 2, None], "suppressed_reported": True,
                    },
                }
            }
        )
        self.assertNotIn("switch.x", ef.demands)
        row = ef.demands["switch.y"]
        self.assertTrue(row["demand_on"])
        self.assertFalse(row["armed"])
        self.assertEqual(row["members"], ["r1"])  # non-str junk filtered
        self.assertTrue(row["suppressed_reported"])


if __name__ == "__main__":
    unittest.main()