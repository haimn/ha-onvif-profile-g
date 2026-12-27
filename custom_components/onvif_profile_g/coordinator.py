"""DataUpdateCoordinator for ONVIF Profile G."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DEFAULT_SCAN_INTERVAL, DOMAIN
from .onvif_client import (
    OnvifAuthError,
    OnvifError,
    OnvifProfileGClient,
    RecordingInfo,
    RecordingSummary,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class OnvifProfileGData:
    """Data fetched by the ONVIF Profile G coordinator."""

    summary: RecordingSummary
    recordings: list[RecordingInfo]


class OnvifProfileGCoordinator(DataUpdateCoordinator[OnvifProfileGData]):
    """Coordinator that polls ONVIF Profile G recording summary and tokens."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: OnvifProfileGClient,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.client = client
        self.config_entry = entry

    async def _async_update_data(self) -> OnvifProfileGData:
        try:
            summary = await self.client.get_recording_summary()
            raw_recordings = await self.client.get_recordings()
            enriched: list[RecordingInfo] = []
            for rec in raw_recordings:
                try:
                    info = await self.client.get_recording_information(rec.token)
                    if info.earliest_recording and info.latest_recording:
                        enriched.append(info)
                except OnvifError:
                    if rec.earliest_recording and rec.latest_recording:
                        enriched.append(rec)
            return OnvifProfileGData(summary=summary, recordings=enriched)
        except OnvifAuthError as err:
            # Raise ConfigEntryAuthFailed so HA pauses polling instead of retrying and locking the NVR
            raise ConfigEntryAuthFailed(str(err)) from err
        except OnvifError as err:
            raise UpdateFailed(str(err)) from err
