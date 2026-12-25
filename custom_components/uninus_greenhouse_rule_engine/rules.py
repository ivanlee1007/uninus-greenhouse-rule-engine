"""Pure rule-engine model: dataclasses, validation, serialization.

No Home Assistant imports — unit-testable via flat import (tests add the
component dir to sys.path). Evaluation semantics live in ``engine.py``;
this module owns the data shapes, their validation boundary and the
versioned storage envelope. M8 (uninus-greenhouse-rollup-causal) rule
semantics are a subset: flat condition lists normalize to a single-root
condition group.
"""
from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field

try:  # package import (runtime)
    from .const import (
        ACTION_KINDS, ACTUATION_KINDS, BAND_ZONES, CONDITION_KINDS,
        DEFAULT_RULE_COOLDOWN,
        DEFAULT_STEP, EDGE_DIRECTIONS, ENGINE_FORMAT, ENGINE_VERSION,
        ENTITY_RE, EVENT_TYPE_RE, GROUP_ID_RE, MAX_CONDITION_DEPTH,
        ON_FAILURE_MODES,
        PLACEHOLDER_KEYS, PLACEHOLDER_RE, RULE_LOGIC, RULE_OPS, SERVICE_RE,
        SHARED_DEMAND_KINDS, SOURCE_LOSS_POLICIES, STATE_OPS, TRIGGERS,
        WIDE_MAX, WIDE_MIN,
    )
except ImportError:  # flat import — unit tests add the component dir
    from const import (
        ACTION_KINDS, ACTUATION_KINDS, BAND_ZONES, CONDITION_KINDS,
        DEFAULT_RULE_COOLDOWN,
        DEFAULT_STEP, EDGE_DIRECTIONS, ENGINE_FORMAT, ENGINE_VERSION,
        ENTITY_RE, EVENT_TYPE_RE, GROUP_ID_RE, MAX_CONDITION_DEPTH,
        ON_FAILURE_MODES,
        PLACEHOLDER_KEYS, PLACEHOLDER_RE, RULE_LOGIC, RULE_OPS, SERVICE_RE,
        SHARED_DEMAND_KINDS, SOURCE_LOSS_POLICIES, STATE_OPS, TRIGGERS,
        WIDE_MAX, WIDE_MIN,
    )


def new_id() -> str:
    return uuid.uuid4().hex[:12]


@dataclass(frozen=True)
class Target:
    """One comparison target: exactly one of threshold_id / entity / value."""

    threshold_id: str = ""
    entity: str = ""
    value: float | str | None = None


@dataclass(frozen=True)
class Condition:
    """A leaf condition. ``kind`` discriminates the field set:

    - ``compare``: ``sensor op target`` (numeric, or string eq/ne only)
    - ``band``: ``sensor`` vs ``(low, high)`` producing below/in/above;
      matches when the computed zone equals ``zone``. Bounds are
      order-independent (normalized to min/max at evaluation).
    - ``state``: ``sensor`` state string eq/ne ``value`` (binary on/off,
      text sensors).
    - ``attribute``: ``sensor``'s numeric ``attr``ibute (e.g. cover
      position) vs a numeric target — v0.9.0 (2026-12-25 decision: numeric
      targets only, threshold or literal; entity targets rejected).
    """

    kind: str
    sensor: str = ""
    op: str = ""
    target: Target | None = None
    low: Target | None = None
    high: Target | None = None
    zone: str = ""
    value: object = None
    # Appended last: positional construction order of the historical fields
    # stays untouched (same pattern as Action.group).
    attr: str = ""


@dataclass
class ConditionGroup:
    """AND/OR node; children are Conditions or nested ConditionGroups."""

    logic: str = "all"
    children: list = field(default_factory=list)


@dataclass(frozen=True)
class Action:
    """One step of a rule's ordered action sequence."""

    kind: str
    target: str = ""
    service: str = ""
    event_type: str = ""
    data: dict = field(default_factory=dict)
    delay_after: float = 0.0
    on_failure: str = "stop"
    # Entity-group alias reference (actuation kinds only, mutually
    # exclusive with ``target``). Appended last: positional construction
    # order of the historical fields stays untouched.
    group: str = ""


