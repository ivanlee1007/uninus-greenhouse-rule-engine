"""Engine persistence — dedicated storage file, full-list replacement.

Groups' mutable state (enabled / auto_master / rules), thresholds, runtime
bookkeeping and the record ring buffer live in ONE versioned storage file
per entry — never in options or subentry data (OptionsFlow/subentry merge
semantics fight full-list replacement; registry writes on every switch
toggle would storm the update listener). Groups are storage-only objects
(keyed by their own uuid): one file is the single source of truth per
group, and the M8 import stays a pure storage write.

Shape (version 1)::

    {
      "version": 1,
      "groups": {"<group_id>": {"name": str, "enabled": bool,
                                 "auto_master": bool, "locked": bool,
                                 "rules": [<serialized rule>...]}},
      "thresholds": [<serialized threshold>...],
      "runtime": {"<rule_id>": {"last_fired", "fired_count", "prev",
                                 "since", "fired_episode"}},
      "records": [<record>...],            # oldest first, capped
      "m8": {"imported": {"<rc_entry_id>": {"group_id", "imported_at"}},
             "dismissed": ["<rc_entry_id>..."]}
    }

The ``m8`` section tracks rollup-causal import provenance (decision 1).
The M8 import feature is RETIRED (2026-12-22): the section is now inert —
kept so already-imported groups round-trip their history unchanged; only
the parse/serialize round-trip touches it.

Corrupt files degrade to empty state — never block setup (M8 precedent).
"""
from __future__ import annotations
import json
import os
import re
import time

import logging
from dataclasses import dataclass, field
from typing import Any

try:  # package import (runtime)
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.storage import Store
except ImportError:  # flat import — unit tests exercise the pure functions
    HomeAssistant = object  # type: ignore[assignment,misc]
    Store = object  # type: ignore[assignment,misc]

try:  # package import (runtime)
    from .const import DOMAIN
    from .engine import new_runtime_entry
    from .rules import (
        Rule,
        ThresholdItem,
        serialize_rule,
        serialize_threshold,
        validate_rule,
        validate_threshold,
    )
except ImportError:  # flat import — unit tests exercise the pure functions
    from const import DOMAIN  # type: ignore[no-redef]
    from engine import new_runtime_entry  # type: ignore[no-redef]
    from rules import (  # type: ignore[no-redef]
        Rule,
        ThresholdItem,
        serialize_rule,
        serialize_threshold,
        validate_rule,
        validate_threshold,
    )

_LOGGER = logging.getLogger(__name__)

ENGINE_STORAGE_VERSION = 4
STORAGE_KEY_PREFIX = f"{DOMAIN}_store_"
# Ring-buffer cap for hit records (the card's 紀錄 tab). Firing is
# episode/cooldown-gated, so growth is slow; 200 records ≈ 60 KB.
MAX_ENGINE_RECORDS = 200
# Ring-buffer cap for the operation-audit ring (v0.11.0, the card's 資料
# tab 操作稽核 section). Operator actions are far rarer than fires; 500
# entries ≈ months-to-years of memory at typical edit rates.
MAX_ENGINE_OPS = 500

# Aggregation window (2026-12-22): a record whose content identity matches
# the NEWEST identical record within this many seconds increments that
# entry's repeat_count instead of appending — repeated identical records
# (a long cooldown's suppression stream, judgment-lane re-fires) collapse
# into one annotated entry, keeping the ring buffer for distinct history.
RECORD_AGGREGATE_WINDOW_SECONDS = 300.0

# Fields excluded from the aggregation identity: the timestamp (each
# occurrence differs by design), the derived fired-count counter, the
# repeat counter itself, and the denormalized display names (group_id /
# rule_id are the keys — a group rename mid-run must not split it).
_RECORD_IDENTITY_EXCLUDED = ("ts", "fired_count", "repeat_count", "group", "rule")


@dataclass
class GroupState:
    """One group's full state, keyed by its group id.

    Groups are storage-only objects (not config subentries): name, toggles
    and rules live in ONE file so the M8 import (decision 1 — rules appear
    by default after install) is a pure storage write with no registry
    churn, and there is a single source of truth per group. The card is
    the management surface (same position as the M8 rules card).
    """

    group_id: str
    name: str = ""
    enabled: bool = True
    auto_master: bool = True
    locked: bool = False  # v0.7.4: group freeze flag (card-enforced guard)
    rules: list = field(default_factory=list)


