"""WebSocket commands for the rule-engine card and tooling (admin-only).

The companion card drives the whole engine surface through these: groups
list/save/delete/flags, entity groups list/save/delete, dry-run test,
thresholds list/save/set-value, records, export/import, and the
shared-demand surface (list/rearm).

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
    EntityGroupInUseError,
    RuleRuntime,
    UnknownEntityGroupError,
)

_LOGGER = logging.getLogger(__name__)


def _runtime(hass: HomeAssistant, entry_id: str) -> RuleRuntime | None:
    return hass.data.get(DOMAIN, {}).get(entry_id, {}).get("engine_runtime")


def _send_error(connection, msg_id: Any, code: str, message: str) -> None:
    connection.send_error(msg_id, code, message)


def _audit(connection, msg, op: str, outcome: str, *, error: str = "",
           detail: dict | None = None, runtime=None) -> None:
    """Operation-audit shim (v0.11.0): append one entry to the ops ring.

    ``runtime is None`` (entry not loaded) → nothing to append to; HA
    core logs the WS-level error anyway. Audited outcomes: "ok" on
    success, "error" with the WS error code on every failure path — a
    refused destructive attempt is exactly the evidence the ring exists
    for (2026-12-25 production incident)."""
    if runtime is None:
        return
    runtime.record_operation(
        connection, op, outcome, error=error, detail=detail,
        card_version=str(msg.get("card_version") or ""),
    )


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
        vol.Optional("card_version"): str,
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
    g_raw = msg["group"] if isinstance(msg.get("group"), dict) else {}
    g_detail = {"name": str(g_raw.get("name") or ""),
                "rules": len(g_raw.get("rules") or []),
                "new": not str(g_raw.get("id") or "")}
    try:
        group = runtime.save_group(msg["group"])
    except ClaimConflictError as err:
        _audit(connection, msg, "group_save", "error",
               error="claim_conflict", detail=g_detail, runtime=runtime)
        _send_error(connection, msg["id"], "claim_conflict", str(err))
        return
    except UnknownEntityGroupError as err:
        _audit(connection, msg, "group_save", "error",
               error="unknown_entity_group", detail=g_detail, runtime=runtime)
        _send_error(connection, msg["id"], "unknown_entity_group", str(err))
        return
    except ValueError as err:
        _audit(connection, msg, "group_save", "error",
               error="invalid_group", detail=g_detail, runtime=runtime)
        _send_error(connection, msg["id"], "invalid_group", str(err))
        return
    _audit(connection, msg, "group_save", "ok",
           detail={**g_detail, "group_id": group.id}, runtime=runtime)
    connection.send_result(msg["id"], {"group_id": group.id})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/group_delete",
        vol.Required("entry_id"): str,
        vol.Optional("card_version"): str,
        vol.Required("group_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_group_delete(hass: HomeAssistant, connection, msg) -> None:
    """Delete one group."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    if not runtime.delete_group(msg["group_id"]):
        _audit(connection, msg, "group_delete", "error",
               error="not_found", detail={"group_id": msg["group_id"]},
               runtime=runtime)
        _send_error(
            connection, msg["id"], "not_found",
            f"Unknown group {msg['group_id']}",
        )
        return
    _audit(connection, msg, "group_delete", "ok",
           detail={"group_id": msg["group_id"]}, runtime=runtime)
    connection.send_result(msg["id"], {"deleted": msg["group_id"]})


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/entity_groups_list",
     vol.Required("entry_id"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_entity_groups_list(hass: HomeAssistant, connection, msg) -> None:
    """Stored entity groups (decision ★1 admin surface) — the card's
    Entity 群組 tab list."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    connection.send_result(
        msg["id"], {"entity_groups": runtime.entity_groups_payload()})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/entity_group_save",
        vol.Required("entry_id"): str,
        vol.Optional("card_version"): str,
        # NOT "id": HA's WS envelope owns the ``id`` key (the frontend
        # overwrites it with its own numeric counter), so a payload field
        # named id always fails str validation — field-proven in rc1/rc2.
        vol.Optional("group_id", default=""): str,
        vol.Required("name"): str,
        vol.Required("members"): [str],
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_entity_group_save(hass: HomeAssistant, connection, msg) -> None:
    """Validate + upsert one entity group (atomic; empty id → new)."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        row = runtime.save_entity_group({
            "id": msg.get("group_id") or "",
            "name": msg["name"],
            "members": msg["members"],
        })
    except ValueError as err:
        _audit(connection, msg, "entity_group_save", "error",
               error="invalid_group",
               detail={"name": msg.get("name", ""),
                       "members": len(msg.get("members") or [])},
               runtime=runtime)
        _send_error(connection, msg["id"], "invalid_group", str(err))
        return
    _audit(connection, msg, "entity_group_save", "ok",
           detail={"group_id": str((row or {}).get("id") or ""),
                   "name": msg.get("name", ""),
                   "members": len(msg.get("members") or [])},
           runtime=runtime)
    connection.send_result(msg["id"], {"entity_group": row})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/entity_group_delete",
        vol.Required("entry_id"): str,
        vol.Optional("card_version"): str,
        vol.Required("group_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_entity_group_delete(hass: HomeAssistant, connection, msg) -> None:
    """Delete one entity group — REFUSED while any rule action still
    references it (decision ★2)."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        deleted = runtime.delete_entity_group(msg["group_id"])
    except EntityGroupInUseError as err:
        _audit(connection, msg, "entity_group_delete", "error",
               error="group_in_use", detail={"group_id": msg["group_id"]},
               runtime=runtime)
        _send_error(connection, msg["id"], "group_in_use", str(err))
        return
    if not deleted:
        _audit(connection, msg, "entity_group_delete", "error",
               error="not_found", detail={"group_id": msg["group_id"]},
               runtime=runtime)
        _send_error(
            connection, msg["id"], "not_found",
            f"Unknown entity group {msg['group_id']}",
        )
        return
    _audit(connection, msg, "entity_group_delete", "ok",
           detail={"group_id": msg["group_id"]}, runtime=runtime)
    connection.send_result(msg["id"], {"deleted": msg["group_id"]})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/group_set",
        vol.Required("entry_id"): str,
        vol.Optional("card_version"): str,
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
    flag_detail = {"group_id": msg["group_id"],
                   "enabled": msg.get("enabled"),
                   "auto_master": msg.get("auto_master")}
    if gs is None:
        _audit(connection, msg, "group_set", "error",
               error="not_found", detail=flag_detail, runtime=runtime)
        _send_error(
            connection, msg["id"], "not_found",
            f"Unknown group {msg['group_id']}",
        )
        return
    _audit(connection, msg, "group_set", "ok",
           detail=flag_detail, runtime=runtime)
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
        vol.Required("type"): f"{DOMAIN}/rule_test_fire",
        vol.Required("entry_id"): str,
        vol.Optional("card_version"): str,
        vol.Required("rule_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_rule_test_fire(hass: HomeAssistant, connection, msg) -> None:
    """One-shot REAL dispatch of one saved rule (card test-fire, v0.8.0).

    Goes through the production dispatch chain (real service calls,
    feedback verdicts, delays) with every *** gate forced open and
    all bookkeeping isolated — see ``RuleRuntime.fire_test``. The
    confirm button in the card's dialog IS the authorization.
    Unknown rule → ``rule_not_found`` (the card tells the user to
    reload; saved-state only, decision ③)."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    f_detail = {"rule_id": msg["rule_id"]}
    try:
        result = runtime.fire_test(msg["rule_id"])
    except KeyError as err:
        _audit(connection, msg, "rule_test_fire", "error",
               error="rule_not_found", detail=f_detail, runtime=runtime)
        _send_error(connection, msg["id"], "rule_not_found", str(err))
        return
    _audit(connection, msg, "rule_test_fire", "ok",
           detail=f_detail, runtime=runtime)
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/rule_test_fire_status",
        vol.Required("entry_id"): str,
        vol.Required("test_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_rule_test_fire_status(hass: HomeAssistant, connection, msg) -> None:
    """Poll one test-fire's live per-step results (v0.8.0).

    ``actions`` is the same step_result feed the record ring shows for
    real fires, so the panel renders executed/failed/skipped + feedback
    verdicts identically. A vanished test_id (restart/eviction) →
    ``not_found``; the card surfaces that honestly instead of freezing
    a half-truth on screen."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        result = runtime.test_fire_status(msg["test_id"])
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
        vol.Optional("card_version"): str,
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
    t_detail = {"count": len(msg.get("thresholds") or [])}
    try:
        merged = runtime.save_thresholds(msg["thresholds"])
    except ValueError as err:
        _audit(connection, msg, "thresholds_save", "error",
               error="invalid_thresholds", detail=t_detail, runtime=runtime)
        _send_error(connection, msg["id"], "invalid_thresholds", str(err))
        return
    _audit(connection, msg, "thresholds_save", "ok",
           detail=t_detail, runtime=runtime)
    connection.send_result(msg["id"], {"thresholds": runtime.threshold_views()})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/thresholds_set_value",
        vol.Required("entry_id"): str,
        vol.Optional("card_version"): str,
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
    f_detail = {"threshold_id": msg["threshold_id"]}
    try:
        clamped = runtime.set_threshold_value(msg["threshold_id"], msg["value"])
    except AdoptedThresholdError as err:
        _audit(connection, msg, "thresholds_set_value", "error",
               error="adopted_threshold", detail=f_detail, runtime=runtime)
        _send_error(connection, msg["id"], "adopted_threshold", str(err))
        return
    except (KeyError, TypeError, ValueError) as err:
        _audit(connection, msg, "thresholds_set_value", "error",
               error="not_found", detail=f_detail, runtime=runtime)
        _send_error(connection, msg["id"], "not_found", str(err))
        return
    _audit(connection, msg, "thresholds_set_value", "ok",
           detail={**f_detail, "value": clamped}, runtime=runtime)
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
        vol.Required("type"): f"{DOMAIN}/ops_list",
        vol.Required("entry_id"): str,
        vol.Optional("limit", default=100): int,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_ops_list(hass: HomeAssistant, connection, msg) -> None:
    """Operation-audit ring, newest-first (v0.11.0 — the card's 資料 tab
    操作稽核 section). Read-only: entries are appended by the audited
    handlers and never edited or deleted (audit integrity)."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    connection.send_result(msg["id"], {"ops": runtime.ops_list(msg["limit"])})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/engine_export",
        vol.Required("entry_id"): str,
        vol.Optional("group_ids"): [str],
        vol.Optional("threshold_mode", default="all"): str,
        vol.Optional("threshold_ids"): [str],
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_engine_export(hass: HomeAssistant, connection, msg) -> None:
    """A (possibly partial) engine export as a portable envelope.

    No group_ids and threshold_mode="all" is the full export; a group
    filter and/or a threshold mode marks the envelope partial.
    """
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        payload = runtime.export_payload(
            group_ids=msg.get("group_ids"),
            threshold_mode=msg.get("threshold_mode", "all"),
            threshold_ids=msg.get("threshold_ids"),
        )
    except ValueError as err:
        _send_error(connection, msg["id"], "invalid_payload", str(err))
        return
    connection.send_result(msg["id"], payload)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/engine_import",
        vol.Required("entry_id"): str,
        vol.Optional("card_version"): str,
        vol.Required("payload"): dict,
        vol.Optional("mode", default="replace"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_engine_import(hass: HomeAssistant, connection, msg) -> None:
    """Atomic import: parse + validate BEFORE mutating anything. mode
    "replace" (default) makes the envelope the whole engine; "merge"
    upserts by id over the current sets. Foreign entity bindings are
    cleared and re-reconciled."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
    p_groups = [g for g in (payload.get("groups") or []) if isinstance(g, dict)]
    i_detail = {"mode": msg.get("mode", "replace"),
                "groups": len(p_groups),
                "rules": sum(len(g.get("rules") or []) for g in p_groups),
                "thresholds": len(payload.get("thresholds") or [])}
    try:
        # v0.10.0: replace imports take a pre-mutation safety snapshot
        # (import_payload_async) — an accidental replace is recoverable.
        result = await runtime.import_payload_async(
            msg["payload"], mode=msg.get("mode", "replace"))
    except ClaimConflictError as err:
        _audit(connection, msg, "engine_import", "error",
               error="claim_conflict", detail=i_detail, runtime=runtime)
        _send_error(connection, msg["id"], "claim_conflict", str(err))
        return
    except UnknownEntityGroupError as err:
        _audit(connection, msg, "engine_import", "error",
               error="unknown_entity_group", detail=i_detail, runtime=runtime)
        _send_error(connection, msg["id"], "unknown_entity_group", str(err))
        return
    except ValueError as err:
        _audit(connection, msg, "engine_import", "error",
               error="invalid_payload", detail=i_detail, runtime=runtime)
        _send_error(connection, msg["id"], "invalid_payload", str(err))
        return
    _audit(connection, msg, "engine_import", "ok",
           detail=i_detail, runtime=runtime)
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
        vol.Optional("card_version"): str,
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
    d_detail = {"target": msg["target"], "armed": bool(msg.get("armed"))}
    try:
        state = runtime.set_demand_armed(msg["target"], msg["armed"])
    except KeyError:
        _audit(connection, msg, "demand_rearm", "error",
               error="not_found", detail=d_detail, runtime=runtime)
        _send_error(connection, msg["id"], "not_found", "Unknown demand target")
        return
    _audit(connection, msg, "demand_rearm", "ok",
           detail=d_detail, runtime=runtime)
    connection.send_result(msg["id"], state)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/storage_health", vol.Required("entry_id"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_storage_health(hass: HomeAssistant, connection, msg) -> None:
    """Upgrade-safety status (v0.4.3): degraded flag, dropped rows,
    quarantine path and section counts — the card's storage banner source."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    connection.send_result(msg["id"], runtime.storage_health())


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/storage_reset",
        vol.Required("entry_id"): str,
        vol.Optional("card_version"): str,
        vol.Required("confirm"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_storage_reset(hass: HomeAssistant, connection, msg) -> None:
    """Lift a degraded-storage write freeze — DESTRUCTIVE: the next save
    overwrites the on-disk file with the current (partial/empty) in-memory
    state. Requires the exact confirm token; the quarantine copy (if any)
    remains the recovery material."""
    # Runtime resolved first (no early return): a refused reset attempt is
    # audited whenever the entry is loaded; the error priority is unchanged
    # (confirm_required still wins over entry_not_found).
    runtime = _runtime(hass, msg["entry_id"])
    if msg.get("confirm") != "RESET-STORAGE":
        _audit(connection, msg, "storage_reset", "error",
               error="confirm_required", runtime=runtime)
        _send_error(
            connection, msg["id"], "confirm_required",
            "confirm must be exactly RESET-STORAGE",
        )
        return
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    _audit(connection, msg, "storage_reset", "ok", runtime=runtime)
    connection.send_result(msg["id"], runtime.storage_reset())


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/backup_list", vol.Required("entry_id"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_backup_list(hass: HomeAssistant, connection, msg) -> None:
    """This entry's backup files (newest first) — the card's download
    list (v0.6.0). Only the entry's own ``engine-<eid>-<stamp>.json``
    files are ever listed."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    connection.send_result(msg["id"], {"files": runtime.backup_listing()})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/backup_download",
        vol.Required("entry_id"): str,
        vol.Required("name"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_backup_download(hass: HomeAssistant, connection, msg) -> None:
    """Read one backup file for download — the name must match the
    entry's backup pattern exactly (no traversal; v0.6.0)."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    result = await runtime.backup_download(msg["name"])
    if result is None:
        _send_error(
            connection, msg["id"], "not_found",
            "Backup file not available (bad name or missing)",
        )
        return
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/backup_now", vol.Required("entry_id"): str,
     vol.Optional("card_version"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_backup_now(hass: HomeAssistant, connection, msg) -> None:
    """Immediate one-shot backup（立即備份, v0.6.0）. Degraded storage
    skips (the store guard) — reported as ok=false so the card can say
    why nothing happened."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    result = await runtime.trigger_backup()
    if result is None:
        _audit(connection, msg, "backup_now", "ok",
               detail={"written": False, "reason": "degraded"}, runtime=runtime)
        connection.send_result(msg["id"], {"ok": False, "reason": "degraded"})
        return
    _audit(connection, msg, "backup_now", "ok",
           detail={"written": True, "kept": result.get("kept")}, runtime=runtime)
    connection.send_result(msg["id"], {"ok": True, **result})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/engine_restore",
        vol.Required("entry_id"): str,
        vol.Optional("card_version"): str,
        vol.Required("payload"): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_engine_restore(hass: HomeAssistant, connection, msg) -> None:
    """Restore the entire entry state from a backup file（還原, v0.6.2）.

    Destructive — the card gates it behind a typed confirm token. The
    payload is a serialize_file backup; parse_file migrates + validates it
    (structural corruption → invalid_backup error)."""
    runtime = _runtime(hass, msg["entry_id"])
    if runtime is None:
        _send_error(connection, msg["id"], "entry_not_found", "Unknown config entry")
        return
    try:
        result = await runtime.restore(msg["payload"])
    except ValueError as e:
        _audit(connection, msg, "engine_restore", "error",
               error="invalid_backup", runtime=runtime)
        _send_error(connection, msg["id"], "invalid_backup", f"備份檔無效：{e}")
        return
    # Audit AFTER restore: the entry must land in the RESTORED file
    # (restore replaced _file), so the restore itself stays on the record.
    _audit(connection, msg, "engine_restore", "ok",
           detail={"groups": result.get("groups"),
                   "thresholds": result.get("thresholds"),
                   "entity_groups": result.get("entity_groups"),
                   "records": result.get("records")},
           runtime=runtime)
    connection.send_result(msg["id"], result)