@dataclass
class Rule:
    id: str
    name: str
    enabled: bool = True
    conditions: ConditionGroup = field(default_factory=ConditionGroup)
    trigger: str = "level"
    edge_direction: str = ""
    duration_seconds: float = 0.0
    cooldown: int = DEFAULT_RULE_COOLDOWN
    max_runtime_seconds: float | None = None
    source_loss: str = "hold"
    actions: list = field(default_factory=list)


@dataclass
class RuleGroup:
    """A rule group (subentry): ordered rules + auto/manual master."""

    id: str
    name: str
    enabled: bool = True
    auto_master: bool = True
    rules: list = field(default_factory=list)
    # v0.7.3: group lock — a UI-level guard flag persisted with the group.
    # When True the management card freezes the group (no rule edits, no
    # reorder/add/delete). The engine stores and round-trips it; enforcement
    # lives in the card so unlocking always stays possible.
    locked: bool = False


@dataclass(frozen=True)
class ThresholdItem:
    """A user-managed threshold value.

    ``exported`` (decision 2, default False): when True the runtime owns a
    number entity for this threshold (``entity_id`` records its registry
    id, empty until reconciled). M8-imported thresholds are exported.
    """

    id: str
    name: str
    value: float
    unit: str = ""
    min_value: float = WIDE_MIN
    max_value: float = WIDE_MAX
    step: float = DEFAULT_STEP
    exported: bool = False
    entity_id: str = ""

    def clamp(self, value: float) -> float:
        return max(self.min_value, min(self.max_value, value))


@dataclass(frozen=True)
class EntityGroup:
    """A named, reusable member list for actuation actions (v3 storage).

    One action carrying ``group`` drives every member — the fan-out lives
    in the dispatch plan, never in the rule authoring surface. Members are
    plain entity_ids; domain compatibility with the action kind is NOT
    enforced here (a wrong-domain member fails per-member at dispatch and
    the card warns at edit time). Empty members are legal (decision ★6):
    execution logs no-members and drives nothing.
    """

    id: str
    name: str
    members: tuple = ()


def rule_lane(rule) -> str:
    """control = drives a physical entity (first-match lane); judgment otherwise."""
    if any(action.kind in ACTUATION_KINDS for action in rule.actions):
        return "control"
    return "judgment"


def validate_entity_group(raw) -> EntityGroup:
    """One stored/WS entity-group row -> EntityGroup (idempotent).

    Format-only at this layer: member EXISTENCE and action-reference
    checks need the EngineFile and live in the runtime save path.
    """
    if isinstance(raw, EntityGroup):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("entity group must be an object")
    gid = str(raw.get("id") or "").strip()
    if not GROUP_ID_RE.fullmatch(gid):
        raise ValueError("entity group id must match [a-z0-9_]{1,64}")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("entity group needs a name (alias)")
    members_raw = raw.get("members")
    if members_raw is None:
        members_raw = []
    if not isinstance(members_raw, (list, tuple)):
        raise ValueError("entity group members must be a list")
    seen, members = set(), []
    for m in members_raw:
        m = str(m).strip()
        if not _entity_ok(m):
            raise ValueError(
                f"entity group member is not a valid entity_id: {m!r}")
        if m not in seen:
            seen.add(m)
            members.append(m)
    return EntityGroup(id=gid, name=name, members=tuple(members))


def serialize_entity_group(eg) -> dict:
    """Plain-JSON shape of one entity group (dict rows accepted)."""
    if not isinstance(eg, EntityGroup):
        eg = validate_entity_group(eg)
    return {"id": eg.id, "name": eg.name, "members": list(eg.members)}


def merge_entity_groups(existing, incoming) -> dict:
    """Merge export-section rows over stored rows, by id (decision ★7).

    ``existing`` is the storage dict (group_id → row); ``incoming`` is a
    list of serialized rows (export shape) or a dict of rows. Stored
    rows that fail validation are dropped leniently; an INVALID incoming
    row raises — imports validate the whole envelope BEFORE the caller
    mutates anything. Incoming wins on id collision."""
    out: dict = {}
    for gid, row in (existing or {}).items():
        if not isinstance(row, dict):
            continue
        row = dict(row)
        row.setdefault("id", str(gid))
        try:
            eg = validate_entity_group(row)
        except ValueError:
            continue
        out[eg.id] = serialize_entity_group(eg)
    raw_rows = (
        list(incoming.values()) if isinstance(incoming, dict)
        else list(incoming or [])
    )
    for raw in raw_rows:
        eg = validate_entity_group(raw)  # invalid incoming raises
        out[eg.id] = serialize_entity_group(eg)
    return out


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