@dataclass
class EngineFile:
    """The whole parsed storage file."""

    version: int = ENGINE_STORAGE_VERSION
    groups: dict = field(default_factory=dict)
    thresholds: list = field(default_factory=list)
    runtime: dict = field(default_factory=dict)
    records: list = field(default_factory=list)
    # v0.11.0: operation-audit ring — one entry per state-changing WS
    # operation (who/when/what/result). Survives replace-import (the very
    # operation being audited must not erase its evidence); restored from
    # backups like records. Oldest-first, capped at MAX_ENGINE_OPS.
    ops: list = field(default_factory=list)
    m8: dict = field(default_factory=lambda: {"imported": {}, "dismissed": []})
    # M2-E: shared-demand aggregates — target entity → {demand_on, armed,
    # members, suppressed_reported}. Leniently parsed like runtime rows.
    demands: dict = field(default_factory=dict)
    # v3: named entity groups for actuation actions — group_id →
    # {id, name, members: [entity_id...]}. Config (user-defined), but
    # parsed leniently like the other sections so v1/v2 files load.
    entity_groups: dict = field(default_factory=dict)
    # v0.4.3: rows the parser SKIPPED while loading (bad rule/threshold
    # rows, malformed group states). Non-empty → the store treats the load
    # as degraded: quarantine the raw file + freeze writes, because
    # writing this partial file back would destroy the skipped rows.
    parse_issues: list = field(default_factory=list)


# --------------------------------------------------------------------------
# Pure parsing / serialization (unit-testable, no HA)
# --------------------------------------------------------------------------

