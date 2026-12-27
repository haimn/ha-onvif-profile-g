"""HTTP view to stream ONVIF Profile G RTSP replay clips as browser-playable H.264 MP4."""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import quote, urlsplit, urlunsplit

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import OnvifProfileGCoordinator
from .onvif_client import OnvifError

_LOGGER = logging.getLogger(__name__)

MAX_CLIP_SECONDS = 600


def _apply_replay_timestamp(
    uri: str, target_date: str, target_time: str, duration_seconds: int
) -> str:
    """Substitute date/time/timelen query parameters in NVR RTSP replay URIs."""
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


class OnvifReplayStreamView(HomeAssistantView):
    """Stream an ONVIF Profile G RTSP replay clip as fragmented H.264 MP4."""

    url = "/api/onvif_profile_g/play/{entry_id}/{recording_token}/{target_date}/{target_time}/{duration}.mp4"
    name = "api:onvif_profile_g:play"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._replay_uri_cache: dict[tuple[str, str], str] = {}

    async def get(
        self,
        request: web.Request,
        entry_id: str,
        recording_token: str,
        target_date: str,
        target_time: str,
        duration: str,
    ) -> web.StreamResponse:
        """Transcode RTSP replay clip to fragmented H.264 MP4 on the fly."""
        coordinators: dict[str, OnvifProfileGCoordinator] = self.hass.data.get(
            DOMAIN, {}
        )
        coordinator = coordinators.get(entry_id)
        if not coordinator:
            return web.Response(status=404, text="Unknown ONVIF Profile G device")

        try:
            dur_sec = max(1, min(int(duration), MAX_CLIP_SECONDS))
        except ValueError:
            dur_sec = 60

        cache_key = (entry_id, recording_token)
        uri = self._replay_uri_cache.get(cache_key)
        if not uri:
            try:
                uri = await coordinator.client.get_replay_uri(recording_token)
                self._replay_uri_cache[cache_key] = uri
            except OnvifError as err:
                _LOGGER.error(
                    "Failed to get replay URI for %s: %s", recording_token, err
                )
                return web.Response(status=502, text=f"ONVIF error: {err}")

        uri = _apply_replay_timestamp(uri, target_date, target_time, dur_sec)
        auth_uri = _inject_rtsp_credentials(
            uri, coordinator.client.username, coordinator.client.password
        )

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-fflags",
            "+genpts+nobuffer+discardcorrupt",
            "-flags",
            "low_delay",
            "-analyzeduration",
            "500000",
            "-probesize",
            "500000",
            "-rtsp_transport",
            "tcp",
            "-i",
            auth_uri,
            "-t",
            str(dur_sec),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-crf",
            "28",
            "-g",
            "30",
            "-pix_fmt",
            "yuv420p",
            "-an",
            "-movflags",
            "frag_keyframe+empty_moov+default_base_moof",
            "-flush_packets",
            "1",
            "-f",
            "mp4",
            "pipe:1",
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "video/mp4",
                "Cache-Control": "no-store",
            },
        )
        await response.prepare(request)

        try:
            assert proc.stdout is not None
            while True:
                chunk = await proc.stdout.read(16384)
                if not chunk:
                    break
                await response.write(chunk)
            await response.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            _LOGGER.debug("Client disconnected from ONVIF replay stream %s", recording_token)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

        return response