def _entity_ok(value) -> bool:
    return isinstance(value, str) and bool(ENTITY_RE.fullmatch(value.strip()))


def _number(raw, field_name: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{field_name} must be a number")
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be finite")
    return value


def validate_target(raw, *, field_name: str = "target") -> Target:
    if isinstance(raw, Target):
        return raw
    if not isinstance(raw, dict):
        raise ValueError(f"{field_name} must be an object")
    threshold_id = str(raw.get("threshold_id") or "").strip()
    entity = str(raw.get("entity") or "").strip()
    has_value = "value" in raw and raw["value"] is not None
    sources = sum([bool(threshold_id), bool(entity), has_value])
    if sources != 1:
        raise ValueError(
            f"{field_name} needs exactly one of threshold_id / entity / value"
        )
    if threshold_id:
        return Target(threshold_id=threshold_id)
    if entity:
        if not _entity_ok(entity):
            raise ValueError(f"{field_name}.entity is not a valid entity id")
        return Target(entity=entity)
    value = raw["value"]
    if isinstance(value, bool):
        raise ValueError(f"{field_name}.value must be a number or string")
    if isinstance(value, (int, float)):
        return Target(value=float(value))
    if isinstance(value, str):
        return Target(value=value)
    raise ValueError(f"{field_name}.value must be a number or string")


def validate_condition(raw) -> Condition:
    if isinstance(raw, Condition):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("condition must be an object")
    kind = str(raw.get("kind") or "").strip()
    if kind not in CONDITION_KINDS:
        raise ValueError(f"condition.kind must be one of {CONDITION_KINDS}")
    sensor = str(raw.get("sensor") or "").strip()
    if not _entity_ok(sensor):
        raise ValueError("condition.sensor must be a valid entity id")
    op = str(raw.get("op") or "").strip()
    if kind == "compare":
        if op not in RULE_OPS:
            raise ValueError(f"condition.op must be one of {RULE_OPS}")
        return Condition(
            kind="compare", sensor=sensor, op=op,
            target=validate_target(raw.get("target"),
                                   field_name="condition.target"),
        )
    if kind == "band":
        zone = str(raw.get("zone") or "").strip()
        if zone not in BAND_ZONES:
            raise ValueError(f"band zone must be one of {BAND_ZONES}")
        low = validate_target(raw.get("low"), field_name="band.low")
        high = validate_target(raw.get("high"), field_name="band.high")
        for name, target in (("low", low), ("high", high)):
            if isinstance(target.value, str):
                raise ValueError(f"band.{name} must be numeric")
        return Condition(kind="band", sensor=sensor, zone=zone,
                         low=low, high=high)
    if kind == "attribute":
        attr = str(raw.get("attr") or "").strip()
        if not attr:
            raise ValueError("attribute condition requires a non-empty attr")
        if op not in RULE_OPS:
            raise ValueError(f"condition.op must be one of {RULE_OPS}")
        target = validate_target(raw.get("target"),
                                 field_name="condition.target")
        # Decision B (2026-12-25): numeric targets only — threshold or
        # numeric literal. Entity targets resolve to STATE (often a string)
        # and are meaningless against a numeric attribute in v1.
        if target.entity:
            raise ValueError(
                "attribute condition target must be a threshold or a "
                "numeric value (entity targets are not supported)"
            )
        if isinstance(target.value, str):
            raise ValueError(
                "attribute condition target value must be numeric")
        return Condition(kind="attribute", sensor=sensor, attr=attr,
                         op=op, target=target)
    # state
    if op not in STATE_OPS:
        raise ValueError(f"state condition op must be one of {STATE_OPS}")
    value = raw.get("value")
    if not isinstance(value, str):
        raise ValueError("state condition value must be a string")
    return Condition(kind="state", sensor=sensor, op=op, value=value)


def validate_node(raw, depth: int = 0):
    if isinstance(raw, (Condition, ConditionGroup)):
        return raw
    if isinstance(raw, dict) and "children" in raw:
        if depth > MAX_CONDITION_DEPTH:
            raise ValueError("condition tree too deep")
        logic = str(raw.get("logic") or "all").strip()
        if logic not in RULE_LOGIC:
            raise ValueError(f"condition group logic must be one of {RULE_LOGIC}")
        children_raw = raw["children"]
        if not isinstance(children_raw, list) or not children_raw:
            raise ValueError("condition group needs at least one child")
        children = [validate_node(child, depth + 1) for child in children_raw]
        return ConditionGroup(logic=logic, children=children)
    return validate_condition(raw)


def _check_placeholders(value, where: str) -> None:
    if isinstance(value, str):
        for match in PLACEHOLDER_RE.finditer(value):
            if match.group(1) not in PLACEHOLDER_KEYS:
                raise ValueError(
                    f"{where}: unknown placeholder {{{match.group(1)}}}"
                )
    elif isinstance(value, dict):
        for item in value.values():
            _check_placeholders(item, where)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_placeholders(item, where)


def validate_action(raw) -> Action:
    if isinstance(raw, Action):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("action must be an object")
    kind = str(raw.get("kind") or "").strip()
    if kind not in ACTION_KINDS:
        raise ValueError(f"action.kind must be one of {ACTION_KINDS}")
    target = str(raw.get("target") or "").strip()
    group = str(raw.get("group") or "").strip()
    if kind in ACTUATION_KINDS:
        if group:
            if kind in SHARED_DEMAND_KINDS:
                raise ValueError(
                    f"action {kind}: group is not supported for "
                    "shared-demand kinds (the aggregate owns its target)")
            if target:
                raise ValueError(
                    f"action {kind}: target and group are mutually exclusive")
            if not GROUP_ID_RE.fullmatch(group):
                raise ValueError(f"action {kind}: invalid group id {group!r}")
        elif not _entity_ok(target):
            raise ValueError(
                f"action {kind} requires a valid target entity or group")
    elif group:
        raise ValueError(
            f"action {kind}: group is only valid for actuation kinds")
    service = str(raw.get("service") or "").strip()
    event_type = str(raw.get("event_type") or "").strip()
    if kind == "service_call" and not SERVICE_RE.fullmatch(service):
        raise ValueError("service_call needs a valid service (domain.name)")
    if kind == "fire_event" and not EVENT_TYPE_RE.fullmatch(event_type):
        raise ValueError("fire_event needs a valid event_type")
    data = raw.get("data") or {}
    if not isinstance(data, dict):
        raise ValueError("action.data must be an object")
    _check_placeholders(data, f"action {kind}")
    if kind == "cover_set_position":
        position = data.get("position")
        if isinstance(position, bool) or not isinstance(position, (int, float)):
            raise ValueError("cover_set_position needs a numeric data.position")
        if not 0 <= float(position) <= 100:
            raise ValueError("cover_set_position data.position must be 0-100")
    delay = raw.get("delay_after", 0)
    if isinstance(delay, bool) or not isinstance(delay, (int, float)):
        raise ValueError("action.delay_after must be a number")
    delay = float(delay)
    if delay < 0:
        raise ValueError("action.delay_after must be >= 0")
    on_failure = str(raw.get("on_failure") or "stop").strip()
    if on_failure not in ON_FAILURE_MODES:
        raise ValueError(f"action.on_failure must be one of {ON_FAILURE_MODES}")
    return Action(kind=kind, target=target, service=service,
                  event_type=event_type, data=data, delay_after=delay,
                  on_failure=on_failure, group=group)


def validate_rule(raw) -> Rule:
    if isinstance(raw, Rule):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("rule must be an object")
    rule_id = str(raw.get("id") or "").strip() or new_id()
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("rule.name is required")
    enabled = bool(raw.get("enabled", True))

    conditions_raw = raw.get("conditions")
    if conditions_raw is None:
        raise ValueError("rule.conditions is required")
    conditions = validate_node(conditions_raw)
    if not isinstance(conditions, ConditionGroup):
        raise ValueError("rule.conditions must be a condition group")

    trigger = str(raw.get("trigger") or "level").strip()
    if trigger not in TRIGGERS:
        raise ValueError(f"rule.trigger must be one of {TRIGGERS}")
    edge_direction = str(raw.get("edge_direction") or "").strip()
    if trigger == "edge":
        if edge_direction not in EDGE_DIRECTIONS:
            raise ValueError("edge trigger needs edge_direction (rising|falling)")
    elif edge_direction:
        raise ValueError("edge_direction is only valid with an edge trigger")

    duration = raw.get("duration_seconds", 0)
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        raise ValueError("rule.duration_seconds must be a number")
    duration = float(duration)
    if duration < 0:
        raise ValueError("rule.duration_seconds must be >= 0")
    if trigger == "edge" and duration > 0:
        # An edge hit is instantaneous — a duration gate would consume the
        # transition while waiting and the rule would never fire. Repeat
        # limiting on edge rules is cooldown's job.
        raise ValueError(
            "edge rules cannot have duration_seconds > 0 "
            "(use cooldown to limit repeats)"
        )

    cooldown = raw.get("cooldown", DEFAULT_RULE_COOLDOWN)
    if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)):
        raise ValueError("rule.cooldown must be a number of seconds")
    cooldown = max(0, int(cooldown))

    actions_raw = raw.get("actions") or []
    if not isinstance(actions_raw, list):
        raise ValueError("rule.actions must be a list")
    actions = [validate_action(item) for item in actions_raw]

    max_runtime = raw.get("max_runtime_seconds")
    if max_runtime is not None:
        if isinstance(max_runtime, bool) or not isinstance(max_runtime, (int, float)):
            raise ValueError("rule.max_runtime_seconds must be a number")
        max_runtime = float(max_runtime)
        if max_runtime <= 0:
            raise ValueError("rule.max_runtime_seconds must be > 0")
        if rule_lane(Rule(id=rule_id, name=name, actions=actions)) != "control":
            raise ValueError(
                "rule.max_runtime_seconds requires at least one "
                "device-actuation action"
            )

    source_loss = str(raw.get("source_loss") or "hold").strip()
    if source_loss not in SOURCE_LOSS_POLICIES:
        raise ValueError(f"rule.source_loss must be one of {SOURCE_LOSS_POLICIES}")

    return Rule(
        id=rule_id, name=name, enabled=enabled, conditions=conditions,
        trigger=trigger, edge_direction=edge_direction,
        duration_seconds=duration, cooldown=cooldown,
        max_runtime_seconds=max_runtime, source_loss=source_loss,
        actions=actions,
    )


