"""Normalize rollup-causal M8 rule payloads into the engine model (pure).

Decision 1 (2026-12-21): M8 rules are KEPT and shown normalized in the rule
editor. This module is the pure half of that import — the M1 runtime fetches
the M8 payload (via rollup-causal WS/storage) and the builtin-threshold
entity map, then hands both here.

M8 shape (rules_store v2): rules are flat condition lists with one ``logic``
(all/any), actions limited to cover_open/cover_close/cover_stop, and
threshold references either ``builtin:<key>`` (the six verdict thresholds,
whose live values live in rollup-causal options and whose number entities
the runtime maps) or a custom threshold id. Normalization:

- flat conditions + logic → a single-root ConditionGroup of compare leaves;
- ``builtin:<key>`` → entity target when the runtime supplied its number
  entity id, otherwise kept as an unresolvable threshold reference (never
  matches — M8 safety parity) plus a warning;
- custom threshold ids → threshold targets (dangling ids warned, kept, and
  therefore never match);
- M8 thresholds → engine thresholds with ``exported=True`` (they keep their
  existing number entities so current automations stay valid);
- rule ids are preserved (record/audit continuity).

Invalid entries are skipped with warnings — import never half-fails.
"""
from __future__ import annotations

from dataclasses import dataclass

try:  # package import (runtime)
    from .const import ENTITY_RE, RULE_LOGIC, RULE_OPS
    from .rules import (
        RuleGroup, new_id, validate_rule, validate_threshold,
    )
except ImportError:  # flat import — unit tests add the component dir
    from const import ENTITY_RE, RULE_LOGIC, RULE_OPS
    from rules import (
        RuleGroup, new_id, validate_rule, validate_threshold,
    )


@dataclass(frozen=True)
class M8Import:
    groups: tuple = ()
    thresholds: tuple = ()
    warnings: tuple = ()


def _normalize_condition(raw, th_ids, builtin_entities, warnings, tag):
    """One M8 condition dict → engine condition raw dict."""
    if not isinstance(raw, dict):
        raise ValueError("condition must be an object")
    sensor = str(raw.get("sensor") or "").strip()
    op = str(raw.get("op") or "").strip()
    if not sensor:
        raise ValueError("condition.sensor is required")
    if op not in RULE_OPS:
        raise ValueError(f"condition.op must be one of {RULE_OPS}")
    threshold_id = str(raw.get("threshold_id") or "").strip()
    has_value = "value" in raw and raw["value"] is not None
    if bool(threshold_id) == has_value:
        raise ValueError("condition needs threshold_id or value, not both")

    if threshold_id:
        if threshold_id.startswith("builtin:"):
            key = threshold_id.split(":", 1)[1]
            entity = str(builtin_entities.get(key) or "").strip()
            if entity and ENTITY_RE.fullmatch(entity):
                return {"kind": "compare", "sensor": sensor, "op": op,
                        "target": {"entity": entity}}
            warnings.append(
                f"{tag}: builtin threshold {threshold_id} has no mapped "
                f"number entity — the condition will never match"
            )
            return {"kind": "compare", "sensor": sensor, "op": op,
                    "target": {"threshold_id": threshold_id}}
        if threshold_id not in th_ids:
            warnings.append(
                f"{tag}: threshold {threshold_id} is not in the imported "
                f"threshold set — the condition will never match"
            )
        return {"kind": "compare", "sensor": sensor, "op": op,
                "target": {"threshold_id": threshold_id}}

    value = raw["value"]
    if isinstance(value, bool):
        raise ValueError("condition value must be a number or string")
    if isinstance(value, (int, float)):
        value = float(value)
    elif not isinstance(value, str):
        raise ValueError("condition value must be a number or string")
    return {"kind": "compare", "sensor": sensor, "op": op,
            "target": {"value": value}}


def _normalize_rule(raw, th_ids, builtin_entities, warnings):
    """One M8 rule dict → validated engine Rule (raises ValueError on bad)."""
    if not isinstance(raw, dict):
        raise ValueError("rule must be an object")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("rule.name is required")
    tag = f"rule {name}"

    logic = str(raw.get("logic") or "all").strip()
    if logic not in RULE_LOGIC:
        raise ValueError(f"rule.logic must be one of {RULE_LOGIC}")
    conditions_raw = raw.get("conditions") or []
    if not isinstance(conditions_raw, list) or not conditions_raw:
        raise ValueError("rule needs at least one condition")
    children = [
        _normalize_condition(c, th_ids, builtin_entities, warnings, tag)
        for c in conditions_raw
    ]

    rule_raw = {
        "id": str(raw.get("id") or "").strip() or new_id(),
        "name": name,
        "enabled": bool(raw.get("enabled", True)),
        "conditions": {"logic": logic, "children": children},
        "actions": raw.get("actions") or [],
        "cooldown": raw.get("cooldown", 180),
    }
    return validate_rule(rule_raw)


def normalize_m8(rules_raw, thresholds_raw, *, builtin_entities=None,
                 group_name="Imported M8 rules", group_id=None):
    """Normalize an M8 payload into one engine group + its thresholds."""
    builtin_entities = builtin_entities or {}
    warnings: list = []

    thresholds = []
    for raw in thresholds_raw or []:
        try:
            # M8 thresholds always own a number entity → exported (decision:
            # imported thresholds keep their entities so current automations
            # referencing them stay valid).
            item = validate_threshold({**raw, "exported": True})
        except ValueError as exc:
            warnings.append(f"threshold skipped: {exc}")
            continue
        thresholds.append(item)
    th_ids = {item.id for item in thresholds}

    rules = []
    seen_ids = set()
    for raw in rules_raw or []:
        try:
            rule = _normalize_rule(raw, th_ids, builtin_entities, warnings)
        except ValueError as exc:
            title = raw.get("name", "?") if isinstance(raw, dict) else "?"
            warnings.append(f"rule {title} skipped: {exc}")
            continue
        if rule.id in seen_ids:
            warnings.append(f"rule {rule.name} skipped: duplicate id {rule.id}")
            continue
        seen_ids.add(rule.id)
        rules.append(rule)

    group = RuleGroup(id=group_id or new_id(), name=group_name, rules=rules)
    return M8Import(groups=(group,), thresholds=tuple(thresholds),
                    warnings=tuple(warnings))
