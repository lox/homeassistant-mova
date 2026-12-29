"""Buttons that mow one saved map zone."""

from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError

from . import MovaEntity
from .cloud import ZONE_TASK, CloudError, Rejected


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    added = set()

    def add_zones():
        # The map read can fail while the mower still reports, so zones join
        # whenever the saved map first reads, or grows one.
        for zone_id in coordinator.data.get("zone_ids") or []:
            if zone_id not in added:
                added.add(zone_id)
                async_add_entities([Zone(entry, zone_id)])

    entry.async_on_unload(coordinator.async_add_listener(add_zones))
    add_zones()


class Zone(MovaEntity, ButtonEntity):
    _attr_icon = "mdi:grass"

    def __init__(self, entry, zone_id):
        super().__init__(entry, f"zone_{zone_id}")
        self.zone_id = zone_id
        self._attr_name = f"Mow zone {zone_id}"

    @property
    def available(self):
        return super().available and self.zone_id in (
            self.coordinator.data.get("zone_ids") or []
        )

    async def async_press(self):
        if not self.available:
            raise HomeAssistantError("This zone is not on the current map")
        try:
            await self.coordinator.client.task(
                self.coordinator.did, ZONE_TASK, {"region": [self.zone_id]}
            )
        except (Rejected, CloudError) as exc:
            raise HomeAssistantError("MOVA did not acknowledge the command") from exc
        await self.coordinator.async_request_refresh()
