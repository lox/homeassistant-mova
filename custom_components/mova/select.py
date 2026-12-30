"""Select the mower's active lawn without starting a mowing task."""

from typing import ClassVar

from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import HomeAssistantError

from . import MovaEntity
from .cloud import SWITCH_MAP, CloudError


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([MowingMap(entry, "map_selector")])


class MowingMap(MovaEntity, SelectEntity):
    _attr_name = "Mowing map"
    _attr_options: ClassVar[list[str]] = ["Map 1", "Map 2"]
    _attr_icon = "mdi:map"

    @property
    def current_option(self):
        active = self.coordinator.data.get("active_map")
        return f"Map {active}" if active else None

    @property
    def available(self):
        data = self.coordinator.data
        return (
            super().available
            and len(data.get("maps", {})) == 2
            and "png" in data
            and self.current_option is not None
            and data.get("activity") in (6, 13)
        )

    async def async_select_option(self, option):
        async with self.map_command():
            coordinator = self.coordinator
            if not self.available or option not in self.options:
                raise HomeAssistantError(
                    "Map selection requires two confirmed maps and a docked mower"
                )
            if option == self.current_option:
                return
            try:
                await coordinator.client.task(
                    coordinator.did, SWITCH_MAP, {"idx": self.options.index(option)}
                )
            except CloudError as exc:
                raise HomeAssistantError(
                    "MOVA did not acknowledge the map switch"
                ) from exc
            await coordinator.async_refresh()
            if not coordinator.last_update_success or self.current_option != option:
                raise HomeAssistantError("MOVA did not confirm the selected map")
