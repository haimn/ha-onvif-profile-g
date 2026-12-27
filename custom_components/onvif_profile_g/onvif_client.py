"""Async ONVIF Profile G client using aiohttp (WS-Security + HTTP Digest)."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import datetime
import hashlib
import re
import secrets
from typing import Any
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

import aiohttp

from .const import NS_DEVICE, NS_RECORDING, NS_REPLAY, NS_SEARCH


class OnvifError(Exception):
    """Base error for ONVIF Profile G operations."""


class OnvifAuthError(OnvifError):
    """Raised when authentication fails (never retried to avoid device lockout)."""


class OnvifProfileGNotSupportedError(OnvifError):
    """Raised when the device does not advertise ONVIF Profile G services."""


@dataclass
class RecordingSummary:
    """Summary returned by search.GetRecordingSummary."""

    data_from: str | None = None
    data_until: str | None = None
    number_recordings: int = 0


@dataclass
class RecordingTrack:
    """Track metadata inside a recording."""

    token: str
    track_type: str = ""
    description: str = ""
    data_from: str | None = None
    data_to: str | None = None


@dataclass
class RecordingInfo:
    """Recording entry from GetRecordings or GetRecordingSearchResults."""

    token: str
    name: str = ""
    source_id: str = ""
    earliest_recording: str | None = None
    latest_recording: str | None = None
    tracks: list[RecordingTrack] = field(default_factory=list)


@dataclass
class RecordingSegment:
    """Actual recorded clip interval discovered via ONVIF FindEvents."""

    recording_token: str
    start_utc: datetime.datetime
    end_utc: datetime.datetime

    @property
    def duration_seconds(self) -> int:
        return max(1, int((self.end_utc - self.start_utc).total_seconds()))


def _build_wsse_header(username: str, password: str) -> str:
    """Build ONVIF WS-Security UsernameToken PasswordDigest SOAP header."""
    nonce_raw = secrets.token_bytes(16)
    created = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    digest = base64.b64encode(
        hashlib.sha1(
            nonce_raw + created.encode("utf-8") + password.encode("utf-8")
        ).digest()
    ).decode("ascii")
    nonce_b64 = base64.b64encode(nonce_raw).decode("ascii")
    return (
        "<s:Header>"
        '<Security s:mustUnderstand="1" '
        'xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
        "<UsernameToken>"
        f"<Username>{username}</Username>"
        '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
        f"{digest}</Password>"
        '<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">'
        f"{nonce_b64}</Nonce>"
        '<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
        f"{created}</Created>"
        "</UsernameToken>"
        "</Security>"
        "</s:Header>"
    )


def _build_digest_auth_header(
    www_auth: str,
    method: str,
    uri: str,
    username: str,
    password: str,
    nc: str = "00000001",
) -> str:
    """Compute an HTTP Digest Authorization header from a WWW-Authenticate challenge."""
    realm_m = re.search(r'realm="([^"]+)"', www_auth)
    nonce_m = re.search(r'nonce="([^"]+)"', www_auth)
    qop_m = re.search(r'qop="([^"]+)"', www_auth)
    opaque_m = re.search(r'opaque="([^"]+)"', www_auth)

    if not realm_m or not nonce_m:
        raise OnvifAuthError("Unsupported WWW-Authenticate Digest challenge")

    realm = realm_m.group(1)
    nonce = nonce_m.group(1)
    qop = qop_m.group(1).split(",")[0].strip() if qop_m else None
    cnonce = secrets.token_hex(8)

    ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode("utf-8")).hexdigest()
    ha2 = hashlib.md5(f"{method}:{uri}".encode("utf-8")).hexdigest()

    if qop:
        response = hashlib.md5(
            f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode("utf-8")
        ).hexdigest()
        header = (
            f'Digest username="{username}", realm="{realm}", nonce="{nonce}", '
            f'uri="{uri}", qop={qop}, nc={nc}, cnonce="{cnonce}", response="{response}"'
        )
    else:
        response = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode("utf-8")).hexdigest()
        header = (
            f'Digest username="{username}", realm="{realm}", nonce="{nonce}", '
            f'uri="{uri}", response="{response}"'
        )

    if opaque_m:
        header += f', opaque="{opaque_m.group(1)}"'
    return header


class OnvifProfileGClient:
    """Lightweight async ONVIF Profile G client."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        session: aiohttp.ClientSession,
        timeout: int = 15,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._base_url = f"http://{host}:{port}"
        self._services: dict[str, str] = {}

    def _normalize_url(self, xaddr: str) -> str:
        """Keep the path/query from XAddr but route through the configured host:port."""
        if not xaddr.startswith("http"):
            return f"{self._base_url}{xaddr}"
        parsed = urlparse(xaddr)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        return f"{self._base_url}{path}"

    async def _soap_request(self, path_or_url: str, body_xml: str) -> ET.Element:
        """Send a SOAP 1.2 request with WS-Security and single-step HTTP Digest auth."""
        url = self._normalize_url(path_or_url)
        uri = urlparse(url).path or "/"
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            f"{_build_wsse_header(self.username, self.password)}"
            f"<s:Body>{body_xml}</s:Body>"
            "</s:Envelope>"
        ).encode("utf-8")

        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}

        async with self._session.post(
            url, data=envelope, headers=headers, timeout=self._timeout
        ) as resp:
            if resp.status == 401 and "Digest" in resp.headers.get(
                "WWW-Authenticate", ""
            ):
                www_auth = resp.headers["WWW-Authenticate"]
                auth_header = _build_digest_auth_header(
                    www_auth, "POST", uri, self.username, self.password
                )
                headers["Authorization"] = auth_header
                # Rebuild WSSE header with fresh nonce/timestamp for the authenticated POST
                envelope = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                    f"{_build_wsse_header(self.username, self.password)}"
                    f"<s:Body>{body_xml}</s:Body>"
                    "</s:Envelope>"
                ).encode("utf-8")
                async with self._session.post(
                    url, data=envelope, headers=headers, timeout=self._timeout
                ) as resp2:
                    text = await resp2.text()
                    status = resp2.status
            else:
                text = await resp.text()
                status = resp.status

        if status in (401, 403):
            raise OnvifAuthError(f"HTTP {status} authentication failed on {url}")

        if "NotAuthorized" in text or "FailedAuthentication" in text:
            raise OnvifAuthError(f"SOAP authentication failed on {url}")

        if status != 200:
            raise OnvifError(f"HTTP {status} from {url}: {text[:300]}")

        try:
            return ET.fromstring(text)
        except ET.ParseError as err:
            raise OnvifError(f"Invalid XML response from {url}: {err}") from err

    async def get_services(self) -> dict[str, str]:
        """Discover ONVIF services via devicemgmt.GetServices."""
        body = (
            f'<GetServices xmlns="{NS_DEVICE}">'
            "<IncludeCapability>false</IncludeCapability>"
            "</GetServices>"
        )
        root = await self._soap_request("/onvif/device_service", body)
        services: dict[str, str] = {}
        for svc in root.iter():
            if svc.tag.endswith("}Service"):
                ns = None
                xaddr = None
                for child in svc:
                    if child.tag.endswith("}Namespace"):
                        ns = child.text
                    elif child.tag.endswith("}XAddr"):
                        xaddr = child.text
                if ns and xaddr:
                    services[ns] = xaddr
        self._services = services
        return services

    async def ensure_profile_g(self) -> dict[str, str]:
        """Ensure Search and Replay Profile G services are discovered."""
        if not self._services:
            await self.get_services()
        if NS_SEARCH not in self._services or NS_REPLAY not in self._services:
            raise OnvifProfileGNotSupportedError(
                "Device does not advertise ONVIF Profile G Search and Replay services"
            )
        return self._services

    async def get_recording_summary(self) -> RecordingSummary:
        """Call search.GetRecordingSummary."""
        services = await self.ensure_profile_g()
        root = await self._soap_request(
            services[NS_SEARCH], f'<GetRecordingSummary xmlns="{NS_SEARCH}"/>'
        )
        summary = RecordingSummary()
        for el in root.iter():
            if el.tag.endswith("}DataFrom"):
                summary.data_from = el.text
            elif el.tag.endswith("}DataUntil"):
                summary.data_until = el.text
            elif el.tag.endswith("}NumberRecordings") and el.text:
                try:
                    summary.number_recordings = int(el.text)
                except ValueError:
                    summary.number_recordings = 0
        return summary

    async def get_recordings(self) -> list[RecordingInfo]:
        """Call recording.GetRecordings if available, else fall back to FindRecordings."""
        services = await self.ensure_profile_g()
        if NS_RECORDING not in services:
            return await self.find_recordings()

        root = await self._soap_request(
            services[NS_RECORDING], f'<GetRecordings xmlns="{NS_RECORDING}"/>'
        )
        recordings: list[RecordingInfo] = []
        for item in root.iter():
            if item.tag.endswith("}RecordingItem"):
                token = ""
                name = ""
                source_id = ""
                tracks: list[RecordingTrack] = []
                for el in item.iter():
                    if el.tag.endswith("}RecordingToken") and el.text:
                        token = el.text
                    elif el.tag.endswith("}Name") and el.text and not name:
                        name = el.text
                    elif el.tag.endswith("}SourceId") and el.text:
                        source_id = el.text
                    elif el.tag.endswith("}Track"):
                        t_tok = ""
                        t_type = ""
                        t_desc = ""
                        for tc in el.iter():
                            if tc.tag.endswith("}TrackToken") and tc.text:
                                t_tok = tc.text
                            elif tc.tag.endswith("}TrackType") and tc.text:
                                t_type = tc.text
                            elif tc.tag.endswith("}Description") and tc.text:
                                t_desc = tc.text
                        if t_tok:
                            tracks.append(
                                RecordingTrack(
                                    token=t_tok,
                                    track_type=t_type,
                                    description=t_desc,
                                )
                            )
                if token:
                    recordings.append(
                        RecordingInfo(
                            token=token,
                            name=name or token,
                            source_id=source_id,
                            tracks=tracks,
                        )
                    )
        return recordings

    async def find_recordings(self, max_matches: int = 50) -> list[RecordingInfo]:
        """Call search.FindRecordings followed by search.GetRecordingSearchResults."""
        services = await self.ensure_profile_g()
        search_url = services[NS_SEARCH]

        find_body = (
            f'<FindRecordings xmlns="{NS_SEARCH}">'
            "<Scope/>"
            f"<MaxMatches>{max_matches}</MaxMatches>"
            "<KeepAliveTime>PT60S</KeepAliveTime>"
            "</FindRecordings>"
        )
        find_root = await self._soap_request(search_url, find_body)
        search_token = None
        for el in find_root.iter():
            if el.tag.endswith("}SearchToken") and el.text:
                search_token = el.text
                break

        if not search_token:
            return []

        res_body = (
            f'<GetRecordingSearchResults xmlns="{NS_SEARCH}">'
            f"<SearchToken>{search_token}</SearchToken>"
            "<MinResults>1</MinResults>"
            f"<MaxResults>{max_matches}</MaxResults>"
            "<WaitTime>PT5S</WaitTime>"
            "</GetRecordingSearchResults>"
        )
        res_root = await self._soap_request(search_url, res_body)
        recordings: list[RecordingInfo] = []
        for info in res_root.iter():
            if info.tag.endswith("}RecordingInformation"):
                rec = RecordingInfo(token="")
                for el in info:
                    if el.tag.endswith("}RecordingToken") and el.text:
                        rec.token = el.text
                    elif el.tag.endswith("}EarliestRecording"):
                        rec.earliest_recording = el.text
                    elif el.tag.endswith("}LatestRecording"):
                        rec.latest_recording = el.text
                    elif el.tag.endswith("}Source"):
                        for sc in el:
                            if sc.tag.endswith("}Name") and sc.text:
                                rec.name = sc.text
                            elif sc.tag.endswith("}SourceId") and sc.text:
                                rec.source_id = sc.text
                    elif el.tag.endswith("}Track"):
                        track = RecordingTrack(token="")
                        for tc in el:
                            if tc.tag.endswith("}TrackToken") and tc.text:
                                track.token = tc.text
                            elif tc.tag.endswith("}TrackType") and tc.text:
                                track.track_type = tc.text
                            elif tc.tag.endswith("}Description") and tc.text:
                                track.description = tc.text
                            elif tc.tag.endswith("}DataFrom"):
                                track.data_from = tc.text
                            elif tc.tag.endswith("}DataTo"):
                                track.data_to = tc.text
                        if track.token:
                            rec.tracks.append(track)
                if rec.token:
                    if not rec.name:
                        rec.name = rec.token
                    recordings.append(rec)
        return recordings

    async def get_replay_uri(
        self,
        recording_token: str,
        stream_type: str = "RTP-Unicast",
        protocol: str = "RTSP",
    ) -> str:
        """Call replay.GetReplayUri for a RecordingToken."""
        services = await self.ensure_profile_g()
        body = (
            f'<GetReplayUri xmlns="{NS_REPLAY}">'
            "<StreamSetup>"
            f'<Stream xmlns="http://www.onvif.org/ver10/schema">{stream_type}</Stream>'
            '<Transport xmlns="http://www.onvif.org/ver10/schema">'
            f"<Protocol>{protocol}</Protocol>"
            "</Transport>"
            "</StreamSetup>"
            f"<RecordingToken>{recording_token}</RecordingToken>"
            "</GetReplayUri>"
        )
        root = await self._soap_request(services[NS_REPLAY], body)
        for el in root.iter():
            if el.tag.endswith("}Uri") and el.text:
                return el.text
        raise OnvifError(f"No Replay URI returned for token {recording_token}")

    async def get_recording_information(self, recording_token: str) -> RecordingInfo:
        """Call search.GetRecordingInformation for a specific RecordingToken."""
        services = await self.ensure_profile_g()
        body = (
            f'<GetRecordingInformation xmlns="{NS_SEARCH}">'
            f"<RecordingToken>{recording_token}</RecordingToken>"
            "</GetRecordingInformation>"
        )
        root = await self._soap_request(services[NS_SEARCH], body)
        rec = RecordingInfo(token=recording_token, name=recording_token)
        for el in root.iter():
            tag = el.tag.split("}")[-1]
            if tag == "EarliestRecording" and el.text:
                rec.earliest_recording = el.text
            elif tag == "LatestRecording" and el.text:
                rec.latest_recording = el.text
            elif tag == "Name" and el.text and rec.name == recording_token:
                rec.name = el.text
            elif tag == "SourceId" and el.text:
                rec.source_id = el.text
        return rec

    async def find_recording_segments(
        self,
        recording_token: str,
        start_utc: datetime.datetime,
        end_utc: datetime.datetime,
        max_matches: int = 200,
    ) -> list[RecordingSegment]:
        """Use ONVIF FindEvents + GetEventSearchResults to list actual recorded clips."""
        services = await self.ensure_profile_g()
        search_url = services[NS_SEARCH]

        start_iso = start_utc.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = end_utc.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        find_body = (
            f'<FindEvents xmlns="{NS_SEARCH}">'
            f"<StartPoint>{start_iso}</StartPoint>"
            f"<EndPoint>{end_iso}</EndPoint>"
            "<Scope>"
            f'<IncludedRecordings xmlns="http://www.onvif.org/ver10/schema">{recording_token}</IncludedRecordings>'
            "</Scope>"
            "<IncludeStartState>true</IncludeStartState>"
            f"<MaxMatches>{max_matches}</MaxMatches>"
            "<KeepAliveTime>PT60S</KeepAliveTime>"
            "</FindEvents>"
        )
        find_root = await self._soap_request(search_url, find_body)
        search_token = next(
            (el.text for el in find_root.iter() if el.tag.endswith("}SearchToken") and el.text),
            None,
        )
        if not search_token:
            return []

        state_events: list[tuple[datetime.datetime, bool]] = []
        for _ in range(10):
            res_body = (
                f'<GetEventSearchResults xmlns="{NS_SEARCH}">'
                f"<SearchToken>{search_token}</SearchToken>"
                "<MinResults>1</MinResults>"
                f"<MaxResults>{max_matches}</MaxResults>"
                "<WaitTime>PT5S</WaitTime>"
                "</GetEventSearchResults>"
            )
            res_root = await self._soap_request(search_url, res_body)
            search_state = next(
                (el.text for el in res_root.iter() if el.tag.endswith("}SearchState")),
                "Completed",
            )
            for res in res_root.iter():
                if not res.tag.endswith("}Result"):
                    continue
                t_str = next((c.text for c in res if c.tag.endswith("}Time") and c.text), None)
                topic = next((el.text for el in res.iter() if el.tag.endswith("}Topic") and el.text), "")
                if not t_str or "Recording/State" not in topic:
                    continue
                is_rec = None
                for si in res.iter():
                    if si.tag.endswith("}SimpleItem") and si.attrib.get("Name") == "IsRecording":
                        is_rec = si.attrib.get("Value", "").lower() == "true"
                        break
                if is_rec is not None:
                    try:
                        dt = datetime.datetime.fromisoformat(t_str.replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=datetime.timezone.utc)
                        state_events.append((dt, is_rec))
                    except ValueError:
                        continue
            if search_state == "Completed":
                break

        # Pair IsRecording=True -> IsRecording=False transitions into clips
        state_events.sort(key=lambda item: item[0])
        segments: list[RecordingSegment] = []
        cur_start: datetime.datetime | None = None
        for dt, is_rec in state_events:
            if is_rec and cur_start is None:
                cur_start = dt
            elif not is_rec and cur_start is not None:
                if dt > cur_start:
                    segments.append(
                        RecordingSegment(
                            recording_token=recording_token,
                            start_utc=cur_start,
                            end_utc=dt,
                        )
                    )
                cur_start = None
        if cur_start is not None and end_utc > cur_start:
            segments.append(
                RecordingSegment(
                    recording_token=recording_token,
                    start_utc=cur_start,
                    end_utc=end_utc,
                )
            )
        return segments
