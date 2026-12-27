"""Unit tests for the async ONVIF Profile G client."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import types

import pytest

_PKG_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "onvif_profile_g"
_pkg = types.ModuleType("onvif_profile_g")
_pkg.__path__ = [str(_PKG_DIR)]
sys.modules["onvif_profile_g"] = _pkg

def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"onvif_profile_g.{name}", _PKG_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"onvif_profile_g.{name}"] = mod
    spec.loader.exec_module(mod)
    return mod

_const = _load("const")
_client = _load("onvif_client")

NS_RECORDING = _const.NS_RECORDING
NS_REPLAY = _const.NS_REPLAY
NS_SEARCH = _const.NS_SEARCH
OnvifAuthError = _client.OnvifAuthError
OnvifProfileGClient = _client.OnvifProfileGClient
OnvifProfileGNotSupportedError = _client.OnvifProfileGNotSupportedError


class _FakeResponse:
    def __init__(self, status: int, text: str, headers: dict[str, str] | None = None):
        self.status = status
        self._text = text
        self.headers = headers or {}

    async def text(self) -> str:
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]):
        self._responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    def post(self, url: str, data=None, headers=None, timeout=None):
        self.calls.append((url, dict(headers or {})))
        return self._responses.pop(0)


SERVICES_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
  <s:Body>
    <tds:GetServicesResponse>
      <tds:Service>
        <tds:Namespace>{NS_SEARCH}</tds:Namespace>
        <tds:XAddr>http://10.0.0.50:80/onvif/SearchRecording</tds:XAddr>
      </tds:Service>
      <tds:Service>
        <tds:Namespace>{NS_REPLAY}</tds:Namespace>
        <tds:XAddr>http://10.0.0.50:80/onvif/Replay</tds:XAddr>
      </tds:Service>
      <tds:Service>
        <tds:Namespace>{NS_RECORDING}</tds:Namespace>
        <tds:XAddr>http://10.0.0.50:80/onvif/Recording</tds:XAddr>
      </tds:Service>
    </tds:GetServicesResponse>
  </s:Body>
</s:Envelope>"""

SUMMARY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:tse="http://www.onvif.org/ver10/search/wsdl"
            xmlns:tt="http://www.onvif.org/ver10/schema">
  <s:Body>
    <tse:GetRecordingSummaryResponse>
      <tse:Summary>
        <tt:DataFrom>2026-05-26T12:58:41Z</tt:DataFrom>
        <tt:DataUntil>2026-12-27T08:03:04Z</tt:DataUntil>
        <tt:NumberRecordings>13</tt:NumberRecordings>
      </tse:Summary>
    </tse:GetRecordingSummaryResponse>
  </s:Body>
</s:Envelope>"""

RECORDINGS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:trc="http://www.onvif.org/ver10/recording/wsdl"
            xmlns:tt="http://www.onvif.org/ver10/schema">
  <s:Body>
    <trc:GetRecordingsResponse>
      <trc:RecordingItem>
        <tt:RecordingToken>Record_1_0</tt:RecordingToken>
      </trc:RecordingItem>
      <trc:RecordingItem>
        <tt:RecordingToken>Record_2_0</tt:RecordingToken>
      </trc:RecordingItem>
    </trc:GetRecordingsResponse>
  </s:Body>
</s:Envelope>"""

REPLAY_URI_XML = """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
            xmlns:trp="http://www.onvif.org/ver10/replay/wsdl">
  <s:Body>
    <trp:GetReplayUriResponse>
      <trp:Uri>rtsp://10.0.0.50:554/chID=1&amp;date=1970-01-01&amp;time=02:00:00&amp;timelen=1&amp;streamType=main&amp;linkType=tcp</trp:Uri>
    </trp:GetReplayUriResponse>
  </s:Body>
</s:Envelope>"""


def test_profile_g_discovery_and_replay():
    session = _FakeSession(
        [
            _FakeResponse(
                401,
                "",
                {"WWW-Authenticate": 'Digest qop="auth", realm="ONVIF Digest", nonce="abc123"'},
            ),
            _FakeResponse(200, SERVICES_XML),
            _FakeResponse(200, SUMMARY_XML),
            _FakeResponse(200, RECORDINGS_XML),
            _FakeResponse(200, REPLAY_URI_XML),
        ]
    )
    client = OnvifProfileGClient("127.0.0.1", 18080, "onvifuser", "secret", session)

    async def _run():
        services = await client.ensure_profile_g()
        assert NS_SEARCH in services
        assert NS_REPLAY in services

        summary = await client.get_recording_summary()
        assert summary.number_recordings == 13
        assert summary.data_from == "2026-05-26T12:58:41Z"

        recordings = await client.get_recordings()
        assert [r.token for r in recordings] == ["Record_1_0", "Record_2_0"]

        uri = await client.get_replay_uri("Record_1_0")
        assert uri.startswith("rtsp://10.0.0.50:554/chID=1")

    asyncio.run(_run())
    # Verify XAddr host was normalized to the configured host:port
    assert session.calls[2][0] == "http://127.0.0.1:18080/onvif/SearchRecording"


def test_auth_failure_stops_immediately():
    session = _FakeSession(
        [
            _FakeResponse(
                401,
                "",
                {"WWW-Authenticate": 'Digest qop="auth", realm="ONVIF Digest", nonce="abc123"'},
            ),
            _FakeResponse(401, "Unauthorized"),
        ]
    )
    client = OnvifProfileGClient("10.0.0.50", 80, "bad", "creds", session)

    with pytest.raises(OnvifAuthError):
        asyncio.run(client.get_services())

    assert len(session.calls) == 2  # challenge + 1 attempt, no retries


def test_missing_profile_g_raises():
    empty_services = """<?xml version="1.0" encoding="UTF-8"?>
    <s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
                xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
      <s:Body><tds:GetServicesResponse/></s:Body>
    </s:Envelope>"""
    session = _FakeSession([_FakeResponse(200, empty_services)])
    client = OnvifProfileGClient("10.0.0.50", 80, "user", "pass", session)

    with pytest.raises(OnvifProfileGNotSupportedError):
        asyncio.run(client.ensure_profile_g())
