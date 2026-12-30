"""LiDAX measurements and counters."""

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    UnitOfArea,
    UnitOfTime,
)
from homeassistant.const import SIGNAL_STRENGTH_DECIBELS_MILLIWATT as DBM

from . import MovaEntity

SENSORS = {
    "active_map": ("Active map", None, None),
    "battery": ("Battery", PERCENTAGE, SensorDeviceClass.BATTERY),
    "wifi": ("Wi-Fi signal", DBM, SensorDeviceClass.SIGNAL_STRENGTH),
    "cellular": ("Cellular signal", DBM, SensorDeviceClass.SIGNAL_STRENGTH),
    "time": ("Mowing time", UnitOfTime.MINUTES, SensorDeviceClass.DURATION),
    "area": ("Area mown", UnitOfArea.SQUARE_METERS, SensorDeviceClass.AREA),
    "count": ("Mowing sessions", None, None),
    "blade": ("Blade usage", UnitOfTime.MINUTES, SensorDeviceClass.DURATION),
    "brush": ("Brush usage", UnitOfTime.MINUTES, SensorDeviceClass.DURATION),
    "maintenance": (
        "Time since maintenance",
        UnitOfTime.MINUTES,
        SensorDeviceClass.DURATION,
    ),
    "delay": ("Rain delay", UnitOfTime.HOURS, SensorDeviceClass.DURATION),
    "mapped": ("Mapped area", UnitOfArea.SQUARE_METERS, SensorDeviceClass.AREA),
    "zones": ("Mowing zones", None, None),
    "exclusions": ("No-go areas", None, None),
    "paths": ("Connecting paths", None, None),
}


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(Reading(entry, key) for key in SENSORS)


class Reading(MovaEntity, SensorEntity):
    def __init__(self, entry, key):
        super().__init__(entry, key)
        self.key = key
        (
            self._attr_name,
            self._attr_native_unit_of_measurement,
            self._attr_device_class,
        ) = SENSORS[key]
        if key in ("battery", "wifi", "cellular"):
            self._attr_state_class = SensorStateClass.MEASUREMENT
        elif key in ("time", "area", "count", "blade", "brush", "maintenance"):
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING

    @property
    def native_value(self):
        return self.coordinator.data.get(self.key)
