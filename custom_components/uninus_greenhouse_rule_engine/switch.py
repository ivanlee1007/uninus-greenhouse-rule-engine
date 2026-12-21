"""Switch platform (M2): one auto/manual master switch per group.

The switch IS the group-level ``auto_master`` flag (decision 6): ON = the
group's control lane is armed (fires may drive devices); OFF = manual —
the control lane is paused (fires still record, and the judgment lane
still reports). Mode switches never drive immediately: the next
evaluation (a state change or the 15 s convergence tick) picks up the
new mode. Toggling goes through the same ``set_group_flag`` path as the
``group_set`` WS command — one semantics, two surfaces.
"""
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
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
    """Set up the engine's group auto/master switches for one config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    entry_data["switch_add_entities"] = async_add_entities


class GroupAutoMasterSwitch(SwitchEntity):
    """Per-group auto/manual master, bound to GroupState.auto_master.

    ``_attr_should_poll`` keeps the switch honest when the flag changes
    through the other surface (the ``group_set`` WS command / the card).
    """

    _attr_should_poll = True
    _attr_icon = "mdi:robot"
    _attr_has_entity_name = False

    def __init__(
        self, entry: ConfigEntry, runtime: RuleRuntime, group_id: str
    ) -> None:
        self._entry = entry
        self._runtime = runtime
        self._group_id = group_id
        self._attr_unique_id = f"{entry.entry_id}_auto_master_{group_id}"
        gs = runtime.group_state(group_id)
        self._attr_name = f"{gs.name if gs is not None else group_id} 自動控制"

    @property
    def available(self) -> bool:
        return self._runtime.group_state(self._group_id) is not None

    @property
    def is_on(self) -> bool:
        gs = self._runtime.group_state(self._group_id)
        return bool(gs.auto_master) if gs is not None else False

    async def async_turn_on(self, **kwargs) -> None:
        """Arm the control lane (auto). Never drives immediately."""
        self._runtime.set_group_flag(self._group_id, auto_master=True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        """Pause the control lane (manual). Judgment keeps reporting."""
        self._runtime.set_group_flag(self._group_id, auto_master=False)
        self.async_write_ha_state()