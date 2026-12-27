"""Sensor platform for ONVIF Profile G."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_HOST, CONF_NAME, DEFAULT_NAME, DOMAIN
from .coordinator import OnvifProfileGCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up ONVIF Profile G sensors from a config entry."""
    coordinator: OnvifProfileGCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([OnvifProfileGRecordingsSensor(coordinator, entry)])


class OnvifProfileGRecordingsSensor(
    CoordinatorEntity[OnvifProfileGCoordinator], SensorEntity
):
    """Sensor showing available ONVIF Profile G recordings."""

    _attr_has_entity_name = True
    _attr_name = "Recordings"
    _attr_icon = "mdi:cctv"

    def __init__(
        self, coordinator: OnvifProfileGCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_recordings"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": entry.data.get(CONF_NAME, DEFAULT_NAME),
            "manufacturer": "ONVIF Profile G",
            "configuration_url": f"http://{entry.data[CONF_HOST]}",
        }

    @property
    def native_value(self) -> int:
        """Return the number of discovered recording tokens."""
        if not self.coordinator.data:
            return 0
        return len(self.coordinator.data.recordings)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return recording summary and token metadata."""
        if not self.coordinator.data:
            return {}
        summary = self.coordinator.data.summary
        return {
            "data_from": summary.data_from,
            "data_until": summary.data_until,
            "summary_number_recordings": summary.number_recordings,
            "recording_tokens": [r.token for r in self.coordinator.data.recordings],
        }
