"""Buttons that mow one saved map zone."""

from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError

from . import MovaEntity
from .cloud import ZONE_TASK, CloudError, Rejected


async def async_setup_entry(hass, entry, async_add_entities):
    zones = entry.runtime_data.data.get("zone_ids") or []
    async_add_entities(Zone(entry, zone_id) for zone_id in zones)


class Zone(MovaEntity, ButtonEntity):
    _attr_icon = "mdi:grass"

    def __init__(self, entry, zone_id):
        super().__init__(entry, f"zone_{zone_id}")
        self.zone_id = zone_id
        self._attr_name = f"Mow zone {zone_id}"

    async def async_press(self):
        try:
            await self.coordinator.client.task(
                self.coordinator.did, ZONE_TASK, {"region": [self.zone_id]}
            )
        except (Rejected, CloudError) as exc:
            raise HomeAssistantError("MOVA did not acknowledge the command") from exc
        await self.coordinator.async_request_refresh()
