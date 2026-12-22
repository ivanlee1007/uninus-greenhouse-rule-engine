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
                                 "auto_master": bool,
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

ENGINE_STORAGE_VERSION = 3
STORAGE_KEY_PREFIX = f"{DOMAIN}_store_"
# Ring-buffer cap for hit records (the card's 紀錄 tab). Firing is
# episode/cooldown-gated, so growth is slow; 200 records ≈ 60 KB.
MAX_ENGINE_RECORDS = 200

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
    rules: list = field(default_factory=list)


@dataclass
class EngineFile:
    """The whole parsed storage file."""

    version: int = ENGINE_STORAGE_VERSION
    groups: dict = field(default_factory=dict)
    thresholds: list = field(default_factory=list)
    runtime: dict = field(default_factory=dict)
    records: list = field(default_factory=list)
    m8: dict = field(default_factory=lambda: {"imported": {}, "dismissed": []})
    # M2-E: shared-demand aggregates — target entity → {demand_on, armed,
    # members, suppressed_reported}. Leniently parsed like runtime rows.
    demands: dict = field(default_factory=dict)
    # v3: named entity groups for actuation actions — group_id →
    # {id, name, members: [entity_id...]}. Config (user-defined), but
    # parsed leniently like the other sections so v1/v2 files load.
    entity_groups: dict = field(default_factory=dict)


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


def _parse_groups(raw: Any) -> dict[str, GroupState]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("groups section must be an object")
    groups: dict[str, GroupState] = {}
    for gid, graw in raw.items():
        if not isinstance(graw, dict):
            raise ValueError(f"group {gid} state must be an object")
        if "rules" not in graw:
            rules_raw: Any = []
        else:
            rules_raw = graw["rules"]
            if not isinstance(rules_raw, list):
                raise ValueError(f"group {gid} rules must be a list")
        groups[str(gid)] = GroupState(
            group_id=str(gid),
            name=str(graw.get("name") or ""),
            enabled=bool(graw.get("enabled", True)),
            auto_master=bool(graw.get("auto_master", True)),
            rules=[validate_rule(r) for r in rules_raw],
        )
    return groups


def _parse_thresholds(raw: Any) -> list[ThresholdItem]:
    if not isinstance(raw, list):
        return []
    return [validate_threshold(t) for t in raw]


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


def parse_file(data: Any) -> EngineFile:
    """Parse + validate the storage file; raises ValueError on malformed
    structural content (the store degrades to empty on any ValueError)."""
    if not isinstance(data, dict):
        raise ValueError("engine file must be an object")
    version = data.get("version", ENGINE_STORAGE_VERSION)
    if not isinstance(version, int) or isinstance(version, bool):
        version = ENGINE_STORAGE_VERSION
    return EngineFile(
        version=version,
        groups=_parse_groups(data.get("groups")),
        thresholds=_parse_thresholds(data.get("thresholds")),
        runtime=_parse_runtime(data.get("runtime")),
        records=_parse_records(data.get("records")),
        m8=_parse_m8(data.get("m8")),
        demands=_parse_demands(data.get("demands")),
        entity_groups=_parse_entity_groups(data.get("entity_groups")),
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
                "rules": [serialize_rule(r) for r in gs.rules],
            }
            for gid, gs in engine_file.groups.items()
        },
        "thresholds": [serialize_threshold(t) for t in engine_file.thresholds],
        "runtime": {rid: dict(row) for rid, row in engine_file.runtime.items()},
        "records": [dict(r) for r in engine_file.records],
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
                  *, window: float = RECORD_AGGREGATE_WINDOW_SECONDS) -> None:
    """Append one hit record (oldest first) and trim to the ring cap.

    Aggregation: when the newest record with the same content identity is
    within ``window`` seconds, the new record increments that entry's
    ``repeat_count`` instead of appending. Records are chronological, so
    the first (newest) identity match decides — an older match is
    unreachable (the gap only grows). ``repeat_count`` is written only
    above 1; ``_parse_records`` passes it through untouched.
    """
    ident = _record_identity(record)
    for existing in reversed(records):
        if _record_identity(existing) != ident:
            continue
        gap = float(record.get("ts", 0)) - float(existing.get("ts", 0))
        if 0 <= gap <= window:
            existing["repeat_count"] = int(existing.get("repeat_count", 1)) + 1
            return
        break
    records.append(record)
    if len(records) > MAX_ENGINE_RECORDS:
        del records[: len(records) - MAX_ENGINE_RECORDS]


# --------------------------------------------------------------------------
# HA storage wrapper
# --------------------------------------------------------------------------

class EngineStore:
    """Per-entry engine file: load / atomic full-file save."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._entry_id = entry_id
        self._store = Store(
            hass, ENGINE_STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}{entry_id}"
        )

    async def async_load(self) -> EngineFile:
        """Return the parsed file; corrupt/missing → empty (never raises)."""
        try:
            data = await self._store.async_load()
        except Exception:
            _LOGGER.warning(
                "Could not load engine file for entry %s",
                self._entry_id, exc_info=True,
            )
            return EngineFile()
        if data is None:
            return EngineFile()
        try:
            return parse_file(data)
        except ValueError:
            _LOGGER.warning(
                "Engine file for entry %s corrupted; starting empty",
                self._entry_id,
            )
            return EngineFile()

    async def async_save(self, engine_file: EngineFile) -> None:
        """Atomic full-file replacement."""
        await self._store.async_save(serialize_file(engine_file))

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