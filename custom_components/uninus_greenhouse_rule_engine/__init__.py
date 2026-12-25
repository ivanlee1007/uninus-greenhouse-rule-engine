"""The UNiNUS Greenhouse Rule Engine integration (M1 read path).

One config entry = one rule-engine instance. Setup order matters:

1. load the per-entry engine file (corrupt/missing → empty, never fatal);
2. build the RuleRuntime shell and publish it in ``hass.data`` BEFORE the
   platforms forward (sensor/number/binary_sensor read it at setup);
3. forward the platforms — they register their add-callbacks in entry_data;
4. ``runtime.async_start()`` — rebuild entities, subscribe, start the
   convergence tick, sync views WITHOUT firing;
5. register the WS commands once per HA instance (hass-level flag; the
   commands are entry-bound by payload and admin-only);
6. update listener: options-only changes (the D5 switch) refresh entities
   in place; data changes reload the entry.

Unload flushes the engine file BEFORE dropping entry data (the M4 lesson:
a reload must never lose the tail of a debounce window).
"""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from . import engine_ws
from .const import DOMAIN
from .engine_store import EngineStore
from .runtime import RuleRuntime

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.NUMBER,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one rule-engine config entry."""
    store = EngineStore(hass, entry.entry_id)
    engine_file = await store.async_load()
    if not store.degraded:
        _LOGGER.info(
            "Engine storage v%d for entry %s: %d groups, %d thresholds, "
            "%d records, %d entity groups",
            engine_file.version, entry.entry_id, len(engine_file.groups),
            len(engine_file.thresholds), len(engine_file.records),
            len(engine_file.entity_groups),
        )

    # Publish the runtime shell before the platforms forward: their setup
    # functions read ``hass.data[DOMAIN][entry_id]["engine_runtime"]``.
    runtime = RuleRuntime(hass, entry, store, engine_file)
    entry_data = hass.data[DOMAIN][entry.entry_id]
    entry_data["_snapshot"] = _entry_shape(entry)

    if PLATFORMS:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Subscriptions + tick + initial view sync (never fires on setup).
    runtime.async_start()

    _register_engine_ws(hass)

    entry.async_on_unload(entry.add_update_listener(_async_handle_entry_update))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry — flush persistence before dropping data."""
    ok = True
    if PLATFORMS:
        ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}
    runtime = data.get("engine_runtime")
    if runtime is not None:
        runtime.async_stop()
        try:
            await runtime.async_flush()
        except Exception:
            _LOGGER.warning(
                "Could not flush engine file for entry %s",
                entry.entry_id, exc_info=True,
            )
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return ok


def _register_engine_ws(hass: HomeAssistant) -> None:
    """Register the engine WS commands once per HA instance (idempotent).

    Commands are entry-bound by message payload (``entry_id``) and
    admin-only (``@require_admin``); re-registering per entry would raise,
    so a hass-level flag guards the first registration.
    """
    root = hass.data.setdefault(DOMAIN, {})
    if root.get("_engine_ws_registered"):
        return
    root["_engine_ws_registered"] = True
    from homeassistant.components import websocket_api

    for command in (
        engine_ws.ws_groups_list,
        engine_ws.ws_group_save,
        engine_ws.ws_group_delete,
        engine_ws.ws_entity_groups_list,
        engine_ws.ws_entity_group_save,
        engine_ws.ws_entity_group_delete,
        engine_ws.ws_group_set,
        engine_ws.ws_rules_test,
        engine_ws.ws_rule_test_fire,
        engine_ws.ws_rule_test_fire_status,
        engine_ws.ws_thresholds_list,
        engine_ws.ws_thresholds_save,
        engine_ws.ws_thresholds_set_value,
        engine_ws.ws_records_list,
        engine_ws.ws_ops_list,
        engine_ws.ws_engine_export,
        engine_ws.ws_engine_import,
        engine_ws.ws_demands_list,
        engine_ws.ws_demand_rearm,
        engine_ws.ws_storage_health,
        engine_ws.ws_storage_reset,
        engine_ws.ws_backup_list,
        engine_ws.ws_backup_download,
        engine_ws.ws_backup_now,
        engine_ws.ws_engine_restore,
    ):
        websocket_api.async_register_command(hass, command)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove a config entry — delete its engine storage file (zero residue).

    Called by HA after the entry has been unloaded (async_unload_entry
    already flushed the file); this removes the ``.storage`` artifact so a
    disposable test entry leaves nothing behind.
    """
    store = EngineStore(hass, entry.entry_id)
    await store.async_remove()


async def _async_handle_entry_update(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Refresh in place for options-only changes; reload for data changes.

    The D5 switch (options) is read live by the runtime, so rewriting
    entity state is enough — reloading would tear entities down
    mid-automation for a flag that gates nothing in M1. Data changes
    (rename) reload so the platforms re-create entities for the new title.
    """
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}
    snapshot = entry_data.get("_snapshot")
    current = _entry_shape(entry)
    runtime = entry_data.get("engine_runtime")
    if (
        snapshot is not None
        and snapshot[0] == current[0]
        and runtime is not None
    ):
        # Options-only: sync views and rewrite entity state in place.
        entry_data["_snapshot"] = current
        runtime.evaluate(execute=False)
        runtime.resync_backup()  # v0.5.0: re-read backup options live
        for key in (
            "rule_entities", "group_entities", "fault_entities",
            "threshold_entities",
        ):
            for entity in entry_data.get(key, {}).values():
                if entity.hass is None:
                    continue
                refresh = getattr(entity, "refresh_from_options", None)
                if refresh is not None:
                    refresh()
                else:
                    entity.async_write_ha_state()
        return
    hass.config_entries.async_schedule_reload(entry.entry_id)


def _entry_shape(entry: ConfigEntry) -> tuple:
    """(data, options) — what the update listener diffs. No subentries:
    groups are storage-only objects (decision 14)."""
    return (dict(entry.data or {}), dict(entry.options or {}))