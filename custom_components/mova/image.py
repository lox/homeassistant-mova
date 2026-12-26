"""Expose the last rendered PNG through Home Assistant's image proxy."""

from homeassistant.components.image import ImageEntity
from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from . import MovaEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([MowingMap(hass, entry)])


class MowingMap(MovaEntity, ImageEntity):
    _attr_name = "Mowing map"
    _attr_content_type = "image/png"

    def __init__(self, hass, entry):
        MovaEntity.__init__(self, entry, "map")
        ImageEntity.__init__(self, hass)
        self._png = self.coordinator.data.get("png")
        self._attr_image_last_updated = dt_util.utcnow() if self._png else None

    @property
    def available(self):
        return super().available and self._png is not None

    @callback
    def _handle_coordinator_update(self):
        png = (
            self.coordinator.data.get("png")
            if self.coordinator.last_update_success
            else None
        )
        if png != self._png:
            self._png = png
            self._attr_image_last_updated = dt_util.utcnow() if png else None
        super()._handle_coordinator_update()

    async def async_image(self):
        return self._png
