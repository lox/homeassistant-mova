"""Read-only MOVA mower integration."""

import asyncio
import logging
from datetime import timedelta

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ServiceValidationError,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .cloud import Cloud, CloudError, Rejected, load_headers
from .discovery import report

DOMAIN = "mova"
NAME = "LiDAX Ultra 2000 AWD"
PLATFORMS = [Platform.LAWN_MOWER, Platform.SENSOR]


async def async_setup(hass, config):
    running = asyncio.Lock()

    async def discover(call):
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if len(entries) != 1:
            raise ServiceValidationError(
                "Discovery needs exactly one loaded MOVA mower"
            )
        if running.locked():
            raise ServiceValidationError("MOVA discovery is already running")
        async with running:
            entry = entries[0]
            return await report(entry.runtime_data.client, entry.unique_id)

    async_register_admin_service(
        hass, DOMAIN, "discover", discover, supports_response=SupportsResponse.ONLY
    )
    return True


async def make_client(hass, data):
    try:
        headers = await hass.async_add_executor_job(load_headers)
    except (OSError, ValueError) as exc:
        raise ConfigEntryError("Prepare MOVA client headers before installing") from exc
    return Cloud(
        async_get_clientsession(hass),
        headers,
        data[CONF_EMAIL].strip(),
        data[CONF_PASSWORD],
    )


class MovaCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry, client):
        super().__init__(
            hass,
            logging.getLogger(__name__),
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(minutes=5),
            always_update=False,
        )
        self.client = client

    async def _async_update_data(self):
        try:
            return await self.client.read(self.config_entry.unique_id)
        except Rejected:
            raise ConfigEntryAuthFailed("MOVA rejected the session") from None
        except CloudError:
            raise UpdateFailed("Could not read MOVA status") from None


async def async_setup_entry(hass, entry):
    # Reuse the session from interactive discovery rather than logging in twice.
    client = hass.data.setdefault(DOMAIN, {}).pop(entry.unique_id, None)
    if client is None:
        client = await make_client(hass, entry.data)
    coordinator = MovaCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass, entry):
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


class MovaEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, entry, key):
        super().__init__(entry.runtime_data)
        self._attr_unique_id = f"{entry.unique_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id)},
            manufacturer="MOVA",
            model=NAME,
            name=NAME,
        )
