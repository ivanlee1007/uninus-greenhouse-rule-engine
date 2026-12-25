"""Engine storage tests — pure parse/serialize round-trips, no HA runtime.

The storage file is the single source of truth for group state (enabled /
auto_master / rules), thresholds, runtime bookkeeping and the record ring
buffer. Group identity (name) lives in config subentries; everything
toggleable lives here so switch writes never touch the entry registry.
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
COMP = os.path.abspath(
    os.path.join(HERE, "..", "custom_components", "uninus_greenhouse_rule_engine")
)
if COMP not in sys.path:
    sys.path.insert(0, COMP)

import engine_store
from engine import new_runtime_entry
from engine_store import (
    MAX_ENGINE_RECORDS,
    RECORD_AGGREGATE_WINDOW_SECONDS,
    ENGINE_STORAGE_VERSION,
    EngineFile,
    GroupState,
    append_record,
    parse_file,
    serialize_file,
    _parse_records,
)
from rules import (
    serialize_group,
    validate_group,
    validate_threshold,
)


def rule_raw(**kw):
    raw = {
        "name": "R",
        "conditions": {"logic": "all", "children": [
            {"kind": "compare", "sensor": "sensor.x", "op": "gt",
             "target": {"value": 10}},
        ]},
        "actions": [{"kind": "fire_event", "event_type": "e"}],
    }
    raw.update(kw)
    return raw


def mk_group_raw(gid, **kw):
    raw = {"id": gid, "name": "群組", "rules": [rule_raw()]}
    raw.update(kw)
    return raw


def mk_file_dict(**kw):
    data = {
        "version": ENGINE_STORAGE_VERSION,
        "groups": {},
        "thresholds": [],
        "runtime": {},
        "records": [],
        "m8": {},
    }
    data.update(kw)
    return data


class TestParseFile(unittest.TestCase):
    def test_parse_minimal_file(self):
        ef = parse_file(mk_file_dict())
        self.assertEqual(ef.version, ENGINE_STORAGE_VERSION)
        self.assertEqual(ef.groups, {})
        self.assertEqual(ef.thresholds, [])
        self.assertEqual(ef.runtime, {})
        self.assertEqual(ef.records, [])
        self.assertEqual(ef.m8, {"imported": {}, "dismissed": []})

    def test_parse_missing_sections_default(self):
        ef = parse_file({"version": 1})
        self.assertEqual(ef.groups, {})
        self.assertEqual(ef.m8["imported"], {})
        self.assertEqual(ef.m8["dismissed"], [])

    def test_parse_not_a_dict_raises(self):
        with self.assertRaises(ValueError):
            parse_file([])

    def test_parse_group_with_rules(self):
        g = validate_group(mk_group_raw("g1"))
        data = mk_file_dict(groups={
            "g1": {
                "name": "風扇",
                "enabled": True,
                "auto_master": False,
                "rules": serialize_group(g)["rules"],
            },
        })
        ef = parse_file(data)
        self.assertIn("g1", ef.groups)
        gs = ef.groups["g1"]
        self.assertEqual(gs.group_id, "g1")
        self.assertEqual(gs.name, "風扇")
        self.assertTrue(gs.enabled)
        self.assertFalse(gs.auto_master)
        self.assertEqual(len(gs.rules), 1)
        self.assertEqual(gs.rules[0].id, g.rules[0].id)

    def test_group_state_defaults(self):
        ef = parse_file(mk_file_dict(groups={"g1": {}}))
        gs = ef.groups["g1"]
        self.assertEqual(gs.name, "")
        self.assertTrue(gs.enabled)
        self.assertTrue(gs.auto_master)
        self.assertEqual(gs.rules, [])

    def test_locked_flag_roundtrip(self):
        # v0.7.4: locked survives storage parse → serialize → parse
        data = mk_file_dict(groups={
            "g1": {"name": "F", "enabled": True, "auto_master": True,
                   "locked": True, "rules": []},
        })
        ef = parse_file(data)
        self.assertTrue(ef.groups["g1"].locked)
        out = serialize_file(ef)
        self.assertTrue(out["groups"]["g1"]["locked"])
        ef2 = parse_file(out)
        self.assertTrue(ef2.groups["g1"].locked)

    def test_locked_defaults_false_when_missing(self):
        ef = parse_file(mk_file_dict(groups={"g2": {"name": "G", "rules": []}}))
        self.assertFalse(ef.groups["g2"].locked)

    def test_bad_rule_skipped_with_issue(self):
        """v0.4.3: one invalid rule is skipped + reported — it must never
        take the whole file down (the old raise-everything behavior was the
        2026-12-22 farm-loss mechanism)."""
        data = mk_file_dict(groups={"g1": {"rules": [{"name": ""}]}})
        ef = parse_file(data)
        self.assertIn("g1", ef.groups)
        self.assertEqual(ef.groups["g1"].rules, [])
        self.assertEqual(len(ef.parse_issues), 1)

    def test_bad_threshold_skipped_with_issue(self):
        """v0.4.3: invalid thresholds are skipped + reported, never fatal."""
        data = mk_file_dict(thresholds=[{"name": ""}])
        ef = parse_file(data)
        self.assertEqual(ef.thresholds, [])
        self.assertEqual(len(ef.parse_issues), 1)

    def test_groups_not_a_dict_raises(self):
        with self.assertRaises(ValueError):
            parse_file(mk_file_dict(groups=[]))


class TestRuntimeNormalization(unittest.TestCase):
    def test_missing_keys_filled(self):
        data = mk_file_dict(runtime={"r1": {"fired_count": 3}})
        ef = parse_file(data)
        row = ef.runtime["r1"]
        self.assertEqual(row["fired_count"], 3)
        self.assertIsNone(row["last_fired"])
        self.assertIsNone(row["prev"])
        self.assertIsNone(row["since"])
        self.assertFalse(row["fired_episode"])

    def test_wrong_typed_values_dropped_to_defaults(self):
        data = mk_file_dict(runtime={"r1": {"last_fired": "x",
                                            "fired_count": "y",
                                            "prev": 1,
                                            "fired_episode": "z"}})
        ef = parse_file(data)
        row = ef.runtime["r1"]
        self.assertIsNone(row["last_fired"])
        self.assertEqual(row["fired_count"], 0)
        self.assertIs(row["prev"], None)   # 1 is not a bool
        self.assertFalse(row["fired_episode"])

    def test_non_dict_row_dropped(self):
        data = mk_file_dict(runtime={"r1": 5, "r2": {"fired_count": 1}})
        ef = parse_file(data)
        self.assertNotIn("r1", ef.runtime)
        self.assertIn("r2", ef.runtime)

    def test_float_coercion(self):
        data = mk_file_dict(runtime={"r1": {"last_fired": 5, "since": 1.5}})
        ef = parse_file(data)
        self.assertEqual(ef.runtime["r1"]["last_fired"], 5.0)
        self.assertEqual(ef.runtime["r1"]["since"], 1.5)


class TestRecords(unittest.TestCase):
    def test_non_dict_records_dropped(self):
        data = mk_file_dict(records=[{"ts": 1}, "junk", 5])
        ef = parse_file(data)
        self.assertEqual(ef.records, [{"ts": 1}])

    def test_append_record_trims_to_cap(self):
        records = []
        for i in range(MAX_ENGINE_RECORDS + 50):
            append_record(records, {"ts": float(i), "n": i})
        self.assertEqual(len(records), MAX_ENGINE_RECORDS)
        self.assertEqual(records[0]["n"], 50)          # oldest dropped
        self.assertEqual(records[-1]["n"], MAX_ENGINE_RECORDS + 49)

    def test_append_record_empty(self):
        records = []
        append_record(records, {"ts": 1.0})
        self.assertEqual(records, [{"ts": 1.0}])


class TestSerializeRoundTrip(unittest.TestCase):
    def _sample(self):
        g = validate_group(mk_group_raw("g1"))
        groups = {"g1": GroupState(group_id="g1", name="遮陰", enabled=True,
                                   auto_master=False, rules=g.rules)}
        thresholds = [
            validate_threshold({"id": "th1", "name": "光照", "value": 24000,
                                "unit": "lx", "min": 0, "max": 120000,
                                "step": 100, "exported": True,
                                "entity_id": "number.th1"}),
            validate_threshold({"id": "th2", "name": "內部", "value": 5}),
        ]
        runtime = {"r1": new_runtime_entry()}
        runtime["r1"]["fired_count"] = 2
        records = [{"ts": 1.0, "rule_id": "r1", "lane": "judgment"}]
        m8 = {"imported": {"rc1": {"group_id": "g1", "imported_at": 9.0}},
              "dismissed": ["rc2"]}
        return EngineFile(groups=groups, thresholds=thresholds,
                          runtime=runtime, records=records, m8=m8)

    def test_round_trip(self):
        ef = self._sample()
        ef2 = parse_file(serialize_file(ef))
        self.assertEqual(ef2.groups, ef.groups)
        self.assertEqual(ef2.thresholds, ef.thresholds)
        self.assertEqual(ef2.runtime, ef.runtime)
        self.assertEqual(ef2.records, ef.records)
        self.assertEqual(ef2.m8, ef.m8)

    def test_serialize_is_plain_json(self):
        import json
        ef = self._sample()
        blob = json.dumps(serialize_file(ef))   # must not raise
        self.assertIn("th1", blob)

    def test_new_runtime_row_shape(self):
        row = new_runtime_entry()
        self.assertEqual(row, {"last_fired": None, "fired_count": 0,
                               "prev": None, "since": None,
                               "fired_episode": False})


class TestConstants(unittest.TestCase):
    def test_storage_key_prefix(self):
        self.assertEqual(engine_store.STORAGE_KEY_PREFIX,
                         "uninus_greenhouse_rule_engine_store_")

    def test_version(self):
        # v2: the ``demands`` section (M2-E shared-demand aggregates);
        # v3: the ``entity_groups`` section (named action-side member
        # lists); v4: the ``ops`` section (operation-audit ring,
        # v0.11.0). Older files parse leniently (missing section → default).
        self.assertEqual(ENGINE_STORAGE_VERSION, 4)


class TestOpsRing(unittest.TestCase):
    """v0.11.0 operation-audit ring: plain append + cap, NO aggregation
    (every attempt — including failures and repeats — is evidence;
    contrast ``append_record``'s repeat_count folding)."""

    def test_append_trims_to_cap_keeping_newest(self):
        cap = engine_store.MAX_ENGINE_OPS
        ops = []
        for i in range(cap + 10):
            engine_store.append_op_record(
                ops, {"ts": float(i), "op": "x", "result": "ok"})
        self.assertEqual(len(ops), cap)
        self.assertEqual(ops[0]["ts"], 10.0)
        self.assertEqual(ops[-1]["ts"], float(cap + 9))

    def test_identical_ops_are_not_aggregated(self):
        ops = []
        rec = {"ts": 1.0, "op": "thresholds_set_value", "result": "ok",
               "detail": {"threshold_id": "t1", "value": 5.0}}
        engine_store.append_op_record(ops, dict(rec))
        engine_store.append_op_record(ops, dict(rec))
        self.assertEqual(len(ops), 2)

    def test_parse_keeps_dict_rows_only_never_degrades(self):
        ef = engine_store.parse_file({"version": 4, "ops": [
            {"ts": 1.0, "op": "x", "result": "ok"}, "junk", 42, None]})
        self.assertEqual(len(ef.ops), 1)
        self.assertEqual(ef.parse_issues, [])

    def test_missing_ops_section_defaults_empty(self):
        ef = engine_store.parse_file({"version": 4, "groups": {}})
        self.assertEqual(ef.ops, [])

    def test_v3_file_migrates_with_empty_ops(self):
        ef = engine_store.parse_file({"version": 3, "groups": {}})
        self.assertEqual(ef.version, 4)
        self.assertEqual(ef.ops, [])

    def test_serialize_roundtrip(self):
        ef = engine_store.EngineFile(ops=[
            {"ts": 1.0, "op": "engine_import", "result": "ok",
             "detail": {"mode": "merge"}}])
        data = engine_store.serialize_file(ef)
        self.assertEqual(data["ops"], ef.ops)
        back = engine_store.parse_file(data)
        self.assertEqual(back.ops, ef.ops)


class TestEntityGroups(unittest.TestCase):
    def test_round_trip_v3(self):
        ef = EngineFile(entity_groups={
            "g1": {"id": "g1", "name": "全部上捲揚",
                   "members": ["cover.a", "cover.b"]}})
        data = serialize_file(ef)
        self.assertEqual(data["version"], ENGINE_STORAGE_VERSION)
        back = parse_file(data)
        self.assertEqual(back.entity_groups, ef.entity_groups)

    def test_lenient_v2_file_without_section(self):
        ef = parse_file({"version": 2, "groups": {}})
        self.assertEqual(ef.entity_groups, {})

    def test_missing_section_defaults_empty(self):
        ef = parse_file(mk_file_dict())
        self.assertEqual(ef.entity_groups, {})

    def test_garbage_rows_and_members_dropped(self):
        ef = parse_file({"entity_groups": {
            "g1": "junk",
            "g2": {"name": "x", "members": ["sensor.a", 7, None]},
            "g3": 42,
        }})
        self.assertEqual(set(ef.entity_groups), {"g2"})
        self.assertEqual(ef.entity_groups["g2"]["members"], ["sensor.a"])

    def test_serialize_is_plain_json(self):
        import json
        ef = EngineFile(entity_groups={
            "g1": {"id": "g1", "name": "群組", "members": ["switch.a"]}})
        blob = json.dumps(serialize_file(ef))
        self.assertIsInstance(json.loads(blob)["entity_groups"]["g1"]["members"], list)


class TestRunMarkerPersistence(unittest.TestCase):
    """Run markers must survive a core restart (M2-B design intent:
    "restart keeps elapsed"). ``_normalize_runtime_row`` used to drop
    them silently — fixed together with the per-member ``on_members``
    shape (decision ★10)."""

    def test_marker_keys_survive_round_trip(self):
        row = new_runtime_entry()
        row["fired_count"] = 3
        row["on_since"] = 100.0
        row["on_target"] = "cover.a"
        row["on_kind"] = "cover_open"
        row["on_members"] = {"cover.b": {"on_since": 101.0,
                                         "on_kind": "cover_open"}}
        ef = EngineFile(runtime={"r1": row})
        back = parse_file(serialize_file(ef))
        self.assertEqual(back.runtime["r1"], row)

    def test_junk_markers_dropped_leniently(self):
        ef = parse_file({"runtime": {"r1": {
            "on_since": "x", "on_target": 7, "on_kind": None,
            "on_members": {"cover.a": "junk",
                           5: {"on_since": 1.0, "on_kind": "cover_open"},
                           "cover.b": {"on_since": 2.0,
                                       "on_kind": "cover_open"}}}}})
        row = ef.runtime["r1"]
        self.assertNotIn("on_since", row)
        self.assertNotIn("on_target", row)
        self.assertNotIn("on_kind", row)
        self.assertEqual(row.get("on_members", {}),
                         {"cover.b": {"on_since": 2.0,
                                      "on_kind": "cover_open"}})


if __name__ == "__main__":
    unittest.main()


class TestRecordAggregation(unittest.TestCase):
    """Repeated identical records collapse into ONE annotated entry
    (repeat_count) within the aggregate window — 2026-12-22 user request."""

    def _rec(self, ts, **over):
        rec = {
            "ts": ts, "group_id": "g1", "group": "G", "rule_id": "r1",
            "rule": "R", "lane": "control", "edge": False,
            "cooldown_skipped": True,
            "conditions": [{"sensor": "s1", "current": 18.8}],
            "actions": [], "fired_count": 3,
        }
        rec.update(over)
        return rec

    def test_identical_within_window_collapses(self):
        recs = []
        for i in range(5):
            append_record(recs, self._rec(1000.0 + i * 15))
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["repeat_count"], 5)
        self.assertEqual(recs[0]["ts"], 1000.0)  # first occurrence kept

    def test_gap_beyond_window_starts_new_entry(self):
        recs = []
        append_record(recs, self._rec(1000.0))
        append_record(recs, self._rec(1000.0 + RECORD_AGGREGATE_WINDOW_SECONDS + 1))
        self.assertEqual(len(recs), 2)
        self.assertNotIn("repeat_count", recs[0])
        self.assertNotIn("repeat_count", recs[1])

    def test_different_content_not_aggregated(self):
        recs = []
        append_record(recs, self._rec(1000.0))
        append_record(recs, self._rec(1015.0, conditions=[{"sensor": "s1", "current": 18.9}]))
        append_record(recs, self._rec(1030.0, cooldown_skipped=False))
        append_record(recs, self._rec(1045.0, rule_id="r2"))
        self.assertEqual(len(recs), 4)

    def test_returns_effective_entry_on_aggregation(self):
        # v0.7.2: callers must mutate the RETURNED entry — a record-only
        # fire (D5 off) followed by a dispatched fire of identical content
        # folds into the old entry; the dispatch result has to land on the
        # buffer entry, not on an orphaned object.
        recs = []
        first = self._rec(1000.0)
        out1 = append_record(recs, first)
        self.assertIs(out1, first)
        second = self._rec(1015.0)  # identical content identity
        out2 = append_record(recs, second)
        self.assertIs(out2, first)
        self.assertIsNot(out2, second)
        self.assertEqual(len(recs), 1)
        self.assertEqual(first["repeat_count"], 2)
        first["actions"] = [{"kind": "cover_close", "target": "c.x",
                             "status": "executed"}]
        self.assertEqual(recs[0]["actions"][0]["status"], "executed")

    def test_returns_new_record_on_append(self):
        recs = []
        rec = self._rec(1000.0, rule_id="r9")
        out = append_record(recs, rec)
        self.assertIs(out, rec)
        self.assertIs(recs[-1], rec)

    def test_fired_count_and_display_names_excluded_from_identity(self):
        recs = []
        append_record(recs, self._rec(1000.0, fired_count=3, group="舊名", rule="舊規則"))
        append_record(recs, self._rec(1015.0, fired_count=4, group="新名", rule="新規則"))
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["repeat_count"], 2)

    def test_cutoff_verdict_participates_in_identity(self):
        recs = []
        append_record(recs, self._rec(1000.0, cutoff={"exceeded_by": 5.0},
                                      conditions=[], cooldown_skipped=False))
        append_record(recs, self._rec(1015.0, cutoff={"exceeded_by": 9.0},
                                      conditions=[], cooldown_skipped=False))
        self.assertEqual(len(recs), 2)

    def test_identical_cutoff_records_do_aggregate(self):
        recs = []
        for i in range(3):
            append_record(recs, self._rec(1000.0 + i * 10, cutoff={"exceeded_by": 5.0},
                                          conditions=[], cooldown_skipped=False))
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["repeat_count"], 3)

    def test_ring_cap_still_enforced_with_aggregation(self):
        recs = []
        for i in range(250):
            append_record(recs, self._rec(1000.0 + i * 10, rule_id=f"r{i}"))
        self.assertLessEqual(len(recs), MAX_ENGINE_RECORDS)

    def test_repeat_count_survives_store_roundtrip(self):
        recs = []
        append_record(recs, self._rec(1000.0))
        append_record(recs, self._rec(1015.0))
        parsed = _parse_records([dict(r) for r in recs])
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["repeat_count"], 2)


