"""Read-only MOVA mower integration."""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import timedelta

from aiohttp import ClientSession, TCPConnector
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    HomeAssistantError,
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

from .cloud import (
    Cloud,
    CloudError,
    Rejected,
    load_headers,
    ssl_context,
)
from .discovery import report
from .map import active_slot, render_map
from .mqtt import LiveChannel

DOMAIN = "mova"
NAME = "LiDAX Ultra 2000 AWD"
PLATFORMS = [
    Platform.LAWN_MOWER,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.IMAGE,
    Platform.SELECT,
    Platform.BUTTON,
    Platform.CAMERA,
]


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
    if data.get("local_cloud") is True:
        context = await hass.async_add_executor_job(ssl_context, True)
        session = ClientSession(connector=TCPConnector(ssl=context))
    else:
        session = async_get_clientsession(hass)
    return Cloud(
        session,
        headers,
        data[CONF_EMAIL].strip(),
        data[CONF_PASSWORD],
        local_cloud=data.get("local_cloud", False),
    )


async def async_setup_entry(hass, entry):
    # Reuse the session from interactive discovery rather than logging in twice.
    client = hass.data.setdefault(DOMAIN, {}).pop(entry.unique_id, None)
    if client is None:
        client = await make_client(hass, entry.data)
    # Register before the first refresh so failed setup attempts close the
    # dedicated local session when Home Assistant schedules a retry.
    entry.async_on_unload(client.close)

    def remember_dual():
        coordinator.dual = True
        if not entry.data.get("seen_dual"):
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "seen_dual": True}
            )

    async def read_inventory():
        inventory = await client.map_inventory(entry.unique_id)
        if len(inventory) == 2:
            remember_dual()
        return inventory

    async def update():
        started = time.monotonic()
        try:
            data = await client.read(entry.unique_id)
            try:
                inventory = await read_inventory()
                active = active_slot(inventory)
                if active is not None:
                    data["active_map"] = active + 1
                batch = await client.map_data(entry.unique_id)
                data.update(
                    await hass.async_add_executor_job(
                        render_map, batch, inventory, entry.data.get("seen_dual", False)
                    )
                )
                if data.get("dual"):
                    remember_dual()
                elif data.get("dual") is False:
                    # Only an identified, rendered single lawn clears the guard.
                    coordinator.dual = False
            except Rejected:
                raise
            except CloudError:
                pass  # Report missing map data without dropping the mower.
            # A push that landed while this poll was running is newer than
            # the read, so it survives the poll's full-dict replace.
            for key, (stamp, value) in coordinator.live_overlay.items():
                if stamp > started:
                    data[key] = value
            return data
        except Rejected:
            raise ConfigEntryAuthFailed("MOVA rejected the session") from None
        except CloudError:
            raise UpdateFailed("Could not read MOVA status") from None

    coordinator = DataUpdateCoordinator(
        hass,
        logging.getLogger(__name__),
        name=DOMAIN,
        config_entry=entry,
        update_method=update,
        # The live channel carries the moment-to-moment changes, but a
        # transient cloud failure still recovers on the old five-minute
        # cadence rather than a quarter-hour.
        update_interval=timedelta(minutes=5),
        always_update=False,
    )
    # Pushed values, with the moment they landed; see update().
    coordinator.live_overlay = {}
    coordinator.map_lock = asyncio.Lock()
    coordinator.dual = entry.data.get("seen_dual", False)
    coordinator.read_inventory = read_inventory
    await coordinator.async_config_entry_first_refresh()
    # Entities send commands through the same client the coordinator reads with.
    coordinator.client = client
    coordinator.did = entry.unique_id

    def on_properties(triples):
        """Fold one push message into the coordinator's cached data.

        Listeners are fired directly rather than through a data update, so
        the scheduled poll keeps its rhythm and the map and app data stay
        fresh while the mower is busy. The overlay remembers what a push
        set and when, so an in-flight poll cannot overwrite it.
        """
        data = dict(coordinator.data)
        now = time.monotonic()
        for siid, piid, value in triples:
            if siid == 2 and piid == 1:
                if type(value) is int:
                    data["activity"] = value
                    coordinator.live_overlay["activity"] = (now, value)
            elif siid == 3 and piid == 1:
                if type(value) is int and 0 <= value <= 100:
                    data["battery"] = value
                    coordinator.live_overlay["battery"] = (now, value)
            elif (
                siid == 1
                and piid == 1
                and isinstance(value, list)
                # The 20-byte heartbeat carries signals and battery health,
                # framed like the poll reads it: CE at both ends.
                and len(value) == 20
                and value[0] == value[-1] == 206
                and all(type(v) is int and 0 <= v <= 255 for v in value)
            ):
                for key, raw in zip(("wifi", "cellular"), value[17:19]):
                    if raw > 128:
                        data[key] = raw - 256
                        coordinator.live_overlay[key] = (now, raw - 256)
        coordinator.data = data
        coordinator.async_update_listeners()

    live = LiveChannel(client, entry.unique_id, on_properties)
    coordinator.live = entry.async_create_background_task(
        hass, live.run(), "mova live channel"
    )
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass, entry):
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


class MovaEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    @asynccontextmanager
    async def map_command(self, *, refresh=True):
        # Don't queue a start behind a switch: the target lawn could change.
        if self.coordinator.map_lock.locked():
            raise HomeAssistantError("Another map or mowing command is in progress")
        async with self.coordinator.map_lock:
            if refresh:
                await self.coordinator.async_refresh()
                if not self.coordinator.last_update_success:
                    raise HomeAssistantError("Could not verify the mower state")
            yield self.coordinator.data

    def __init__(self, entry, key):
        super().__init__(entry.runtime_data)
        self._attr_unique_id = f"{entry.unique_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id)},
            manufacturer="MOVA",
            model=NAME,
            name=NAME,
        )
