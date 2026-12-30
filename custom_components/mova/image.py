"""Expose the last rendered PNG through Home Assistant's image proxy."""

from homeassistant.components.image import ImageEntity
from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from . import MovaEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(MowingMap(hass, entry, slot) for slot in (None, 0, 1))


class MowingMap(MovaEntity, ImageEntity):
    _attr_name = "Mowing map"
    _attr_content_type = "image/png"

    def __init__(self, hass, entry, slot):
        key = "map" if slot is None else f"map_{slot + 1}"
        MovaEntity.__init__(self, entry, key)
        ImageEntity.__init__(self, hass)
        self.slot = slot
        if slot is not None:
            self._attr_name = f"Map {slot + 1}"
        self._png = self._lawn.get("png")
        self._attr_image_last_updated = dt_util.utcnow() if self._png else None

    @property
    def _lawn(self):
        data = self.coordinator.data
        return data if self.slot is None else data.get("maps", {}).get(self.slot, {})

    @property
    def extra_state_attributes(self):
        return {
            k: self._lawn[k]
            for k in ("mapped", "zones", "exclusions", "paths", "zone_ids")
            if k in self._lawn
        }

    @property
    def available(self):
        return super().available and self._png is not None

    @callback
    def _handle_coordinator_update(self):
        png = self._lawn.get("png") if self.coordinator.last_update_success else None
        if png != self._png:
            self._png = png
            self._attr_image_last_updated = dt_util.utcnow() if png else None
        super()._handle_coordinator_update()

    async def async_image(self):
        return self._png
