"""HA-coupled runtime shell (M1) — storage, dispatch, audit.

The pure semantics live in ``rules`` / ``engine`` / ``engine_runtime``; this
module is the thin Home Assistant shell that drives them:

- owns the per-entry engine file (``EngineStore`` / ``EngineFile``) and
  persists it (debounced on fires, immediate on config changes, flushed on
  unload — the M4 lesson: never lose the tail of a burst);
- subscribes to every referenced entity (condition sensors, entity targets,
  exported/adopted threshold surfaces) and dispatches a state change to the
  AFFECTED groups only (``affected_groups`` — requirement 4);
- a self-rescheduling convergence tick re-evaluates everything every
  ``CONVERGENCE_TICK_SECONDS`` — covers missed events and duration/cooldown
  elapse between events, and reaps user-deleted entities;
- fire side effects (M1 READ PATH): ring-buffer record + ``rule_fired`` bus
  event + entity refresh. No device is ever driven — that is M2, behind the
  D5 switch (``actuation_enabled`` entry option, default OFF); state-aware
  re-assertion (``reassert_enabled`` entry option, default OFF since
  v0.14.0 — opt-in during the dual-control transition) lets a latched rule
  re-fire when its drive target sits in the settled wrong state;
- config mutations (group/rule/threshold save/delete, threshold value write,
  dry run, export/import) for the WS surface, each atomic (validate first,
  mutate second);
- the rollup-causal M8 bridge (decision 1) is RETIRED (2026-12-22): groups
  imported earlier stay as regular groups; the storage ``m8`` provenance
  section is kept inert (round-trips unchanged).

Entity coordination follows the v0.4.1 lesson: persistent per-id maps,
remove/add only what truly changed, a grace window before re-creating an
entity the user deleted (a freshly added entity is not hass-ready yet, so
remove+add of a LIVE stable unique_id within one tick races the registry and
drops it).
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import time
from datetime import timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)

from .const import (
    CONVERGENCE_TICK_SECONDS,
    CONF_ACTUATION_ENABLED,
    CONF_BACKUP_DIR,
    CONF_BACKUP_ENABLED,
    CONF_BACKUP_INTERVAL_MINUTES,
    CONF_BACKUP_KEEP,
    CONF_REASSERT_ENABLED,
    DEFAULT_BACKUP_DIR,
    DEFAULT_BACKUP_INTERVAL_MINUTES,
    DEFAULT_BACKUP_KEEP,
    DOMAIN,
    EVENT_RULE_FIRED,
    REBUILD_REFRESH_DELAY,
    SAVE_DEBOUNCE_SECONDS,
    clamp_int_option,
)
from .engine import (
    build_sensor_index,
    control_targets,
    evaluate_group,
    group_sensors,
    new_runtime_entry,
    rule_level_match,
)
from .engine_runtime import (
    UnknownEntityGroupError,
    affected_groups,
    build_op_record,
    build_record,
    build_test_hit,
    build_threshold_index,
    check_entity_group_refs,
    entity_group_references,
    evaluate_entry,
    group_from_state,
    pre_import_snapshot,
    prune_runtime,
    prune_test_fires,
    reset_group_history,
    resolve_threshold_values,
    runtime_views,
    serialize_hit,
    structural_faults,
    suppressed_hits,
)
from .engine_store import (
    ENGINE_STORAGE_VERSION,
    EngineFile,
    EngineStore,
    GroupState,
    append_op_record,
    append_record,
    parse_file,
)
from .executor import (
    demand_members,
    find_claim_conflicts,
    find_save_conflicts,
    format_claim_conflicts,
    restart_disarm_state,
    target_claims,
)
from .ha_executor import EntryExecutor
from .rules import (
    parse_engine,
    rule_lane,
    merge_engine,
    merge_entity_groups,
    new_id,
    select_export,
    serialize_engine,
    serialize_entity_group,
    serialize_group,
    serialize_threshold,
    validate_engine,
    validate_entity_group,
    validate_group,
    validate_threshold,
)

_LOGGER = logging.getLogger(__name__)

# Shown on sensors/WS so a consumer can see the evaluation model without
# reading the card source (M8 parity: the executor carried a semantics string).
SEMANTICS = (
    "dual-lane: control lane is a first-match firewall scoped per drive "
    "target (v0.7.0: a control rule is shadowed only when its actuation "
    "targets — entity groups expand to members — overlap an earlier "
    "matched rule's; disjoint targets all fire); judgment lane evaluates "
    "every rule; fires are episode- and cooldown-gated; M2 dispatches "
    "action sequences behind the D5 switch + group auto_master, verifies "
    "feedback and cuts over-long runs (max-runtime); M2-E aggregates "
    "shared demands (OR over member rules, gated freeze, restart disarms "
    "— never auto re-enables)"
)


class AdoptedThresholdError(Exception):
    """A threshold adopted from rollup-causal — written via its own entity."""


class ClaimConflictError(ValueError):
    """Cross-group actuation target conflict (plan §4.6 exclusivity):
    one drive target belongs to one owning group."""


class EntityGroupInUseError(ValueError):
    """An entity group is still referenced by rule actions (decision ★2):
    deletion is refused until the references are gone. ``references``
    carries the (group_name, rule_name) list for the card's notice."""

    def __init__(self, group_id: str, references: list):
        self.group_id = group_id
        self.references = list(references)
        detail = "; ".join(
            f"{gname} / {rname}" for gname, rname in self.references)
        super().__init__(
            f"entity group {group_id} is still referenced by: {detail} "
            "— remove those references first")


def engine_threshold_unique_id(entry_id: str, threshold_id: str) -> str:
    """Stable identity for an engine-owned exported threshold entity (uuid5).

    Same scheme shape as rollup-causal's ``rule_threshold_unique_id`` but
    under the engine's domain, so the two integrations never collide.
    """
    return uuid5(
        NAMESPACE_URL, f"{DOMAIN}:threshold:{entry_id}:{threshold_id}"
    ).hex


_MANIFEST_VERSION: str | None = None


def _engine_version() -> str:
    """Integration version from manifest.json (cached at first call).

    The manifest ships beside the code, so this is the authoritative
    runtime version for the card's about-tab display (v0.9.2)."""
    global _MANIFEST_VERSION
    if _MANIFEST_VERSION is None:
        try:
            path = os.path.join(os.path.dirname(__file__), "manifest.json")
            with open(path, encoding="utf-8") as fh:
                _MANIFEST_VERSION = str(json.load(fh).get("version") or "unknown")
        except Exception:  # pragma: no cover — the manifest always ships
            _MANIFEST_VERSION = "unknown"
    return _MANIFEST_VERSION


