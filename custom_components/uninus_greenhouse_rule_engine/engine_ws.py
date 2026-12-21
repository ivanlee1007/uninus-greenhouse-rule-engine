"""WebSocket commands for the rule-engine card and tooling (admin-only).

The companion card drives the whole engine surface through these: groups
list/save/delete/flags, dry-run test, thresholds list/save/set-value,
records, export/import, and the M8 (rollup-causal) bridge scan/import.

Every mutation is atomic: validate the whole payload FIRST, mutate the
storage file second, persist third (the rc rules_ws contract — one bad rule
rejects the whole save).
"""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .runtime import (
    AdoptedThresholdError,
    ClaimConflictError,
    M8Error,
    RuleRuntime,
)

_LOGGER = logging.getLogger(__name__)


def _runtime(hass: HomeAssistant, entry_id: str) -> RuleRuntime | None:
    return hass.data.get(DOMAIN, {}).get(entry_id, {}).get("engine_runtime")


def _send_error(connection, msg_id: Any, code: str, message: str) -> None:
    connection.send_error(msg_id, code, message)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/groups_list", vol.Required("entry_id"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_groups_list(hass: HomeAssistant, connection, msg) -> None:
    """All groups (serialized + runtime rows + live matched flags) and
    thresholds with ownership flags — the card's one round-trip."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    connection.send_result(
        msg["id"],
        {
            "groups": runtime.groups_payload(),
            "thresholds": runtime.threshold_views(),
            "actuation_enabled": runtime.actuation_enabled,
            "semantics": runtime.semantics,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/group_save",
        vol.Required("entry_id"): str,
        vol.Required("group"): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_group_save(hass: HomeAssistant, connection, msg) -> None:
    """Validate + upsert one group (atomic; no id → new group)."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        group = runtime.save_group(msg["group"])
    except ClaimConflictError as err:
        _send_error(connection, msg["id"], "claim_conflict", str(err))
        return
    except ValueError as err:
        _send_error(connection, msg["id"], "invalid_group", str(err))
        return
    connection.send_result(msg["id"], {"group_id": group.id})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/group_delete",
        vol.Required("entry_id"): str,
        vol.Required("group_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_group_delete(hass: HomeAssistant, connection, msg) -> None:
    """Delete one group. A deleted M8-imported group dismisses its source
    entry so the auto-import never resurrects it."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    if not runtime.delete_group(msg["group_id"]):
        _send_error(
            connection, msg["id"], "not_found",
            f"Unknown group {msg['group_id']}",
        )
        return
    connection.send_result(msg["id"], {"deleted": msg["group_id"]})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/group_set",
        vol.Required("entry_id"): str,
        vol.Required("group_id"): str,
        vol.Optional("enabled"): bool,
        vol.Optional("auto_master"): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_group_set(hass: HomeAssistant, connection, msg) -> None:
    """Toggle a group's enabled / auto_master flag (re-enable resets
    episodes; audit counters survive)."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    gs = runtime.set_group_flag(
        msg["group_id"],
        enabled=msg.get("enabled"),
        auto_master=msg.get("auto_master"),
    )
    if gs is None:
        _send_error(
            connection, msg["id"], "not_found",
            f"Unknown group {msg['group_id']}",
        )
        return
    connection.send_result(msg["id"], {"group_id": gs.group_id})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/rules_test",
        vol.Required("entry_id"): str,
        vol.Optional("group_id"): str,
        vol.Optional("rules"): list,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_rules_test(hass: HomeAssistant, connection, msg) -> None:
    """Dry-run: evaluate candidate rules (or one group's current rules)
    against live states. No records, no events, no persistence."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        result = runtime.dry_run(
            rules_raw=msg.get("rules"), group_id=msg.get("group_id") or ""
        )
    except ValueError as err:
        _send_error(connection, msg["id"], "invalid_rules", str(err))
        return
    except KeyError as err:
        _send_error(connection, msg["id"], "not_found", str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/thresholds_list",
        vol.Required("entry_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_thresholds_list(hass: HomeAssistant, connection, msg) -> None:
    """Thresholds with ownership flags (adopted / engine_owned)."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    connection.send_result(msg["id"], {"thresholds": runtime.threshold_views()})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/thresholds_save",
        vol.Required("entry_id"): str,
        vol.Required("thresholds"): list,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_thresholds_save(hass: HomeAssistant, connection, msg) -> None:
    """Validate + replace the whole threshold list (atomic). Entity bindings
    are server-owned: the payload cannot forge or drop them."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        merged = runtime.save_thresholds(msg["thresholds"])
    except ValueError as err:
        _send_error(connection, msg["id"], "invalid_thresholds", str(err))
        return
    connection.send_result(msg["id"], {"thresholds": runtime.threshold_views()})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/thresholds_set_value",
        vol.Required("entry_id"): str,
        vol.Required("threshold_id"): str,
        vol.Required("value"): vol.Coerce(float),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_thresholds_set_value(hass: HomeAssistant, connection, msg) -> None:
    """Clamp + persist + re-evaluate the affected groups (M8 semantics: a
    threshold write behaves like a sensor change). Adopted thresholds are
    refused — rc's own entity is their write surface."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        clamped = runtime.set_threshold_value(msg["threshold_id"], msg["value"])
    except AdoptedThresholdError as err:
        _send_error(connection, msg["id"], "adopted_threshold", str(err))
        return
    except (KeyError, TypeError, ValueError) as err:
        _send_error(connection, msg["id"], "not_found", str(err))
        return
    connection.send_result(msg["id"], {"value": clamped})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/records_list",
        vol.Required("entry_id"): str,
        vol.Optional("limit", default=100): int,
        vol.Optional("filter"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_records_list(hass: HomeAssistant, connection, msg) -> None:
    """Newest-first ring-buffer records. filter: all | hits | suppressed."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    flt = msg.get("filter")
    if flt not in (None, "all", "hits", "suppressed"):
        _send_error(connection, msg["id"], "invalid_filter", "Unknown filter")
        return
    if flt == "all":
        flt = None
    connection.send_result(
        msg["id"], {"records": runtime.records_list(msg["limit"], flt)}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/engine_export",
        vol.Required("entry_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_engine_export(hass: HomeAssistant, connection, msg) -> None:
    """The whole engine (groups + thresholds) as a portable envelope."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    connection.send_result(msg["id"], runtime.export_payload())


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/engine_import",
        vol.Required("entry_id"): str,
        vol.Required("payload"): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_engine_import(hass: HomeAssistant, connection, msg) -> None:
    """Atomic full replacement: parse + validate BEFORE mutating anything.
    Foreign entity bindings are cleared and re-reconciled."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        result = runtime.import_payload(msg["payload"])
    except ClaimConflictError as err:
        _send_error(connection, msg["id"], "claim_conflict", str(err))
        return
    except ValueError as err:
        _send_error(connection, msg["id"], "invalid_payload", str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/m8_scan",
        vol.Required("entry_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_m8_scan(hass: HomeAssistant, connection, msg) -> None:
    """Candidate rollup-causal entries with M8 rule counts + import state."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        candidates = await runtime.m8_scan()
    except M8Error as err:
        _send_error(connection, msg["id"], "m8_error", str(err))
        return
    connection.send_result(msg["id"], {"candidates": candidates})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/m8_import",
        vol.Required("entry_id"): str,
        vol.Required("rc_entry_id"): str,
        vol.Optional("group_name"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_m8_import(hass: HomeAssistant, connection, msg) -> None:
    """Import one rollup-causal entry (FORCE: overrides imported/dismissed
    markers; re-import updates the group in place)."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        result = await runtime.m8_import(
            msg["rc_entry_id"], group_name=msg.get("group_name")
        )
    except ClaimConflictError as err:
        _send_error(connection, msg["id"], "claim_conflict", str(err))
        return
    except M8Error as err:
        _send_error(connection, msg["id"], "m8_error", str(err))
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/demands_list", vol.Required("entry_id"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_demands_list(hass: HomeAssistant, connection, msg) -> None:
    """Live shared-demand aggregates (M2-E): every demanded target with
    member holds, aggregate state and gate view — the card's demand
    surface."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    connection.send_result(msg["id"], {"demands": runtime.demands_payload()})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/demand_rearm",
        vol.Required("entry_id"): str,
        vol.Required("target"): str,
        # PLAIN bool — never vol.Boolean here: voluptuous's Boolean
        # validator flipped false → true on .223 (every disarm request
        # arrived as a re-arm; the rc3 "race" observation was this bug).
        # group_set's plain-bool schema is the proven family pattern.
        vol.Required("armed"): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_demand_rearm(hass: HomeAssistant, connection, msg) -> None:
    """Operator re-arm / disarm of one shared demand (M2-E). Disarm keeps
    the demand_on baseline — the immediate re-evaluation ends the run
    exactly once; re-arm resumes aggregation."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        state = runtime.set_demand_armed(msg["target"], msg["armed"])
    except KeyError:
        _send_error(connection, msg["id"], "not_found", "Unknown demand target")
        return
    connection.send_result(msg["id"], state)