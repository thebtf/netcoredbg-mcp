import asyncio
import hashlib
import json
import os
from pathlib import Path
from zipfile import ZipFile

import pytest

from . import native_smoke_memory_capture as capture


ARCHIVES = {
    "metrics": ("47616740272-1/linux-attach-metric.zip",
                "b38ab50f926a48097c38e8284b5718255d9547ad115e4e0bb71c341ae37328e6"),
    "linux-case": ("47711686381-1/16013253066.zip",
                   "2a3bccbe760db7b0a838a4ea6557e7c4640df2900adc6fa17ed0fcb269618e8c"),
    "windows-case": ("47711686381-1/16013122744.zip",
                     "d034a1f206405af88386c564e6d70f0764be0a7511b0ed98b0f3202a789f5ecc"),
}


def retained(tmp_path, archive, side):
    relative, digest = ARCHIVES[archive]
    directory = os.environ.get("NCD044_MEMORY_ARCHIVES")
    if not directory:
        pytest.skip("Set NCD044_MEMORY_ARCHIVES to replay the retained hosted originals")
    source = Path(directory) / relative
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
    with ZipFile(source) as original:
        prefix = f"raw/{side}/"
        for member in original.namelist():
            if member.startswith(prefix) and not member.endswith("/"):
                target = tmp_path / member.removeprefix(prefix)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(original.read(member))
    return read(tmp_path, "observation.json")


def read(root, name):
    return json.loads((root / name).read_bytes())


def update(root, name, value):
    (root / name).write_text(json.dumps(value), encoding="utf-8")


def validate(root, side, observed):
    return capture.require_observation(root, side, observed["platform"], observed["provenance"]["sha"], observed["journey"])


@pytest.mark.parametrize("side", ["candidate", "reference"])
def test_original_linux_attached_metric_and_natural_cleanup(tmp_path, side):
    observed = retained(tmp_path, "metrics", side)
    verdict = validate(tmp_path, side, observed)
    assert verdict["verdict"] == "ATTACHED_RSS_OBSERVED"
    assert verdict["requests"] == ({"owned": 6, "adapter": 7, "detached": 10} if side == "candidate" else {"owned": 4})


@pytest.mark.parametrize("field,value", [("teardownErrors", ["unfinished census"]), ("remaining", None),
                                          ("failure", "failed even with a clean EOF")])
def test_missing_or_contradicted_cleanup_cannot_pass(tmp_path, field, value):
    update(tmp_path, "observation.json", {})
    update(tmp_path, "frames.json", [])
    clean = {"failure": None, "remaining": [], "teardownErrors": [],
             "eof": {"exit_code": 0, "escalated": False, "stdout_eof": True, "residual_stdout": ""}}
    update(tmp_path, "cleanup.json", {**clean, field: value})
    with pytest.raises(ValueError, match="clean peer EOF"):
        capture.require_observation(tmp_path, "candidate", "linux-x64", "unused", capture.ATTACH_METRIC)


def test_original_metric_rejects_alleged_refusal_with_the_wrong_wire_reply(tmp_path):
    observed = retained(tmp_path, "metrics", "candidate")
    frames = read(tmp_path, "frames.json")
    reply = next(frame for frame in frames if frame.get("id") == 10 and frame["direction"] == "received")
    owned = next(frame for frame in frames if frame.get("id") == 6 and frame["direction"] == "received")
    reply["result"] = owned["result"]
    update(tmp_path, "frames.json", frames)
    with pytest.raises(ValueError, match="differs from the original reply"):
        validate(tmp_path, "candidate", observed)


def test_original_metric_rejects_failed_runtime_cleanup_even_with_clean_eof(tmp_path):
    side = "candidate"
    observed = retained(tmp_path, "metrics", side)
    cleanup = read(tmp_path, "cleanup.json")
    frames = read(tmp_path, "frames.json")
    reply = next(frame for frame in frames if frame.get("id") == 10 and frame["direction"] == "received")
    payload = json.loads(reply["result"]["content"][0]["text"])
    payload["data"]["cleanup"]["status"] = "FAIL"
    reply["result"]["content"][0]["text"] = json.dumps(payload)
    for attach in (observed["attach"], cleanup["stages"]["attach"]):
        attach["memory"]["detached"]["reply"]["data"]["cleanup"]["status"] = "FAIL"
    update(tmp_path, "observation.json", observed)
    update(tmp_path, "cleanup.json", cleanup)
    update(tmp_path, "frames.json", frames)
    with pytest.raises(ValueError, match="clean runtime cleanup"):
        validate(tmp_path, side, observed)


