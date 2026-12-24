"""Unit tests for the v0.8.0 test-fire pair (card 實測 button support).

Covers the PURE pieces only, per family convention: ``build_test_hit``
(the synthetic always-actionable hit) and ``prune_test_fires`` (the
in-memory registry bound) live in ``engine_runtime``; the HA shell
(``RuleRuntime.fire_test`` / ``test_fire_status`` and
``EntryExecutor.schedule_test_fire``) is verified live on .223.

Run from the repo root:  python -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path

COMP = Path(__file__).resolve().parents[1] / "custom_components" / \
    "uninus_greenhouse_rule_engine"
sys.path.insert(0, str(COMP))

from engine_runtime import (  # noqa: E402
    TEST_FIRE_KEEP,
    build_test_hit,
    prune_test_fires,
)
from rules import validate_rule  # noqa: E402


# ---- raw-dict helpers (same style as test_engine_runtime.py) ----

def cond_raw(sensor="sensor.x", op="gt", value=10.0, threshold_id="t_air"):
    target = {"threshold_id": threshold_id} if threshold_id else {"value": value}
    return {"kind": "compare", "sensor": sensor, "op": op, "target": target}


def grp_raw(*children, logic="all"):
    return {"logic": logic, "children": list(children)}


def mk_rule(rid="r1", name="測試規則", actions=None, **kw):
    raw = {
        "id": rid,
        "name": name,
        "enabled": True,
        "trigger": "level",
        "conditions": grp_raw(cond_raw()),
        "actions": actions if actions is not None
        else [{"kind": "cover_close", "target": "cover.shade_1"}],
    }
    raw.update(kw)
    return validate_rule(raw)


class TestBuildTestHit(unittest.TestCase):
    """build_test_hit forces every *** gate open."""

    def test_all_gates_forced_open(self):
        hit = build_test_hit(mk_rule(), [])
        self.assertTrue(hit.matched)
        self.assertTrue(hit.qualified)
        self.assertTrue(hit.cooldown_ok)
        self.assertTrue(hit.actionable)
        self.assertFalse(hit.shadowed)
        self.assertFalse(hit.edge)
        self.assertEqual(hit.lane, "control")

    def test_judgment_lane_when_only_judgment_actions(self):
        rule = mk_rule(actions=[{
            "kind": "fire_event",
            "event_type": "uninus_test_event",
        }])
        hit = build_test_hit(rule, [])
        self.assertEqual(hit.lane, "judgment")

    def test_rule_identity_and_snapshots_pass_through(self):
        rule = mk_rule(rid="abc123")
        snaps = [{"sensor": "sensor.x", "current": 1.5, "matched": True}]
        hit = build_test_hit(rule, snaps)
        self.assertIs(hit.rule, rule)
        self.assertEqual(hit.snapshots, tuple(snaps))

    def test_snapshots_default_empty_tuple(self):
        hit = build_test_hit(mk_rule())
        self.assertEqual(hit.snapshots, ())

    def test_edge_rule_still_forces_edge_false(self):
        # 實測 is not an edge event: {direction} placeholder resolves to
        # "" exactly like a level fire (mockup-approved semantics).
        rule = mk_rule(trigger="edge", edge_direction="rising")
        hit = build_test_hit(rule, [])
        self.assertFalse(hit.edge)
        self.assertTrue(hit.actionable)


class TestPruneTestFires(unittest.TestCase):
    """prune_test_fires keeps the registry bounded, finished-first."""

    @staticmethod
    def _mk(n, status="done", base=1000.0):
        return {
            f"t{i}": {"status": status, "started": base + i}
            for i in range(n)
        }

    def test_no_op_when_under_keep(self):
        fires = self._mk(TEST_FIRE_KEEP)
        self.assertEqual(prune_test_fires(fires), [])
        self.assertEqual(len(fires), TEST_FIRE_KEEP)

    def test_evicts_oldest_finished_first(self):
        fires = self._mk(12)  # 12 done entries, keep 8 → drop t0..t3
        removed = prune_test_fires(fires)
        self.assertEqual(sorted(removed), ["t0", "t1", "t2", "t3"])
        self.assertNotIn("t0", fires)
        self.assertIn("t11", fires)
        self.assertEqual(len(fires), 8)

    def test_running_entries_survive_while_finished_exist(self):
        fires = self._mk(10)
        # t9 is the newest AND running — must not be evicted while
        # finished entries are available.
        fires["t9"]["status"] = "running"
        removed = prune_test_fires(fires)
        self.assertNotIn("t9", removed)
        self.assertEqual(len(fires), 8)

    def test_running_evicted_only_when_nothing_else(self):
        fires = self._mk(10, status="running")
        removed = prune_test_fires(fires)
        self.assertEqual(sorted(removed), ["t0", "t1"])
        self.assertEqual(len(fires), 8)

    def test_missing_started_key_does_not_crash(self):
        fires = {
            "a": {"status": "done"},
            "b": {"status": "done", "started": 5.0},
            "c": {"status": "running", "started": 1.0},
        }
        removed = prune_test_fires(fires, keep=1)
        self.assertEqual(len(fires), 1)
        self.assertEqual(len(removed), 2)

    def test_keep_zero_empties_registry(self):
        fires = self._mk(3)
        removed = prune_test_fires(fires, keep=0)
        self.assertEqual(sorted(removed), ["t0", "t1", "t2"])
        self.assertEqual(fires, {})


if __name__ == "__main__":
    unittest.main()