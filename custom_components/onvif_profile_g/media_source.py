"""Media Source platform for browsing ONVIF Profile G recordings."""

from __future__ import annotations

from urllib.parse import quote, urlsplit, urlunsplit

from homeassistant.components.media_player import MediaClass, MediaType
from homeassistant.components.media_source.error import Unresolvable
from homeassistant.components.media_source.models import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
)
from homeassistant.core import HomeAssistant

from .const import CONF_NAME, DEFAULT_NAME, DOMAIN
from .coordinator import OnvifProfileGCoordinator
from .onvif_client import OnvifError


async def async_get_media_source(hass: HomeAssistant) -> OnvifProfileGMediaSource:
    """Set up ONVIF Profile G media source."""
    return OnvifProfileGMediaSource(hass)


def _inject_rtsp_credentials(uri: str, username: str, password: str) -> str:
    """Safely inject URL-encoded credentials into an RTSP URI if not already present."""
    parts = urlsplit(uri)
    if parts.username or not username:
        return uri
    netloc = f"{quote(username, safe='')}:{quote(password, safe='')}@{parts.netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


class OnvifProfileGMediaSource(MediaSource):
    """Provide ONVIF Profile G NVR recordings as a Home Assistant Media Source."""

    name: str = "ONVIF Profile G"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Resolve a recording token identifier to its RTSP Replay URI."""
        if not item.identifier or "/" not in item.identifier:
            raise Unresolvable("Invalid ONVIF Profile G media identifier")

        entry_id, recording_token = item.identifier.split("/", 1)
        coordinators: dict[str, OnvifProfileGCoordinator] = self.hass.data.get(
            DOMAIN, {}
        )
        coordinator = coordinators.get(entry_id)
        if not coordinator:
            raise Unresolvable(f"Unknown ONVIF Profile G device: {entry_id}")

        try:
            uri = await coordinator.client.get_replay_uri(recording_token)
        except OnvifError as err:
            raise Unresolvable(f"Failed to get replay URI: {err}") from err

        auth_uri = _inject_rtsp_credentials(
            uri, coordinator.client.username, coordinator.client.password
        )
        return PlayMedia(auth_uri, "video/mp4")

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Browse configured NVRs and their ONVIF Profile G recordings."""
        coordinators: dict[str, OnvifProfileGCoordinator] = self.hass.data.get(
            DOMAIN, {}
        )

        # Root level: list configured NVRs
        if not item.identifier:
            children = [
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=entry_id,
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=MediaType.VIDEO,
                    title=coord.config_entry.data.get(CONF_NAME, DEFAULT_NAME),
                    can_play=False,
                    can_expand=True,
                )
                for entry_id, coord in coordinators.items()
            ]
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier="",
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.VIDEO,
                title="ONVIF Profile G",
                can_play=False,
                can_expand=True,
                children=children,
            )

        # Device level: list RecordingTokens for the selected NVR
        entry_id = item.identifier
        coordinator = coordinators.get(entry_id)
        if not coordinator:
            raise Unresolvable(f"Unknown ONVIF Profile G device: {entry_id}")

        recordings = coordinator.data.recordings if coordinator.data else []
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry_id}/{rec.token}",
                media_class=MediaClass.VIDEO,
                media_content_type=MediaType.VIDEO,
                title=rec.name or rec.token,
                can_play=True,
                can_expand=False,
            )
            for rec in recordings
        ]

        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=entry_id,
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.VIDEO,
            title=coordinator.config_entry.data.get(CONF_NAME, DEFAULT_NAME),
            can_play=False,
            can_expand=True,
            children=children,
        )
