"""M2 executor pure core — the semantics the HA shell must not improvise.

Everything here is pure (no HA imports): dispatch planning with placeholder
resolution, per-step result shapes, the shared-demand OR-aggregate that
never auto-re-enables after a restart or owner loss (water-control
generalization), max-runtime cutoff eligibility, feedback verification
(never claims a stop that was not observed), and cross-group exclusivity
claims. The HA-coupled shell (runtime.py) owns the actual service calls,
timers and persistence — this module owns the decisions.
"""
from __future__ import annotations

try:  # package import (runtime)
    from .const import (ACTUATION_KINDS, PLACEHOLDER_KEYS, PLACEHOLDER_RE,
                        SHARED_DEMAND_KINDS)
    from .rules import validate_rule
except ImportError:  # flat import — unit tests add the component dir
    from const import (ACTUATION_KINDS, PLACEHOLDER_KEYS, PLACEHOLDER_RE,
                       SHARED_DEMAND_KINDS)
    from rules import validate_rule

# Action kinds whose ``data`` is a placeholder template. Every other kind
# carries literal payloads (e.g. cover_set_position's position) and must
# never be template-resolved.
_TEMPLATE_KINDS = ("service_call", "fire_event")


# --------------------------------------------------------------------------
# Placeholder resolution (nutrient-tank action_data pattern, generalized)
# --------------------------------------------------------------------------

def build_placeholder_context(hit, group_name, *, now_iso,
                              unit_by_threshold=None) -> dict:
    """Map one hit + its group context onto every declared placeholder key.

    The primary reference is the hit's FIRST condition snapshot (the
    triggering condition): its sensor is ``{sensor}``, its live reading is
    ``{value}``/``{current}``/``{state}``, its resolved threshold is
    ``{threshold}`` and ``{unit}`` (looked up by the snapshot's threshold
    id). Edge hits contribute ``{direction}``. A hit without snapshots
    yields empty strings — resolution never raises.
    """
    snap = hit.snapshots[0] if hit.snapshots else {}
    current = snap.get("current")
    resolved = snap.get("resolved")
    threshold_id = ""
    target = snap.get("target")
    if isinstance(target, dict):
        threshold_id = str(target.get("threshold_id") or "")
    unit = ""
    if threshold_id and unit_by_threshold:
        unit = str(unit_by_threshold.get(threshold_id) or "")
    rule = hit.rule
    direction = rule.edge_direction if getattr(hit, "edge", False) else ""
    return {
        "sensor": str(snap.get("sensor") or ""),
        "value": "" if current is None else current,
        "current": "" if current is None else current,
        "threshold": "" if resolved is None else resolved,
        "unit": unit,
        "direction": direction,
        "state": "" if current is None else str(current),
        "rule": rule.name,
        "group": str(group_name or ""),
        "time": str(now_iso or ""),
    }


