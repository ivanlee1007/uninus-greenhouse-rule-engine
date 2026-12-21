"""Config flow for the UNiNUS Greenhouse Rule Engine integration.

One config entry = one rule-engine instance (a name). Rule groups are
STORAGE-ONLY objects inside the per-entry engine file — not config
subentries — so the flow stays minimal and the M8 default import (decision
1) needs no registry race: a group can appear by a plain storage write the
moment the integration is installed.

The options flow carries the D5 switch (``actuation_enabled``, default OFF):
M1 is the read path — the option is stored and surfaced but gates nothing
until M2's executor lands. Saving ALWAYS writes the key so switching back
off actually clears a previous on (the rc OptionsFlow lesson).
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import CONF_ACTUATION_ENABLED, CONF_NAME, DEFAULT_NAME, DOMAIN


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
    """Edit the D5 actuation switch (stored in entry options).

    Saving MERGES into existing options so other keys are never dropped, and
    always writes ``actuation_enabled`` so turning it off actually clears a
    previous on.
    """

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            new_options = {**(self.config_entry.options or {})}
            new_options[CONF_ACTUATION_ENABLED] = bool(
                user_input.get(CONF_ACTUATION_ENABLED, False)
            )
            return self.async_create_entry(title="", data=new_options)
        current = self.config_entry.options or {}
        # Never default=None (the number/bool widget crashes on null): the
        # default is always a real bool here.
        fields: dict[Any, Any] = {
            vol.Optional(
                CONF_ACTUATION_ENABLED,
                default=bool(current.get(CONF_ACTUATION_ENABLED, False)),
            ): selector.BooleanSelector()
        }
        return self.async_show_form(step_id="init", data_schema=vol.Schema(fields))