class TestStorageMigration(unittest.TestCase):
    """v0.4.3 upgrade-safety chain: versioned migrations, lenient row
    parsing, quarantine + write freeze (the 2026-12-22 farm-loss fix)."""

    VALID_RULE = {
        "id": "r1", "name": "R", "enabled": True, "trigger": "level",
        "cooldown": 0, "duration_seconds": 0,
        "conditions": {"logic": "all", "children": [
            {"kind": "state", "sensor": "sensor.x", "op": "eq", "value": "v"}]},
        "actions": [{"kind": "device_turn_on", "target": "switch.a",
                     "on_failure": "stop"}],
    }

    def _file(self, version=1, **extra):
        data = {
            "version": version,
            "groups": {"g1": {"name": "G", "enabled": True, "auto_master": True,
                              "rules": [dict(self.VALID_RULE)]}},
            "thresholds": [],
            "runtime": {},
            "records": [{"ts": 1.0, "group_id": "g1", "rule_id": "r1"}],
            "m8": {"imported": {}, "dismissed": []},
        }
        data.update(extra)
        return data

    def test_v1_file_migrates_and_survives(self):
        ef = parse_file(self._file(1))
        self.assertEqual(ef.version, ENGINE_STORAGE_VERSION)
        self.assertEqual(len(ef.groups), 1)
        self.assertEqual(len(ef.groups["g1"].rules), 1)
        self.assertEqual(len(ef.records), 1)
        self.assertEqual(ef.parse_issues, [])

    def test_v2_file_migrates(self):
        ef = parse_file(self._file(2, demands={}))
        self.assertEqual(ef.parse_issues, [])
        self.assertEqual(len(ef.groups["g1"].rules), 1)

    def test_newer_version_refused(self):
        with self.assertRaises(ValueError):
            parse_file(self._file(ENGINE_STORAGE_VERSION + 1))

    def test_unknown_old_version_refused(self):
        with self.assertRaises(ValueError):
            parse_file(self._file(0))

    def test_bad_rule_skipped_file_survives(self):
        data = self._file(ENGINE_STORAGE_VERSION)
        data["groups"]["g1"]["rules"] = [
            {"id": "bad", "name": ""},  # invalid → skipped + issue
            dict(self.VALID_RULE),
        ]
        ef = parse_file(data)
        self.assertEqual(len(ef.groups["g1"].rules), 1)
        self.assertEqual(len(ef.parse_issues), 1)
        self.assertIn("skipped", ef.parse_issues[0])

    def test_bad_group_state_skipped(self):
        data = self._file(ENGINE_STORAGE_VERSION)
        data["groups"]["bad"] = "not-a-dict"
        ef = parse_file(data)
        self.assertIn("g1", ef.groups)
        self.assertNotIn("bad", ef.groups)
        self.assertEqual(len(ef.parse_issues), 1)

    def test_bad_threshold_skipped(self):
        data = self._file(ENGINE_STORAGE_VERSION)
        data["thresholds"] = [{"id": "t1", "name": ""}]  # invalid → skipped
        ef = parse_file(data)
        self.assertEqual(len(ef.thresholds), 0)
        self.assertEqual(len(ef.parse_issues), 1)

    def test_structural_corruption_still_raises(self):
        data = self._file(ENGINE_STORAGE_VERSION)
        data["groups"] = "not-a-dict"
        with self.assertRaises(ValueError):
            parse_file(data)


