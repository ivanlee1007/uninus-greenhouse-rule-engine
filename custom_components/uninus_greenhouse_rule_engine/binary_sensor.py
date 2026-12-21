"""Binary sensor platform (M1): one fault sensor per group.

The fault sensor is ON when the group has structural faults — a condition
sensor, entity target or threshold reference that no longer exists (the
``structural_faults`` dangling-reference scan). It answers "is this group
silently broken?" without the user opening the editor.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .runtime import RuleRuntime

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the engine's fault sensors for one config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    entry_data["fault_add_entities"] = async_add_entities


class GroupFaultSensor(BinarySensorEntity):
    """Structural-fault indicator for one rule group."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_should_poll = True
    _attr_icon = "mdi:alert-outline"
    _attr_has_entity_name = False

    def __init__(
        self, entry: ConfigEntry, runtime: RuleRuntime, group_id: str
    ) -> None:
        self._entry = entry
        self._runtime = runtime
        self._group_id = group_id
        self._attr_unique_id = f"{entry.entry_id}_fault_{group_id}"
        gs = runtime.group_state(group_id)
        self._attr_name = f"{gs.name if gs is not None else group_id} 故障"

    @property
    def is_on(self) -> bool:
        return bool(self._runtime.faults_for(self._group_id))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "group_id": self._group_id,
            "faults": self._runtime.faults_for(self._group_id),
        }