"""Sensor platform (M1 read path): per-rule result sensors, per-group
summary sensors, and the entry-level engine feed.

All three poll (``should_poll = True``) as a self-healing safety net — the
v0.4.1 lesson: dynamically added entities proved unreliable for post-add
writes on the test instance, so the poll grid guarantees state never freezes
stale. The runtime also rewrites their state on every evaluation pass.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .runtime import RuleRuntime

_LOGGER = logging.getLogger(__name__)

NO_RECORD = "尚無記錄"
FEED_RECENT_LIMIT = 20


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the engine's sensor entities for one config entry."""
    runtime: RuleRuntime = hass.data[DOMAIN][entry.entry_id]["engine_runtime"]
    entry_data = hass.data[DOMAIN][entry.entry_id]
    # Register the add callbacks the runtime's rebuild drives.
    entry_data["rule_add_entities"] = async_add_entities
    entry_data["group_add_entities"] = async_add_entities
    entry_data["demand_add_entities"] = async_add_entities
    # The entry-level feed sensor is static (one per entry, never rebuilt —
    # remove+add of its stable unique_id in one tick raced the registry).
    feed = EngineFeedSensor(entry, runtime)
    entry_data["feed_sensor"] = feed
    async_add_entities([feed])


class RuleResultSensor(SensorEntity):
    """Live match state of one rule (judgment output, never actuation).

    State: ``match`` / ``no_match`` / ``disabled``. Attributes carry the live
    condition snapshot (sensor, op, value, current, matched), the rule's
    lane/trigger/cooldown/actions and the runtime audit counters
    (last_fired, fired_count) — one glance shows the whole chain link.
    """

    _attr_should_poll = True
    _attr_icon = "mdi:shield-check-outline"
    _attr_has_entity_name = False

    def __init__(
        self, entry: ConfigEntry, runtime: RuleRuntime,
        group_id: str, rule: Any,
    ) -> None:
        self._entry = entry
        self._runtime = runtime
        self._group_id = group_id
        self._rule_id = rule.id
        self._attr_name = rule.name
        self._attr_unique_id = f"{entry.entry_id}_rule_{rule.id}"

    @property
    def native_value(self) -> str:
        gs = self._runtime.group_state(self._group_id)
        if gs is None or not gs.enabled:
            return "disabled"
        rule = self._runtime.rule_by_id(self._rule_id)
        if rule is None or not rule.enabled:
            return "disabled"
        matched, _snaps, _row = self._runtime.snapshot_for(self._rule_id)
        return "match" if matched else "no_match"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "rule_id": self._rule_id,
            "group_id": self._group_id,
        }
        gs = self._runtime.group_state(self._group_id)
        rule = self._runtime.rule_by_id(self._rule_id)
        if gs is not None:
            attrs["group"] = gs.name
        if rule is not None:
            from .rules import rule_lane, serialize_action, serialize_rule

            matched, snaps, row = self._runtime.snapshot_for(self._rule_id)
            attrs["lane"] = rule_lane(rule)
            attrs["trigger"] = rule.trigger
            attrs["cooldown"] = rule.cooldown
            attrs["matched"] = matched
            attrs["conditions"] = snaps
            attrs["actions"] = [serialize_action(a) for a in rule.actions]
            attrs["last_fired"] = row.get("last_fired")
            attrs["fired_count"] = row.get("fired_count", 0)
            attrs["actuation_enabled"] = self._runtime.actuation_enabled
            # Keep the full serialized rule for the card editor's round-trip.
            attrs["rule"] = serialize_rule(rule)
        return attrs