def resolve_placeholders(value, context):
    """Recursively resolve ``{key}`` templates inside ``value``.

    A string that IS exactly one placeholder keeps the raw context value
    (type preserved — services that expect numbers get numbers); embedded
    placeholders substitute as strings. Unknown keys (blocked at validation
    time) and non-string values pass through untouched.
    """
    if isinstance(value, str):
        whole = PLACEHOLDER_RE.fullmatch(value)
        if whole:
            key = whole.group(1)
            if key not in PLACEHOLDER_KEYS:
                return value
            return context.get(key, "")

        def _sub(match):
            key = match.group(1)
            if key not in PLACEHOLDER_KEYS:
                return match.group(0)
            raw = context.get(key, "")
            return "" if raw is None else str(raw)

        return PLACEHOLDER_RE.sub(_sub, value)
    if isinstance(value, dict):
        return {k: resolve_placeholders(v, context) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [resolve_placeholders(v, context) for v in value]
    return value


def resolve_action_data(action, context) -> dict:
    """The placeholder-resolved data payload of a template action."""
    data = getattr(action, "data", None) or {}
    return resolve_placeholders(data, context)


# --------------------------------------------------------------------------
# Dispatch planning
# --------------------------------------------------------------------------

def build_dispatch_plan(rule, hit, group_name, *, now_iso,
                        unit_by_threshold=None, entity_groups=None) -> list:
    """One hit → the ordered execution steps of its rule's action sequence.

    Order is preserved exactly (the control-lane firewall already picked
    the winner; the sequence runs top to bottom). Only ``service_call`` /
    ``fire_event`` data are template-resolved; every other kind keeps its
    literal payload. Gates (``delay_after`` / ``on_failure``) ride along
    per step. The plan builder is gate-agnostic: D5 / auto_master gating
    is projected by ``serialize_hit``'s ``would_execute`` and enforced in
    the shell — a judgment-lane hit still produces a plan.

    Entity-group actions (``action.group``, decision ★3) expand HERE, in
    the pure core: one action stays one step (``index`` unchanged) and
    the resolved member list rides inside ``step["group"]``; ``target``
    is blanked so no consumer can accidentally drive an empty target.
    An unknown group id fails fast (ValueError) — the dry-run and the
    live dispatch can never disagree about a group that does not exist.
    """
    context = build_placeholder_context(
        hit, group_name, now_iso=now_iso, unit_by_threshold=unit_by_threshold)
    steps = []
    for index, action in enumerate(rule.actions):
        if action.kind in _TEMPLATE_KINDS:
            data = resolve_action_data(action, context)
        else:
            data = dict(action.data) if isinstance(action.data, dict) else {}
        step = {
            "index": index,
            "kind": action.kind,
            "target": action.target,
            "service": action.service,
            "event_type": action.event_type,
            "data": data,
            "delay_after": action.delay_after,
            "on_failure": action.on_failure,
        }
        if action.group:
            eg = (entity_groups or {}).get(action.group)
            if eg is None:
                raise ValueError(f"unknown entity group {action.group!r}")
            members = [str(m) for m in (eg.get("members") or [])]
            step["group"] = {"id": action.group,
                             "name": str(eg.get("name") or ""),
                             "members": members,
                             "member_count": len(members)}
            step["target"] = ""
        steps.append(step)
    return steps


def step_result(index, kind, status, detail="", target="") -> dict:
    """One dispatched step's outcome record — a dispatch RESULT, not an
    intent (M8 wrapper pattern). ``status`` ∈ executed / failed / skipped.
    ``target`` is the entity the step drove ("" for target-less kinds and
    entity-group steps — group members carry their own targets inside
    ``members``). v0.4.2: carried on EVERY dispatch path so record
    consumers (the causal card) can match actions to entities."""
    return {"index": index, "kind": kind, "status": status,
            "detail": detail, "target": target}


# --------------------------------------------------------------------------
# Shared demand output (water-control alarm-group generalization)
# --------------------------------------------------------------------------

def shared_demand_tick(member_hits, state, *, owner_present=True) -> dict:
    """Pure OR-aggregate over a shared demand's member rules.

    ``member_hits`` maps rule_id → whether that member currently holds the
    demand. ``state`` is the persisted aggregate ``{"demand_on", "armed",
    "members"}``. Semantics (plan §4.4):

    - any member holding → demand ON; the last member releasing → OFF.
    - ``owner_present=False`` (the guarded owner or its independent
      non-HA cutoff is gone) → forced OFF; the demand never stays claimed
      by a rule set that lost its owner.
    - ``armed=False`` (fresh state after a restart, or an operator turned
      it off) → member hits are TRACKED but the demand stays OFF and a
      ``suppressed`` event fires once — it never auto-re-enables. Only an
      explicit re-arm (shell/WS) resumes aggregation.
    """
    hits = {str(rid): bool(on) for rid, on in (member_hits or {}).items()}
    prev = state or {}
    prev_on = bool(prev.get("demand_on"))
    armed = bool(prev.get("armed"))
    events = []

    if not owner_present:
        if prev_on:
            events.append({"kind": "owner_lost"})
        return {
            "demand_on": False,
            "state": {"demand_on": False, "armed": armed, "members": []},
            "events": events,
        }

    active = sorted(rid for rid, on in hits.items() if on)

    if not armed:
        already_reported = bool(prev.get("suppressed_reported"))
        if active and not already_reported:
            events.append({"kind": "suppressed", "members": active})
        return {
            "demand_on": False,
            "state": {
                "demand_on": False,
                "armed": False,
                "members": active,
                "suppressed_reported": bool(active),
            },
            "events": events,
        }

    demand_on = bool(active)
    if demand_on and not prev_on:
        events.append({"kind": "on", "members": active})
    elif not demand_on and prev_on:
        events.append({"kind": "off", "members": active})
    return {
        "demand_on": demand_on,
        "state": {"demand_on": demand_on, "armed": True, "members": active},
        "events": events,
    }


# --------------------------------------------------------------------------
# Shared-demand wiring decisions (M2-E — the shell maps these to calls)
# --------------------------------------------------------------------------

def demand_unique_id(entry_id: str, target: str) -> str:
    """Stable identity for one demand-target sensor (uuid5, HA-free)."""
    from uuid import NAMESPACE_URL, uuid5
    return uuid5(NAMESPACE_URL, f"uninus_greenhouse_rule_engine:demand:{entry_id}:{target}").hex


def demand_drive_service(target: str, transition: str) -> tuple[str, str]:
    """(domain, service) for a shared-demand aggregate transition.

    ``homeassistant.turn_on``/``turn_off`` do not drive cover targets in
    current core, so cover demands go through the cover domain directly.
    """
    if str(target or "").startswith("cover."):
        return ("cover", "open_cover" if transition == "on" else "close_cover")
    return ("homeassistant", "turn_on" if transition == "on" else "turn_off")


def demand_members(groups) -> dict:
    """target entity → [(group_id, rule_id)] for every ``shared_demand_on``
    action across the given groups.

    ``shared_demand_off`` is NOT a member — it is the forced-off + disarm
    surface (plan §4.4: the aggregate owns the target; an off action ends
    the demand and requires an explicit re-arm). Same shape tolerance as
    :func:`target_claims` (GroupState / dict probes / Rule instances / raw
    rule dicts); malformed rules are skipped, not raised.
    """
    members: dict = {}
    for gs in groups or []:
        if isinstance(gs, dict):
            group_id = str(gs.get("group_id") or gs.get("id") or "")
            raw_rules = gs.get("rules") or []
        else:
            group_id = str(
                getattr(gs, "group_id", "") or getattr(gs, "id", "") or "")
            raw_rules = getattr(gs, "rules", None) or []
        for raw in raw_rules:
            try:
                rule = validate_rule(raw)
            except (ValueError, TypeError):
                continue
            for action in rule.actions:
                if action.kind == "shared_demand_on" and action.target:
                    members.setdefault(action.target, []).append(
                        (group_id, rule.id))
    return members


def demand_step(member_hits, state, *, gated, owner_present=True) -> dict:
    """One shared-demand aggregate evaluation (M2-E).

    Wraps :func:`shared_demand_tick` with the gating freeze: when
    ``gated`` (D5 off, group disabled or manual), the aggregate FREEZES —
    no state change, no transition, no event (a mode switch never drives:
    the engine neither turns its output on nor off while paused; the next
    gated evaluation resumes from the frozen baseline). Returns
    ``{"applied", "state", "transition": "on"|"off"|None, "events"}`` —
    the shell maps transitions to service calls and owns persistence.
    """
    prev = state or {}
    if gated:
        return {"applied": False, "state": prev, "transition": None,
                "events": []}
    out = shared_demand_tick(member_hits, prev, owner_present=owner_present)
    prev_on = bool(prev.get("demand_on"))
    new_on = bool(out["demand_on"])
    if new_on and not prev_on:
        transition = "on"
    elif not new_on and prev_on:
        transition = "off"
    else:
        transition = None
    return {
        "applied": True,
        "state": out["state"],
        "transition": transition,
        "events": out["events"],
    }


def disarm_demand_state(state) -> dict:
    """Forced-off + disarm (a ``shared_demand_off`` action or an operator
    disarm that already made its own off call): the demand ends and never
    resumes without an explicit re-arm. Members are kept for tracking; the
    suppressed report resets — a fresh episode of silence is worth one
    more audit line."""
    prev = state or {}
    return {
        "demand_on": False,
        "armed": False,
        "members": [str(m) for m in (prev.get("members") or [])],
        "suppressed_reported": False,
    }


def restart_disarm_state(state) -> dict:
    """Boot-time / operator disarm (plan §4.4: 重啟後不自動重新啟用):
    ``armed=False`` but the persisted ``demand_on`` baseline is KEPT, so
    the first gated evaluation reconciles the target exactly once — a run
    the engine started but is no longer armed for ends; it never turns
    itself back on, and the state never diverges from the target."""
    prev = state or {}
    return {
        "demand_on": bool(prev.get("demand_on")),
        "armed": False,
        "members": [str(m) for m in (prev.get("members") or [])],
        "suppressed_reported": bool(prev.get("suppressed_reported")),
    }


def rearm_demand_state(state) -> dict:
    """Operator re-arm: aggregation resumes on the next evaluation; the
    members/baseline carry over (an on-transition re-asserts the target)."""
    prev = state or {}
    return {
        "demand_on": bool(prev.get("demand_on")),
        "armed": True,
        "members": [str(m) for m in (prev.get("members") or [])],
        "suppressed_reported": bool(prev.get("suppressed_reported")),
    }


# --------------------------------------------------------------------------
# Max-runtime cutoff (water-control cutoff generalization)
# --------------------------------------------------------------------------

def check_max_runtime(rule, *, on_since, now, still_holds) -> dict | None:
    """Cutoff decision for one control rule's continuously-on target.

    ``None`` when the rule declares no ``max_runtime_seconds``, the target
    is not tracked as on (``on_since is None``), the limit has not elapsed,
    or the driving condition no longer holds (that is a normal release,
    not a fault). Otherwise the cutoff verdict with the overshoot.
    """
    limit = getattr(rule, "max_runtime_seconds", None)
    if limit is None or on_since is None or not still_holds:
        return None
    elapsed = float(now) - float(on_since)
    limit = float(limit)
    if elapsed < limit:
        return None
    return {
        "cutoff": True,
        "exceeded_by": elapsed - limit,
        "elapsed": elapsed,
        "limit": limit,
    }


# --------------------------------------------------------------------------
# Feedback verification (water-control / fan semantics)
# --------------------------------------------------------------------------

def feedback_check(*, expected, observed, elapsed, timeout) -> dict:
    """One feedback observation for a dispatched actuation.

    ``confirmed`` only when the target actually reported the expected
    state. Within the timeout without the expected state: ``pending``.
    After the timeout without it: ``unconfirmed`` — the ONLY negative
    terminal. The engine never claims a stop it did not observe; callers
    record ``on_unconfirmed`` / ``off_unconfirmed`` instead.
    """
    if observed is not None and observed == expected:
        return {"status": "confirmed", "observed": observed}
    if elapsed >= timeout:
        return {"status": "unconfirmed", "observed": observed}
    return {"status": "pending", "observed": observed}


def feedback_aggregate(verdicts) -> str:
    """Group-level feedback verdict (decision ★2 — ALL members must
    confirm). ``verdicts``: per-member terminal statuses from the
    shell's feedback waits (``confirmed`` / ``pending`` / ``unconfirmed``).
    Any unconfirmed → ``unconfirmed`` (the only negative terminal); all
    confirmed → ``confirmed``; otherwise ``pending``. Empty → ``""``
    (nothing was awaited — e.g. an empty group drives no member)."""
    vs = [str(v) for v in verdicts if v]
    if not vs:
        return ""
    if all(v == "confirmed" for v in vs):
        return "confirmed"
    if any(v == "unconfirmed" for v in vs):
        return "unconfirmed"
    return "pending"


# --------------------------------------------------------------------------
# Cross-group exclusivity (fan-style single ownership, plan §4.6)
# --------------------------------------------------------------------------

def _entity_group_members(eg) -> tuple:
    """Member ids from a stored row (dict) or a validated EntityGroup."""
    if eg is None:
        return ()
    if isinstance(eg, dict):
        return tuple(str(m) for m in (eg.get("members") or []))
    return tuple(str(m) for m in (getattr(eg, "members", None) or ()))


def target_claims(groups, entity_groups=None) -> dict:
    """entity_id → [(group_id, rule_id, action_kind)] for every actuation
    target declared across the given groups.

    Entity-group actions (``action.group``) contribute EVERY member as a
    claim of the referencing rule group (decision ★2 sibling: the
    one-target-one-group gate holds per member — two rule groups can
    never claim the same physical entity through different group
    references). An unresolvable group id contributes nothing here; the
    runtime save path rejects unknown references BEFORE claims are
    collected, so that branch is purely defensive.

    Accepts GroupState objects, plain dicts, Rule objects or raw rule
    dicts (``validate_rule`` passes Rule instances through). Malformed
    rules are skipped, not raised — fault reporting belongs to
    ``structural_faults``; claim collection must never explode on them.
    """
    claims: dict = {}
    for gs in groups or []:
        if isinstance(gs, dict):
            group_id = str(gs.get("group_id") or gs.get("id") or "")
            raw_rules = gs.get("rules") or []
        else:
            group_id = str(
                getattr(gs, "group_id", "") or getattr(gs, "id", "") or "")
            raw_rules = getattr(gs, "rules", None) or []
        for raw in raw_rules:
            try:
                rule = validate_rule(raw)
            except (ValueError, TypeError):
                continue
            for action in rule.actions:
                if action.kind not in ACTUATION_KINDS:
                    continue
                if action.group:
                    for member in _entity_group_members(
                            (entity_groups or {}).get(action.group)):
                        claims.setdefault(member, []).append(
                            (group_id, rule.id, action.kind))
                elif action.target:
                    claims.setdefault(action.target, []).append(
                        (group_id, rule.id, action.kind))
    return claims


def _exclusive_claims(claims):
    """Device/cover claims only — drop shared_demand_on/off entries.

    A shared-demand target is multi-group by design (M2-E aggregation,
    M4-D irrigation), so it is never an exclusivity conflict; device and
    cover targets keep the one-target-one-group rule.
    """
    out = {}
    for target, entries in claims.items():
        device = [e for e in entries if e[2] not in SHARED_DEMAND_KINDS]
        if device:
            out[target] = device
    return out


def find_claim_conflicts(claims) -> list:
    """Targets claimed by MORE THAN ONE group. Two rules of the SAME group
    sharing a target is fine — the control lane's first-match firewall
    resolves them in order. shared_demand targets are exempt (multi-group
    by design — M2-E aggregation / M4-D irrigation)."""
    claims = _exclusive_claims(claims)
    conflicts = []
    for entity in sorted(claims):
        entries = claims[entity]
        group_ids = sorted({str(entry[0]) for entry in entries})
        if len(group_ids) > 1:
            conflicts.append({
                "entity": entity,
                "groups": group_ids,
                "claims": [list(entry) for entry in entries],
            })
    return conflicts


# --------------------------------------------------------------------------
# HA service mapping (pure — the shell owns the actual calls)
# --------------------------------------------------------------------------

_FEEDBACK_STATES = {
    "cover_open": "open",
    "cover_close": "closed",
    "device_turn_on": "on",
    "device_turn_off": "off",
    "shared_demand_on": "on",
    "shared_demand_off": "off",
}


def service_call_for(action):
    """Map one action to an ``(domain, service, data)`` HA service call.

    ``None`` means the action is not a service call — ``fire_event`` rides
    the bus instead. ``service_call`` splits its ``domain.name``; every
    other kind maps to its canonical HA service against the action target.
    """
    kind = action.kind
    target = action.target
    if kind == "cover_open":
        return ("cover", "open_cover", {"entity_id": target})
    if kind == "cover_close":
        return ("cover", "close_cover", {"entity_id": target})
    if kind == "cover_stop":
        return ("cover", "stop_cover", {"entity_id": target})
    if kind == "cover_set_position":
        return ("cover", "set_cover_position",
                {"entity_id": target,
                 "position": (action.data or {}).get("position")})
    if kind in ("device_turn_on", "shared_demand_on"):
        return ("homeassistant", "turn_on", {"entity_id": target})
    if kind in ("device_turn_off", "shared_demand_off"):
        return ("homeassistant", "turn_off", {"entity_id": target})
    if kind == "device_toggle":
        return ("homeassistant", "toggle", {"entity_id": target})
    if kind == "service_call":
        domain, _, name = str(action.service).partition(".")
        return (domain, name, dict(action.data or {}))
    return None


def expected_feedback_state(kind):
    """The state an actuation target must report for the dispatch to count
    as confirmed — ``None`` for kinds without deterministic feedback
    (stop / toggle / position / service / event)."""
    return _FEEDBACK_STATES.get(kind)


def cutoff_call_for(action):
    """The reverse/stop command a max-runtime cutoff dispatches for an
    ON-kind action — ``None`` when the action has no cutoff semantics
    (OFF kinds, stop, toggle, position, service, event)."""
    if action.kind == "cover_open":
        return ("cover", "stop_cover", {"entity_id": action.target})
    if action.kind in ("device_turn_on", "shared_demand_on"):
        return ("homeassistant", "turn_off", {"entity_id": action.target})
    return None


# --------------------------------------------------------------------------
# Per-member run markers (decision ★10) — the cutoff sweep must see every
# tracked member of a group action, and legacy single-marker rows (on_since
# / on_target / on_kind, persisted before entity groups) migrate into the
# same view. Pure dict helpers over one runtime row; the shell owns I/O.
# --------------------------------------------------------------------------

def group_step_outcome(index, kind, gname, member_results) -> dict:
    """Aggregate per-member results into ONE step outcome (decision ★3).

    ``member_results``: the per-member ``step_result`` dicts (each carries
    ``target``, plus ``feedback`` when a verdict was awaited). Status:
    ``executed`` only when EVERY member executed; ``failed`` when any
    member failed; ``skipped`` otherwise (decision ★6's empty-group skip
    and ★1's aborted tail both land here). Detail carries the n/N summary
    plus each failure's target and reason; the group feedback verdict is
    ALL-members-confirmed (decision ★2) via :func:`feedback_aggregate`.
    """
    ok = sum(1 for m in member_results if m.get("status") == "executed")
    failed = [m for m in member_results if m.get("status") == "failed"]
    total = len(member_results)
    if total and ok == total:
        status = "executed"
    elif failed:
        status = "failed"
    else:
        status = "skipped"
    detail = f"entity group '{gname}' {ok}/{total}"
    if failed:
        detail += "; " + "; ".join(
            f"{m.get('target')}: {m.get('detail', '')}"
            for m in failed)[:300]
    outcome = {"index": index, "kind": kind, "status": status,
               "detail": detail, "target": ""}
    outcome["members"] = list(member_results)
    agg = feedback_aggregate(
        [m.get("feedback") or "" for m in member_results])
    if agg:
        outcome["feedback"] = agg
    return outcome


def run_marker_entries(row) -> dict:
    """{target: {"on_since": float, "on_kind": str}} view over one row.

    Junk entries are dropped leniently (markers are state, not config).
    """
    out: dict = {}
    members = row.get("on_members")
    if isinstance(members, dict):
        for target, mrow in members.items():
            if not isinstance(target, str) or not target:
                continue
            if not isinstance(mrow, dict):
                continue
            since = mrow.get("on_since")
            kind = mrow.get("on_kind")
            if isinstance(since, bool) or not isinstance(since, (int, float)):
                continue
            if not isinstance(kind, str) or not kind:
                continue
            out[target] = {"on_since": float(since), "on_kind": kind}
    target = row.get("on_target")
    since = row.get("on_since")
    kind = row.get("on_kind")
    if (isinstance(target, str) and target and target not in out
            and not isinstance(since, bool)
            and isinstance(since, (int, float))
            and isinstance(kind, str) and kind):
        out[target] = {"on_since": float(since), "on_kind": kind}
    return out


def run_marker_set(row, target, kind, since) -> None:
    """Record one tracked run start (per-member; group steps call this
    per member). Writes only the new key — legacy keys stay untouched
    for single-target rows; :func:`run_marker_entries` merges both."""
    members = row.get("on_members")
    if not isinstance(members, dict):
        members = {}
        row["on_members"] = members
    members[str(target)] = {"on_since": float(since),
                            "on_kind": str(kind)}


def run_marker_clear(row, target=None) -> None:
    """Drop one member's marker, or (``target=None``) every marker plus
    the legacy single-marker keys."""
    if target is None:
        row.pop("on_members", None)
        for key in ("on_since", "on_target", "on_kind"):
            row.pop(key, None)
        return
    target = str(target)
    members = row.get("on_members")
    if isinstance(members, dict) and target in members:
        members.pop(target, None)
        if not members:
            row.pop("on_members", None)
    if row.get("on_target") == target:
        for key in ("on_since", "on_target", "on_kind"):
            row.pop(key, None)


# --------------------------------------------------------------------------
# Save-time exclusivity gate (plan §4.6: one drive target, one owning group)
# --------------------------------------------------------------------------

def _group_gid(gs) -> str:
    """Group id from a GroupState (.group_id), a RuleGroup (.id) or a dict
    probe — the three shapes the shell passes in."""
    if isinstance(gs, dict):
        return str(gs.get("group_id") or gs.get("id") or "")
    return str(
        getattr(gs, "group_id", "") or getattr(gs, "id", "") or "")


def find_save_conflicts(incoming, existing_groups,
                        entity_groups=None) -> list:
    """Cross-group exclusivity check for ONE incoming group.

    ``incoming`` is anything :func:`target_claims` understands — a
    validated RuleGroup, a stored GroupState, or a ``{group_id, rules}``
    probe. The incoming group's own id is skipped: an upsert never
    conflicts with itself, and same-group duplicates are resolved by the
    control lane's first-match firewall. shared_demand targets are exempt
    (multi-group by design — M2-E aggregation / M4-D irrigation). Group
    actions claim per member (``entity_groups`` maps group id → stored
    row), so a member-level collision across groups is caught here too.
    Returns the conflict list (empty = save allowed).
    """
    incoming_claims = _exclusive_claims(
        target_claims([incoming], entity_groups))
    incoming_gid = _group_gid(incoming)
    conflicts = []
    for gs in existing_groups or []:
        gid = _group_gid(gs)
        if gid == incoming_gid:
            continue
        other_claims = _exclusive_claims(
            target_claims([gs], entity_groups))
        for entity in sorted(set(incoming_claims) & set(other_claims)):
            conflicts.append({
                "entity": entity,
                "groups": sorted([incoming_gid, gid]),
                "incoming_claims": [list(e) for e in incoming_claims[entity]],
                "other_claims": [list(e) for e in other_claims[entity]],
            })
    return conflicts


def format_claim_conflicts(conflicts, names=None) -> str:
    """Human-readable conflict summary for error messages (WS + logs)."""
    names = names or {}
    parts = []
    for conflict in conflicts:
        label = " / ".join(
            str(names.get(gid, gid)) for gid in conflict["groups"])
        parts.append(f"{conflict['entity']}（{label}）")
    return ("drive target conflict — one target belongs to one group: "
            + "; ".join(parts))