class TestStoreFreezeGuard(unittest.TestCase):
    """v0.4.3: degraded loads quarantine the raw file and REFUSE saves —
    the unconditional unload flush can never overwrite good on-disk data
    with an empty/partial in-memory state again."""

    def _make(self, tmpdir, load_result, raise_on_load=False):
        class FakeConfig:
            def path(self, *parts):
                p = os.path.join(tmpdir, *parts)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                return p

        class FakeHass:
            config = FakeConfig()

            async def async_add_executor_job(self, fn, *args):
                return fn(*args)

        class FakeStore:
            def __init__(self, hass, minor, key):
                self.key = key
                self.saved = []
                self._data = load_result

            async def async_load(self):
                if raise_on_load:
                    raise RuntimeError("simulated Store failure")
                return self._data

            async def async_save(self, data):
                self.saved.append(data)

            async def async_remove(self):
                pass

        original = engine_store._EngineFileStore
        engine_store._EngineFileStore = FakeStore
        try:
            store = engine_store.EngineStore(FakeHass(), "eid1")
        finally:
            engine_store._EngineFileStore = original
        return store

    def test_clean_load_allows_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = {"version": ENGINE_STORAGE_VERSION, "groups": {},
                    "thresholds": [], "runtime": {}, "records": [],
                    "m8": {"imported": {}, "dismissed": []},
                    "demands": {}, "entity_groups": {}}
            store = self._make(tmp, good)
            ef = asyncio.run(store.async_load())
            self.assertFalse(store.degraded)
            asyncio.run(store.async_save(ef))
            self.assertEqual(len(store._store.saved), 1)

    def test_hard_corruption_freezes_and_quarantines(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp, {"version": 99, "groups": {}})
            ef = asyncio.run(store.async_load())
            self.assertTrue(store.degraded)
            self.assertIsNotNone(store.quarantine_path)
            self.assertTrue(os.path.exists(store.quarantine_path))
            asyncio.run(store.async_save(ef))
            self.assertEqual(len(store._store.saved), 0)  # REFUSED

    def test_dropped_rows_freeze_and_quarantines(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = {"version": ENGINE_STORAGE_VERSION,
                    "groups": {"g1": {"name": "G", "enabled": True,
                                      "auto_master": True,
                                      "rules": [{"id": "bad", "name": ""}]}},
                    "thresholds": [], "runtime": {}, "records": [],
                    "m8": {"imported": {}, "dismissed": []},
                    "demands": {}, "entity_groups": {}}
            store = self._make(tmp, data)
            ef = asyncio.run(store.async_load())
            self.assertTrue(store.degraded)  # dropped rows → freeze
            self.assertEqual(len(store.parse_issues), 1)
            self.assertIsNotNone(store.quarantine_path)
            asyncio.run(store.async_save(ef))
            self.assertEqual(len(store._store.saved), 0)

    def test_fresh_entry_not_degraded(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp, None)
            ef = asyncio.run(store.async_load())
            self.assertFalse(store.degraded)
            asyncio.run(store.async_save(ef))
            self.assertEqual(len(store._store.saved), 1)

    def test_reset_freeze_lifts_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp, {"version": 99})
            ef = asyncio.run(store.async_load())
            self.assertTrue(store.degraded)
            store.reset_freeze()
            self.assertFalse(store.degraded)
            asyncio.run(store.async_save(ef))
            self.assertEqual(len(store._store.saved), 1)


