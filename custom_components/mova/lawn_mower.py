"""Mower activity without remote controls."""

from homeassistant.components.lawn_mower import LawnMowerActivity, LawnMowerEntity

from . import MovaEntity

ACTIVITIES = {
    1: LawnMowerActivity.MOWING,
    2: LawnMowerActivity.IDLE,
    3: LawnMowerActivity.PAUSED,
    4: LawnMowerActivity.ERROR,
    5: LawnMowerActivity.RETURNING,
    6: LawnMowerActivity.DOCKED,
    13: LawnMowerActivity.DOCKED,
}


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([Mower(entry, "mower")])


class Mower(MovaEntity, LawnMowerEntity):
    _attr_name = None

    @property
    def activity(self):
        return ACTIVITIES.get(self.coordinator.data["activity"])