def validate_group(raw) -> RuleGroup:
    if isinstance(raw, RuleGroup):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("group must be an object")
    group_id = str(raw.get("id") or "").strip() or new_id()
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("group.name is required")
    enabled = bool(raw.get("enabled", True))
    auto_master = bool(raw.get("auto_master", True))
    locked = bool(raw.get("locked", False))
    rules_raw = raw.get("rules") or []
    if not isinstance(rules_raw, list):
        raise ValueError("group.rules must be a list")
    rules = [validate_rule(item) for item in rules_raw]
    return RuleGroup(id=group_id, name=name, enabled=enabled,
                     auto_master=auto_master, rules=rules, locked=locked)


def validate_threshold(raw) -> ThresholdItem:
    if isinstance(raw, ThresholdItem):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("threshold must be an object")
    threshold_id = str(raw.get("id") or "").strip() or new_id()
    if threshold_id.startswith("builtin:"):
        raise ValueError("threshold ids may not use the builtin: prefix")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("threshold.name is required")
    if "value" not in raw or raw["value"] is None:
        raise ValueError("threshold.value is required")
    value = _number(raw["value"], "threshold.value")
    min_value = (_number(raw["min"], "threshold.min")
                 if raw.get("min") is not None else WIDE_MIN)
    max_value = (_number(raw["max"], "threshold.max")
                 if raw.get("max") is not None else WIDE_MAX)
    if min_value > max_value:
        raise ValueError("threshold.min must be <= threshold.max")
    step = (_number(raw["step"], "threshold.step")
            if raw.get("step") is not None else DEFAULT_STEP)
    if step <= 0:
        raise ValueError("threshold.step must be > 0")
    unit = str(raw.get("unit") or "").strip()
    exported = bool(raw.get("exported", False))
    entity_id = str(raw.get("entity_id") or "").strip()
    if entity_id and not _entity_ok(entity_id):
        raise ValueError("threshold.entity_id must be a valid entity id")
    return ThresholdItem(
        id=threshold_id, name=name, value=value, unit=unit,
        min_value=min_value, max_value=max_value, step=step,
        exported=exported, entity_id=entity_id,
    )


