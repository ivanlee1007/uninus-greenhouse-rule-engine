"""Number platform (M1): one writable number entity per ENGINE-OWNED
exported threshold (decision 2 — opt-in export, default off).

State mirrors the threshold's stored value; writes go through the runtime
(clamp + persist + re-evaluate the affected groups — a threshold write
behaves like a sensor change, M8 parity). Thresholds ADOPTED from
rollup-causal keep rc's own entity as their surface — the engine never
duplicates them.
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.number import NumberEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .runtime import RuleRuntime, engine_threshold_unique_id

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the engine's threshold number entities for one config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    entry_data["threshold_add_entities"] = async_add_entities


class EngineThresholdNumber(NumberEntity):
    """One engine-owned exported threshold as a writable native number."""

    _attr_has_entity_name = True
    _attr_should_poll = True

    def __init__(
        self, entry: ConfigEntry, runtime: RuleRuntime, threshold_id: str
    ) -> None:
        self._entry = entry
        self._runtime = runtime
        self._threshold_id = threshold_id
        self._attr_unique_id = engine_threshold_unique_id(
            entry.entry_id, threshold_id
        )
        item = runtime.threshold_item(threshold_id)
        if item is not None:
            self._attr_name = item.name
            self._attr_native_unit_of_measurement = item.unit or None
            self._attr_native_min_value = item.min_value
            self._attr_native_max_value = item.max_value
            self._attr_native_step = item.step

    @property
    def native_value(self) -> float | None:
        return self._runtime.threshold_value(self._threshold_id)

    async def async_set_native_value(self, value: float) -> None:
        try:
            self._runtime.set_threshold_value(self._threshold_id, float(value))
        except Exception:  # noqa: BLE001 — surface, never crash the platform
            _LOGGER.warning(
                "Could not set threshold %s", self._threshold_id, exc_info=True
            )
        self.async_write_ha_state()

    def refresh_from_options(self) -> None:
        """Options-flow hook (rc parity): rewrite state so a D5/options
        change is reflected without an entry reload."""
        if self.hass is not None:
            self.async_write_ha_state()