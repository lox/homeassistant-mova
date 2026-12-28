"""Set up one Australian MOVAhome mower."""

import probatio
from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlow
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
    @staticmethod
    async def close_on_error(client):
        if client and client.local_cloud:
            await client.session.close()

    async def async_step_reauth(self, entry_data):
        self._local_default = entry_data.get("local_cloud", False)
        return await self.async_step_user()

    async def async_step_user(self, user_input=None):
        errors = {}
        detail = ""
        client = None
        if user_input is not None:
            try:
                client = await make_client(self.hass, user_input)
                did = await client.discover()
            except ConfigEntryError:
                await self.close_on_error(client)
                errors["base"] = "missing_headers"
            except Rejected:
                await self.close_on_error(client)
                errors["base"] = "invalid_auth"
            except InventoryError:
                await self.close_on_error(client)
                errors["base"] = "inventory"
            except CloudError as exc:
                await self.close_on_error(client)
                errors["base"] = "cannot_connect"
                stage = "Device discovery" if client.expires else "Sign-in"
                detail = f"{stage}: {exc}."
            else:
                await self.async_set_unique_id(did)
                if self.source == SOURCE_REAUTH:
                    self._abort_if_unique_id_mismatch()
                    self.hass.data.setdefault(DOMAIN, {})[did] = client
                    return self.async_update_reload_and_abort(
                        self._get_reauth_entry(), data=user_input
                    )
                self._abort_if_unique_id_configured()
                self.hass.data.setdefault(DOMAIN, {})[did] = client
                return self.async_create_entry(title=NAME, data=user_input)
        return self.async_show_form(
            step_id="user",
            data_schema=schema(getattr(self, "_local_default", False)),
            errors=errors,
            description_placeholders={"detail": detail},
        )
