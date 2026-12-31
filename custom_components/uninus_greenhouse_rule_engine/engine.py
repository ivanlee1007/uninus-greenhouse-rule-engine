"""Pure rule evaluation: conditions, triggers, dual-lane group evaluation.

No Home Assistant imports. Runtime wiring (subscriptions, timers, action
execution, threshold number entities) lands in M1+; this module is the
testable semantics core.

Lane model (design §4.6, user decision 2026-12-21; per-target scope
user decision 2026-12-23):
- A rule with any ACTUATION_KINDS action belongs to the CONTROL lane:
  firewall-style first-match ordered chain, scoped PER DRIVE TARGET
  (v0.7.0) — within one pass a control rule is shadowed only when its
  actuation targets (entity-group actions expand to their members)
  overlap targets already claimed by an earlier matching control rule.
  Rules driving disjoint entities all win and fire; conflicting drives
  over the same entity still resolve first-match, so no conflicting
  command pair can fire.
- Every other rule belongs to the JUDGMENT lane: evaluate-all — every match
  is reported and actionable (subject to duration/cooldown gates).
- ``actuation_enabled`` (entry D5) and the group ``auto_master`` gate the
  CONTROL lane only. Judgment-lane hits stay actionable when either is off:
  their events/services are the alarm/notification side (M8 audit-trail
  precedent — the judgment side never waits on the actuation switch).

Safety invariants (M8 parity, carried over):
- No-reading states (None/""/unknown/unavailable/none) never match and never
  drive; an unresolvable threshold/entity target never matches.
- An empty condition group never matches (a rule must never fire on nothing).
- Edge triggers never fire on unknown history (``previous=None``).
- A control rule that FIRES resets the match episodes of opposite-polarity
  rivals on overlapping drive targets (v0.12.0): a physical interruption by a
  rival rule re-arms the interrupted side instead of latching it shut.
- A control rule whose condition keeps matching but whose drive target sits
  in the settled WRONG state re-asserts (once per cooldown) while
  ``reassert_enabled`` (v0.13.0): a manual/legacy intervention does not
  permanently defeat the rule's intent. No-reading and in-transit cover
  states never diverge.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

try:  # package import (runtime)
    from .const import (
        ACTUATION_KINDS, CLOSE_REQUEST_KINDS, COVER_MOVING_STATES,
        EXPECTED_TARGET_STATE, NO_READING, OPEN_REQUEST_KINDS,
    )
    from .rules import (
        ConditionGroup, Rule, RuleGroup, rule_lane, serialize_target,
    )
except ImportError:  # flat import — unit tests add the component dir
    from const import (
        ACTUATION_KINDS, CLOSE_REQUEST_KINDS, COVER_MOVING_STATES,
        EXPECTED_TARGET_STATE, NO_READING, OPEN_REQUEST_KINDS,
    )
    from rules import (
        ConditionGroup, Rule, RuleGroup, rule_lane, serialize_target,
    )


@dataclass(frozen=True)
class RuleHit:
    """One matched rule with its live condition snapshots and gate results."""

    rule: Rule
    lane: str = "judgment"
    matched: bool = False
    edge: bool = False
    qualified: bool = False
    cooldown_ok: bool = False
    actionable: bool = False
    shadowed: bool = False
    snapshots: tuple = ()
    reassert: bool = False   # v0.13.0: drive target settled in wrong state
    reasserted: bool = False  # v0.14.0: THIS fire was a re-assertion (latch
                              # bypassed) — marks the record, not the target


@dataclass(frozen=True)
class GroupEvaluation:
    """Result of one group pass: every hit + the first control-lane winner.

    With per-target shadowing (v0.7.0) a pass can yield several winning
    control hits (disjoint drive targets); ``control_hit`` stays the FIRST
    non-shadowed control hit for the informational sensors/tests.

    ``levels`` maps rule_id → the raw LEVEL match of every enabled rule
    (before edge transformation) — the runtime feed for bookkeeping: edge
    history (``prev``) and duration episodes (``since``) both track level
    state, not edge state.

    ``episode_resets`` (v0.12.0) carries (closer_id, rival_id) candidate
    pairs: a control rule that matched AND claimed its targets this pass is
    paired with every enabled rule of the OPPOSITE request polarity on
    overlapping drive targets. apply_fire_policy consumes a pair only when
    the closer actually FIRED — matched-but-gated or shadowed closers never
    moved anything, so they never consume episodes.
    """

    group_id: str = ""
    hits: tuple = ()
    control_hit: object = None
    levels: dict = field(default_factory=dict)
    episode_resets: tuple = ()


# --------------------------------------------------------------------------
# Target resolution
# --------------------------------------------------------------------------

def resolve_target(target, states, thresholds):
    """Resolve one comparison target to a live value, or None (never matches).

    - ``threshold_id`` → the live threshold value (None when missing)
    - ``entity`` → the entity state as a finite float (None on no-reading,
      missing entity, or non-numeric state — text entity values are never
      numeric targets)
    - ``value`` → the literal (number or string), as stored
    """
    if target.threshold_id:
        return thresholds.get(target.threshold_id)
    if target.entity:
        raw = states.get(target.entity)
        if raw in NO_READING:
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    return target.value


def _target_kind(target) -> str:
    if target.threshold_id:
        return "threshold"
    if target.entity:
        return "entity"
    return "literal"


# --------------------------------------------------------------------------
# Condition evaluation
# --------------------------------------------------------------------------

def _snapshot(base: dict, current, matched: bool) -> dict:
    snap = dict(base)
    snap["current"] = current
    snap["matched"] = matched
    return snap


def evaluate_condition(condition, states, thresholds, attrs=None):
    """Evaluate one leaf condition. Returns (matched, [snapshot]).

    ``attrs`` (v0.9.0) maps entity_id → attributes dict for the
    ``attribute`` kind; None keeps every attribute condition unmatched
    (fail-safe — a missing map must never invent a match).
    """
    current = states.get(condition.sensor)

    if condition.kind == "compare":
        resolved = resolve_target(condition.target, states, thresholds)
        base = {
            "kind": "compare",
            "sensor": condition.sensor,
            "op": condition.op,
            "target_kind": _target_kind(condition.target),
            "target": serialize_target(condition.target),
            "resolved": resolved,
        }
        if current in NO_READING or resolved is None:
            return False, [_snapshot(base, current, False)]
        if isinstance(resolved, str):
            # String targets support equality only (M8 parity); ordering ops
            # over strings never match.
            if condition.op == "eq":
                matched = str(current) == resolved
            elif condition.op == "ne":
                matched = str(current) != resolved
            else:
                matched = False
            return matched, [_snapshot(base, current, matched)]
        try:
            cur = float(current)
        except (TypeError, ValueError):
            return False, [_snapshot(base, current, False)]
        matched = {
            "gt": cur > resolved,
            "lt": cur < resolved,
            "ge": cur >= resolved,
            "le": cur <= resolved,
            "eq": cur == resolved,
            "ne": cur != resolved,
        }[condition.op]
        return matched, [_snapshot(base, current, matched)]

    if condition.kind == "band":
        low = resolve_target(condition.low, states, thresholds)
        high = resolve_target(condition.high, states, thresholds)
        base = {
            "kind": "band",
            "sensor": condition.sensor,
            "zone": condition.zone,
            "low": low,
            "high": high,
        }
        if current in NO_READING or low is None or high is None:
            return False, [_snapshot(base, current, False)]
        if isinstance(low, str) or isinstance(high, str):
            return False, [_snapshot(base, current, False)]
        try:
            cur = float(current)
        except (TypeError, ValueError):
            return False, [_snapshot(base, current, False)]
        # Order-independent bounds (shade thresholdBounds pattern).
        lo, hi = min(low, high), max(low, high)
        if cur < lo:
            computed = "below"
        elif cur > hi:
            computed = "above"
        else:
            computed = "in"
        matched = computed == condition.zone
        base["computed_zone"] = computed
        return matched, [_snapshot(base, current, matched)]

    if condition.kind == "attribute":
        # v0.9.0: compare the entity's numeric ATTRIBUTE (e.g. cover
        # position) — the STATE is irrelevant here (a cover's "open"
        # string never feeds this path). Missing attribute / non-numeric
        # value / missing map all fail safe to no-match.
        resolved = resolve_target(condition.target, states, thresholds)
        attr_map = (attrs or {}).get(condition.sensor) or {}
        raw_attr = attr_map.get(condition.attr)
        base = {
            "kind": "attribute",
            "sensor": condition.sensor,
            "attr": condition.attr,
            "op": condition.op,
            "target_kind": _target_kind(condition.target),
            "target": serialize_target(condition.target),
            "resolved": resolved,
        }
        if raw_attr is None or resolved is None or isinstance(resolved, str):
            return False, [_snapshot(base, raw_attr, False)]
        try:
            cur = float(raw_attr)
        except (TypeError, ValueError):
            return False, [_snapshot(base, raw_attr, False)]
        matched = {
            "gt": cur > resolved,
            "lt": cur < resolved,
            "ge": cur >= resolved,
            "le": cur <= resolved,
            "eq": cur == resolved,
            "ne": cur != resolved,
        }[condition.op]
        return matched, [_snapshot(base, raw_attr, matched)]

    # state
    base = {
        "kind": "state",
        "sensor": condition.sensor,
        "op": condition.op,
        "value": condition.value,
    }
    if current in NO_READING:
        return False, [_snapshot(base, current, False)]
    if condition.op == "eq":
        matched = str(current) == condition.value
    else:
        matched = str(current) != condition.value
    return matched, [_snapshot(base, current, matched)]


def evaluate_node(node, states, thresholds, attrs=None):
    """Evaluate a condition tree node. Returns (matched, [leaf snapshots])."""
    if isinstance(node, ConditionGroup):
        if not node.children:
            # Safety: an empty group never matches (M8 empty-rule rule).
            return False, []
        results = []
        snapshots: list = []
        for child in node.children:
            matched, snaps = evaluate_node(child, states, thresholds, attrs)
            results.append(matched)
            snapshots.extend(snaps)
        if node.logic == "all":
            return all(results), snapshots
        return any(results), snapshots
    return evaluate_condition(node, states, thresholds, attrs)


def rule_level_match(rule, states, thresholds, attrs=None):
    """Level-trigger match of one rule's condition tree."""
    return evaluate_node(rule.conditions, states, thresholds, attrs)


