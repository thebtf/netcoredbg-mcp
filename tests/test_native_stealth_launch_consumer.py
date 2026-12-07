import asyncio
import base64
import hashlib
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from . import native_stealth_launch_consumer as consumer
from .native_stealth_launch_consumer import (
    FRAME,
    MARKER,
    png_result,
    require_path,
    require_quiet,
    require_restore,
)


def window(hwnd, pid, birth):
    return {"hwnd": hwnd, "pid": pid, "birthUtcTicks": birth, "threadId": pid + 100}


ORIGINAL = window(101, 11, 20)
TARGET = window(102, 12, 21)
FOREIGN = window(103, 13, 22)
REPLACEMENT = window(104, 11, 20)


def samples(*windows):
    return [
        {"window": w, "stable": True, "monotonicNs": n, "cursor": [14, 36]}
        for n, w in enumerate(windows)
    ]


def test_witness_matches_real_same_birth_foreground_round_trip():
    rows = samples(ORIGINAL, ORIGINAL, TARGET, TARGET, ORIGINAL, ORIGINAL)
    assert require_path(rows, 0, [ORIGINAL, TARGET, ORIGINAL]) == [rows[0], rows[2], rows[4]]


@pytest.mark.parametrize(
    "observed",
    [
        [ORIGINAL, ORIGINAL, ORIGINAL],
        [ORIGINAL, TARGET, REPLACEMENT],
        [ORIGINAL, window(102, 12, 999), ORIGINAL],
        [ORIGINAL, FOREIGN, TARGET, ORIGINAL],
    ],
)
def test_wrong_or_missing_foreground_transition_cannot_pass(observed):
    with pytest.raises(ValueError, match="foreground"):
        require_path(samples(*observed), 0, [ORIGINAL, TARGET, ORIGINAL])


def test_negative_trace_rejects_side_effects_and_wrong_decision_source():
    receipt = {
        "sessionId": "session",
        "requestId": "9",
        "reason": "destination_changed",
        "dispatches": 0,
        "destination": ORIGINAL,
        "foreground": TARGET,
        "targetPid": 12,
        "targetIdentity": "process_12_start_21",
    }
    require_restore(receipt, 9, "destination_changed", ORIGINAL, TARGET, TARGET)
    for difference in (
        {"dispatches": 1},
        {"foreground": FOREIGN},
        {"targetIdentity": "process_12_start_22"},
        {"destination": REPLACEMENT},
        {"requestId": "8"},
    ):
        with pytest.raises(ValueError):
            require_restore(
                {**receipt, **difference}, 9, "destination_changed", ORIGINAL, TARGET, TARGET
            )


def test_nonactivating_capture_rejects_a_transient_foreground_switch_or_pointer_motion():
    start, end = samples(ORIGINAL, ORIGINAL)
    assert require_quiet([start, end], 0, ORIGINAL) == [start, end]
    for intermediate in ({**start, "window": TARGET}, {**start, "cursor": [15, 36]}):
        with pytest.raises(ValueError, match="foreground or pointer"):
            require_quiet([start, intermediate, end], 0, ORIGINAL)


def test_live_positive_tools_reject_foreground_change_after_settle(monkeypatch):
    settled, transient = samples(ORIGINAL, TARGET)
    observations = [settled, transient]

    def take(stage):
        observations.append({**settled, "stage": stage})
        return observations[-1]

    async def call(_wire, name, _arguments):
        if name == "ui_hover":
            return SimpleNamespace(error="Stealth mode requires ui_bring_to_front", request={"id": 4}, envelope={})
        return SimpleNamespace(error=None, body={"found": True}, envelope={})

    async def raw_tool(_name, _arguments):
        return 6, {}

    monkeypatch.setattr(consumer, "call", call)
    monkeypatch.setattr(consumer, "window_observation", lambda *_: ((64, 48), True))
    monkeypatch.setattr(consumer, "png_result", lambda *_args, **_kwargs: {})
    with pytest.raises(ValueError, match="foreground or pointer moved"):
        asyncio.run(consumer.positive_tools(
            SimpleNamespace(raw_tool=raw_tool), SimpleNamespace(rows=observations, take=take),
            None, ORIGINAL, TARGET, False, None, None, settled=0,
        ))


def png(color, target):
    buffer = io.BytesIO()
    with Image.new("RGB", (390, 250), FRAME) as image:
        image.paste(color, (85, 60, 305, 190))
        image.save(buffer, format="PNG")
    raw = buffer.getvalue()
    metadata = {
        "process_id": target["pid"],
        "hwnd": target["hwnd"],
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    return {
        "content": [
            {"type": "image", "mimeType": "image/png", "data": base64.b64encode(raw).decode()},
            {"type": "text", "text": json.dumps(metadata)},
        ]
    }


def test_png_must_contain_target_marker_bound_to_original_bytes_and_hwnd():
    assert (
        png_result(png(MARKER, TARGET), TARGET, candidate=True, expected_size=(390, 250), archived_inline=True)["status"]
        == "marker-decoded"
    )
    with pytest.raises(ValueError, match="debuggee marker"):
        png_result(png((184, 50, 108), TARGET), TARGET, candidate=True, expected_size=(390, 250), archived_inline=True)
    with pytest.raises(ValueError, match="admitted window"):
        png_result(png(MARKER, ORIGINAL), TARGET, candidate=True, expected_size=(390, 250), archived_inline=True)


def test_released_webp_preview_and_hd_png_are_distinct_original_artifacts(tmp_path):
    workspace = tmp_path / "released"
    workspace.mkdir()
    foreign = tmp_path / "other"
    foreign.mkdir()
    hd = workspace / "screenshot_a81bb110.png"
    captured = tmp_path / "captured.png"
    screenshot = png(MARKER, TARGET)
    original = base64.b64decode(screenshot["content"][0]["data"])
    hd.write_bytes(original)
    wire = io.BytesIO()
    with Image.open(io.BytesIO(original)) as image:
        image.save(wire, format="WEBP")
    screenshot["content"][0] = {
        "type": "image",
        "mimeType": "image/webp",
        "data": base64.b64encode(wire.getvalue()).decode(),
    }
    screenshot["content"][1]["text"] = json.dumps({"format": "png", "hd_path": str(hd)})
    with pytest.raises(ValueError, match="outside this peer"):
        png_result(
            screenshot,
            TARGET,
            candidate=False,
            expected_size=(390, 250),
            workspace=foreign,
            retained=captured,
        )
    proof = png_result(
        screenshot,
        TARGET,
        candidate=False,
        expected_size=(390, 250),
        workspace=workspace,
        retained=captured,
    )
    assert captured.read_bytes() == original
    assert proof["sha256"] != proof["previewSha256"] and proof["previewMime"] == "image/webp"


def test_png_refusal_is_not_misreported_as_capture():
    unavailable = {
        "structuredContent": {
            "error": "No usable nonactivating PNG is available for the originally observed window. "
            "Call ui_bring_to_front."
        }
    }
    assert png_result(unavailable, TARGET, candidate=True, expected_size=(390, 250)) == {
        "status": "unusable-nonactivating-capture"
    }
    with pytest.raises(ValueError, match="bounded capture refusal"):
        png_result(
            {"structuredContent": {"error": "Bridge unavailable"}},
            TARGET,
            candidate=True,
            expected_size=(390, 250),
        )
