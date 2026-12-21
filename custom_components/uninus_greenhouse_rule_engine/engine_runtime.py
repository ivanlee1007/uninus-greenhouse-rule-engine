"""Engine runtime — orchestration helpers (pure) + HA shell (M1).

The pure half pins the entry-level pass the HA-coupled shell drives on every
sensor change / timer tick:

- ``group_from_state`` — storage ``GroupState`` → engine ``RuleGroup``;
- ``runtime_views`` — runtime rows → the prev/since/last_fired views
  ``evaluate_group`` consumes;
- ``evaluate_entry`` — one pass over all enabled groups: dual-lane
  evaluation + fire policy, returning ``(group, evaluation, fires)`` per
  group;
- ``prune_runtime`` / ``reset_group_history`` — bookkeeping maintenance on
  rule deletion and group toggles / rule edits;
- ``build_record`` — one ring-buffer record for a fire (M1: every action is
  ``record-only``; device execution lands in M2 behind D5);
- ``suppressed_hits`` — cooldown-blocked hits for the audit ring, with the
  M8 noise filter generalized per lane (plan §稽核);
- ``resolve_threshold_values`` — threshold id → live value (adopted
  thresholds read their number entity; internal ones use the stored value);
- ``build_threshold_index`` — threshold id → [group ids], so a threshold
  entity write dispatches to exactly the groups that reference it;
- ``affected_groups`` — the changed-entity → affected-group dispatch
  (requirement 4: only the groups whose inputs actually moved re-evaluate);
- ``serialize_hit`` — one hit as the dry-run / WS response shape, with the
  ``would_execute`` projection for the M2 executor;
- ``select_m8_imports`` / ``install_m8_import`` — decision-1 M8 import:
  pick the rollup-causal entries not yet imported/dismissed and install the
  normalized payload as a storage-only group (pure storage write, no
  registry churn).

Audit semantics (M8 parity, user decision 2026-12-21): a fire produces the
bus event + record + counter regardless of ``actuation_enabled`` (D5); D5
gates only the ``actionable`` flag — the drive permission the M2 executor
will consult. The judgment lane never waits on the actuation switch.
"""
from __future__ import annotations

from typing import Any

try:  # package import (runtime)
    from .const import NO_READING
    from .engine import RuleHit, apply_fire_policy, evaluate_group
    from .engine_store import EngineFile, GroupState
    from .m8_import import M8Import
    from .rules import ConditionGroup, RuleGroup, new_id, serialize_action
except ImportError:  # flat import — unit tests add the component dir
    from const import NO_READING  # type: ignore[no-redef]
    from engine import (  # type: ignore[no-redef]
        RuleHit, apply_fire_policy, evaluate_group,
    )
    from engine_store import EngineFile, GroupState  # type: ignore[no-redef]
    from m8_import import M8Import  # type: ignore[no-redef]
    from rules import (  # type: ignore[no-redef]
        ConditionGroup, RuleGroup, new_id, serialize_action,
    )


# --------------------------------------------------------------------------
# Group / runtime views
# --------------------------------------------------------------------------

def group_from_state(gs: GroupState) -> RuleGroup:
    """Convert a storage group state to the engine's evaluation model."""
    return RuleGroup(
        id=gs.group_id,
        name=gs.name,
        enabled=gs.enabled,
        auto_master=gs.auto_master,
        rules=list(gs.rules),
    )


def runtime_views(runtime: dict) -> tuple:
    """(prev, since, last_fired) views for ``evaluate_group`` from rows."""
    prev = {rid: row.get("prev") for rid, row in runtime.items()}
    since = {rid: row.get("since") for rid, row in runtime.items()}
    last = {rid: row.get("last_fired") for rid, row in runtime.items()}
    return prev, since, last