# --------------------------------------------------------------------------
# Triggers and timing gates
# --------------------------------------------------------------------------

def edge_fires(previous, current, direction):
    """True on a real transition. Unknown history (previous=None) never fires."""
    if previous is None:
        return False
    if direction == "rising":
        return (not previous) and bool(current)
    if direction == "falling":
        return bool(previous) and (not current)
    return False


def duration_qualified(since, now, delay):
    """True when the hit has persisted ``delay`` seconds (0 = immediate).

    ``since`` is when the current uninterrupted match began (None = never
    seen). Same signature-keyed semantics as water-control's qualify timer.
    """
    if delay is None or delay <= 0:
        return True
    if since is None:
        return False
    return (now - since) >= delay


def cooldown_expired(last_fired, cooldown, now):
    """True when a rule may run its side effects again (M8 parity)."""
    if last_fired is None:
        return True
    return (now - last_fired) >= cooldown


# --------------------------------------------------------------------------
# Sensor index (requirement 4: sensor change → only affected groups)
# --------------------------------------------------------------------------

def _node_sensors(node, out: set) -> None:
    if isinstance(node, ConditionGroup):
        for child in node.children:
            _node_sensors(child, out)
        return
    out.add(node.sensor)
    for target in (node.target, node.low, node.high):
        if target is not None and target.entity:
            out.add(target.entity)