class TestEnvelopeNormalization(unittest.TestCase):
    """v0.4.4: the Store subclass normalizes older envelopes (1/2) instead
    of letting HA's default migrate hook raise on major-version mismatch —
    the confirmed farm-loss mechanism (E2E-reproduced on .223)."""

    def test_migrate_hook_returns_payload_unchanged(self):
        data = {"version": 1, "groups": {}, "thresholds": []}
        out = asyncio.run(
            engine_store._EngineFileStore._async_migrate_func(None, 1, 1, data)
        )
        self.assertEqual(out, data)

    def test_engine_store_uses_the_subclass(self):
        import inspect
        src = inspect.getsource(engine_store.EngineStore.__init__)
        self.assertIn("_EngineFileStore(", src)

    def test_store_raise_degrades_and_refuses_saves(self):
        with tempfile.TemporaryDirectory() as tmp:
            holder = TestStoreFreezeGuard()  # reuse the FakeHass/FakeStore builder
            store = holder._make(tmp, None, raise_on_load=True)
            ef = asyncio.run(store.async_load())
            self.assertTrue(store.degraded)
            asyncio.run(store.async_save(ef))
            self.assertEqual(len(store._store.saved), 0)


class TestEngineBackup(unittest.TestCase):
    """v0.5.0: periodic full-file backups — parseable snapshots, per-entry
    rotation, and the degraded-state guard (never enshrine a loss)."""

    def _make(self, tmpdir):
        class FakeConfig:
            def path(self, *parts):
                p = os.path.join(tmpdir, *parts)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                return p

        class FakeHass:
            config = FakeConfig()

            async def async_add_executor_job(self, fn, *args):
                return fn(*args)

        class FakeStore:
            def __init__(self, hass, minor, key):
                self.key = key

            async def async_load(self):
                return None

            async def async_save(self, data):
                pass

            async def async_remove(self):
                pass

        original = engine_store._EngineFileStore
        engine_store._EngineFileStore = FakeStore
        try:
            store = engine_store.EngineStore(FakeHass(), "eid1")
        finally:
            engine_store._EngineFileStore = original
        return store

    def test_backup_writes_parseable_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp)
            res = asyncio.run(store.async_backup(engine_store.EngineFile(), "bk", 5))
            self.assertIsNotNone(res)
            self.assertTrue(os.path.exists(res["path"]))
            self.assertIn("engine-eid1-", os.path.basename(res["path"]))
            with open(res["path"], encoding="utf-8") as fh:
                data = json.load(fh)
            ef2 = engine_store.parse_file(data)  # restorable round-trip
            self.assertEqual(ef2.version, engine_store.ENGINE_STORAGE_VERSION)
            self.assertEqual(ef2.parse_issues, [])

    def test_rotation_keeps_newest_n(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp)
            ef = engine_store.EngineFile()
            for _ in range(3):
                asyncio.run(store.async_backup(ef, "bk", 2))
                time.sleep(1.05)  # second-resolution stamps must differ
            directory = os.path.join(tmp, "bk")
            files = sorted(f for f in os.listdir(directory) if f.endswith(".json"))
            self.assertEqual(len(files), 2)
            self.assertTrue(all("engine-eid1-" in f for f in files))

    def test_rotation_never_touches_other_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp)
            ef = engine_store.EngineFile()
            asyncio.run(store.async_backup(ef, "bk", 5))
            directory = os.path.join(tmp, "bk")
            other = os.path.join(directory, "engine-OTHERENTRY-20200101-000000.json")
            with open(other, "w", encoding="utf-8") as fh:
                fh.write("{}")
            asyncio.run(store.async_backup(ef, "bk", 1))
            files = sorted(f for f in os.listdir(directory) if f.endswith(".json"))
            self.assertIn("engine-OTHERENTRY-20200101-000000.json", files)
            self.assertEqual(
                len([f for f in files if f.startswith("engine-eid1-")]), 1
            )

    def test_degraded_state_never_backed_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp)
            store._degraded = True
            res = asyncio.run(store.async_backup(engine_store.EngineFile(), "bk", 5))
            self.assertIsNone(res)
            directory = os.path.join(tmp, "bk")
            self.assertFalse(os.path.exists(directory) and os.listdir(directory))

    def test_parse_issues_state_never_backed_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp)
            store._parse_issues = ["group g1 rule #1: junk — rule skipped"]
            res = asyncio.run(store.async_backup(engine_store.EngineFile(), "bk", 5))
            self.assertIsNone(res)


