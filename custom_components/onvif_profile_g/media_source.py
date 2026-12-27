"""Media Source platform for browsing ONVIF Profile G recordings."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import logging
import re
from urllib.parse import quote, urlsplit, urlunsplit

from homeassistant.components.media_player import MediaClass, MediaType
from homeassistant.components.media_source.error import Unresolvable
from homeassistant.components.media_source.models import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
)
from homeassistant.components.stream import create_stream
from homeassistant.core import HomeAssistant

from .const import CONF_NAME, DEFAULT_NAME, DOMAIN
from .coordinator import OnvifProfileGCoordinator
from .onvif_client import OnvifError, RecordingInfo

_LOGGER = logging.getLogger(__name__)

MAX_TIMELINE_DAYS = 30
SLOT_DURATION_SECONDS = 3600  # 1-hour timeline segments


async def async_get_media_source(hass: HomeAssistant) -> OnvifProfileGMediaSource:
    """Set up ONVIF Profile G media source."""
    return OnvifProfileGMediaSource(hass)


def _natural_sort_key(rec: RecordingInfo) -> tuple[int, str]:
    """Sort recording tokens naturally (e.g. Record_1_0 .. Record_2_0 .. Record_10_0)."""
    match = re.search(r"(\d+)", rec.token)
    return (int(match.group(1)) if match else 999999, rec.token)


def _camera_display_name(rec: RecordingInfo) -> str:
    """Return a friendly camera folder name for a RecordingToken."""
    if rec.name and rec.name != rec.token:
        return rec.name
    match = re.match(r"^Record_(\d+)_\d+$", rec.token)
    if match:
        return f"Camera {match.group(1)}"
    return rec.token


def _parse_iso_date(value: str | None) -> date | None:
    """Parse an ISO-8601 timestamp string into a UTC date."""
    if not value:
        return None
    try:
        cleaned = value.replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned).date()
    except ValueError:
        return None


def _apply_replay_timestamp(
    uri: str,
    target_date: str | None,
    target_time: str | None,
    duration_seconds: int = SLOT_DURATION_SECONDS,
) -> str:
    """Substitute date/time/timelen query parameters in NVR RTSP replay URIs (e.g. TVT/Provision-ISR)."""
    if not target_date or not target_time:
        return uri
    updated = re.sub(r"date=[^&]+", f"date={target_date}", uri)
    updated = re.sub(r"time=[^&]+", f"time={target_time}", updated)
    updated = re.sub(r"timelen=[^&]+", f"timelen={duration_seconds}", updated)
    return updated


def _inject_rtsp_credentials(uri: str, username: str, password: str) -> str:
    """Safely inject URL-encoded credentials into an RTSP URI if not already present."""
    parts = urlsplit(uri)
    if parts.username or not username:
        return uri
    netloc = f"{quote(username, safe='')}:{quote(password, safe='')}@{parts.netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


class OnvifProfileGMediaSource(MediaSource):
    """Provide ONVIF Profile G NVR recordings as a Home Assistant Media Source.

    Folder hierarchy:
      Root -> NVR Device -> Camera (RecordingToken) -> Date (YYYY-MM-DD) -> Hourly Timeline Slot
    """

    name: str = "ONVIF Profile G"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Resolve a timeline slot identifier to a browser-playable HLS stream."""
        if not item.identifier:
            raise Unresolvable("Empty ONVIF Profile G media identifier")

        parts = item.identifier.split("/")
        if len(parts) < 2:
            raise Unresolvable(f"Invalid ONVIF Profile G media identifier: {item.identifier}")

        entry_id = parts[0]
        recording_token = parts[1]
        target_date = parts[2] if len(parts) >= 3 else None
        target_time = parts[3] if len(parts) >= 4 else None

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

        uri = _apply_replay_timestamp(uri, target_date, target_time)
        auth_uri = _inject_rtsp_credentials(
            uri, coordinator.client.username, coordinator.client.password
        )

        # Convert RTSP to HLS using Home Assistant's built-in stream component so browsers can play it
        try:
            stream = create_stream(
                self.hass,
                auth_uri,
                options={"rtsp_transport": "tcp"},
                stream_label=f"ONVIF Replay {recording_token}",
            )
            stream.add_provider("hls")
            await stream.start()
            hls_url = stream.endpoint_url("hls")
            return PlayMedia(hls_url, "application/x-mpegURL")
        except Exception as err:
            _LOGGER.error("Failed to start HLS stream for %s: %s", recording_token, err)
            raise Unresolvable(f"Failed to start playback stream: {err}") from err

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """Browse configured NVRs -> Cameras -> Dates -> Hourly Timeline."""
        coordinators: dict[str, OnvifProfileGCoordinator] = self.hass.data.get(
            DOMAIN, {}
        )

        # Level 0: Root -> list configured NVRs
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

        parts = item.identifier.split("/")
        entry_id = parts[0]
        coordinator = coordinators.get(entry_id)
        if not coordinator:
            raise Unresolvable(f"Unknown ONVIF Profile G device: {entry_id}")

        device_name = coordinator.config_entry.data.get(CONF_NAME, DEFAULT_NAME)
        recordings = sorted(
            coordinator.data.recordings if coordinator.data else [],
            key=_natural_sort_key,
        )

        # Level 1: NVR -> list Camera folders (one per RecordingToken)
        if len(parts) == 1:
            children = [
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/{rec.token}",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=MediaType.VIDEO,
                    title=_camera_display_name(rec),
                    can_play=False,
                    can_expand=True,
                )
                for rec in recordings
            ]
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=entry_id,
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.VIDEO,
                title=device_name,
                can_play=False,
                can_expand=True,
                children=children,
            )

        recording_token = parts[1]
        rec_obj = next((r for r in recordings if r.token == recording_token), None)
        cam_title = _camera_display_name(rec_obj) if rec_obj else recording_token

        # Level 2: Camera -> list Dates (most recent first, bounded by GetRecordingSummary)
        if len(parts) == 2:
            summary = coordinator.data.summary if coordinator.data else None
            end_date = _parse_iso_date(summary.data_until if summary else None) or datetime.now(
                timezone.utc
            ).date()
            start_date = _parse_iso_date(summary.data_from if summary else None) or (
                end_date - timedelta(days=MAX_TIMELINE_DAYS - 1)
            )
            earliest = max(start_date, end_date - timedelta(days=MAX_TIMELINE_DAYS - 1))

            days: list[BrowseMediaSource] = []
            cur = end_date
            while cur >= earliest:
                day_str = cur.isoformat()
                days.append(
                    BrowseMediaSource(
                        domain=DOMAIN,
                        identifier=f"{entry_id}/{recording_token}/{day_str}",
                        media_class=MediaClass.DIRECTORY,
                        media_content_type=MediaType.VIDEO,
                        title=day_str,
                        can_play=False,
                        can_expand=True,
                    )
                )
                cur -= timedelta(days=1)

            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry_id}/{recording_token}",
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.VIDEO,
                title=cam_title,
                can_play=False,
                can_expand=True,
                children=days,
            )

        # Level 3: Camera -> Date -> list Hourly Timeline slots
        day_str = parts[2]
        now_local = datetime.now()
        is_today = day_str == now_local.date().isoformat()
        max_hour = now_local.hour if is_today else 23

        slots: list[BrowseMediaSource] = []
        for hour in range(max_hour, -1, -1):
            start_t = f"{hour:02d}:00:00"
            end_h = hour + 1
            slots.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/{recording_token}/{day_str}/{start_t}",
                    media_class=MediaClass.VIDEO,
                    media_content_type="application/x-mpegURL",
                    title=f"{day_str}  {hour:02d}:00 – {end_h:02d}:00",
                    can_play=True,
                    can_expand=False,
                )
            )

        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=f"{entry_id}/{recording_token}/{day_str}",
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.VIDEO,
            title=f"{cam_title} — {day_str}",
            can_play=False,
            can_expand=True,
            children=slots,
        )
