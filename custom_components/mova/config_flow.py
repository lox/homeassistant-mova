"""Set up one Australian MOVAhome mower."""

import probatio
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE, ConfigFlow
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.exceptions import ConfigEntryError

from . import DOMAIN, NAME, make_client
from .cloud import CloudError, InventoryError, Rejected


def schema(local_default=False):
    return probatio.Schema(
        {
            probatio.Required(CONF_EMAIL): str,
            probatio.Required(probatio.Secret(CONF_PASSWORD)): str,
            probatio.Optional("local_cloud", default=local_default): bool,
        }
    )


class MovaFlow(ConfigFlow, domain=DOMAIN):
    async def async_step_reauth(self, entry_data):
        self._local_default = entry_data.get("local_cloud", False)
        return await self.async_step_user()

    async def async_step_reconfigure(self, entry_data):
        entry = self._get_reconfigure_entry()
        self._local_default = entry.data.get("local_cloud", False)
        return await self.async_step_user()

    async def async_step_user(self, user_input=None):
        errors = {}
        detail = ""
        client = None
        handed_off = False
        if user_input is not None:
            try:
                try:
                    client = await make_client(self.hass, user_input)
                    did = await client.discover()
                except ConfigEntryError:
                    errors["base"] = "missing_headers"
                except Rejected:
                    errors["base"] = "invalid_auth"
                except InventoryError:
                    errors["base"] = "inventory"
                except CloudError as exc:
                    errors["base"] = "cannot_connect"
                    stage = "Device discovery" if client.expires else "Sign-in"
                    detail = f"{stage}: {exc}."
                else:
                    await self.async_set_unique_id(did)
                    if self.source in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
                        self._abort_if_unique_id_mismatch()
                        entry = (
                            self._get_reauth_entry()
                            if self.source == SOURCE_REAUTH
                            else self._get_reconfigure_entry()
                        )
                        self.hass.data.setdefault(DOMAIN, {})[did] = client
                        handed_off = True
                        return self.async_update_reload_and_abort(
                            entry, data_updates=user_input
                        )
                    self._abort_if_unique_id_configured()
                    self.hass.data.setdefault(DOMAIN, {})[did] = client
                    handed_off = True
                    return self.async_create_entry(title=NAME, data=user_input)
            finally:
                if client is not None and not handed_off:
                    await client.close()
        return self.async_show_form(
            step_id="user",
            data_schema=schema(getattr(self, "_local_default", False)),
            errors=errors,
            description_placeholders={"detail": detail},
        )