def evaluate_entry(groups, states, threshold_values, runtime: dict,
                   now: float, *, actuation_enabled: bool = True,
                   apply_fire: bool = True) -> list:
    """One entry-level evaluation pass over every enabled group.

    ``threshold_values`` is the already-resolved id → value map (see
    :func:`resolve_threshold_values`). Returns ``[(group, evaluation,
    fires), ...]`` — disabled groups are skipped entirely (their rules keep
    stale bookkeeping until re-enabled, and ``reset_group_history`` decides
    what that means). Mutates ``runtime`` in place via the fire policy.

    ``apply_fire=False`` is the config-refresh path: bookkeeping syncs
    (prev/since) but nothing fires and no counters move — M8 parity
    (config changes must never surprise-fire).
    """
    prev, since, last = runtime_views(runtime)
    passes: list = []
    for group in groups:
        if not group.enabled:
            continue
        evaluation = evaluate_group(
            group, states, threshold_values,
            actuation_enabled=actuation_enabled,
            prev=prev, duration_since=since, now=now, last_fired=last,
        )
        fires = apply_fire_policy(evaluation, runtime, now, fire=apply_fire)
        passes.append((group, evaluation, fires))
    return passes


# --------------------------------------------------------------------------
# Bookkeeping maintenance
# --------------------------------------------------------------------------

def prune_runtime(runtime: dict, live_rule_ids) -> int:
    """Drop runtime rows for rules that no longer exist; return count."""
    dead = [rid for rid in runtime if rid not in live_rule_ids]
    for rid in dead:
        del runtime[rid]
    return len(dead)


def reset_group_history(runtime: dict, group) -> None:
    """Clear episode history for one group's rules (toggle / rule edit).

    ``prev``/``since``/``fired_episode`` reset so a stale episode can neither
    suppress nor cause a surprise fire; the audit counters
    (``last_fired``/``fired_count``) survive. Rows absent from the group are
    untouched.
    """
    for rule in group.rules:
        row = runtime.get(rule.id)
        if row is None:
            continue
        row["prev"] = None
        row["since"] = None
        row["fired_episode"] = False


# --------------------------------------------------------------------------
# Suppressed-hit audit (M8 parity, plan §稽核)
# --------------------------------------------------------------------------

def suppressed_hits(evaluation, *, actuation_enabled: bool = True,
                    auto_master: bool = True) -> list:
    """Hits the cooldown gate blocked — candidates for audit records.

    A suppression is matched + qualified (duration gate passed) + not
    shadowed, but ``cooldown_ok`` is False. Shadowed hits (the control
    firewall already produced a winner) and duration-pending hits (still
    waiting, not blocked) are never suppressions.

    M8's noise filter — a suppression record only when a side effect would
    actually have been attempted — generalized for the dual-lane model:
    judgment-lane rules with actions always qualify (their events/services
    never wait on the actuation switch); control-lane rules qualify only
    when D5 (``actuation_enabled``) and the group's ``auto_master`` are on.
    Rules without actions never suppress-log (nothing to report). The
    caller decides whether to actually record (``build_record`` with
    ``cooldown_skipped=True``).
    """
    out: list = []
    for hit in evaluation.hits:
        if hit.shadowed or not hit.qualified or hit.cooldown_ok:
            continue
        if not hit.rule.actions:
            continue
        if hit.lane == "judgment" or (actuation_enabled and auto_master):
            out.append(hit)
    return out


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------

def build_record(group, hit: RuleHit, now: float,
                 runtime_row: dict | None, *,
                 cooldown_skipped: bool = False) -> dict:
    """One ring-buffer record for a fire (or a cooldown-suppressed hit).

    M1 records every action as ``record-only`` — the read path never drives
    a device. M2's executor replaces the status with the real dispatch
    result behind the D5 gate. Cooldown-suppressed hits (plan §稽核: every
    hit lands in the ring buffer, M8 parity) carry an empty action list —
    nothing was attempted.
    """
    row = runtime_row or {}
    actions = [] if cooldown_skipped else [
        {"kind": a.kind, "target": a.target, "status": "record-only"}
        for a in hit.rule.actions
    ]
    return {
        "ts": now,
        "group_id": group.id,
        "group": group.name,
        "rule_id": hit.rule.id,
        "rule": hit.rule.name,
        "lane": hit.lane,
        "edge": hit.edge,
        "cooldown_skipped": cooldown_skipped,
        "conditions": [dict(s) for s in hit.snapshots],
        "actions": actions,
        "fired_count": int(row.get("fired_count", 0)),
    }