class TestEngineBackupUI(unittest.TestCase):
    """v0.6.0: backup listing + download for the card UI — prefix filter,
    newest-first, and strict name validation (no traversal)."""

    def _make(self, tmpdir):
        class FakeConfig:
            def path(self, *parts):
                p = os.path.join(tmpdir, *parts)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                return p

        class FakeHass:
            config = FakeConfig()

            async def async_add_executor_job(self, fn, *args):
                return fn(*args)

        class FakeStore:
            def __init__(self, hass, minor, key):
                self.key = key

            async def async_load(self):
                return None

            async def async_save(self, data):
                pass

            async def async_remove(self):
                pass

        original = engine_store._EngineFileStore
        engine_store._EngineFileStore = FakeStore
        try:
            store = engine_store.EngineStore(FakeHass(), "eid1")
        finally:
            engine_store._EngineFileStore = original
        return store

    def test_listing_prefix_filter_and_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp)
            ef = engine_store.EngineFile()
            for _ in range(2):
                asyncio.run(store.async_backup(ef, "bk", 5))
                time.sleep(1.05)
            directory = os.path.join(tmp, "bk")
            with open(os.path.join(directory, "engine-OTHER-20200101-000000.json"), "w", encoding="utf-8") as fh:
                fh.write("{}")
            with open(os.path.join(directory, "notes.txt"), "w", encoding="utf-8") as fh:
                fh.write("x")
            rows = store.backup_listing("bk")
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(r["name"].startswith("engine-eid1-") for r in rows))
            self.assertGreaterEqual(rows[0]["mtime"], rows[1]["mtime"])
            self.assertTrue(all(r["size"] > 0 for r in rows))

    def test_listing_missing_dir_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp)
            self.assertEqual(store.backup_listing("no-such-dir"), [])

    def test_download_valid_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp)
            res = asyncio.run(store.async_backup(engine_store.EngineFile(), "bk", 5))
            name = os.path.basename(res["path"])
            got = asyncio.run(store.backup_download("bk", name))
            self.assertIsNotNone(got)
            data = json.loads(got["content"])
            self.assertEqual(data["version"], engine_store.ENGINE_STORAGE_VERSION)

    def test_download_refuses_traversal_and_shapes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make(tmp)
            res = asyncio.run(store.async_backup(engine_store.EngineFile(), "bk", 5))
            name = os.path.basename(res["path"])
            for bad in [
                "../secret.json",
                "engine-OTHER-20200101-000000.json",
                name + ".tmp",
                "engine-eid1-20200101-000000.json",  # pattern-ok but missing
                "",
                "engine-eid1-../x.json",
            ]:
                self.assertIsNone(
                    asyncio.run(store.backup_download("bk", bad)), f"refused? {bad!r}"
                )
