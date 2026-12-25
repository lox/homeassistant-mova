"""Whether the mower's rain protection setting is enabled."""

from homeassistant.components.binary_sensor import BinarySensorEntity

from . import MovaEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([RainProtection(entry, "rain")])


class RainProtection(MovaEntity, BinarySensorEntity):
    _attr_name = "Rain protection"
    _attr_icon = "mdi:weather-rainy"

    @property
    def is_on(self):
        return self.coordinator.data.get("rain")
