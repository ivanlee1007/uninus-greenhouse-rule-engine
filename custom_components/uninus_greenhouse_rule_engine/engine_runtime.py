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
- ``build_test_hit`` / ``prune_test_fires`` — the v0.8.0 test-fire pair:
  a synthetic always-actionable hit (the card's 實測 button IS the
  authorization) and the bound on its in-memory result registry;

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
    from .rules import (
        ConditionGroup, RuleGroup, new_id, rule_lane, serialize_action,
    )
except ImportError:  # flat import — unit tests add the component dir
    from const import NO_READING  # type: ignore[no-redef]
    from engine import (  # type: ignore[no-redef]
        RuleHit, apply_fire_policy, evaluate_group,
    )
    from engine_store import EngineFile, GroupState  # type: ignore[no-redef]
    from rules import (  # type: ignore[no-redef]
        ConditionGroup, RuleGroup, new_id, rule_lane, serialize_action,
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
        locked=gs.locked,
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
                   apply_fire: bool = True, entity_groups=None,
                   attrs=None, reassert_enabled: bool = True) -> list:
    """One entry-level evaluation pass over every enabled group.

    ``threshold_values`` is the already-resolved id → value map (see
    :func:`resolve_threshold_values`). ``entity_groups`` is the storage
    entity-group id → row map forwarded to ``evaluate_group`` for the
    per-target control firewall (v0.7.0); ``None`` keeps the group-id
    fallback. Returns ``[(group, evaluation, fires), ...]`` — disabled
    groups are skipped entirely (their rules keep stale bookkeeping until
    re-enabled, and ``reset_group_history`` decides what that means).
    Mutates ``runtime`` in place via the fire policy.

    ``apply_fire=False`` is the config-refresh path: bookkeeping syncs
    (prev/since) but nothing fires and no counters move — M8 parity
    (config changes must never surprise-fire). ``reassert_enabled``
    (v0.13.0) is the entry-option switch for the state-aware re-assertion
    check, forwarded to :func:`evaluate_group` (default True).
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
            entity_groups=entity_groups, attrs=attrs,
            reassert_enabled=reassert_enabled,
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
                    auto_master: bool = True,
                    runtime: dict | None = None) -> list:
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

    Episode latch (v0.4.2): when ``runtime`` (rule_id → row map) is given,
    a hit whose rule already fired for the CURRENT match episode never
    qualifies — the latch blocks it regardless of cooldown, so a "cooldown
    skipped" record would misattribute the blocker AND flood the ring
    buffer (one per tick for the whole cooldown window). A FRESH episode
    blocked by cooldown (``fired_episode`` False) still qualifies: there
    the cooldown is the only thing standing between the hit and a fire.
    """
    out: list = []
    for hit in evaluation.hits:
        if hit.shadowed or not hit.qualified or hit.cooldown_ok:
            continue
        if not hit.rule.actions:
            continue
        if runtime is not None:
            row = runtime.get(hit.rule.id) or {}
            if row.get("fired_episode"):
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

    v0.14.0 record categories (``record_kind``): every ring-buffer record
    carries its deviation class from a normal fire — "cooldown_skip"
    (suppressed hit), "reassert" (state-aware re-assertion fire, v0.13.0:
    the latch was bypassed because the drive target sat in the settled
    wrong state), "gated" (control fire that D5 / auto_master turned
    record-only — the actions keep their ``record-only`` status), or
    "fire" (plain). The max-runtime CUTOFF class stays structural (the
    executor appends ``cutoff`` to the stored record after dispatch — not
    visible at build time); the card's recordKind() merges all three
    sources. ``record_kind`` participates in the aggregation identity — a
    re-assertion or gated record never folds into a normal fire of
    otherwise identical content (the v0.7.2 lesson, one notch wider).
    """
    row = runtime_row or {}
    if cooldown_skipped:
        record_kind = "cooldown_skip"
    elif getattr(hit, "reasserted", False):
        record_kind = "reassert"
    elif hit.lane == "control" and not hit.actionable:
        record_kind = "gated"
    else:
        record_kind = "fire"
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
        "record_kind": record_kind,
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
# Test-fire (v0.8.0 — card 實測 button): one-shot REAL dispatch of a single
# saved rule. Pure helpers here; the HA shell (runtime.fire_test /
# executor.schedule_test_fire) owns the side effects.
# --------------------------------------------------------------------------

TEST_FIRE_KEEP = 8


def build_test_hit(rule, snapshots=()) -> RuleHit:
    """Synthetic always-actionable hit for one-shot test-fire dispatch.

    The card's 實測 button IS the authorization (user decision 2026-12-25):
    every *** flag is forced — matched / qualified / cooldown_ok /
    actionable, never shadowed — so D5, group auto_master, cooldown,
    shadowing and episode latches never suppress a test fire. Snapshots
    ride from a real ``rule_level_match`` pass so placeholder templates
    ({sensor} / {value} / {threshold} / {unit}) resolve to CURRENT live
    values, exactly like a real fire. ``lane`` follows the rule itself
    (``rule_lane``) so group-step fan-out and demand routing behave the
    same as in production.
    """
    return RuleHit(
        rule=rule,
        lane=rule_lane(rule),
        matched=True,
        edge=False,
        qualified=True,
        cooldown_ok=True,
        actionable=True,
        shadowed=False,
        snapshots=tuple(snapshots),
    )


def prune_test_fires(fires: dict, keep: int = TEST_FIRE_KEEP) -> list:
    """Bound the in-memory test-fire registry — return removed test ids.

    Eviction is oldest-first (``started``), preferring FINISHED entries
    so a run the card is still polling survives; running entries are
    evicted only when there are not enough finished ones — a bounded
    registry beats pinning memory forever. Never persisted, never
    exported — the registry dies with the runtime (decision ②: results
    live only in the transient panel).
    """
    overflow = len(fires) - keep
    if overflow <= 0:
        return []
    ordered = sorted(fires.items(),
                     key=lambda kv: (kv[1].get("started") or 0.0, kv[0]))
    removed = [tid for tid, entry in ordered
               if entry.get("status") != "running"][:overflow]
    if len(removed) < overflow:
        chosen = set(removed)
        for tid, _entry in ordered:
            if len(removed) >= overflow:
                break
            if tid not in chosen:
                removed.append(tid)
                chosen.add(tid)
    for test_id in removed:
        fires.pop(test_id, None)
    return removed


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


class UnknownEntityGroupError(ValueError):
    """A rule action references an entity group that does not exist
    (save-time gate — decision ★7 sibling; atomic save contract)."""


def entity_group_references(groups, gid) -> list:
    """[(group_name, rule_name)] for every rule action referencing entity
    group ``gid`` — the delete guard's input (decision ★2: a referenced
    group is refused deletion). Duck-typed over RuleGroup / GroupState /
    raw probes; actions without ``group`` never match."""
    refs = []
    for gs in groups or []:
        gname = str(getattr(gs, "name", "") or "")
        for rule in getattr(gs, "rules", None) or []:
            for action in getattr(rule, "actions", None) or []:
                if getattr(action, "group", "") == gid:
                    refs.append(
                        (gname, str(getattr(rule, "name", "") or "")))
    return refs


def check_entity_group_refs(group, entity_groups) -> None:
    """Save-path gate: every ``action.group`` must resolve in
    ``entity_groups`` (the storage dict). Raises listing ALL offenders —
    one bad reference rejects the whole save (atomic contract).
    ``entity_groups=None`` skips the gate (defensive; the runtime save
    paths always pass the file's mapping)."""
    if entity_groups is None:
        return
    missing = set()
    for rule in group.rules:
        for action in rule.actions:
            gid = getattr(action, "group", "")
            if gid and gid not in entity_groups:
                missing.add((gid, str(rule.id), str(rule.name)))
    if missing:
        detail = "; ".join(
            f"rule {rid!r} ({rname}): entity group {gid!r} not found"
            for gid, rid, rname in sorted(missing))
        raise UnknownEntityGroupError(
            f"unknown entity group reference: {detail}")


def structural_faults(group, thresholds, known_entities,
                      entity_groups=None) -> list:
    """Dangling references in one group — the fault binary_sensor's input.

    A fault is anything that would silently never match: a condition sensor
    that does not exist, an entity target that does not exist, a threshold
    reference with no such threshold, an adopted threshold whose backing
    entity is gone, or an action whose entity group reference no longer
    resolves (``entity_groups`` given). Deterministic (deduplicated,
    sorted)."""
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
    if entity_groups is not None:
        for rule in group.rules:
            for action in rule.actions:
                gid = getattr(action, "group", "")
                if gid and gid not in entity_groups:
                    faults.add(f"entity group {gid} missing")
    return sorted(faults)


def pre_import_snapshot(mode) -> bool:
    """Whether an ``engine_import`` must snapshot the CURRENT state
    BEFORE mutating it (v0.10.0).

    ``replace`` makes the envelope the whole engine — an accidental
    replace is otherwise unrecoverable (production incident
    2026-12-25), so the runtime takes a backup snapshot first
    (best effort; the store's degraded guard still applies inside
    ``async_backup``). ``merge`` is the routine upsert path and must
    NOT consume rotation slots. Unknown/missing modes fail safe
    toward snapshotting; ``import_payload`` rejects them before any
    mutation anyway.
    """
    return str(mode or "replace") == "replace"


def build_op_record(ts, op: str, result: str, *, error: str = "",
                    user_id: str = "", user_name: str = "",
                    card_version: str = "", detail: dict | None = None) -> dict:
    """One operation-audit entry (v0.11.0) — pure shaping, no HA.

    ``result`` is ``"ok"`` or ``"error"``; ``error`` carries the WS error
    code on failures (the evidence: who TRIED what, and what happened).
    ``detail`` must stay small and bounded (counts, names, ids) — never
    full rule JSON (ring-size discipline, same as records)."""
    return {
        "ts": float(ts),
        "op": str(op),
        "result": str(result),
        "error": str(error or ""),
        "user_id": str(user_id or ""),
        "user_name": str(user_name or ""),
        "card_version": str(card_version or ""),
        "detail": dict(detail or {}),
    }