class RuleRuntime:
    """Per-entry engine shell: file, subscriptions, dispatch, audit, bridge."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry,
        store: EngineStore, engine_file: EngineFile,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._store = store
        self._file = engine_file
        self._running = False
        self._unsub_state: Any = None
        # v0.5.0 auto-backup: interval unsub + last result (storage_health)
        self._backup_unsub: Any = None
        self._last_backup: dict | None = None
        self._tick_unsub: Any = None
        self._save_unsub: Any = None
        self._refresh_unsub: Any = None
        self._entry_data = hass.data.setdefault(DOMAIN, {}).setdefault(
            entry.entry_id, {}
        )
        self._entry_data["engine_runtime"] = self
        # Persistent per-id entity maps (v0.4.1 lesson — see _rebuild_entities).
        self._entry_data.setdefault("rule_entities", {})
        self._entry_data.setdefault("group_entities", {})
        self._entry_data.setdefault("fault_entities", {})
        self._entry_data.setdefault("threshold_entities", {})
        self._entry_data.setdefault("auto_master_entities", {})
        self._entry_data.setdefault("demand_entities", {})
        # M2 executor shell — dispatch/feedback/cutoffs; every decision
        # lives in the pure executor core, this is the thin HA side.
        self._executor = EntryExecutor(self)
        # v0.8.0 test-fire registry (card 實測 button): IN-MEMORY ONLY —
        # never persisted, never exported, dies with the runtime. Bounded
        # by prune_test_fires (oldest finished entries evicted first).
        self._test_fires: dict = {}

    # ----------------------------------------------------------- properties
    @property
    def semantics(self) -> str:
        return SEMANTICS

    @property
    def actuation_enabled(self) -> bool:
        """D5 (entry option, default OFF). M1 surfaces it; M2 gates with it."""
        return bool((self._entry.options or {}).get(CONF_ACTUATION_ENABLED, False))

    @property
    def reassert_enabled(self) -> bool:
        """State-aware re-assertion (entry option, default OFF — v0.14.0;
        v0.13.0 shipped default ON).

        When a control rule's condition keeps matching but its drive target
        sits in the settled wrong state (manual/legacy intervention), the
        engine may re-fire that rule — gated by its own duration/cooldown —
        to restore the rule's intent. OFF (the default) restores the
        v0.12.0 episode-latch behavior exactly.
        """
        return bool(
            (self._entry.options or {}).get(CONF_REASSERT_ENABLED, False)
        )

    # ------------------------------------------------- auto-backup (v0.5.0)
    @property
    def backup_enabled(self) -> bool:
        """Periodic full-file backup on/off (entry option, default OFF)."""
        return bool((self._entry.options or {}).get(CONF_BACKUP_ENABLED, False))

    @property
    def backup_interval_minutes(self) -> int:
        return clamp_int_option(
            (self._entry.options or {}).get(CONF_BACKUP_INTERVAL_MINUTES),
            DEFAULT_BACKUP_INTERVAL_MINUTES, 1, 10080,
        )

    @property
    def backup_keep(self) -> int:
        return clamp_int_option(
            (self._entry.options or {}).get(CONF_BACKUP_KEEP),
            DEFAULT_BACKUP_KEEP, 1, 50,
        )

    @property
    def backup_dir(self) -> str:
        return (
            str((self._entry.options or {}).get(CONF_BACKUP_DIR) or "").strip()
            or DEFAULT_BACKUP_DIR
        )

    @property
    def groups(self):
        return [group_from_state(gs) for gs in self._file.groups.values()]

    @property
    def thresholds(self):
        return list(self._file.thresholds)

    @property
    def records(self):
        return list(self._file.records)

    def group_state(self, group_id: str):
        return self._file.groups.get(group_id)

    def rule_by_id(self, rule_id: str):
        for gs in self._file.groups.values():
            for rule in gs.rules:
                if rule.id == rule_id:
                    return rule
        return None

    def threshold_item(self, threshold_id: str):
        for item in self._file.thresholds:
            if item.id == threshold_id:
                return item
        return None

    def threshold_value(self, threshold_id: str):
        item = self.threshold_item(threshold_id)
        return item.value if item is not None else None

    def unit_by_threshold(self) -> dict:
        """threshold_id → unit — placeholder ``{unit}`` resolution for M2
        dispatch (service_call / fire_event data templates)."""
        return {
            item.id: str(getattr(item, "unit", "") or "")
            for item in self._file.thresholds
        }

    def referenced_entities(self) -> set:
        """Every entity the shell watches: condition sensors + the drive
        targets of every rule (entity-group actions expanded to members —
        v0.13.0 re-assertion reads their settled states), plus every
        threshold surface that carries an entity id (engine-owned exports
        AND rollup-causal-adopted ones)."""
        refs: set = set()
        for group in self.groups:
            refs |= group_sensors(group)
            for rule in group.rules:
                refs |= control_targets(rule, self._file.entity_groups)
        for item in self._file.thresholds:
            if item.entity_id:
                refs.add(item.entity_id)
        return refs

    # ----------------------------------------------------------- lifecycle
    def async_start(self) -> None:
        """Subscribe, start the convergence tick, sync views (never fires)."""
        self._running = True
        # M2-E: a restart never auto re-enables a shared demand — disarm
        # before the first tick so the baseline reconciles the target once.
        self._disarm_demands_at_startup()
        self._rebuild_entities()
        self._resubscribe()
        self._schedule_tick()
        self._schedule_backup()
        self._entry.async_on_unload(self._stop_tracking)
        self.evaluate(execute=False)

    def async_stop(self) -> None:
        """Cancel subscriptions/timers and in-flight dispatch tasks
        (persistence is flushed separately)."""
        self._running = False
        self._stop_tracking()
        self._executor.async_shutdown()

    def storage_health(self) -> dict:
        """Upgrade-safety status (v0.4.3) — the card banner + tooling view:
        degraded flag, dropped rows, quarantine path, section counts."""
        store = self._store
        return {
            "degraded": store.degraded,
            "parse_issues": store.parse_issues,
            "quarantine_path": store.quarantine_path,
            "storage_version": ENGINE_STORAGE_VERSION,
            "engine_version": _engine_version(),
            "groups": len(self._file.groups),
            "thresholds": len(self._file.thresholds),
            "records": len(self._file.records),
            "entity_groups": len(self._file.entity_groups),
            # v0.5.0 auto-backup status
            "backup_enabled": self.backup_enabled,
            "backup_interval_minutes": self.backup_interval_minutes,
            "backup_keep": self.backup_keep,
            "backup_dir": self.backup_dir,
            "last_backup": self._last_backup,
            "backup_files": self._backup_file_count(),
        }

    def storage_reset(self) -> dict:
        """Explicit operator reset of a degraded freeze (WS-gated with a
        confirm token). Returns the post-reset health view."""
        self._store.reset_freeze()
        return self.storage_health()

    async def restore(self, payload: dict) -> dict:
        """Replace the entire entry state from a backup file (v0.6.2).

        Destructive + explicit (WS-gated; the card confirms with a typed
        token). ``payload`` is a serialize_file backup; parse_file migrates
        + validates it — structural corruption raises ValueError (the caller
        turns that into an error), individual bad rows are skipped into
        parse_issues (reported, same tolerance as a normal load).

        Restoring IS the recovery path, so a degraded freeze is lifted
        before the write; the validated backup replaces the on-disk file.
        Live views rebuild through the same reconciliation a group edit
        uses (persistent per-id entity maps)."""
        engine_file = parse_file(payload)
        self._file = engine_file
        self._store.reset_freeze()
        await self._store.async_save(engine_file)
        self._rebuild_entities()
        self._resubscribe()
        self._refresh_entities()
        _LOGGER.info(
            "Engine state restored for entry %s: %d groups, %d thresholds, "
            "%d entity_groups, %d records (parse_issues=%d)",
            self._entry.entry_id, len(engine_file.groups),
            len(engine_file.thresholds), len(engine_file.entity_groups),
            len(engine_file.records), len(engine_file.parse_issues),
        )
        return {
            "groups": len(engine_file.groups),
            "thresholds": len(engine_file.thresholds),
            "entity_groups": len(engine_file.entity_groups),
            "records": len(engine_file.records),
            "parse_issues": engine_file.parse_issues,
        }

    def record_operation(self, connection, op: str, outcome: str, *,
                         error: str = "", detail: dict | None = None,
                         card_version: str = "") -> None:
        """Append one operation-audit entry (v0.11.0) + a system_log line.

        ``outcome`` is "ok" or "error" (``error`` = the WS error code on
        failures — denials are evidence too). ``detail`` must stay small
        and bounded (counts, names, ids) — never full rule JSON. The
        operator is the WS connection's authenticated user (anonymous →
        empty strings). Persistence rides the normal debounced save; the
        ring trims itself (MAX_ENGINE_OPS). Auditing observes — it never
        changes an operation's outcome and never raises into the handler.
        """
        user = getattr(connection, "user", None)
        rec = build_op_record(
            time.time(), op, outcome, error=error,
            user_id=str(getattr(user, "id", "") or ""),
            user_name=str(getattr(user, "name", "") or ""),
            card_version=card_version, detail=detail,
        )
        try:
            append_op_record(self._file.ops, rec)
            self._schedule_save()
        except Exception:
            _LOGGER.warning("Operation-audit append failed (%s)", op,
                            exc_info=True)
            return
        _LOGGER.info(
            "Operation audit: %s outcome=%s error=%s user=%s card=%s detail=%s",
            op, outcome, error or "-",
            rec["user_name"] or rec["user_id"] or "anonymous",
            card_version or "-", rec["detail"] or "-",
        )

    def ops_list(self, limit: int = 100) -> list:
        """Newest-first operation-audit entries (v0.11.0 — the card's
        資料 tab 操作稽核 section)."""
        return list(reversed(self._file.ops))[: max(1, int(limit))]

    async def async_flush(self) -> None:
        """Persist the current file NOW (M4 lesson: flush before dropping
        entry data so a reload never loses the tail of a debounce window).

        v0.4.3: the store refuses the write itself while degraded — the
        flush here is unconditional, but the chokepoint guard protects the
        on-disk file from an empty/partial in-memory state."""
        if self._save_unsub is not None:
            self._save_unsub()
            self._save_unsub = None
        await self._store.async_save(self._file)

    def _stop_tracking(self) -> None:
        self._cancel_backup()
        if self._unsub_state is not None:
            self._unsub_state()
            self._unsub_state = None
        if self._tick_unsub is not None:
            self._tick_unsub()
            self._tick_unsub = None
        if self._refresh_unsub is not None:
            self._refresh_unsub()
            self._refresh_unsub = None

    # ----------------------------------------------------------- evaluation
    def _collect_states(self) -> dict:
        states: dict = {}
        for entity in self.referenced_entities():
            state = self._hass.states.get(entity)
            states[entity] = state.state if state is not None else None
        return states

    def _collect_attributes(self) -> dict:
        """entity_id → attributes dict for the attribute condition kind
        (v0.9.0). Same watch set as _collect_states; missing entities are
        simply absent (evaluation fails safe to no-match)."""
        attrs: dict = {}
        for entity in self.referenced_entities():
            state = self._hass.states.get(entity)
            if state is not None:
                attrs[entity] = state.attributes or {}
        return attrs

    def _threshold_values(self, states: dict) -> dict:
        return resolve_threshold_values(self._file.thresholds, states)

    def evaluate(self, *, execute: bool, group_ids: set | None = None):
        """One entry-level pass. ``execute=False`` is the view/config-sync
        path: bookkeeping refreshes, nothing fires, no records, no events.

        Returns the list of ``(group, evaluation, fires)`` passes.
        """
        states = self._collect_states()
        attrs = self._collect_attributes()
        threshold_values = self._threshold_values(states)
        now = time.time()
        groups = self.groups
        if group_ids is not None:
            groups = [g for g in groups if g.id in group_ids]
        passes = evaluate_entry(
            groups, states, threshold_values, self._file.runtime, now,
            actuation_enabled=self.actuation_enabled, apply_fire=execute,
            entity_groups=self._file.entity_groups, attrs=attrs,
            reassert_enabled=self.reassert_enabled,
        )
        side_effects = False
        for group, evaluation, fires in passes:
            for hit in fires:
                self._record_fire(group, hit, now)
                side_effects = True
            if execute:
                for hit in suppressed_hits(
                    evaluation,
                    actuation_enabled=self.actuation_enabled,
                    auto_master=group.auto_master,
                    runtime=self._file.runtime,
                ):
                    self._record_suppressed(group, hit, now)
                    side_effects = True
        if execute:
            # M2-E: reconcile shared-demand aggregates on every executed
            # pass (state changes, threshold writes, convergence ticks).
            # Member holds are computed FRESH inside the executor, so a
            # filtered pass (group_ids) stays correct.
            self._executor.demand_tick(now)
        self._refresh_entities()
        if side_effects:
            self._schedule_save()
        return passes

    def _record_fire(self, group, hit, now: float) -> None:
        """One fire → ring-buffer record + bus event + (M2) background
        dispatch of the rule's action sequence.

        The audit trail is not gated by D5: every fire lands a record and
        a bus event (M8 parity). Device dispatch IS gated — since v0.7.1
        the ``actionable`` drive permission (D5 + group auto_master, the
        same flag serialize_hit projects as would_execute) gates the
        dispatch call itself. Before v0.7.1 the flag was computed and
        projected but never consumed by the dispatch chain, so a D5-off
        control fire still drove devices — contrary to the manual (§2.2)
        and this docstring's own claim. Judgment-lane hits are actionable
        by construction (their actions carry no actuation kinds) and always
        dispatch. A gated-off control fire keeps its ``record-only`` action
        entries — the honest "would have driven" audit the manual promises;
        an ungated fire's entries are replaced live by the dispatch task.
        """
        row = self._file.runtime.get(hit.rule.id) or {}
        record = build_record(group, hit, now, row)
        # v0.7.2: append_record returns the entry that now lives in the
        # ring buffer — the existing one when this fire aggregated into an
        # identical recent record. The dispatch task mutates the RETURNED
        # entry; handing it the (possibly orphaned) input would lose live
        # dispatch results from the audit trail.
        stored = append_record(self._file.records, record)
        self._hass.bus.async_fire(
            EVENT_RULE_FIRED, {"entry_id": self._entry.entry_id, **record}
        )
        if hit.actionable:
            self._executor.schedule_hit(group, hit, stored, now)

    def _record_suppressed(self, group, hit, now: float) -> None:
        """A cooldown-blocked hit that WOULD have had a side effect → audit
        record only (no bus event; the ring buffer is the audit trail)."""
        row = self._file.runtime.get(hit.rule.id) or {}
        record = build_record(group, hit, now, row, cooldown_skipped=True)
        append_record(self._file.records, record)

    # ------------------------------------------------------- subscriptions
    def _resubscribe(self) -> None:
        if self._unsub_state is not None:
            self._unsub_state()
            self._unsub_state = None
        refs = sorted(self.referenced_entities())
        if not refs:
            return
        self._unsub_state = async_track_state_change_event(
            self._hass, refs, self._on_state_change
        )

    @callback
    def _on_state_change(self, event: Event) -> None:
        entity = (event.data or {}).get("entity_id")
        if not entity:
            return
        affected = affected_groups(
            build_sensor_index(self.groups),
            build_threshold_index(self.groups),
            self._file.thresholds,
            entity,
        )
        if affected:
            # Requirement 4: only the groups whose inputs actually moved.
            self.evaluate(execute=True, group_ids=affected)

    def _schedule_tick(self) -> None:
        self._tick_unsub = async_call_later(
            self._hass, CONVERGENCE_TICK_SECONDS, self._on_tick
        )

    # ------------------------------------------------------ auto-backup (v0.5.0)
    def _schedule_backup(self) -> None:
        """(Re)schedule the periodic full-file backup from entry options.

        Pure interval — the first backup lands one interval after enable /
        restart. There is deliberately NO startup backup so frequent
        restarts cannot burn the rotation slots (keep=N stays time-based).
        A degraded/partial storage is never backed up (EngineStore guard).
        """
        self._cancel_backup()
        if not self.backup_enabled or not self._running:
            return
        self._backup_unsub = async_track_time_interval(
            self._hass, self._on_backup_tick,
            timedelta(minutes=self.backup_interval_minutes),
        )

    def _cancel_backup(self) -> None:
        if self._backup_unsub is not None:
            self._backup_unsub()
            self._backup_unsub = None

    async def _on_backup_tick(self, _now) -> None:
        if not self._running:
            return
        result = await self._store.async_backup(
            self._file, self.backup_dir, self.backup_keep
        )
        if result:
            self._last_backup = result

    def resync_backup(self) -> None:
        """Re-read backup options and reschedule (options-flow update)."""
        self._schedule_backup()

    def backup_listing(self) -> list:
        """This entry's backup files, newest first (v0.6.0 card UI)."""
        return self._store.backup_listing(self.backup_dir)

    async def backup_download(self, name: str):
        """Read one backup file for download (v0.6.0)."""
        return await self._store.backup_download(self.backup_dir, name)

    async def trigger_backup(self):
        """Immediate one-shot backup（立即備份）. Returns the store
        result, or None when skipped (degraded guard decides)."""
        result = await self._store.async_backup(
            self._file, self.backup_dir, self.backup_keep
        )
        if result:
            self._last_backup = result
        return result

    def _backup_file_count(self) -> int:
        """Per-entry backup files present in the backup dir (best effort)."""
        try:
            directory = self._hass.config.path(self.backup_dir)
            prefix = f"engine-{self._entry.entry_id}-"
            return len([
                f for f in os.listdir(directory)
                if f.startswith(prefix) and f.endswith(".json")
            ])
        except Exception:
            return 0

    @callback
    def _on_tick(self, _now) -> None:
        self._tick_unsub = None
        if not self._running:
            return
        # Convergence net: re-create user-deleted entities, re-evaluate
        # everything (missed events, duration/cooldown elapse), and keep
        # threshold entity bindings in sync with the registry.
        self._reap_dead_entities()
        passes = self.evaluate(execute=True)
        self._executor.schedule_cutoff_check(passes, time.time())
        self._reconcile_threshold_entity_ids()
        self._schedule_tick()

    # ----------------------------------------------------------- persistence
    def _schedule_save(self) -> None:
        if self._save_unsub is not None:
            return  # a pending save serializes the CURRENT file — coalesced
        self._save_unsub = async_call_later(
            self._hass, SAVE_DEBOUNCE_SECONDS, self._on_save_timer
        )

    @callback
    def _on_save_timer(self, _now) -> None:
        self._save_unsub = None
        self._hass.async_create_task(self._store.async_save(self._file))

    # ------------------------------------------------- sensor-facing views
    def snapshot_for(self, rule_id: str):
        """(matched level, condition snapshots, runtime row) for one rule —
        recomputed FRESH from live states (result sensors poll; the level is
        the honest live view, edge/fire state lives in the row counters)."""
        row = dict(self._file.runtime.get(rule_id) or new_runtime_entry())
        rule = self.rule_by_id(rule_id)
        if rule is None:
            return False, [], row
        states = self._collect_states()
        matched, snaps = rule_level_match(
            rule, states, self._threshold_values(states),
            self._collect_attributes(),
        )
        return matched, [dict(s) for s in snaps], row

    def group_view(self, group_id: str):
        """Live summary for one group (summary/fault sensors + WS)."""
        gs = self._file.groups.get(group_id)
        if gs is None:
            return None
        group = group_from_state(gs)
        states = self._collect_states()
        attrs = self._collect_attributes()
        threshold_values = self._threshold_values(states)
        rules = []
        matched_count = 0
        enabled_count = 0
        for rule in group.rules:
            matched, _ = rule_level_match(rule, states, threshold_values, attrs)
            row = self._file.runtime.get(rule.id) or {}
            if rule.enabled:
                enabled_count += 1
                if matched:
                    matched_count += 1
            rules.append({
                "id": rule.id,
                "name": rule.name,
                "enabled": rule.enabled,
                "lane": rule_lane(rule),
                "trigger": rule.trigger,
                "matched": matched,
                "last_fired": row.get("last_fired"),
                "fired_count": row.get("fired_count", 0),
            })
        return {
            "group_id": group.id,
            "name": group.name,
            "enabled": group.enabled,
            "auto_master": group.auto_master,
            "locked": group.locked,
            "rules": rules,
            "matched": matched_count,
            "enabled_count": enabled_count,
            "referenced_sensors": sorted(group_sensors(group)),
            "faults": self.faults_for(group.id),
            "actuation_enabled": self.actuation_enabled,
            "reassert_enabled": self.reassert_enabled,
        }

    def faults_for(self, group_id: str) -> list:
        gs = self._file.groups.get(group_id)
        if gs is None:
            return []
        # The ENTITY REGISTRY is the existence truth — the state machine
        # misses entities of unloaded integrations (boot-time false faults)
        # and an unavailable entity is a runtime state, not a structural one.
        # 2026.12+: the registry container is ``entities`` (entity_id ->
        # RegistryEntry); the old ``async_entities`` attribute is gone.
        known = {
            reg_entry.entity_id
            for reg_entry in er.async_get(self._hass).entities.values()
        }
        return structural_faults(
            group_from_state(gs), self._file.thresholds, known,
            self._file.entity_groups
        )

    # ------------------------------------------------------ config mutations
    def save_group(self, raw: dict):
        """Upsert one group (atomic: validate_group first, mutate second).

        Rule content or the enabled flag changed → episode history resets so
        a stale episode can neither suppress nor surprise-fire (the audit
        counters survive; ``reset_group_history`` semantics, stage 1).
        """
        group = validate_group(raw)
        gid = group.id
        # Entity-group gate (decision ★7 sibling): every action.group must
        # resolve BEFORE claims/mutation — one bad reference rejects the
        # whole save (atomic contract).
        check_entity_group_refs(group, self._file.entity_groups)
        # Exclusivity gate (plan §4.6): one drive target, one owning group.
        # Group actions claim per member (decision ★2 sibling).
        others = [gs for g, gs in self._file.groups.items() if g != gid]
        conflicts = find_save_conflicts(group, others,
                                        self._file.entity_groups)
        if conflicts:
            names = {g: gs.name for g, gs in self._file.groups.items()}
            names[gid] = group.name
            raise ClaimConflictError(format_claim_conflicts(conflicts, names))
        old = self._file.groups.get(gid)
        gs = GroupState(
            group_id=gid,
            name=group.name,
            enabled=group.enabled,
            auto_master=group.auto_master,
            locked=group.locked,
            rules=list(group.rules),
        )
        self._file.groups[gid] = gs
        if old is None or old.rules != gs.rules or old.enabled != gs.enabled:
            reset_group_history(self._file.runtime, group)
        self._prune_runtime()
        self._after_structure_change()
        return group

    def delete_group(self, group_id: str) -> bool:
        if group_id not in self._file.groups:
            return False
        del self._file.groups[group_id]
        self._prune_runtime()
        self._after_structure_change()
        return True

    # ------------------------------------------------ entity-group CRUD
    def save_entity_group(self, raw: dict) -> dict:
        """Upsert one entity group (atomic: validate first, mutate second).

        Empty id → fresh 12-hex (same generator as rule groups). Returns
        the serialized stored row. Members are NOT existence-checked here
        (a member entity may be created later; dispatch fails that member
        per-member and the card warns at edit time).
        """
        raw = dict(raw or {})
        if not str(raw.get("id") or "").strip():
            raw["id"] = new_id()
        eg = validate_entity_group(raw)
        row = serialize_entity_group(eg)
        self._file.entity_groups[row["id"]] = row
        self._after_structure_change()
        return row

    def delete_entity_group(self, group_id: str) -> bool:
        """Delete one entity group — REFUSED while any rule action still
        references it (decision ★2): the error carries the referencing
        (group, rule) list so the card can name the offenders."""
        if group_id not in self._file.entity_groups:
            return False
        refs = entity_group_references(
            list(self._file.groups.values()), group_id)
        if refs:
            raise EntityGroupInUseError(group_id, refs)
        del self._file.entity_groups[group_id]
        self._after_structure_change()
        return True

    def entity_groups_payload(self) -> list:
        """Stored entity groups for the card's Entity 群組 surface —
        sorted by (name, id) for a stable UI order."""
        rows = [dict(row) for row in self._file.entity_groups.values()]
        rows.sort(key=lambda r: (str(r.get("name") or ""),
                                 str(r.get("id") or "")))
        return rows

    def set_group_flag(self, group_id: str, *, enabled=None, auto_master=None):
        """Toggle a group flag; returns the updated GroupState (or None)."""
        gs = self._file.groups.get(group_id)
        if gs is None:
            return None
        if enabled is not None:
            gs.enabled = bool(enabled)
            if gs.enabled:
                # Re-enable → fresh episodes (stage-1 reset semantics).
                reset_group_history(self._file.runtime, group_from_state(gs))
        if auto_master is not None:
            gs.auto_master = bool(auto_master)
        self._after_structure_change()
        return gs

    def save_thresholds(self, items_raw: list) -> list:
        """Replace the threshold list (atomic: validate every item first).

        ``entity_id`` is SERVER-OWNED: the card cannot forge or drop a
        binding. An existing binding survives a round-trip that omits it; a
        new item starts unbound (the runtime reconciles it once the number
        entity exists); un-exporting an engine-owned threshold clears its
        binding so the stored value is the source again.
        """
        items = [validate_threshold(t) for t in items_raw]
        existing = {t.id: t for t in self._file.thresholds}
        merged = []
        for item in items:
            old = existing.get(item.id)
            if old is not None and old.entity_id:
                if item.exported or self._is_adopted(old):
                    # Keep the server-owned binding (reconciled engine entity
                    # or rc-adopted surface).
                    item = dataclasses.replace(item, entity_id=old.entity_id)
                else:
                    # Un-exported engine-owned threshold → drop the binding.
                    item = dataclasses.replace(item, entity_id="")
            else:
                item = dataclasses.replace(item, entity_id="")
            merged.append(item)
        self._file.thresholds = merged
        self._after_structure_change()
        return merged

    def set_threshold_value(self, threshold_id: str, value: float) -> float:
        """Clamp + persist + re-evaluate the groups referencing it (M8
        semantics: a threshold write behaves like a sensor change).

        An ADOPTED threshold (entity owned by rollup-causal) is refused —
        its own entity is the write surface, keeping rc the source of truth.
        """
        item = self.threshold_item(threshold_id)
        if item is None:
            raise KeyError(f"unknown threshold {threshold_id}")
        if self._is_adopted(item):
            raise AdoptedThresholdError(
                "threshold is adopted from rollup-causal — write via its own "
                "number entity"
            )
        clamped = item.clamp(float(value))
        self._file.thresholds = [
            dataclasses.replace(t, value=clamped) if t.id == threshold_id else t
            for t in self._file.thresholds
        ]
        item = self.threshold_item(threshold_id)
        entity = self._entry_data.get("threshold_entities", {}).get(threshold_id)
        if entity is not None and entity.hass is not None:
            # Push the new value into the engine's own number entity BEFORE
            # evaluating: resolution reads entity state, so the state machine
            # must already carry it or the pass would see the old value.
            entity.async_write_ha_state()
        elif item is not None and item.entity_id:
            # Bound surface is gone — drop the stale binding so the stored
            # value is the source again (resolve would read a dead entity).
            self._file.thresholds = [
                dataclasses.replace(t, entity_id="") if t.id == threshold_id
                else t
                for t in self._file.thresholds
            ]
        affected = set(build_threshold_index(self.groups).get(threshold_id, ()))
        self.evaluate(execute=True, group_ids=affected)
        self._schedule_save()
        return clamped

    def records_list(self, limit: int = 100, flt: str | None = None) -> list:
        """Newest-first ring-buffer records. ``flt``: None | hits | suppressed."""
        recs = list(reversed(self._file.records))
        if flt == "hits":
            recs = [r for r in recs if not r.get("cooldown_skipped")]
        elif flt == "suppressed":
            recs = [r for r in recs if r.get("cooldown_skipped")]
        return recs[: max(1, int(limit))]

    def dry_run(self, rules_raw: list | None = None, group_id: str = "") -> dict:
        """Side-effect-free evaluation (WS rules_test): current states, real
        gate views, candidate or existing group rules. Nothing is recorded,
        fired or persisted."""
        if rules_raw is not None:
            group = validate_group(
                {"id": "dry-run", "name": "Dry run", "rules": rules_raw}
            )
        else:
            gs = self._file.groups.get(group_id or "")
            if gs is None:
                raise KeyError(f"unknown group {group_id}")
            group = group_from_state(gs)
        states = self._collect_states()
        threshold_values = self._threshold_values(states)
        prev, since, last = runtime_views(self._file.runtime)
        evaluation = evaluate_group(
            group, states, threshold_values,
            actuation_enabled=self.actuation_enabled,
            prev=prev, duration_since=since, last_fired=last,
            now=time.time(),
            entity_groups=self._file.entity_groups,
            reassert_enabled=self.reassert_enabled,
        )
        return {
            "group_id": group.id,
            "hits": [
                serialize_hit(
                    hit,
                    actuation_enabled=self.actuation_enabled,
                    auto_master=group.auto_master,
                )
                for hit in evaluation.hits
            ],
            "levels": dict(evaluation.levels),
        }

    # ------------------------------------------------------- test fire (v0.8.0)
    def fire_test(self, rule_id: str) -> dict:
        """One-shot REAL dispatch of a single SAVED rule (card 實測 button).

        Saved-state only (decision ③): the rule is resolved from the
        storage file, so unsaved card edits are structurally unreachable.
        The synthetic hit (``build_test_hit``) forces every *** flag
        open — the card's confirm button IS the authorization — and the
        dispatch runs the production chain (same plan builder, same
        ``_run_step``: real service calls, feedback verdicts, delay
        waits, fail-stop). Bookkeeping is fully isolated: the record is
        a throwaway dict owned by the in-memory registry (never appended
        to the ring buffer), no EVENT_RULE_FIRED, episode/cooldown
        untouched, no run markers, no shared-demand aggregate writes, no
        storage save. Returns the initial view; the card polls
        ``test_fire_status`` for per-step progress.
        """
        rule = self.rule_by_id(rule_id)
        if rule is None:
            raise KeyError(f"unknown rule {rule_id}")
        group = None
        for gs in self._file.groups.values():
            if any(r.id == rule_id for r in gs.rules):
                group = group_from_state(gs)
                break
        if group is None:  # pragma: no cover — rule_by_id found it
            raise KeyError(f"unknown rule {rule_id}")
        now = time.time()
        states = self._collect_states()
        threshold_values = self._threshold_values(states)
        _matched, snaps = rule_level_match(
            rule, states, threshold_values, self._collect_attributes())
        hit = build_test_hit(rule, snaps)
        record: dict = {"actions": []}
        test_id = new_id()
        entry = {
            "test_id": test_id,
            "status": "running",
            "rule_id": rule.id,
            "rule": rule.name,
            "group": group.name,
            "started": now,
            "finished": None,
            "error": None,
            "matched_now": bool(_matched),
            "record": record,
        }
        self._test_fires[test_id] = entry
        prune_test_fires(self._test_fires)

        def _done(error):
            entry["status"] = "error" if error else "done"
            entry["error"] = error
            entry["finished"] = time.time()

        self._executor.schedule_test_fire(group, hit, record, now, _done)
        return self._test_fire_view(entry)

    def test_fire_status(self, test_id: str) -> dict:
        """Poll one test fire's live per-step results (WS polling).

        ``actions`` is the SAME list the dispatch chain mutates in place,
        so every poll shows current progress (pending → executed/failed/
        skipped + feedback verdicts). A missing test_id (engine restart,
        eviction) raises KeyError — the card then tells the user the test
        no longer exists instead of showing a half-truth.
        """
        entry = self._test_fires.get(test_id)
        if entry is None:
            raise KeyError(f"unknown test fire {test_id}")
        return self._test_fire_view(entry)

    @staticmethod
    def _test_fire_view(entry: dict) -> dict:
        """Registry entry → WS payload. The record's actions list IS the
        live step feed (step_result dicts, identical shape to the record
        ring's entries); ``_delay`` rides along while a delay_after sleep
        is in flight so the panel can count down honestly."""
        record = entry["record"]
        delay = record.get("_delay")
        if delay:
            # elapsed is computed HERE (engine clock) so the panel's
            # countdown never depends on the browser's clock; the card
            # extrapolates locally between polls and re-syncs each poll.
            delay = dict(delay)
            delay["elapsed"] = max(
                0.0, time.time() - float(delay.get("since") or 0.0))
        return {
            "test_id": entry["test_id"],
            "status": entry["status"],
            "rule_id": entry["rule_id"],
            "rule": entry["rule"],
            "group": entry["group"],
            "started": entry["started"],
            "finished": entry["finished"],
            # engine clock at serialization — the card computes 用時 from
            # engine epochs so a skewed browser clock can't lie (the .223
            # host clock has been observed minutes off); between polls the
            # card extrapolates from this anchor.
            "now": time.time(),
            "error": entry["error"],
            "matched_now": entry["matched_now"],
            "actions": record.get("actions") or [],
            "delay": delay,
        }

    def export_payload(self, group_ids=None, threshold_mode="all",
                       threshold_ids=None) -> dict:
        groups, thresholds, partial = select_export(
            self.groups, self._file.thresholds,
            group_ids=group_ids, threshold_mode=threshold_mode,
            threshold_ids=threshold_ids)
        scope = None
        if partial:
            scope = {"group_ids": group_ids, "threshold_mode": threshold_mode}
            if threshold_mode == "selected":
                scope["threshold_ids"] = threshold_ids
        payload = serialize_engine(
            groups, thresholds,
            exported_at=time.time(), source_entry=self._entry.title,
            partial=partial, scope=scope,
        )
        # Decision ★7: entity_groups always ride the FULL export — they
        # are small and cross-cutting; a partial group filter never hides
        # them, and imports merge them back by id.
        payload["entity_groups"] = [
            dict(row) for row in self._file.entity_groups.values()]
        return payload

    def import_payload(self, payload: dict, mode: str = "replace") -> dict:
        """Import an envelope atomically: parse + validate the whole
        envelope BEFORE mutating anything.

        mode="replace" (default, back-compat): the imported set becomes
        the whole engine. mode="merge": upsert by id over the current
        sets, preserving everything the envelope does not mention.

        Entity-id hygiene: a binding is kept only when THIS instance's
        registry confirms it as the engine's own entity for the same
        threshold id. Cross-instance exports and rollup-causal adoptions
        are cleared and re-reconciled.
        """
        if mode not in ("replace", "merge"):
            raise ValueError(f"unsupported import mode {mode!r}")
        groups, thresholds = parse_engine(payload)
        validate_engine(groups, thresholds)
        # Entity groups (decision ★7): merge by id over the stored set —
        # an envelope WITHOUT the section leaves them untouched (legacy /
        # partial exports must never silently delete them). Invalid rows
        # raise HERE, before any mutation (atomic contract).
        merged_entity_groups = merge_entity_groups(
            self._file.entity_groups, payload.get("entity_groups") or [])
        registry = er.async_get(self._hass)
        cleaned = []
        for item in thresholds:
            if item.entity_id:
                reg_entry = registry.async_get(item.entity_id)
                engine_owned = (
                    reg_entry is not None
                    and reg_entry.platform == DOMAIN
                    and reg_entry.unique_id
                    == engine_threshold_unique_id(self._entry.entry_id, item.id)
                )
                if not engine_owned:
                    item = dataclasses.replace(item, entity_id="")
            cleaned.append(item)
        if mode == "merge":
            final_groups, final_thresholds = merge_engine(
                self.groups, self._file.thresholds, groups, cleaned)
            conflicts = find_claim_conflicts(
                target_claims(final_groups, merged_entity_groups))
            if conflicts:
                names = {g.id: g.name for g in final_groups}
                raise ClaimConflictError(format_claim_conflicts(conflicts, names))
        else:
            # Exclusivity gate on the whole imported set (it replaces everything).
            conflicts = find_claim_conflicts(
                target_claims(groups, merged_entity_groups))
            if conflicts:
                names = {g.id: g.name for g in groups}
                raise ClaimConflictError(format_claim_conflicts(conflicts, names))
            final_groups, final_thresholds = groups, cleaned
        for group in final_groups:
            # Every imported group's action.group must resolve in the
            # MERGED entity-group set (existing + imported).
            check_entity_group_refs(group, merged_entity_groups)
        self._file.groups = {
            g.id: GroupState(
                group_id=g.id, name=g.name, enabled=g.enabled,
                auto_master=g.auto_master, locked=g.locked,
                rules=list(g.rules),
            )
            for g in final_groups
        }
        self._file.thresholds = final_thresholds
        self._file.entity_groups = merged_entity_groups
        # Imported content is new content: fresh episodes for the imported
        # groups only (a merge must not reset untouched groups' history).
        for group in groups:
            reset_group_history(self._file.runtime, group)
        self._prune_runtime()
        self._after_structure_change()
        return {"groups": len(final_groups), "thresholds": len(final_thresholds),
                "mode": mode, "imported_groups": len(groups),
                "imported_thresholds": len(cleaned),
                "entity_groups": len(merged_entity_groups)}

    async def import_payload_async(self, payload: dict, mode: str = "replace") -> dict:
        """Async import entry (v0.10.0): ``replace`` snapshots the CURRENT
        state BEFORE the destructive mutation — the recovery point for an
        accidental replace (production incident 2026-12-25: one-click
        replace wiped every group with no confirm and no snapshot).
        Best effort: a skipped snapshot (store degraded guard) or a failed
        one never blocks the import; both are logged. ``merge`` skips the
        snapshot — routine upserts must not consume rotation slots."""
        if pre_import_snapshot(mode):
            try:
                snap = await self.trigger_backup()
                if snap:
                    _LOGGER.info(
                        "Pre-import safety snapshot (replace mode): %s (%d kept)",
                        snap.get("path"), snap.get("kept", 0),
                    )
            except Exception:
                _LOGGER.warning(
                    "Pre-import backup failed — proceeding with replace import",
                    exc_info=True,
                )
        return self.import_payload(payload, mode=mode)

    def _prune_runtime(self) -> None:
        live = {r.id for gs in self._file.groups.values() for r in gs.rules}
        prune_runtime(self._file.runtime, live)

    def _prune_demands(self) -> None:
        """Drop aggregate state for targets no rule demands anymore."""
        live = set(demand_members(self.groups))
        for target in list(self._file.demands):
            if target not in live:
                del self._file.demands[target]

    def _disarm_demands_at_startup(self) -> None:
        """M2-E: a restart never auto re-enables a shared demand. The
        persisted demand_on baseline is KEPT so the first gated tick
        reconciles the target exactly once (a run the engine started but
        is no longer armed for ends); only an explicit re-arm (WS
        demand_rearm) resumes aggregation."""
        if not self._file.demands:
            return
        for target, state in list(self._file.demands.items()):
            self._file.demands[target] = restart_disarm_state(state)
        _LOGGER.info(
            "Shared demands disarmed at startup (never auto re-enable): %s",
            sorted(self._file.demands),
        )
        self._schedule_save()

    def _after_structure_change(self) -> None:
        """Shared tail of every config mutation: resubscribe (refs may have
        moved), rebuild entities, sync views WITHOUT firing, persist."""
        self._resubscribe()
        self._rebuild_entities()
        self.evaluate(execute=False)
        self._prune_demands()
        self._schedule_save()

    # ------------------------------------------------- WS-facing projections
    def groups_payload(self) -> list:
        """Serialized groups + per-rule runtime rows + live matched flags —
        everything the rule editor needs in one round-trip."""
        states = self._collect_states()
        attrs = self._collect_attributes()
        threshold_values = self._threshold_values(states)
        out = []
        for gs in self._file.groups.values():
            group = group_from_state(gs)
            payload = serialize_group(group)
            runtime: dict = {}
            matched: dict = {}
            for rule in group.rules:
                runtime[rule.id] = dict(
                    self._file.runtime.get(rule.id) or {}
                )
                level, _ = rule_level_match(rule, states, threshold_values, attrs)
                matched[rule.id] = level
            payload["runtime"] = runtime
            payload["matched"] = matched
            out.append(payload)
        return out

    def demands_payload(self) -> list:
        """Live shared-demand view (WS demands_list — the card's demand
        surface): every demanded target with its members' current holds,
        the aggregate state and the gate view."""
        members = demand_members(self.groups)
        out = []
        for target, member_list in sorted(members.items()):
            gid = member_list[0][0]
            group = next((g for g in self.groups if g.id == gid), None)
            state = self._file.demands.get(target) or {}
            gated = not (
                self.actuation_enabled
                and group is not None
                and group.enabled
                and group.auto_master
            )
            member_rows = []
            for _gid, rid in member_list:
                rule = self.rule_by_id(rid)
                member_rows.append({
                    "rule_id": rid,
                    "rule": rule.name if rule is not None else rid,
                    "matched": bool(self.snapshot_for(rid)[0]),
                })
            out.append({
                "target": target,
                "group_id": gid,
                "group": group.name if group is not None else "",
                "members": member_rows,
                "demand_on": bool(state.get("demand_on")),
                "armed": bool(state.get("armed")),
                "gated": gated,
                "suppressed_reported": bool(state.get("suppressed_reported")),
            })
        return out

    def set_demand_armed(self, target: str, armed: bool) -> dict:
        """Operator re-arm / disarm surface (WS demand_rearm).

        Both directions keep the ``demand_on`` baseline and flip only
        ``armed`` (restart-disarm semantics): the serialized re-evaluation
        produces the single reconciliation call — disarming an ON demand
        ends the run exactly once; re-arming resumes aggregation (and
        re-asserts ON when a member holds). A gated demand stays frozen;
        the next gated tick resumes from the same baseline, so the state
        never diverges from the target.

        The flip runs inside the executor's serialization (M2-E race
        fix): an operator disarm issued during an in-flight reconciliation
        must survive it — the executor waits the mutex out, flips, and
        re-evaluates in one synchronous stretch. This method returns the
        REQUEST receipt; ``demands_list`` is the truth read-back.
        """
        members = demand_members(self.groups)
        if target not in members and target not in self._file.demands:
            raise KeyError(f"unknown demand target {target}")
        self._executor.demand_set_armed(target, bool(armed), time.time())
        return {"target": target, "armed": bool(armed), "queued": True}

    def threshold_views(self) -> list:
        """Serialized thresholds + ownership flags for the card/WS."""
        out = []
        for item in self._file.thresholds:
            data = serialize_threshold(item)
            adopted = self._is_adopted(item)
            data["adopted"] = adopted
            data["engine_owned"] = bool(item.exported) and not adopted
            out.append(data)
        return out

    def runtime_snapshot(self) -> dict:
        """Per-rule bookkeeping rows (copies) for the WS surface."""
        return {rid: dict(row) for rid, row in self._file.runtime.items()}

    def _is_adopted(self, item) -> bool:
        """True when the item's entity belongs to rollup-causal (a non-engine
        platform). A dangling id (registry entry gone) is NOT adopted — the
        reconcile/rebuild path re-creates or clears it."""
        if not item.entity_id:
            return False
        reg_entry = er.async_get(self._hass).async_get(item.entity_id)
        if reg_entry is None:
            return False
        return reg_entry.platform != DOMAIN

    def _is_engine_owned(self, item) -> bool:
        """True when the item's entity_id is confirmed in THIS registry as
        the engine's own number entity for this threshold id."""
        if not item.entity_id or not item.exported:
            return False
        reg_entry = er.async_get(self._hass).async_get(item.entity_id)
        if reg_entry is None:
            return False
        return (
            reg_entry.platform == DOMAIN
            and reg_entry.unique_id
            == engine_threshold_unique_id(self._entry.entry_id, item.id)
        )

    # ------------------------------------------------------ entity rebuild
    def _rebuild_entities(self) -> None:
        """Reconcile dynamic entities against the live rule/group/threshold
        sets. Persistent per-id maps (v0.4.1 lesson: remove+add of a LIVE
        stable unique_id within one tick races the entity registry and drops
        it) — an existing entity is KEPT; only genuinely new ids are added
        and dead ids removed. A desired id mapped to a hass-less entity past
        the grace window (the user deleted it) is re-created. Platforms
        register their add callbacks in entry_data."""
        added = 0
        # --- rule result sensors (one per rule, all groups)
        desired_rules = {
            r.id: (gs.group_id, r)
            for gs in self._file.groups.values()
            for r in gs.rules
        }
        added += self._reconcile_map(
            self._entry_data["rule_entities"], desired_rules,
            lambda payload: self._make_rule_sensor(*payload),
            self._entry_data.get("rule_add_entities"), "rule entity",
        )
        # --- group summaries + fault binary sensors (one per group)
        desired_groups = {gid: gid for gid in self._file.groups}
        added += self._reconcile_map(
            self._entry_data["group_entities"], desired_groups,
            lambda gid: self._make_group_sensor(gid),
            self._entry_data.get("group_add_entities"), "group entity",
        )
        added += self._reconcile_map(
            self._entry_data["fault_entities"], desired_groups,
            lambda gid: self._make_fault_sensor(gid),
            self._entry_data.get("fault_add_entities"), "fault entity",
        )
        # --- group auto/manual master switches (one per group, bound to
        #     GroupState.auto_master — decision 6's group-level gate)
        added += self._reconcile_map(
            self._entry_data["auto_master_entities"], desired_groups,
            lambda gid: self._make_auto_master_switch(gid),
            self._entry_data.get("switch_add_entities"),
            "auto-master entity",
        )
        # --- exported-threshold number entities (engine-owned only; an
        #     adopted rollup-causal entity is its own surface — never
        #     duplicated)
        desired_thr = {
            t.id: t.id for t in self._file.thresholds
            if t.exported and not self._is_adopted(t)
        }
        # --- shared-demand sensors (one per demanded target; live aggregate
        #     state for states-only consumers — WS demands_list stays the
        #     management surface)
        desired_demands = {target: target for target in demand_members(self.groups)}
        added += self._reconcile_map(
            self._entry_data["demand_entities"], desired_demands,
            lambda target: self._make_demand_sensor(target),
            self._entry_data.get("demand_add_entities"), "demand entity",
        )
        added += self._reconcile_map(
            self._entry_data["threshold_entities"], desired_thr,
            lambda tid: self._make_threshold_number(tid),
            self._entry_data.get("threshold_add_entities"), "threshold entity",
        )
        self._reconcile_threshold_entity_ids()
        if added:
            self._schedule_deferred_refresh()

    def _reconcile_map(self, mapping: dict, desired: dict, factory,
                       add_cb, label: str) -> int:
        """Reconcile one persistent per-id entity map. Returns the number of
        entities added (so the caller can defer a refresh only when the set
        actually grew)."""
        now = time.monotonic()
        added = 0
        for key in list(mapping):
            ent = mapping[key]
            if key not in desired:
                mapping.pop(key)
                entity_id = getattr(ent, "entity_id", None)
                if entity_id:
                    # Canonical full removal: deleting the registry entry
                    # fires EVENT_ENTITY_REGISTRY_UPDATED(action=remove),
                    # and the entity's own listener then detaches it from
                    # the platform and removes its state (Entity.
                    # _async_process_registry_update_or_remove). A bare
                    # Entity.async_remove() would only mark the state
                    # unavailable and leave a registry ghost behind; an
                    # un-awaited call would do nothing at all.
                    # registry.async_remove tolerates missing ids.
                    try:
                        er.async_get(self._hass).async_remove(entity_id)
                    except Exception:  # noqa: BLE001 — registry races survive
                        _LOGGER.debug("Could not remove stale %s %s", label, key)
            elif (
                ent.hass is None
                and now - getattr(ent, "_engine_added_mono", 0.0)
                > REBUILD_REFRESH_DELAY
            ):
                # User deleted it (or it never became ready) beyond the grace
                # window → drop the stale mapping so it is re-created below.
                # The registry entry is already gone, so this is race-free.
                mapping.pop(key)
        if add_cb is not None:
            new = []
            for key, payload in desired.items():
                if key not in mapping:
                    ent = factory(payload)
                    ent._engine_added_mono = now
                    mapping[key] = ent
                    new.append(ent)
            if new:
                add_cb(new)
                added = len(new)
        return added

    def _make_rule_sensor(self, group_id: str, rule):
        from .sensor import RuleResultSensor
        return RuleResultSensor(self._entry, self, group_id, rule)

    def _make_group_sensor(self, group_id: str):
        from .sensor import GroupSummarySensor
        return GroupSummarySensor(self._entry, self, group_id)

    def _make_fault_sensor(self, group_id: str):
        from .binary_sensor import GroupFaultSensor
        return GroupFaultSensor(self._entry, self, group_id)

    def _make_demand_sensor(self, target: str):
        from .sensor import DemandSensor
        return DemandSensor(self._entry, self, target)

    def _make_auto_master_switch(self, group_id: str):
        from .switch import GroupAutoMasterSwitch
        return GroupAutoMasterSwitch(self._entry, self, group_id)

    def _make_threshold_number(self, threshold_id: str):
        from .number import EngineThresholdNumber
        return EngineThresholdNumber(self._entry, self, threshold_id)

    def _reap_dead_entities(self) -> None:
        """On the convergence tick, re-create mapped entities the user deleted
        (hass is None beyond the grace window). Cheap when nothing is dead."""
        now = time.monotonic()
        for key in (
            "rule_entities", "group_entities", "fault_entities",
            "threshold_entities",
        ):
            for ent in list(self._entry_data.get(key, {}).values()):
                if (
                    ent.hass is None
                    and now - getattr(ent, "_engine_added_mono", 0.0)
                    > REBUILD_REFRESH_DELAY
                ):
                    self._rebuild_entities()
                    return

    def _reconcile_threshold_entity_ids(self) -> None:
        """Keep each engine-owned export's entity_id in sync with the
        registry: fill it when the number entity exists, clear it when the
        bound entity is gone (so the stored value is the source again).
        Adopted (rollup-causal) bindings are left untouched."""
        registry = er.async_get(self._hass)
        changed = False
        for index, item in enumerate(self._file.thresholds):
            if not item.exported or self._is_adopted(item):
                continue
            uid = engine_threshold_unique_id(self._entry.entry_id, item.id)
            entity_id = registry.async_get_entity_id("number", DOMAIN, uid)
            if entity_id and entity_id != item.entity_id:
                self._file.thresholds[index] = dataclasses.replace(
                    item, entity_id=entity_id
                )
                changed = True
            elif not entity_id and item.entity_id:
                # Bound surface is gone — drop the stale id.
                self._file.thresholds[index] = dataclasses.replace(
                    item, entity_id=""
                )
                changed = True
        if changed:
            self._schedule_save()

    def _schedule_deferred_refresh(self) -> None:
        if self._refresh_unsub is not None:
            self._refresh_unsub()
        self._refresh_unsub = async_call_later(
            self._hass, REBUILD_REFRESH_DELAY, self._deferred_refresh
        )

    @callback
    def _deferred_refresh(self, _now) -> None:
        self._refresh_unsub = None
        self._refresh_entities()

    def _refresh_entities(self) -> None:
        for key in (
            "rule_entities", "group_entities", "fault_entities",
            "threshold_entities",
        ):
            for entity in self._entry_data.get(key, {}).values():
                if entity.hass is not None:
                    entity.async_write_ha_state()
        feed = self._entry_data.get("feed_sensor")
        if feed is not None and feed.hass is not None:
            feed.async_write_ha_state()