def group_sensors(group) -> set:
    """Every entity a group's conditions read (sensors + entity targets)."""
    out: set = set()
    for rule in group.rules:
        _node_sensors(rule.conditions, out)
    return out


def build_sensor_index(groups) -> dict:
    """entity_id → [group ids] — the sensor→group dispatch index."""
    index: dict = {}
    for group in groups:
        for entity in group_sensors(group):
            index.setdefault(entity, []).append(group.id)
    return index


# --------------------------------------------------------------------------
# Control-lane drive targets (per-target firewall, v0.7.0)
# --------------------------------------------------------------------------

def control_targets(rule, entity_groups=None) -> frozenset:
    """Every drive target a control rule claims, as entity_ids.

    Actuation actions contribute ``action.target``; ``action.group``
    actions expand to the entity group's members (the same per-member
    semantics the cross-group exclusivity gate uses). An existing group
    with zero members claims nothing (decision ★6: it drives nothing, so
    it conflicts with nothing). A group reference that does not resolve
    falls back to claiming the group id itself (``group:<id>`` token) so
    two rules pointing at the same dangling reference still overlap —
    dangling references are structural faults flagged elsewhere, never
    a shadowing loophole.
    """
    out: set = set()
    eg_map = entity_groups or {}
    for action in rule.actions:
        if action.kind not in ACTUATION_KINDS:
            continue
        if action.group:
            row = eg_map.get(action.group)
            if row is None:
                out.add(f"group:{action.group}")
            elif isinstance(row, dict):
                out.update(str(m) for m in (row.get("members") or ()))
            else:
                out.update(str(m)
                           for m in (getattr(row, "members", None) or ()))
        elif action.target:
            out.add(action.target)
    return frozenset(out)