def validate_engine(groups, thresholds) -> None:
    """Cross-object checks: unique ids + exclusive actuation targets."""
    group_ids: set = set()
    rule_ids: set = set()
    threshold_ids: set = set()
    target_owner: dict = {}
    for group in groups:
        if group.id in group_ids:
            raise ValueError(f"duplicate group id {group.id}")
        group_ids.add(group.id)
        for rule in group.rules:
            if rule.id in rule_ids:
                raise ValueError(f"duplicate rule id {rule.id}")
            rule_ids.add(rule.id)
            for action in rule.actions:
                if action.kind in SHARED_DEMAND_KINDS:
                    continue  # shared demand is multi-group by design (M2-E/M4-D)
                if action.kind in ACTUATION_KINDS and action.target:
                    owner = target_owner.get(action.target)
                    if owner is not None and owner != group.id:
                        raise ValueError(
                            f"actuation target {action.target} claimed by "
                            f"groups '{owner}' and '{group.id}'"
                        )
                    target_owner[action.target] = group.id
    for item in thresholds:
        if item.id in threshold_ids:
            raise ValueError(f"duplicate threshold id {item.id}")
        threshold_ids.add(item.id)


# --------------------------------------------------------------------------
# Serialization (versioned storage envelope)
# --------------------------------------------------------------------------

