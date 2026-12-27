# Home Assistant — ONVIF Profile G Recordings

A lightweight, HACS-compatible Home Assistant custom integration to discover and read recordings from **ONVIF Profile G** compatible NVRs and cameras (such as Provision-ISR / TVT Ossia OS, Hikvision, Dahua, and Uniview).

## Features

- **Pure-async ONVIF Profile G client** (`aiohttp` + SOAP 1.2) supporting both **WS-Security `UsernameToken`** and **HTTP Digest Authentication** — no heavy WSDL/Zeep runtime dependencies.
- **Lockout-safe authentication**: never retries failed logins in a loop; raises `ConfigEntryAuthFailed` on `401`/`403` or SOAP auth faults.
- **Media Source (`Media → ONVIF Profile G`)**: browse configured NVRs and their `RecordingToken` entries, resolving to ONVIF `GetReplayUri` RTSP playback URIs.
- **Recordings Sensor**: exposes discovered recording count along with `data_from`, `data_until`, and `recording_tokens` attributes.
- **Services with Response Data**:
  - `onvif_profile_g.get_replay_uri` — returns the RTSP replay URI for any `recording_token`.
  - `onvif_profile_g.find_recordings` — runs `FindRecordings` + `GetRecordingSearchResults` and returns matching tokens, tracks, and timestamps.

## Installation

### HACS (Custom Repository)

1. Open **HACS → Integrations → ⋮ → Custom repositories**.
2. Add `https://github.com/haimn/ha-onvif-profile-g` as an **Integration**.
3. Install **ONVIF Profile G Recordings** and restart Home Assistant.

### Manual

Copy `custom_components/onvif_profile_g` into your Home Assistant `config/custom_components/` directory and restart Home Assistant.

## Configuration

1. Go to **Settings → Devices & Services → Add Integration**.
2. Search for **ONVIF Profile G**.
3. Enter your NVR's **Host/IP**, **ONVIF HTTP Port** (usually `80`, `8000`, or `8899`), **ONVIF Username**, and **ONVIF Password**.

## Example Service Calls

```yaml
action: onvif_profile_g.find_recordings
data:
  max_matches: 20
```

```yaml
action: onvif_profile_g.get_replay_uri
data:
  recording_token: Record_1_0
  stream_type: RTP-Unicast
  protocol: RTSP
```

## License

MIT