class GroupSummarySensor(SensorEntity):
    """Per-group rule overview: matched/enabled + per-rule live state.

    State: ``<matched>/<enabled>`` (``disabled`` when the group is off).
    Attributes carry the per-rule list (id, name, enabled, lane, trigger,
    matched, last_fired, fired_count), the referenced sensors, the structural
    faults and the D5 switch state — the card's group row is this sensor.
    """

    _attr_should_poll = True
    _attr_icon = "mdi:shield-outline"
    _attr_has_entity_name = False

    def __init__(
        self, entry: ConfigEntry, runtime: RuleRuntime, group_id: str
    ) -> None:
        self._entry = entry
        self._runtime = runtime
        self._group_id = group_id
        self._attr_unique_id = f"{entry.entry_id}_group_{group_id}"
        gs = runtime.group_state(group_id)
        self._attr_name = gs.name if gs is not None else group_id

    @property
    def native_value(self) -> str:
        view = self._runtime.group_view(self._group_id)
        if view is None:
            return NO_RECORD
        if not view["enabled"]:
            return "disabled"
        return f"{view['matched']}/{view['enabled_count']}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        view = self._runtime.group_view(self._group_id)
        if view is None:
            return {"group_id": self._group_id}
        attrs = dict(view)
        attrs["group_id"] = self._group_id
        attrs["semantics"] = self._runtime.semantics
        return attrs


class EngineFeedSensor(SensorEntity):
    """Entry-level engine feed: the newest HIT record + recent history.

    State = the newest non-suppressed record's ``group·rule`` summary (or
    ``尚無記錄``). Attributes carry the recent records (newest-first,
    cooldown-skipped audit entries EXCLUDED — they carry no actions, can
    never match a consumer's target filter, and would crowd real hits out
    of the window), the TOTAL record count and the D5 switch state — the
    fact-based activity feed for the causal card. The full audit trail
    (suppressions included) stays in the ring buffer, served to the rule
    engine card via WS ``records_list``.
    """

    _attr_should_poll = True
    _attr_icon = "mdi:timeline-clock-outline"
    _attr_has_entity_name = False

    def __init__(self, entry: ConfigEntry, runtime: RuleRuntime) -> None:
        self._entry = entry
        self._runtime = runtime
        self._attr_name = f"{entry.title} 引擎動態"
        self._attr_unique_id = f"{entry.entry_id}_feed"

    @property
    def native_value(self) -> str:
        recent = self._runtime.records_list(limit=1, flt="hits")
        if not recent:
            return NO_RECORD
        last = recent[0]
        return f"{last.get('group', '?')}·{last.get('rule', '?')}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "recent": self._runtime.records_list(
                limit=FEED_RECENT_LIMIT, flt="hits"),
            "record_count": len(self._runtime.records),
            "actuation_enabled": self._runtime.actuation_enabled,
            "semantics": self._runtime.semantics,
        }


class DemandSensor(SensorEntity):
    """Live shared-demand aggregate for one target (M2-E, states-only view).

    State: ``on`` / ``off`` (``demand_on``). Attributes carry the full
    ``demands_payload`` row — member holds, armed/gated flags — so
    states-only consumers (the rollup-causal card) can display the
    aggregate without a WS call. ``should_poll`` keeps it honest between
    evaluation passes.
    """

    _attr_should_poll = True
    _attr_icon = "mdi:share-variant"
    _attr_has_entity_name = False

    def __init__(self, entry: ConfigEntry, runtime: RuleRuntime, target: str) -> None:
        from .executor import demand_unique_id

        self._entry = entry
        self._runtime = runtime
        self._target = target
        self._attr_unique_id = demand_unique_id(entry.entry_id, target)
        self._attr_name = f"{target} 共用需求"

    def _row(self):
        for row in self._runtime.demands_payload():
            if row.get("target") == self._target:
                return row
        return None

    @property
    def native_value(self) -> str:
        row = self._row()
        if row is None:
            return NO_RECORD
        return "on" if row.get("demand_on") else "off"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        row = self._row()
        if row is None:
            return {"target": self._target}
        attrs = dict(row)
        attrs["actuation_enabled"] = self._runtime.actuation_enabled
        return attrs