def serialize_hit(hit: RuleHit, *, actuation_enabled: bool = True,
                  auto_master: bool = True) -> dict:
    """One hit as the dry-run / WS response shape (no record side effects).

    ``would_execute`` answers "if this fired right now, would the M2
    executor actually drive?": judgment-lane hits never wait on D5;
    control-lane hits need D5 and the group's auto_master; shadowed hits
    never execute (the control firewall already produced a winner).
    """
    would_execute = bool(
        hit.actionable
        and not hit.shadowed
        and (hit.lane == "judgment" or (actuation_enabled and auto_master))
    )
    return {
        "rule_id": hit.rule.id,
        "rule": hit.rule.name,
        "lane": hit.lane,
        "matched": hit.matched,
        "edge": hit.edge,
        "qualified": hit.qualified,
        "cooldown_ok": hit.cooldown_ok,
        "actionable": hit.actionable,
        "shadowed": hit.shadowed,
        "would_execute": would_execute,
        "conditions": [dict(s) for s in hit.snapshots],
        "actions": [serialize_action(a) for a in hit.rule.actions],
    }


# --------------------------------------------------------------------------
# Threshold resolution
# --------------------------------------------------------------------------

def resolve_threshold_values(thresholds, states) -> dict:
    """Threshold id → live value.

    Adopted thresholds (``entity_id`` set — engine-exported or M8-imported)
    read their number entity: no-reading states, missing entities and
    non-numeric states resolve to None (never match, M8 safety parity).
    Internal thresholds use the stored value.
    """
    out: dict = {}
    for item in thresholds:
        if not item.entity_id:
            out[item.id] = item.value
            continue
        raw = states.get(item.entity_id)
        if raw in NO_READING:
            out[item.id] = None
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            out[item.id] = None
            continue
        if value != value or value in (float("inf"), float("-inf")):
            out[item.id] = None
            continue
        out[item.id] = value
    return out


def _node_threshold_ids(node, out: set) -> None:
    if isinstance(node, ConditionGroup):
        for child in node.children:
            _node_threshold_ids(child, out)
        return
    target = getattr(node, "target", None)
    if target is not None and getattr(target, "threshold_id", ""):
        out.add(target.threshold_id)


def build_threshold_index(groups) -> dict:
    """Threshold id → [group ids] — the threshold-entity dispatch index.

    A write to an adopted threshold's number entity behaves like a sensor
    change: the shell re-evaluates exactly the groups whose conditions
    reference that threshold (M8 ``set_threshold_value`` semantics).
    """
    index: dict = {}
    for group in groups:
        for rule in group.rules:
            ids: set = set()
            _node_threshold_ids(rule.conditions, ids)
            for tid in ids:
                index.setdefault(tid, []).append(group.id)
    return index


def affected_groups(sensor_index: dict, threshold_index: dict,
                    thresholds, entity_id: str) -> set:
    """Group ids whose inputs the changed entity actually feeds (req. 4).

    A state change only re-evaluates the groups that reference the changed
    entity: the sensor→group index for condition sensors and entity
    targets, plus the adopted-threshold dispatch (a threshold whose
    ``entity_id`` matches the changed entity pulls in every group that
    references that threshold id). Internal thresholds have no entity and
    never dispatch through here — their value changes go through
    ``set_threshold_value`` instead.
    """
    out: set = set(sensor_index.get(entity_id, ()))
    for item in thresholds:
        if item.entity_id and item.entity_id == entity_id:
            out.update(threshold_index.get(item.id, ()))
    return out


