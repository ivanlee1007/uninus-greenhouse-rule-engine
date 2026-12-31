"""Config flow for the UNiNUS Greenhouse Rule Engine integration.

One config entry = one rule-engine instance (a name). Rule groups are
STORAGE-ONLY objects inside the per-entry engine file — not config
subentries — so the flow stays minimal and a group can appear by a plain
storage write with no registry race.

The options flow carries the D5 switch (``actuation_enabled``, default OFF)
and the v0.13.0 state-aware re-assertion switch (``reassert_enabled``,
default OFF since v0.14.0). M1 is the read path — the option is stored and
surfaced but gates nothing until M2's executor lands. Saving ALWAYS writes
the keys so switching back off actually clears a previous on (the rc
OptionsFlow lesson).
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_ACTUATION_ENABLED,
    CONF_BACKUP_DIR,
    CONF_BACKUP_ENABLED,
    CONF_BACKUP_INTERVAL_MINUTES,
    CONF_BACKUP_KEEP,
    CONF_NAME,
    CONF_REASSERT_ENABLED,
    DEFAULT_BACKUP_DIR,
    DEFAULT_BACKUP_INTERVAL_MINUTES,
    DEFAULT_BACKUP_KEEP,
    DEFAULT_NAME,
    DOMAIN,
    clamp_int_option,
)


class RuleEngineConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up one rule-engine instance (name only)."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            name = (user_input.get(CONF_NAME) or "").strip() or DEFAULT_NAME
            return self.async_create_entry(title=name, data={CONF_NAME: name})
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_NAME, default=DEFAULT_NAME): str}
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """The D5 actuation switch lives in entry options."""
        return RuleEngineOptionsFlow()


class RuleEngineOptionsFlow(OptionsFlow):
    """Edit the entry-option switches (stored in entry options): the D5
    actuation gate and the v0.13.0 state-aware re-assertion switch.

    Saving MERGES into existing options so other keys are never dropped, and
    always writes ``actuation_enabled`` and ``reassert_enabled`` so turning
    either off actually clears a previous on.
    """

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            new_options = {**(self.config_entry.options or {})}
            new_options[CONF_ACTUATION_ENABLED] = bool(
                user_input.get(CONF_ACTUATION_ENABLED, False)
            )
            # v0.13.0 state-aware re-assertion — product default OFF since
            # v0.14.0: a partial save that omits the key falls back to the
            # product default (same discipline as D5), never silently ON.
            new_options[CONF_REASSERT_ENABLED] = bool(
                user_input.get(CONF_REASSERT_ENABLED, False)
            )
            # v0.5.0 auto-backup options — clamped server-side (the box-mode
            # number widget accepts out-of-range typing).
            new_options[CONF_BACKUP_ENABLED] = bool(
                user_input.get(CONF_BACKUP_ENABLED, False)
            )
            new_options[CONF_BACKUP_INTERVAL_MINUTES] = clamp_int_option(
                user_input.get(CONF_BACKUP_INTERVAL_MINUTES),
                DEFAULT_BACKUP_INTERVAL_MINUTES, 1, 10080,
            )
            new_options[CONF_BACKUP_KEEP] = clamp_int_option(
                user_input.get(CONF_BACKUP_KEEP), DEFAULT_BACKUP_KEEP, 1, 50,
            )
            new_options[CONF_BACKUP_DIR] = (
                str(user_input.get(CONF_BACKUP_DIR) or "").strip()
                or DEFAULT_BACKUP_DIR
            )
            return self.async_create_entry(title="", data=new_options)
        current = self.config_entry.options or {}
        # Never default=None (the number/bool widget crashes on null): the
        # default is always a real value here.
        fields: dict[Any, Any] = {
            vol.Optional(
                CONF_ACTUATION_ENABLED,
                default=bool(current.get(CONF_ACTUATION_ENABLED, False)),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_REASSERT_ENABLED,
                default=bool(current.get(CONF_REASSERT_ENABLED, False)),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_BACKUP_ENABLED,
                default=bool(current.get(CONF_BACKUP_ENABLED, False)),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_BACKUP_INTERVAL_MINUTES,
                default=int(current.get(
                    CONF_BACKUP_INTERVAL_MINUTES, DEFAULT_BACKUP_INTERVAL_MINUTES,
                )),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=10080, step=1,
                    mode=selector.NumberSelectorMode.BOX,
                    unit_of_measurement="minutes",
                )
            ),
            vol.Optional(
                CONF_BACKUP_KEEP,
                default=int(current.get(CONF_BACKUP_KEEP, DEFAULT_BACKUP_KEEP)),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=50, step=1, mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_BACKUP_DIR,
                default=str(current.get(CONF_BACKUP_DIR) or DEFAULT_BACKUP_DIR),
            ): selector.TextSelector(),
        }
        return self.async_show_form(step_id="init", data_schema=vol.Schema(fields))