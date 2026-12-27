"""Media Source platform for browsing ONVIF Profile G recordings."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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

SLOT_DURATION_SECONDS = 3600  # 1-hour segments within actual recorded intervals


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
    """Parse an ISO-8601 timestamp string into an aware datetime."""
    if not value:
        return None
    try:
        cleaned = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _recording_intervals(rec: RecordingInfo) -> list[tuple[datetime, datetime]]:
    """Extract actual recorded (start, end) intervals reported by the NVR for a camera."""
    intervals: list[tuple[datetime, datetime]] = []

    # Prefer Video track intervals if present
    for track in rec.tracks:
        if track.track_type.lower() == "video" and track.data_from and track.data_to:
            start = _parse_iso_datetime(track.data_from)
            end = _parse_iso_datetime(track.data_to)
            if start and end and end >= start:
                intervals.append((start, end))

    # Fall back to RecordingInformation earliest/latest if no video track intervals
    if not intervals and rec.earliest_recording and rec.latest_recording:
        start = _parse_iso_datetime(rec.earliest_recording)
        end = _parse_iso_datetime(rec.latest_recording)
        if start and end and end >= start:
            intervals.append((start, end))

    return intervals


def _recorded_dates(intervals: list[tuple[datetime, datetime]]) -> list[str]:
    """Return sorted (newest first) YYYY-MM-DD dates that have actual recordings."""
    dates: set[str] = set()
    for start, end in intervals:
        cur = start.date()
        end_d = end.date()
        while cur <= end_d:
            dates.add(cur.isoformat())
            cur += timedelta(days=1)
    return sorted(dates, reverse=True)


def _recorded_slots_for_date(
    intervals: list[tuple[datetime, datetime]], day_str: str
) -> list[tuple[str, int, str]]:
    """Return (start_time_HH:MM:SS, duration_sec, label) only for times within recorded intervals."""
    target_date = datetime.fromisoformat(day_str).date()
    day_start = datetime(
        target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=timezone.utc
    )
    day_end = day_start + timedelta(days=1)

    slots: list[tuple[str, int, str]] = []
    for start, end in intervals:
        seg_start = max(start, day_start)
        seg_end = min(end, day_end)
        if seg_end < seg_start:
            continue

        # If the NVR reports a single-point or short segment (< 1h), expose it directly
        if (seg_end - seg_start).total_seconds() <= SLOT_DURATION_SECONDS:
            dur = max(1, int((seg_end - seg_start).total_seconds()))
            t_str = seg_start.strftime("%H:%M:%S")
            end_str = seg_end.strftime("%H:%M:%S")
            slots.append((t_str, dur, f"{day_str}  {t_str} – {end_str}"))
            continue

        # Otherwise slice only the actual recorded interval into 1-hour chunks
        cur = seg_start.replace(minute=0, second=0, microsecond=0)
        while cur < seg_end:
            chunk_start = max(cur, seg_start)
            chunk_end = min(cur + timedelta(seconds=SLOT_DURATION_SECONDS), seg_end)
            dur = max(1, int((chunk_end - chunk_start).total_seconds()))
            t_str = chunk_start.strftime("%H:%M:%S")
            end_str = chunk_end.strftime("%H:%M:%S")
            slots.append((t_str, dur, f"{day_str}  {t_str} – {end_str}"))
            cur += timedelta(seconds=SLOT_DURATION_SECONDS)

    # Newest first, deduplicated
    seen: set[str] = set()
    unique: list[tuple[str, int, str]] = []
    for item in reversed(slots):
        if item[0] not in seen:
            seen.add(item[0])
            unique.append(item)
    return unique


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

    Only displays cameras, dates, and time segments that actually have recordings
    reported by the NVR.
    """

    name: str = "ONVIF Profile G"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Resolve a recorded slot identifier to a browser-playable HLS stream."""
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
                from types import SimpleNamespace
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
        """Browse configured NVRs -> Cameras (with recordings) -> Dates -> Recorded Segments."""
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
        all_recordings = sorted(
            coordinator.data.recordings if coordinator.data else [],
            key=_natural_sort_key,
        )
        # Filter out cameras that have no actual recorded intervals
        recordings_with_data = [r for r in all_recordings if _recording_intervals(r)]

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
                for rec in recordings_with_data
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
        rec_obj = next((r for r in recordings_with_data if r.token == recording_token), None)
        if not rec_obj:
            raise Unresolvable(f"No recordings found for {recording_token}")

        cam_title = _camera_display_name(rec_obj)
        intervals = _recording_intervals(rec_obj)

        # Level 2: Camera -> list only Dates that have actual recordings
        if len(parts) == 2:
            dates = _recorded_dates(intervals)
            children = [
                BrowseMediaSource(
                    domain=DOMAIN,
                    identifier=f"{entry_id}/{recording_token}/{day_str}",
                    media_class=MediaClass.DIRECTORY,
                    media_content_type=MediaType.VIDEO,
                    title=day_str,
                    can_play=False,
                    can_expand=True,
                )
                for day_str in dates
            ]
            return BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry_id}/{recording_token}",
                media_class=MediaClass.DIRECTORY,
                media_content_type=MediaType.VIDEO,
                title=cam_title,
                can_play=False,
                can_expand=True,
                children=children,
            )

        # Level 3: Camera -> Date -> list only actual recorded segments for that date
        day_str = parts[2]
        slots = _recorded_slots_for_date(intervals, day_str)
        children = [
            BrowseMediaSource(
                domain=DOMAIN,
                identifier=f"{entry_id}/{recording_token}/{day_str}/{start_t}/{dur}",
                media_class=MediaClass.VIDEO,
                media_content_type="application/x-mpegURL",
                title=label,
                can_play=True,
                can_expand=False,
            )
            for start_t, dur, label in slots
        ]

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