def _node_refs(node, sensors: set, entities: set, thresholds: set) -> None:
    """Collect every reference a condition tree makes (sensors, entity
    targets, threshold ids) — the fault scan's input."""
    if isinstance(node, ConditionGroup):
        for child in node.children:
            _node_refs(child, sensors, entities, thresholds)
        return
    if getattr(node, "sensor", ""):
        sensors.add(node.sensor)
    for target in (getattr(node, "target", None),
                   getattr(node, "low", None),
                   getattr(node, "high", None)):
        if target is None:
            continue
        if getattr(target, "entity", ""):
            entities.add(target.entity)
        if getattr(target, "threshold_id", ""):
            thresholds.add(target.threshold_id)


def structural_faults(group, thresholds, known_entities) -> list:
    """Dangling references in one group — the fault binary_sensor's input.

    A fault is anything that would silently never match: a condition sensor
    that does not exist, an entity target that does not exist, a threshold
    reference with no such threshold, or an adopted threshold whose backing
    entity is gone. Deterministic (deduplicated, sorted).
    """
    sensors: set = set()
    entities: set = set()
    threshold_ids: set = set()
    for rule in group.rules:
        _node_refs(rule.conditions, sensors, entities, threshold_ids)
    by_id = {item.id: item for item in thresholds}
    faults: set = set()
    for sensor in sensors:
        if sensor not in known_entities:
            faults.add(f"sensor {sensor} not found")
    for entity in entities:
        if entity not in known_entities:
            faults.add(f"entity {entity} not found")
    for tid in threshold_ids:
        item = by_id.get(tid)
        if item is None:
            faults.add(f"threshold {tid} missing")
        elif item.entity_id and item.entity_id not in known_entities:
            faults.add(f"threshold {tid} entity {item.entity_id} missing")
    return sorted(faults)


# --------------------------------------------------------------------------
# M8 import (decision 1)
# --------------------------------------------------------------------------

def select_m8_imports(candidates, m8_section) -> list:
    """Rollup-causal entries eligible for import.

    ``candidates``: ``[{"entry_id", "title", "rule_count"}, ...]``;
    ``m8_section``: the engine file's ``m8`` dict. Entries with no rules,
    already imported, or explicitly dismissed (the user deleted the imported
    group) are filtered out — a deleted import never resurrects.
    """
    imported = (m8_section or {}).get("imported") or {}
    dismissed = (m8_section or {}).get("dismissed") or []
    return [
        dict(c) for c in candidates
        if int(c.get("rule_count") or 0) > 0
        and c.get("entry_id") not in imported
        and c.get("entry_id") not in dismissed
    ]


def install_m8_import(engine_file: EngineFile, rc_entry_id: str,
                      result: M8Import, now: float) -> GroupState:
    """Install one normalized M8 payload into the engine file (pure).

    First import creates the group; re-import of the same rc entry updates
    its rules IN PLACE — the user's name / enabled / auto_master edits and
    the group identity survive. Thresholds merge by id (the rc side is the
    source for its own exported thresholds). The imported marker is written
    and any prior dismissal cleared (an explicit import overrides it).
    """
    m8 = engine_file.m8
    imported = m8.setdefault("imported", {})
    dismissed = m8.setdefault("dismissed", [])
    src = result.groups[0] if result.groups else None

    prior = imported.get(rc_entry_id) or {}
    gid = str(prior.get("group_id") or "")
    if gid and gid in engine_file.groups:
        gs = engine_file.groups[gid]
        gs.rules = list(src.rules) if src is not None else []
    else:
        gid = src.id if src is not None else new_id()
        while gid in engine_file.groups:
            gid = new_id()
        gs = GroupState(
            group_id=gid,
            name=src.name if src is not None else "Imported M8 rules",
            enabled=True,
            auto_master=True,
            rules=list(src.rules) if src is not None else [],
        )
        engine_file.groups[gid] = gs

    position = {item.id: i for i, item in enumerate(engine_file.thresholds)}
    for item in result.thresholds:
        if item.id in position:
            engine_file.thresholds[position[item.id]] = item
        else:
            position[item.id] = len(engine_file.thresholds)
            engine_file.thresholds.append(item)

    imported[rc_entry_id] = {"group_id": gid, "imported_at": now}
    if rc_entry_id in dismissed:
        dismissed.remove(rc_entry_id)
    return gs