def serialize_target(target: Target) -> dict:
    if target.threshold_id:
        return {"threshold_id": target.threshold_id}
    if target.entity:
        return {"entity": target.entity}
    return {"value": target.value}


def serialize_condition(condition: Condition) -> dict:
    if condition.kind == "compare":
        return {"kind": "compare", "sensor": condition.sensor,
                "op": condition.op,
                "target": serialize_target(condition.target)}
    if condition.kind == "band":
        return {"kind": "band", "sensor": condition.sensor,
                "zone": condition.zone,
                "low": serialize_target(condition.low),
                "high": serialize_target(condition.high)}
    if condition.kind == "attribute":
        return {"kind": "attribute", "sensor": condition.sensor,
                "attr": condition.attr, "op": condition.op,
                "target": serialize_target(condition.target)}
    return {"kind": "state", "sensor": condition.sensor,
            "op": condition.op, "value": condition.value}


def serialize_node(node) -> dict:
    if isinstance(node, ConditionGroup):
        return {"logic": node.logic,
                "children": [serialize_node(child) for child in node.children]}
    return serialize_condition(node)


def serialize_action(action: Action) -> dict:
    d = {"kind": action.kind, "target": action.target,
         "service": action.service, "event_type": action.event_type,
         "data": action.data, "delay_after": action.delay_after,
         "on_failure": action.on_failure}
    if action.group:
        # Written only when set — group-less actions keep the historical
        # serialization shape byte-for-byte.
        d["group"] = action.group
    return d


def serialize_rule(rule: Rule) -> dict:
    return {"id": rule.id, "name": rule.name, "enabled": rule.enabled,
            "trigger": rule.trigger, "edge_direction": rule.edge_direction,
            "duration_seconds": rule.duration_seconds,
            "cooldown": rule.cooldown,
            "max_runtime_seconds": rule.max_runtime_seconds,
            "source_loss": rule.source_loss,
            "conditions": serialize_node(rule.conditions),
            "actions": [serialize_action(a) for a in rule.actions]}


def serialize_group(group: RuleGroup) -> dict:
    return {"id": group.id, "name": group.name, "enabled": group.enabled,
            "auto_master": group.auto_master,
            "locked": group.locked,
            "rules": [serialize_rule(rule) for rule in group.rules]}


