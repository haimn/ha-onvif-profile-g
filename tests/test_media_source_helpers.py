"""Unit tests for media_source helper functions."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import re
from urllib.parse import quote, urlsplit, urlunsplit


def _load_helpers():
    src = (
        Path(__file__).resolve().parents[1]
        / "custom_components"
        / "onvif_profile_g"
        / "media_source.py"
    ).read_text()
    tree = ast.parse(src)
    ns = {
        "re": re,
        "quote": quote,
        "urlsplit": urlsplit,
        "urlunsplit": urlunsplit,
        "SLOT_DURATION_SECONDS": 3600,
    }
    wanted = {
        "_natural_sort_key",
        "_camera_display_name",
        "_apply_replay_timestamp",
        "_inject_rtsp_credentials",
    }
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            mod = ast.Module(body=[node], type_ignores=[])
            exec(compile(mod, "media_source.py", "exec"), ns)
    return ns


@dataclass
class _Rec:
    token: str
    name: str = ""


def test_natural_sort_and_display_name():
    h = _load_helpers()
    recs = [_Rec("Record_10_0"), _Rec("Record_2_0"), _Rec("Record_1_0")]
    ordered = sorted(recs, key=h["_natural_sort_key"])
    assert [r.token for r in ordered] == ["Record_1_0", "Record_2_0", "Record_10_0"]
    assert h["_camera_display_name"](_Rec("Record_1_0")) == "Camera 1"
    assert h["_camera_display_name"](_Rec("Record_10_0", "Front Gate")) == "Front Gate"


def test_apply_replay_timestamp_and_credentials():
    h = _load_helpers()
    raw = "rtsp://10.0.0.50:554/chID=10&date=1970-01-01&time=02:00:00&timelen=1&streamType=main&linkType=tcp"
    dated = h["_apply_replay_timestamp"](raw, "2026-12-27", "14:00:00", 3600)
    assert "date=2026-12-27" in dated
    assert "time=14:00:00" in dated
    assert "timelen=3600" in dated

    authed = h["_inject_rtsp_credentials"](dated, "user", "p@ss:1")
    assert authed.startswith("rtsp://user:p%40ss%3A1@10.0.0.50:554/")
