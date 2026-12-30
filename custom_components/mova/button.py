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
        for slot, lawn in coordinator.data.get("maps", {}).items():
            for zone_id in lawn["zone_ids"]:
                if (slot, zone_id) not in added:
                    added.add((slot, zone_id))
                    async_add_entities([Zone(entry, slot, zone_id)])

    entry.async_on_unload(coordinator.async_add_listener(add_zones))
    add_zones()


class Zone(MovaEntity, ButtonEntity):
    _attr_icon = "mdi:grass"

    def __init__(self, entry, slot, zone_id):
        # Keep existing automations bound to the first lawn, even when IDs overlap.
        prefix = "" if slot == 0 else f"map_{slot + 1}_"
        super().__init__(entry, f"{prefix}zone_{zone_id}")
        self.slot = slot
        self.zone_id = zone_id
        self._attr_name = (
            f"Mow zone {zone_id}" if slot == 0 else f"Map {slot + 1} mow zone {zone_id}"
        )

    @property
    def available(self):
        data = self.coordinator.data
        return (
            super().available
            and data.get("active_map") == self.slot + 1
            and self.zone_id in data.get("zone_ids", [])
        )

    async def async_press(self):
        async with self.map_command():
            if not self.available:
                raise HomeAssistantError("This zone is not on the current map")
            try:
                await self.coordinator.client.task(
                    self.coordinator.did, ZONE_TASK, {"region": [self.zone_id]}
                )
            except (Rejected, CloudError) as exc:
                raise HomeAssistantError(
                    "MOVA did not acknowledge the command"
                ) from exc
            await self.coordinator.async_request_refresh()