def serialize_threshold(item: ThresholdItem) -> dict:
    return {"id": item.id, "name": item.name, "unit": item.unit,
            "value": item.value, "min": item.min_value, "max": item.max_value,
            "step": item.step, "exported": item.exported,
            "entity_id": item.entity_id}


def serialize_engine(groups, thresholds, *, exported_at=None,
                     source_entry=None, partial=False, scope=None) -> dict:
    envelope = {"format": ENGINE_FORMAT, "version": ENGINE_VERSION}
    if exported_at is not None:
        envelope["exported_at"] = exported_at
    if source_entry is not None:
        envelope["source_entry"] = source_entry
    if partial:
        envelope["partial"] = True
        if scope is not None:
            envelope["scope"] = scope
    envelope["groups"] = [serialize_group(g) for g in groups]
    envelope["thresholds"] = [serialize_threshold(t) for t in thresholds]
    return envelope


def _walk_conditions(node):
    if isinstance(node, ConditionGroup):
        for child in node.children:
            yield from _walk_conditions(child)
    elif isinstance(node, Condition):
        yield node


def referenced_threshold_ids(groups) -> set:
    """Threshold ids referenced by any condition target in `groups`."""
    ids = set()
    for group in groups or []:
        for rule in group.rules or []:
            for cond in _walk_conditions(rule.conditions):
                for slot in (cond.target, cond.low, cond.high):
                    if slot is not None and getattr(slot, "threshold_id", ""):
                        ids.add(slot.threshold_id)
    return ids


def select_export(groups, thresholds, group_ids=None, threshold_mode="all",
                  threshold_ids=None) -> tuple:
    """Pick the (groups, thresholds) an export should contain.

    group_ids=None exports every group; an explicit list (possibly empty)
    filters by id and marks the export partial. threshold_mode:
    "all" (default, back-compat), "referenced" (only ids referenced by the
    selected groups), "selected" (threshold_ids only), "none".
    Returns (selected_groups, selected_thresholds, partial).
    """
    if threshold_mode not in ("all", "referenced", "selected", "none"):
        raise ValueError(f"unsupported threshold_mode {threshold_mode!r}")
    partial = group_ids is not None or threshold_mode != "all"
    if group_ids is None:
        selected_groups = list(groups or [])
    else:
        wanted = set(group_ids)
        selected_groups = [g for g in (groups or []) if g.id in wanted]
    if threshold_mode == "all":
        selected_thresholds = list(thresholds or [])
    elif threshold_mode == "none":
        selected_thresholds = []
    elif threshold_mode == "referenced":
        keep = referenced_threshold_ids(selected_groups)
        selected_thresholds = [t for t in (thresholds or []) if t.id in keep]
    else:  # selected
        keep = set(threshold_ids or [])
        selected_thresholds = [t for t in (thresholds or []) if t.id in keep]
    return selected_groups, selected_thresholds, partial


def merge_engine(current_groups, current_thresholds,
                 incoming_groups, incoming_thresholds) -> tuple:
    """Upsert incoming groups/thresholds by id over the current sets.

    Incoming entries replace same-id current entries in place (order
    preserved); new ids append. Returns (groups, thresholds).
    """
    def _upsert(current, incoming):
        merged = list(current or [])
        index = {item.id: pos for pos, item in enumerate(merged)}
        for item in incoming or []:
            if item.id in index:
                merged[index[item.id]] = item
            else:
                index[item.id] = len(merged)
                merged.append(item)
        return merged
    return (_upsert(current_groups, incoming_groups),
            _upsert(current_thresholds, incoming_thresholds))


def parse_engine(data):
    """Parse + validate a storage/export envelope; returns (groups, thresholds)."""
    if not isinstance(data, dict):
        raise ValueError("engine payload must be an object")
    if data.get("format") != ENGINE_FORMAT:
        raise ValueError(f"unsupported format {data.get('format')!r}")
    if data.get("version") != ENGINE_VERSION:
        raise ValueError(f"unsupported version {data.get('version')!r}")
    groups = [validate_group(item) for item in data.get("groups") or []]
    thresholds = [validate_threshold(item) for item in data.get("thresholds") or []]
    return groups, thresholds