def request_polarities(rule) -> frozenset:
    """End-states a rule's actions ask for: a subset of {"open", "close"}.

    v0.12.0 opposing-fire episode reset keys off this: cover_open /
    device_turn_on request "open", cover_close / device_turn_off request
    "close". Neutral kinds (cover_stop, cover_set_position, device_toggle)
    and shared-demand kinds carry no polarity; a mixed-action rule can
    request both.
    """
    kinds = {a.kind for a in rule.actions}
    pol = set()
    if kinds & set(OPEN_REQUEST_KINDS):
        pol.add("open")
    if kinds & set(CLOSE_REQUEST_KINDS):
        pol.add("close")
    return frozenset(pol)


def _eg_member_list(group_id, entity_groups) -> tuple:
    """Entity-group members for target expansion — empty when the reference
    dangles (a dangling group never diverges, mirroring its zero claim)."""
    row = (entity_groups or {}).get(group_id)
    if row is None:
        return ()
    if isinstance(row, dict):
        return tuple(str(m) for m in (row.get("members") or ()))
    return tuple(str(m) for m in (getattr(row, "members", None) or ()))


def _state_diverges(state, expected: str, kind: str) -> bool:
    """True when a SETTLED state contradicts what ``kind`` requests.

    No-reading states (missing/unknown/unavailable) never diverge — an
    unavailable target must not trigger a re-drive (same fail-safe
    invariant as conditions). Covers in transit (opening/closing) are
    already moving toward the request and never diverge.
    """
    if state in NO_READING:
        return False
    if kind.startswith("cover_") and state in COVER_MOVING_STATES:
        return False
    return state != expected


def targets_diverged(rule, states, entity_groups=None) -> bool:
    """True when any checkable drive target sits in the settled WRONG state.

    v0.13.0 state-aware re-assertion. Only kinds with a stable expected
    state (``EXPECTED_TARGET_STATE``) participate; entity-group actions
    expand to members and ANY diverged member counts. A re-assertion is an
    ordinary fire — duration, cooldown and the per-target firewall still
    gate it, and the entry option ``reassert_enabled`` switches the whole
    check off (exact v0.12.0 episode-latch behavior).
    """
    for action in rule.actions:
        expected = EXPECTED_TARGET_STATE.get(action.kind)
        if expected is None:
            continue
        if action.group:
            candidates = _eg_member_list(action.group, entity_groups)
        elif action.target:
            candidates = (action.target,)
        else:
            continue
        for target in candidates:
            if _state_diverges(states.get(target), expected, action.kind):
                return True
    return False


# --------------------------------------------------------------------------
# Group evaluation (dual lane)
# --------------------------------------------------------------------------

