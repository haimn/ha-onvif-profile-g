"""Media Source platform for browsing ONVIF Profile G recordings."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re
from types import SimpleNamespace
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
from homeassistant.util import dt as dt_util

from .const import CONF_NAME, DEFAULT_NAME, DOMAIN
from .coordinator import OnvifProfileGCoordinator
from .onvif_client import OnvifError, RecordingInfo

_LOGGER = logging.getLogger(__name__)

MAX_TIMELINE_DAYS = 30
SLOT_DURATION_SECONDS = 3600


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


def _parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into an aware UTC datetime."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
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
      Root -> NVR -> Camera (with recordings) -> Date -> Actual recorded clips (via FindEvents)
    """

    name: str = "ONVIF Profile G"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Resolve a recorded clip identifier to a browser-playable HLS stream."""
        if not item.identifier:
            raise Unresolvable("Empty ONVIF Profile G media identifier")

        parts = item.identifier.split("/")
        if len(parts) < 2:
            raise Unresolvable(f"Invalid ONVIF Profile G media identifier: {item.identifier}")

        entry_id = parts[0]
        recording_token = parts[1]
        target_date = parts[2] if len(parts) >= 3 else None
        target_time = parts[3] if len(parts) >= 4 else None
        duration = int(parts[4]) if len(parts) >= 5 and parts[4].isdigit() else SLOT_DURATION_SECONDS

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

        uri = _apply_replay_timestamp(uri, target_date, target_time, duration)
        auth_uri = _inject_rtsp_credentials(
            uri, coordinator.client.username, coordinator.client.password
        )

        # Convert RTSP to HLS using Home Assistant's built-in stream component
        try:
            dyn_settings = None
            for mod_name in (
                "homeassistant.components.camera",
                "homeassistant.components.stream",
                "homeassistant.components.stream.const",
                "homeassistant.components.stream.core",
            ):
                try:
                    mod = __import__(mod_name, fromlist=["DynamicStreamSettings"])
                    cls = getattr(mod, "DynamicStreamSettings", None)
                    if cls is not None:
                        dyn_settings = cls()
                        break
                except ImportError:
                    continue

            if dyn_settings is None:
                dyn_settings = SimpleNamespace(preload_stream=False, orientation=1)

            stream = create_stream(
                self.hass,
                auth_uri,
                options={"rtsp_transport": "tcp"},
                dynamic_stream_settings=dyn_settings,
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
        """Browse NVRs -> Cameras (with recordings) -> Dates -> Actual Recorded Clips."""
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
            [
                r
                for r in (coordinator.data.recordings if coordinator.data else [])
                if r.earliest_recording and r.latest_recording
            ],
            key=_natural_sort_key,
        )

        # Level 1: NVR -> list only Camera folders that actually have recordings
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
        if not rec_obj:
            raise Unresolvable(f"No recordings found for {recording_token}")

        cam_title = _camera_display_name(rec_obj)

        # Level 2: Camera -> list Dates within the camera's actual earliest..latest range
        if len(parts) == 2:
            start_dt = _parse_iso_datetime(rec_obj.earliest_recording)
            end_dt = _parse_iso_datetime(rec_obj.latest_recording)
            if not start_dt or not end_dt:
                return BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/{recording_token}",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=MediaType.VIDEO,
                    title=cam_title,
                    can_play=False,
                    can_expand=True,
                    children=[],
                )

            end_local = dt_util.as_local(end_dt).date()
            start_local = dt_util.as_local(start_dt).date()
            earliest = max(start_local, end_local - timedelta(days=MAX_TIMELINE_DAYS - 1))

            days: list[BrowseMediaSource] = []
            cur = end_local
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

        # Level 3: Camera -> Date -> query ONVIF FindEvents for actual recorded clips on that local date
        day_str = parts[2]
        local_tz = dt_util.get_default_time_zone()
        day_date = datetime.fromisoformat(day_str).date()
        day_start_local = datetime(
            day_date.year, day_date.month, day_date.day, 0, 0, 0, tzinfo=local_tz
        )
        day_end_local = day_start_local + timedelta(days=1)

        try:
            segments = await coordinator.client.find_recording_segments(
                recording_token,
                day_start_local.astimezone(timezone.utc),
                day_end_local.astimezone(timezone.utc),
            )
        except OnvifError as err:
            _LOGGER.warning("FindEvents failed for %s on %s: %s", recording_token, day_str, err)
            segments = []

        # Display newest clips first, using NVR's local time (which RTSP replay expects)
        children: list[BrowseMediaSource] = []
        for seg in reversed(segments):
            s_local = dt_util.as_local(seg.start_utc)
            e_local = dt_util.as_local(seg.end_utc)
            d_str = s_local.strftime("%Y-%m-%d")
            t_str = s_local.strftime("%H:%M:%S")
            end_t_str = e_local.strftime("%H:%M:%S")
            dur = seg.duration_seconds
            children.append(
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/{recording_token}/{d_str}/{t_str}/{dur}",
                    media_class=MediaClass.VIDEO,
                    media_content_type="application/x-mpegURL",
                    title=f"{t_str} – {end_t_str} ({dur}s)",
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
            children=children,
        )