@pytest.mark.parametrize("archive", ["windows-case", "linux-case"])
def test_original_native_threshold_requires_matching_explicit_disposition(tmp_path, archive):
    side = "candidate"
    observed = retained(tmp_path, archive, side)
    cleanup = read(tmp_path, "cleanup.json")
    with pytest.raises(ValueError, match="threshold disposition"):
        validate(tmp_path, side, observed)
    # This pre-disposition archive already has the raw threshold result and independent allocation.
    for disposition in ("REFERENCE_TARGET_UNOBSERVED", "NATIVE_THRESHOLD_ENFORCED"):
        observed["attach"]["caseMemory"]["metricDisposition"] = disposition
        cleanup["stages"]["attach"]["caseMemory"]["metricDisposition"] = disposition
        update(tmp_path, "observation.json", observed)
        update(tmp_path, "cleanup.json", cleanup)
        if disposition == "REFERENCE_TARGET_UNOBSERVED":
            with pytest.raises(ValueError, match="threshold disposition"):
                validate(tmp_path, side, observed)
        else:
            assert validate(tmp_path, side, observed)["verdict"] == "NATIVE_THRESHOLD_ENFORCED"


def test_direct_stock_adapter_only_accepts_the_exact_configured_image(tmp_path):
    original = tmp_path / "stock" / "netcoredbg.exe"
    lookalike = tmp_path / "other" / original.name
    staged = tmp_path / (".native-passive-stage-" + "a" * 32) / original.name
    for image in (original, lookalike, staged):
        image.parent.mkdir()
        image.write_bytes(b"configured stock fixture")
    matches = capture.lifecycle.attached_adapter_matches
    assert matches(original, original, staged=True, allow_direct=True)
    assert not matches(original, original, staged=True)
    assert not matches(lookalike, original, staged=True, allow_direct=True)
    assert matches(staged, original, staged=True)
    staged.write_bytes(b"different stock fixture")
    assert not matches(staged, original, staged=True, allow_direct=True)


def test_direct_windows_replay_requires_the_original_configured_path_and_digest():
    digest = hashlib.sha256(b"configured stock fixture").hexdigest()
    configured = r"D:\ci\stock\netcoredbg.exe"
    attach = {"stageVerified": False, "adapter": {"image": configured}, "adapterImageSha256": digest}
    provenance = {"debugger": configured, "debuggerSha256": digest}
    replay = capture.require_adapter_identity
    replay(attach, provenance, "windows-x64", capture.ATTACH_CASE_MEMORY, True, (configured, digest))
    for unbound in (None, (r"D:\ci\other\netcoredbg.exe", digest), (configured, "0" * 64)):
        with pytest.raises(ValueError, match="configured stock debugger"):
            replay(attach, provenance, "windows-x64", capture.ATTACH_CASE_MEMORY, True, unbound)
    with pytest.raises(ValueError, match="staged stock image"):
        replay(attach, provenance, "linux-x64", capture.ATTACH_CASE_MEMORY, True, (configured, digest))


@pytest.mark.parametrize("side,platform,journey", [
    ("foreign", "linux-x64", capture.ATTACH_METRIC),
    ("candidate", "windows-x64", capture.ATTACH_METRIC),
    ("reference", "linux-x64", capture.ATTACH_CASE_MEMORY),
    ("candidate", "linux-x64", "full"),
])
def test_out_of_scope_observation_leaves_no_directories(tmp_path, side, platform, journey):
    work, out = tmp_path / "work", tmp_path / "out"
    with pytest.raises(ValueError, match="attached memory cell"):
        asyncio.run(capture.observe(side, tmp_path / "entry", tmp_path / "adapter", work, out,
                                    tmp_path / "program", platform, "unused", journey))
    assert not work.exists()
    assert not out.exists()