def evaluate_group(group, states, thresholds, *, actuation_enabled=True,
                   prev=None, duration_since=None, now=0.0,
                   last_fired=None, entity_groups=None, attrs=None,
                   reassert_enabled=True):
    """One evaluation pass over a group's ordered rule chain.

    ``prev`` maps rule_id → last level-match (edge history); ``duration_since``
    maps rule_id → when the current uninterrupted match began; ``last_fired``
    maps rule_id → last side-effect timestamp (cooldown). All maps default to
    empty (fresh history). ``entity_groups`` maps entity-group id → stored row
    so actuation ``group`` references expand to member entity_ids for the
    per-target control firewall (v0.7.0); without it a group reference
    falls back to claiming the group id itself.

    ``reassert_enabled`` (v0.13.0) switches the state-aware re-assertion
    check off — with it False no hit carries ``reassert`` and the fire
    policy behaves exactly like v0.12.0.
    """
    prev = prev or {}
    duration_since = duration_since or {}
    last_fired = last_fired or {}

    if not group.enabled:
        return GroupEvaluation(group_id=group.id, hits=(), control_hit=None)

    hits: list = []
    levels: dict = {}
    control_hit = None
    # Per-target firewall (v0.7.0): drive targets already claimed by an
    # earlier MATCHED control rule in this pass. Shadowing is match-level
    # (a matched-but-gated rule still holds its targets), same as the
    # historical one-winner-per-group behavior for same-target pairs.
    claimed: set = set()

    for rule in group.rules:
        if not rule.enabled:
            continue
        level_matched, snaps = rule_level_match(rule, states, thresholds, attrs)
        levels[rule.id] = level_matched

        is_edge = rule.trigger == "edge"
        if is_edge:
            matched = edge_fires(prev.get(rule.id), level_matched,
                                 rule.edge_direction)
        else:
            matched = level_matched
        if not matched:
            continue

        lane = rule_lane(rule)
        qualified = duration_qualified(duration_since.get(rule.id), now,
                                        rule.duration_seconds)
        cd_ok = cooldown_expired(last_fired.get(rule.id), rule.cooldown, now)

        shadowed = False
        if lane == "control":
            targets = control_targets(rule, entity_groups)
            if targets & claimed:
                shadowed = True
            else:
                claimed |= targets
        actionable = (
            qualified and cd_ok and not shadowed
            and (lane == "judgment"
                 or (actuation_enabled and group.auto_master))
        )
        hit = RuleHit(
            rule=rule, lane=lane, matched=True, edge=is_edge,
            qualified=qualified, cooldown_ok=cd_ok,
            actionable=actionable, shadowed=shadowed,
            reassert=(reassert_enabled and lane == "control"
                      and targets_diverged(rule, states, entity_groups)),
            snapshots=tuple(snaps),
        )
        hits.append(hit)
        if lane == "control" and not shadowed and control_hit is None:
            control_hit = hit

    # --- Opposing-fire episode reset candidates (v0.12.0) --------------------
    # Claimed (non-shadowed) control hits are the physical interrupters; pair
    # each with the enabled rules of OPPOSITE request polarity whose drive
    # targets overlap. The reset itself is consumed by apply_fire_policy and
    # happens only for closers that actually FIRED.
    episode_resets: list = []
    claimers = [h for h in hits if h.lane == "control" and not h.shadowed]
    if claimers:
        by_id = {r.id: r for r in group.rules}
        rival_cache: dict = {}
        for h in claimers:
            c = by_id[h.rule.id]
            c_pol = request_polarities(c)
            if not c_pol:
                continue
            c_targets = control_targets(c, entity_groups)
            for o in group.rules:
                if o.id == c.id or not o.enabled:
                    continue
                if o.id not in rival_cache:
                    o_pol = request_polarities(o)
                    rival_cache[o.id] = (
                        o_pol,
                        control_targets(o, entity_groups) if o_pol else frozenset(),
                    )
                o_pol, o_targets = rival_cache[o.id]
                if not o_pol or not (o_targets & c_targets):
                    continue
                if (("close" in c_pol and "open" in o_pol)
                        or ("open" in c_pol and "close" in o_pol)):
                    episode_resets.append((c.id, o.id))

    return GroupEvaluation(group_id=group.id, hits=tuple(hits),
                           control_hit=control_hit, levels=levels,
                           episode_resets=tuple(episode_resets))


# --------------------------------------------------------------------------
# Fire policy (runtime bookkeeping)
# --------------------------------------------------------------------------

