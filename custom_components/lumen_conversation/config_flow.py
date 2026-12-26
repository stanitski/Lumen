"""Config flow for Lumen Conversation."""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant import config_entries

from .const import (
    CONF_SPEAK_VIA_SPEAKER,
    CONF_URL,
    DEFAULT_SPEAK_VIA_SPEAKER,
    DEFAULT_URL,
    DOMAIN,
)


class LumenConversationConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="Lumen", data=user_input)

        schema = vol.Schema({
            vol.Required(CONF_URL, default=DEFAULT_URL): str,
            vol.Required(CONF_SPEAK_VIA_SPEAKER, default=DEFAULT_SPEAK_VIA_SPEAKER): bool,
        })
        return self.async_show_form(step_id="user", data_schema=schema)
