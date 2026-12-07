from __future__ import annotations

import voluptuous as vol
from homeassistant import config_entries

from .const import CONF_PREFIX, DEFAULT_PREFIX, DOMAIN


class HAPilotConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        if user_input is not None:
            prefix = user_input[CONF_PREFIX].strip().strip("/") or DEFAULT_PREFIX
            return self.async_create_entry(
                title="HAPilot Server",
                data={CONF_PREFIX: prefix},
            )

        schema = vol.Schema({vol.Required(CONF_PREFIX, default=DEFAULT_PREFIX): str})
        return self.async_show_form(step_id="user", data_schema=schema)