def new_runtime_entry() -> dict:
    """Fresh per-rule runtime bookkeeping row (persisted by the runtime)."""
    return {
        "last_fired": None,       # ts of the last fire (cooldown basis)
        "fired_count": 0,         # audit counter
        "prev": None,             # last level match (edge history)
        "since": None,            # start ts of the current match episode
        "fired_episode": False,   # already fired for the current episode
    }


def apply_fire_policy(evaluation, runtime: dict, now: float,
                      *, fire: bool = True) -> list:
    """Update bookkeeping from one group evaluation; return the hits that FIRE.

    Fire = matched + qualified (duration gate, already on the hit) +
    cooldown-expired (already on the hit) + not shadowed + not already fired
    for the current match episode. Level rules re-arm when they stop matching
    (``fired_episode`` resets, ``since`` clears); edge rules fire once per
    transition because ``edge_fires`` only hits on transitions and the
    episode re-arms on non-match. v0.12.0 opposing-fire reset: a hit that
    FIRES also clears the episode of every opposite-polarity rival on
    overlapping drive targets (the ``episode_resets`` pairs from
    :func:`evaluate_group`) — the physical interruption re-arms the
    interrupted side instead of latching it shut. v0.13.0 state-aware
    re-assertion: a LATCHED hit whose drive target sits in the settled
    wrong state (``hit.reassert``) fires again — an ordinary fire bounded
    by the same duration/cooldown/firewall gates, so a manual or legacy
    intervention gets undone once the cooldown expires instead of
    permanently defeating the rule. A re-assertion fire is marked on the
    hit (``reasserted``, v0.14.0) so the audit record can tell it apart
    from a first fire. ``runtime`` maps rule_id →
    the row from :func:`new_runtime_entry` (created on demand); rows for
    rules absent from this evaluation are left untouched (stale ids are
    pruned by the caller). Mutates ``runtime`` in place — the runtime
    persists it.

    ``fire=False`` runs the bookkeeping pass (prev/since sync, episode
    re-arm) but returns no fires and never touches ``last_fired`` /
    ``fired_count`` / ``fired_episode`` — the config-refresh path that must
    update sensor views without surprise-firing (M8 parity).
    """
    fires: list = []
    for rule_id, level in evaluation.levels.items():
        rt = runtime.get(rule_id)
        if rt is None:
            rt = new_runtime_entry()
            runtime[rule_id] = rt
        if level:
            if rt["since"] is None:
                rt["since"] = now          # episode starts on first sight
        else:
            rt["since"] = None            # episode over → re-arm
            rt["fired_episode"] = False
        rt["prev"] = level
    if not fire:
        return fires
    for hit in evaluation.hits:
        if hit.shadowed or not hit.qualified or not hit.cooldown_ok:
            continue
        rt = runtime.setdefault(hit.rule.id, new_runtime_entry())
        if rt["fired_episode"] and not hit.reassert:
            continue                      # once per episode — v0.13.0: a
                                          # diverged-target hit re-asserts
        reasserted = rt["fired_episode"]  # past the latch branch, True here
                                          # means THIS fire bypassed it —
                                          # v0.14.0 marks the record
        rt["fired_episode"] = True
        rt["last_fired"] = now
        rt["fired_count"] = int(rt.get("fired_count", 0)) + 1
        fires.append(replace(hit, reasserted=True) if reasserted else hit)
    # --- Opposing-fire episode reset (v0.12.0) --------------------------------
    # Every rival whose episode was just interrupted by a FIRED opposite-
    # polarity closer gets a FULL episode reset (since cleared, fired_episode
    # released): it re-qualifies from scratch and re-asserts once the
    # interruption ends. Runs after the fire loop — a fired closer's
    # overlapping rivals are shadowed in the same pass and can never appear
    # in ``fires`` beside it. The fire=False refresh path returns above and
    # never resets.
    if fires and evaluation.episode_resets:
        fired_ids = {f.rule.id for f in fires}
        for closer_id, rival_id in evaluation.episode_resets:
            if closer_id not in fired_ids:
                continue
            rt = runtime.setdefault(rival_id, new_runtime_entry())
            rt["since"] = None
            rt["fired_episode"] = False
    return fires