def _coerce_float(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def _normalize_runtime_row(raw: Any) -> dict | None:
    """One persisted runtime row → canonical shape; None = drop the row.

    Structural junk is dropped leniently (runtime rows are counters, not
    config): missing keys fall back to :func:`new_runtime_entry` defaults,
    wrong-typed values fall back per field.
    """
    if not isinstance(raw, dict):
        return None
    row = new_runtime_entry()
    last_fired = _coerce_float(raw.get("last_fired"))
    if last_fired is not None:
        row["last_fired"] = last_fired
    fired_count = raw.get("fired_count")
    if isinstance(fired_count, int) and not isinstance(fired_count, bool):
        row["fired_count"] = max(0, fired_count)
    prev = raw.get("prev")
    if isinstance(prev, bool):
        row["prev"] = prev
    since = _coerce_float(raw.get("since"))
    if since is not None:
        row["since"] = since
    fired_episode = raw.get("fired_episode")
    if isinstance(fired_episode, bool):
        row["fired_episode"] = fired_episode
    # Max-runtime run markers (M2-B design intent: "restart keeps
    # elapsed") — these used to be dropped silently on reload. Legacy
    # single-marker keys AND the per-member ``on_members`` shape
    # (entity groups, decision ★10). Lenient per-field coercion; junk
    # markers are dropped, never raise.
    on_since = _coerce_float(raw.get("on_since"))
    if on_since is not None:
        row["on_since"] = on_since
    on_target = raw.get("on_target")
    if isinstance(on_target, str) and on_target:
        row["on_target"] = on_target
    on_kind = raw.get("on_kind")
    if isinstance(on_kind, str) and on_kind:
        row["on_kind"] = on_kind
    members_raw = raw.get("on_members")
    if isinstance(members_raw, dict):
        members: dict = {}
        for target, mrow in members_raw.items():
            if not isinstance(target, str) or not target:
                continue
            if not isinstance(mrow, dict):
                continue
            ms = _coerce_float(mrow.get("on_since"))
            mk = mrow.get("on_kind")
            if ms is None or not isinstance(mk, str) or not mk:
                continue
            members[target] = {"on_since": ms, "on_kind": mk}
        if members:
            row["on_members"] = members
    return row


def _parse_groups(raw: Any, issues: list | None = None) -> dict[str, GroupState]:
    """Lenient per group/rule: a malformed group state or an invalid rule
    row is SKIPPED + reported in ``issues`` — never fatal for the file
    (v0.4.3). Only a non-object ``groups`` section itself stays fatal."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("groups section must be an object")
    groups: dict[str, GroupState] = {}
    for gid, graw in raw.items():
        if not isinstance(graw, dict):
            _issue(issues, f"group {gid}: state is not an object — group skipped")
            continue
        rules_raw: Any = graw.get("rules")
        if rules_raw is None:
            rules_raw = []
        if not isinstance(rules_raw, list):
            _issue(issues, f"group {gid}: rules is not a list — group skipped")
            continue
        rules = []
        for idx, rraw in enumerate(rules_raw):
            try:
                rules.append(validate_rule(rraw))
            except Exception as err:  # one bad rule must not kill the file
                _issue(issues, f"group {gid} rule #{idx + 1}: {err} — rule skipped")
        groups[str(gid)] = GroupState(
            group_id=str(gid),
            name=str(graw.get("name") or ""),
            enabled=bool(graw.get("enabled", True)),
            auto_master=bool(graw.get("auto_master", True)),
            locked=bool(graw.get("locked", False)),
            rules=rules,
        )
    return groups


def _parse_thresholds(raw: Any, issues: list | None = None) -> list[ThresholdItem]:
    """Lenient per row (v0.4.3): invalid thresholds are skipped + reported,
    never fatal for the file."""
    if not isinstance(raw, list):
        return []
    out: list[ThresholdItem] = []
    for idx, t in enumerate(raw):
        try:
            out.append(validate_threshold(t))
        except Exception as err:
            _issue(issues, f"threshold #{idx + 1}: {err} — skipped")
    return out


def _parse_runtime(raw: Any) -> dict[str, dict]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for rid, row in raw.items():
        normalized = _normalize_runtime_row(row)
        if normalized is not None:
            out[str(rid)] = normalized
    return out


def _parse_records(raw: Any) -> list[dict]:
    if not isinstance(raw, list):
        return []
    return [r for r in raw if isinstance(r, dict)]


def _parse_ops(raw: Any) -> list[dict]:
    """Operation-audit ring rows (v0.11.0) — lenient exactly like
    ``_parse_records``: keep dict rows, drop anything else SILENTLY.
    Audit data must never trip the degraded freeze (one corrupt ops row
    cannot hold the whole engine hostage)."""
    if not isinstance(raw, list):
        return []
    return [r for r in raw if isinstance(r, dict)]


def _normalize_demand_row(raw: Any) -> dict | None:
    """One persisted demand row → canonical shape; None = drop the row.

    Lenient like runtime rows (aggregates are state, not config):
    wrong-typed values fall back per field, junk member ids are filtered.
    """
    if not isinstance(raw, dict):
        return None
    demand_on = raw.get("demand_on")
    armed = raw.get("armed")
    suppressed = raw.get("suppressed_reported")
    members = raw.get("members")
    return {
        "demand_on": demand_on if isinstance(demand_on, bool) else False,
        "armed": armed if isinstance(armed, bool) else False,
        "members": (
            [str(m) for m in members if isinstance(m, str)]
            if isinstance(members, list) else []
        ),
        "suppressed_reported": (
            suppressed if isinstance(suppressed, bool) else False
        ),
    }


def _parse_demands(raw: Any) -> dict[str, dict]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for target, row in raw.items():
        normalized = _normalize_demand_row(row)
        if normalized is not None:
            out[str(target)] = normalized
    return out


def _parse_entity_groups(raw: Any) -> dict:
    """Lenient: missing/invalid section -> {} (v1/v2 files carry none).

    Entity groups are user config, but a junk row must never brick the
    whole storage file — rows that are not objects are dropped, non-str
    members are filtered, per-row coercion mirrors :func:`_parse_demands`.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for gid, row in raw.items():
        if not isinstance(row, dict):
            continue
        members = [str(m) for m in (row.get("members") or [])
                   if isinstance(m, str)]
        out[str(gid)] = {
            "id": str(gid),
            "name": str(row.get("name") or ""),
            "members": members,
        }
    return out


def _parse_m8(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raw = {}
    imported = raw.get("imported")
    if not isinstance(imported, dict):
        imported = {}
    dismissed = raw.get("dismissed")
    if not isinstance(dismissed, list):
        dismissed = []
    return {"imported": imported, "dismissed": [str(d) for d in dismissed]}


# --------------------------------------------------------------------------
# Versioned migrations (v0.4.3) — the upgrade-safety contract
# --------------------------------------------------------------------------
# Every structural change since M1 is an additive section, so each step only
# fills the default; the FRAMEWORK exists so future changes get an explicit,
# tested step instead of relying on lenient parsing. Files newer than the
# code (downgrade scenario) and unknown old versions are refused — they must
# never be parsed into a partial state.

def _migrate_1_to_2(data: dict) -> dict:
    """v1 → v2 (M2-E): shared-demand aggregates section added."""
    data.setdefault("demands", {})
    data["version"] = 2
    return data


def _migrate_2_to_3(data: dict) -> dict:
    """v2 → v3 (v0.4.0): named entity-groups section added."""
    data.setdefault("entity_groups", {})
    data["version"] = 3
    return data


def _migrate_3_to_4(data: dict) -> dict:
    """v3 → v4 (v0.11.0): operation-audit ring section added."""
    data.setdefault("ops", [])
    data["version"] = 4
    return data


STORAGE_MIGRATIONS: dict = {1: _migrate_1_to_2, 2: _migrate_2_to_3,
                            3: _migrate_3_to_4}


def migrate_file(data: Any) -> dict:
    """Bring a storage file up to ENGINE_STORAGE_VERSION, one step at a
    time. Raises ValueError on unknown/newer versions or a missing path."""
    if not isinstance(data, dict):
        raise ValueError("engine file must be an object")
    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        version = 1  # missing/garbage version → oldest known format
    if version > ENGINE_STORAGE_VERSION:
        raise ValueError(
            f"storage version {version} is newer than this code "
            f"({ENGINE_STORAGE_VERSION}) — refusing to parse (downgrade?)"
        )
    while version < ENGINE_STORAGE_VERSION:
        step = STORAGE_MIGRATIONS.get(version)
        if step is None:
            raise ValueError(f"no migration path from storage version {version}")
        data = step(dict(data))
        version = int(data.get("version", version + 1))
    return data


def _issue(issues, text: str) -> None:
    if issues is not None:
        issues.append(text)


def parse_file(data: Any) -> EngineFile:
    """Migrate + parse + validate the storage file.

    Structural corruption raises ValueError (the store then quarantines the
    raw file and freezes writes). Individual bad rows are SKIPPED and
    reported in ``parse_issues`` instead — one corrupt rule must never take
    the whole file down (the 2026-12-22 farm-loss mechanism)."""
    data = migrate_file(data)
    issues: list = []
    return EngineFile(
        version=ENGINE_STORAGE_VERSION,
        groups=_parse_groups(data.get("groups"), issues),
        thresholds=_parse_thresholds(data.get("thresholds"), issues),
        runtime=_parse_runtime(data.get("runtime")),
        records=_parse_records(data.get("records")),
        ops=_parse_ops(data.get("ops")),
        m8=_parse_m8(data.get("m8")),
        demands=_parse_demands(data.get("demands")),
        entity_groups=_parse_entity_groups(data.get("entity_groups")),
        parse_issues=issues,
    )


def serialize_file(engine_file: EngineFile) -> dict:
    """Plain-JSON shape of the storage file (json.dumps-safe)."""
    return {
        "version": ENGINE_STORAGE_VERSION,
        "groups": {
            gid: {
                "name": gs.name,
                "enabled": gs.enabled,
                "auto_master": gs.auto_master,
                "locked": gs.locked,
                "rules": [serialize_rule(r) for r in gs.rules],
            }
            for gid, gs in engine_file.groups.items()
        },
        "thresholds": [serialize_threshold(t) for t in engine_file.thresholds],
        "runtime": {rid: dict(row) for rid, row in engine_file.runtime.items()},
        "records": [dict(r) for r in engine_file.records],
        "ops": [dict(r) for r in engine_file.ops],
        "m8": {
            "imported": dict(engine_file.m8.get("imported") or {}),
            "dismissed": list(engine_file.m8.get("dismissed") or []),
        },
        "demands": {
            target: dict(row) for target, row in engine_file.demands.items()
        },
        "entity_groups": {
            gid: {
                "id": gid,
                "name": str(row.get("name") or ""),
                "members": [str(m) for m in (row.get("members") or [])],
            }
            for gid, row in engine_file.entity_groups.items()
        },
    }


def _record_identity(record: dict) -> str:
    """Content identity for aggregation — everything except the excluded
    volatile/derived fields (see ``_RECORD_IDENTITY_EXCLUDED``). Cutoff
    verdicts, condition snapshots and action results all participate."""
    payload = {k: v for k, v in record.items()
               if k not in _RECORD_IDENTITY_EXCLUDED}
    return json.dumps(payload, sort_keys=True, default=str)


def append_record(records: list, record: dict,
                  *, window: float = RECORD_AGGREGATE_WINDOW_SECONDS) -> dict:
    """Append one hit record (oldest first) and trim to the ring cap.

    Aggregation: when the newest record with the same content identity is
    within ``window`` seconds, the new record increments that entry's
    ``repeat_count`` instead of appending. Records are chronological, so
    the first (newest) identity match decides — an older match is
    unreachable (the gap only grows). ``repeat_count`` is written only
    above 1; ``_parse_records`` passes it through untouched.

    Returns the entry that now lives in the ring buffer: the existing
    entry when aggregated (repeat_count already bumped), else the record
    just appended. Callers that mutate the record afterwards — the
    executor replacing action entries with live dispatch results — MUST
    mutate the returned entry. Mutating the input after aggregation would
    land on an orphan no buffer holds: v0.7.2 fixed exactly that, a
    record-only fire (D5 off) followed within the window by a dispatched
    fire of identical content folded into the old entry while the
    dispatch result vanished from the audit trail.
    """
    ident = _record_identity(record)
    for existing in reversed(records):
        if _record_identity(existing) != ident:
            continue
        gap = float(record.get("ts", 0)) - float(existing.get("ts", 0))
        if 0 <= gap <= window:
            existing["repeat_count"] = int(existing.get("repeat_count", 1)) + 1
            return existing
        break
    records.append(record)
    if len(records) > MAX_ENGINE_RECORDS:
        del records[: len(records) - MAX_ENGINE_RECORDS]
    return record


def append_op_record(ops: list, record: dict) -> dict:
    """Append one operation-audit entry and trim to the ring cap (v0.11.0).

    NO aggregation — deliberately unlike :func:`append_record`: every
    attempt must survive as evidence, including failures (claim_conflict
    denials) and identical repeats (double-clicks). Evidence that folds
    itself away is no evidence (2026-12-25 production incident).
    Oldest-first; cap ``MAX_ENGINE_OPS``.
    """
    ops.append(record)
    if len(ops) > MAX_ENGINE_OPS:
        del ops[: len(ops) - MAX_ENGINE_OPS]
    return record


# --------------------------------------------------------------------------
# HA storage wrapper
# --------------------------------------------------------------------------

def _write_text(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


class _EngineFileStore(Store):
    """Store subclass — envelope-version upgrades must never brick loads.

    HA's Store (2026.12+) treats the constructor ``version`` as the
    envelope MAJOR version: on a mismatch it calls ``_async_migrate_func``,
    whose default raises NotImplementedError — and the load RAISES for any
    major-version difference. Earlier builds of this integration wrote
    envelopes 1/2/3 (one per ENGINE_STORAGE_VERSION bump), so every bump
    raised on real data files — the 2026-12-22 farm-loss mechanism
    (reproduced E2E on .223: a v1 file written by v0.3.0-rc1 failed to
    load under v0.4.3 → degraded → empty).

    The override returns the payload unchanged: HA re-saves it under the
    current envelope (one-time normalization). The engine's own schema
    migration lives INSIDE the payload (``version`` field + parse_file /
    migrate_file) and is unit-tested independently of HA's Store.

    KEEP THIS OVERRIDE IN EVERY FUTURE VERSION that bumps
    ENGINE_STORAGE_VERSION — removing it re-introduces the brick.
    """

    async def _async_migrate_func(self, old_major_version, old_minor_version, old_data):
        """Envelope normalization only — payload schema migration is
        parse_file's job (migrate_file inside the payload)."""
        return old_data


class EngineStore:
    """Per-entry engine file: load / atomic full-file save.

    Upgrade-safety chain (v0.4.3): a load that fails hard or drops rows
    marks the store DEGRADED — the raw file is quarantined for recovery and
    EVERY save is refused (single chokepoint: all five trigger paths —
    debounced saves and the unconditional unload flush — go through
    ``async_save``). Without the freeze, a degraded load followed by any
    reload would overwrite good on-disk data with the empty in-memory
    state (the 2026-12-22 farm-loss mechanism). The freeze lifts only via
    ``reset_freeze`` — an explicit operator action."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._store = _EngineFileStore(
            hass, ENGINE_STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}{entry_id}"
        )
        self._degraded = False
        self._parse_issues: list = []
        self._quarantine_path: str | None = None

    @property
    def degraded(self) -> bool:
        return self._degraded

    @property
    def parse_issues(self) -> list:
        return list(self._parse_issues)

    @property
    def quarantine_path(self) -> str | None:
        return self._quarantine_path

    async def async_load(self) -> EngineFile:
        """Return the parsed file; corrupt/missing → empty (never raises).

        On a hard parse failure or any dropped row the store goes DEGRADED:
        the raw bytes are quarantined and saves are frozen."""
        self._degraded = False
        self._parse_issues = []
        self._quarantine_path = None
        try:
            data = await self._store.async_load()
        except Exception:
            _LOGGER.error(
                "Could not load engine file for entry %s — writes frozen",
                self._entry_id, exc_info=True,
            )
            self._degraded = True
            # The Store raised before handing us data — quarantine the raw
            # file off disk anyway (v0.4.4: this path had no quarantine).
            self._quarantine_path = await self._quarantine_file()
            return EngineFile()
        if data is None:
            return EngineFile()  # fresh entry — nothing to protect
        try:
            engine_file = parse_file(data)
        except ValueError as err:
            self._quarantine_path = await self._quarantine(data)
            _LOGGER.error(
                "Engine file for entry %s cannot be parsed (%s) — writes "
                "frozen; raw file quarantined at %s",
                self._entry_id, err, self._quarantine_path,
            )
            self._degraded = True
            return EngineFile()
        if engine_file.parse_issues:
            self._parse_issues = list(engine_file.parse_issues)
            self._quarantine_path = await self._quarantine(data)
            for issue in engine_file.parse_issues:
                _LOGGER.warning("Engine file entry %s: %s", self._entry_id, issue)
            _LOGGER.error(
                "Engine file for entry %s loaded with %d dropped row(s) — "
                "writes frozen to protect the on-disk data; raw file "
                "quarantined at %s",
                self._entry_id, len(engine_file.parse_issues),
                self._quarantine_path,
            )
            self._degraded = True
        return engine_file

    async def async_save(self, engine_file: EngineFile) -> None:
        """Atomic full-file replacement — REFUSED while degraded.

        After a failed/partial load the in-memory file is not the whole
        truth; writing it back would destroy the skipped on-disk rows."""
        if self._degraded:
            _LOGGER.error(
                "Refusing to save engine file for entry %s — storage "
                "degraded, writes frozen (see storage_health)",
                self._entry_id,
            )
            return
        await self._store.async_save(serialize_file(engine_file))

    def reset_freeze(self) -> None:
        """Lift a degraded freeze (explicit operator action, WS-gated).

        The NEXT save then overwrites the on-disk file with the current
        in-memory state — irreversible for whatever the parse dropped; the
        quarantine copy (if any) remains the recovery material."""
        self._degraded = False
        self._parse_issues = []

    async def _quarantine_file(self) -> str | None:
        """Best-effort quarantine when Store.async_load itself raised —
        read the raw file off disk (the Store never handed us data)."""
        try:
            src = self._store.path
        except Exception:
            return None
        try:
            def _read():
                with open(src, "r", encoding="utf-8") as fh:
                    return fh.read()

            text = await self._hass.async_add_executor_job(_read)
            name = (
                f"{STORAGE_KEY_PREFIX}{self._entry_id}"
                f".quarantine-{int(time.time())}.json"
            )
            path = self._hass.config.path(".storage", name)
            await self._hass.async_add_executor_job(_write_text, path, text)
            return path
        except Exception:
            _LOGGER.warning(
                "Could not quarantine engine file for entry %s",
                self._entry_id, exc_info=True,
            )
            return None

    async def _quarantine(self, raw: Any) -> str | None:
        """Best-effort copy of the raw (unparsed) file for recovery."""
        try:
            name = (
                f"{STORAGE_KEY_PREFIX}{self._entry_id}"
                f".quarantine-{int(time.time())}.json"
            )
            path = self._hass.config.path(".storage", name)
            text = json.dumps(raw, ensure_ascii=False)
            await self._hass.async_add_executor_job(_write_text, path, text)
            return path
        except Exception:
            _LOGGER.warning(
                "Could not quarantine engine file for entry %s",
                self._entry_id, exc_info=True,
            )
            return None

    async def async_backup(self, engine_file: EngineFile, backup_dir: str,
                           keep: int) -> dict | None:
        """Snapshot the ENTIRE engine file to ``backup_dir`` (v0.5.0).

        The backup payload is ``serialize_file`` output — directly
        ``parse_file``-able, i.e. restorable. Rotation keeps the newest
        ``keep`` snapshots PER ENTRY (filename prefix ``engine-<entry_id>-``
        so one entry's rotation never touches another's files). Atomic
        write (tmp + os.replace).

        Guard: a degraded/partial load is NEVER backed up — the in-memory
        file would enshrine the loss and rotate good snapshots out.

        Returns ``{"path", "kept"}`` or None when skipped/failed."""
        if self._degraded or self._parse_issues:
            _LOGGER.warning(
                "Backup skipped for entry %s — storage degraded/partial; "
                "backing it up would enshrine a loss",
                self._entry_id,
            )
            return None
        try:
            payload = serialize_file(engine_file)
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
            directory = self._hass.config.path(backup_dir)
            path = os.path.join(directory, f"engine-{self._entry_id}-{stamp}.json")

            def _write() -> int:
                os.makedirs(directory, exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                os.replace(tmp, path)
                n_keep = max(1, int(keep))
                prefix = f"engine-{self._entry_id}-"
                files = sorted(
                    f for f in os.listdir(directory)
                    if f.startswith(prefix) and f.endswith(".json")
                )
                for old in files[:-n_keep]:
                    try:
                        os.unlink(os.path.join(directory, old))
                    except OSError:
                        pass
                return len(files[-n_keep:])

            kept = await self._hass.async_add_executor_job(_write)
            _LOGGER.info(
                "Engine backup for entry %s written: %s (%d kept)",
                self._entry_id, path, kept,
            )
            return {"path": path, "kept": kept}
        except Exception:
            _LOGGER.warning(
                "Engine backup failed for entry %s", self._entry_id, exc_info=True
            )
            return None

    def backup_listing(self, backup_dir: str) -> list:
        """This entry's backup files, newest first (v0.6.0 card UI).

        Only ``engine-<entry_id>-<stamp>.json`` files in ``backup_dir`` —
        nothing else is ever listed. Returns [{"name", "size", "mtime"}],
        newest first, capped at 50. Sync + cheap: a small directory.
        """
        try:
            directory = self._hass.config.path(backup_dir)
            prefix = f"engine-{self._entry_id}-"
            rows = []
            for name in os.listdir(directory):
                if not (name.startswith(prefix) and name.endswith(".json")):
                    continue
                try:
                    st = os.stat(os.path.join(directory, name))
                except OSError:
                    continue
                rows.append({"name": name, "size": st.st_size,
                             "mtime": st.st_mtime})
            rows.sort(key=lambda r: r["mtime"], reverse=True)
            return rows[:50]
        except Exception:
            return []

    async def backup_download(self, backup_dir: str, name: str):
        """Read one backup file for download (v0.6.0).

        The name must match ``engine-<entry_id>-<YYYYmmdd-HHMMSS>.json``
        EXACTLY — no separators, no traversal, nothing else; >10 MB is
        refused. Returns {"name", "content"} or None.
        """
        pattern = rf"engine-{self._entry_id}-\d{{8}}-\d{{6}}\.json"
        if not re.fullmatch(pattern, name or ""):
            _LOGGER.warning("Backup download refused: bad name %r", name)
            return None
        try:
            path = os.path.join(self._hass.config.path(backup_dir), name)
            if os.path.getsize(path) > 10 * 1024 * 1024:
                return None
            text = await self._hass.async_add_executor_job(_read_text, path)
            return {"name": name, "content": text}
        except Exception:
            _LOGGER.warning(
                "Backup download failed for %s", name, exc_info=True
            )
            return None

    async def async_remove(self) -> None:
        """Delete the storage file (entry removal — zero-residue cleanup).

        A missing file is not an error; HA's Store.async_remove already
        tolerates it, but the guard keeps unusual backends from raising.
        """
        try:
            await self._store.async_remove()
        except Exception:
            _LOGGER.warning(
                "Could not remove engine storage for entry %s",
                self._entry_id, exc_info=True,
            )