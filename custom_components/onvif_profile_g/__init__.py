"""The ONVIF Profile G integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME, DEFAULT_PORT, DOMAIN
from .coordinator import OnvifProfileGCoordinator
from .http_view import OnvifReplayStreamView
from .onvif_client import OnvifError, OnvifProfileGClient

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]

SERVICE_GET_REPLAY_URI = "get_replay_uri"
SERVICE_FIND_RECORDINGS = "find_recordings"

SCHEMA_GET_REPLAY_URI = vol.Schema(
    {
        vol.Optional("entry_id"): str,
        vol.Required("recording_token"): str,
        vol.Optional("stream_type", default="RTP-Unicast"): str,
        vol.Optional("protocol", default="RTSP"): str,
    }
)

SCHEMA_FIND_RECORDINGS = vol.Schema(
    {
        vol.Optional("entry_id"): str,
        vol.Optional("max_matches", default=50): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=500)
        ),
    }
)


def _get_coordinator(hass: HomeAssistant, entry_id: str | None) -> OnvifProfileGCoordinator:
    """Resolve coordinator by entry_id or return the only configured one."""
    coordinators: dict[str, OnvifProfileGCoordinator] = hass.data.get(DOMAIN, {})
    if not coordinators:
        raise HomeAssistantError("No ONVIF Profile G devices configured")
    if entry_id:
        if entry_id not in coordinators:
            raise HomeAssistantError(f"Unknown entry_id: {entry_id}")
        return coordinators[entry_id]
    return next(iter(coordinators.values()))


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ONVIF Profile G from a config entry."""
    session = async_get_clientsession(hass)
    client = OnvifProfileGClient(
        host=entry.data[CONF_HOST],
        port=entry.data.get(CONF_PORT, DEFAULT_PORT),
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
        session=session,
    )

    coordinator = OnvifProfileGCoordinator(hass, client, entry)
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_register_services(hass)
    if not hass.data.get(f"{DOMAIN}_view_registered"):
        hass.http.register_view(OnvifReplayStreamView(hass))
        hass.data[f"{DOMAIN}_view_registered"] = True
    return True


def _async_register_services(hass: HomeAssistant) -> None:
    """Register integration services once."""
    if hass.services.has_service(DOMAIN, SERVICE_GET_REPLAY_URI):
        return

    async def handle_get_replay_uri(call: ServiceCall) -> ServiceResponse:
        coordinator = _get_coordinator(hass, call.data.get("entry_id"))
        try:
            uri = await coordinator.client.get_replay_uri(
                recording_token=call.data["recording_token"],
                stream_type=call.data["stream_type"],
                protocol=call.data["protocol"],
            )
        except OnvifError as err:
            raise HomeAssistantError(str(err)) from err
        return {"uri": uri, "recording_token": call.data["recording_token"]}

    async def handle_find_recordings(call: ServiceCall) -> ServiceResponse:
        coordinator = _get_coordinator(hass, call.data.get("entry_id"))
        try:
            recordings = await coordinator.client.find_recordings(
                max_matches=call.data["max_matches"]
            )
        except OnvifError as err:
            raise HomeAssistantError(str(err)) from err
        return {
            "recordings": [
                {
                    "token": rec.token,
                    "name": rec.name,
                    "source_id": rec.source_id,
                    "earliest_recording": rec.earliest_recording,
                    "latest_recording": rec.latest_recording,
                    "tracks": [
                        {
                            "token": t.token,
                            "type": t.track_type,
                            "description": t.description,
                            "data_from": t.data_from,
                            "data_to": t.data_to,
                        }
                        for t in rec.tracks
                    ],
                }
                for rec in recordings
            ]
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_REPLAY_URI,
        handle_get_replay_uri,
        schema=SCHEMA_GET_REPLAY_URI,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_FIND_RECORDINGS,
        handle_find_recordings,
        schema=SCHEMA_FIND_RECORDINGS,
        supports_response=SupportsResponse.ONLY,
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, SERVICE_GET_REPLAY_URI)
            hass.services.async_remove(DOMAIN, SERVICE_FIND_RECORDINGS)
    return unload_ok
