import hashlib
import json
import os
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from .installed_python_reference import DIGEST, RELEASE
from .native_smoke_frozen_comparison import Disposition, classify_frozen_reference


@pytest.mark.parametrize("disposition", list(Disposition))
def test_disposition_preserves_wire_string(disposition):
    wire = json.loads(json.dumps({"disposition": disposition}))
    assert wire["disposition"] == disposition.value == str(disposition)
    assert wire["disposition"] == disposition


CASES = (
    ("debug-preflight", "windows-x64", 47746226274, 146388548191, 16027952377,
     "db18dde2f55420c6075c9bd553da0c11cefcd2e5", "49d2826b10c89a793a5f0fc586daf8a7da9e6d432fef1e93b67febd1e5c1d061",
     "scenarios/debug-preflight", "NativeOutputApp", "outputFixture", 21, 6300),
    ("smoke-evaluation/running", "windows-x64", 47698696775, 146237507109, 16008067512,
     "918a7f969cebb5840cc8d0c0f99e3d2daaafeca8", "d77775f84caa1240e8a66bf36b4f1ebe94a02d22d313d8dca6edae940845d828",
     "", "NativeValueApp", "valueFixture", 5, 2496),
    ("smoke-evaluation/running", "linux-x64", 47698696775, 146237507436, 16007608338,
     "918a7f969cebb5840cc8d0c0f99e3d2daaafeca8", "c5de170fb39514ba8e51d0550173c8b566c1940bf96638401bf92c23b2b01fe8",
     "", "NativeValueApp", "valueFixture", 5, 3911),
    ("attach-case-memory", "windows-x64", 47711686381, 146278606925, 16013122744,
     "6bdcf65d1014a01d2f9416e3f4608390468ab1a1", "d034a1f206405af88386c564e6d70f0764be0a7511b0ed98b0f3202a789f5ecc",
     "raw", "NativePauseApp", "attachFixture", 6, 5384),
    ("attach-case-memory", "linux-x64", 47711686381, 146278606725, 16013253066,
     "6bdcf65d1014a01d2f9416e3f4608390468ab1a1", "2a3bccbe760db7b0a838a4ea6557e7c4640df2900adc6fa17ed0fcb269618e8c",
     "raw", "NativePauseApp", "attachFixture", 7, 3321),
)


def original(case) -> dict[str, Any]:
    scenario, platform, run, job, artifact, source, digest, prefix, fixture, key, request, _ = case
    if not (directory := os.environ.get("NCD044_FROZEN_ARCHIVES")):
        pytest.skip("Set NCD044_FROZEN_ARCHIVES to the retained hosted originals directory")
    archive = Path(directory) / f"{run}-1" / f"{artifact}.zip"
    member = "/".join(filter(None, (prefix, "candidate", "frames.json")))
    with ZipFile(archive) as retained:
        sent = {}
        for frame in json.loads(retained.read(member)):
            if frame["direction"] == "sent":
                message = json.loads(frame["text"]) if "text" in frame else frame
                if message.get("method") == "tools/call":
                    sent[message["id"]] = message["params"]
    arguments = sent[request]["arguments"]
    launch = next((m["arguments"] for m in sent.values() if m["name"] == "start_debug"), None)
    nonce = None
    baseline = None
    if scenario == "attach-case-memory":
        launch = None
        baseline = arguments["plan"]["cases"][0]["transitions"][0]["probes"][0]["path"]
    else:
        assert launch is not None
        nonce = next(value for key_name, value in launch["env"].items() if key_name.endswith("_NONCE"))
    sources = Path(__file__).parent / "fixtures" / fixture
    fixture_files = {f"source/{path.name}": hashlib.sha256(path.read_bytes()).hexdigest()
                     for path in sources.iterdir() if path.is_file()}
    stock = {"windows-x64": "23fc802866a03c5aa02484937d61ecbccf0ca731718d1840b0871f153340a823",
             "linux-x64": "03dbc5dd30471ff5648a973e9b1542fea6aca345fd913292159904c44aaf8c1a"}[platform]
    identity = {"platform": platform, "runnerOs": "Windows" if platform == "windows-x64" else "Linux",
                "runnerArch": "X64", "wheelSha256": DIGEST, "referenceVersion": "0.23.17",
                "referenceReleaseCommit": RELEASE, "stockAdapterSha256": stock, "stockArchiveMemberSha256": stock,
                "stockRelease": "3.2.0-1092", key: {"files": fixture_files, "program": launch and launch["program"]}}
    pin = {"sourceSha": source, "runId": run, "attempt": 1, "jobId": job, "artifactId": artifact,
           "artifactSha256": digest}
    return dict(archive=archive, scenario=scenario, pin=pin, identity=identity, fixture_dir=sources,
                arguments=arguments, launch_arguments=launch, nonce=nonce, baseline_path=baseline)


@pytest.mark.parametrize("case", CASES, ids=["preflight", "win-eval", "linux-eval", "win-memory", "linux-memory"])
def test_frozen_reference_uses_original_negative_wire(case):
    result = classify_frozen_reference(**original(case))
    disposition, status = {
        "debug-preflight": (Disposition.WINDOWS_PREFLIGHT_RESTOP, "PASS"),
        "smoke-evaluation/running": (Disposition.RUNNING_EVALUATE_TIMEOUT, "BLOCKED"),
        "attach-case-memory": (Disposition.IMPLICIT_CASE_MEMORY_PID_UNAVAILABLE, "PASS"),
    }[case[0]]
    assert (result.disposition, result.status, result.version) == (disposition, status, "0.23.17")
    assert result.receiving["pid"] == case[-1]
    assert result.jobId == case[3]
    with ZipFile(original(case)["archive"]) as retained:
        assert result.memberSha256 == hashlib.sha256(retained.read(result.member)).hexdigest()
    assert "/reference/" in "/" + result.member
    if disposition == Disposition.IMPLICIT_CASE_MEMORY_PID_UNAVAILABLE:
        assert result.receiving["allocatedBytes"] == 32 * 1024 * 1024
        assert result.receiving["thresholdAssertions"] == []
    elif disposition == Disposition.RUNNING_EVALUATE_TIMEOUT:
        assert result.receiving["probeValue"] is None
    else:
        assert result.receiving["line"] == 48
        assert result.receiving["stdoutReplyPresent"] is False


@pytest.mark.parametrize("case, mutation", [(CASES[0], "preflight"), (CASES[2], "expression"), (CASES[4], "threshold"),
                                             (CASES[3], "path"), (CASES[1], "optional-launch-flag"),
                                             (CASES[0], "boolean-as-number")])
def test_changed_candidate_arguments_are_not_covered(case, mutation):
    inputs = original(case)
    args = inputs["arguments"]
    if mutation == "preflight":
        args["probe"]["checkpoint"] = "another-checkpoint"
    elif mutation == "expression":
        args["plan"]["cases"][0]["transitions"][0]["probes"][0]["expression"] = "1 + 2"
    elif mutation == "threshold":
        args["plan"]["metrics_thresholds"]["working_set_delta_mb"]["max"] = 17
    elif mutation == "path":
        args["plan"]["cases"][0]["transitions"][0]["probes"][0]["path"] = "/other/case-memory-baseline.json"
    elif mutation == "boolean-as-number":
        args["debug_preflight"] = 1
    else:
        inputs["launch_arguments"]["env"]["NCD043_LITERAL_COUNT"] = "1"
    with pytest.raises(ValueError):
        classify_frozen_reference(**inputs)


@pytest.mark.parametrize("field", ["sourceSha", "attempt", "jobId", "artifactId", "artifactSha256"])
def test_changed_archive_pin_is_rejected(field):
    inputs = original(CASES[0])
    inputs["pin"][field] = 0
    with pytest.raises(ValueError, match="pin"):
        classify_frozen_reference(**inputs)


def test_changed_fixture_even_with_recomputed_hash_is_rejected(tmp_path):
    inputs = original(CASES[4])
    source = inputs["fixture_dir"] / "Program.cs"
    changed = source.read_bytes().replace(b"32 * 1024", b"31 * 1024")
    assert changed != source.read_bytes()
    (tmp_path / source.name).write_bytes(changed)
    (tmp_path / "NativePauseApp.csproj").write_bytes((source.parent / "NativePauseApp.csproj").read_bytes())
    (tmp_path / "linux_exec_bootstrap.c").write_bytes((source.parent / "linux_exec_bootstrap.c").read_bytes())
    inputs["fixture_dir"] = tmp_path
    inputs["identity"]["attachFixture"]["files"]["source/Program.cs"] = hashlib.sha256(changed).hexdigest()
    with pytest.raises(ValueError, match="fixture"):
        classify_frozen_reference(**inputs)


def test_changed_archive_cannot_substitute_candidate_wire(tmp_path):
    inputs = original(CASES[2])
    substituted = tmp_path / inputs["archive"].name
    with ZipFile(inputs["archive"]) as original_zip, ZipFile(substituted, "w") as changed:
        for member in original_zip.namelist():
            replaced = "candidate/frames.json" if member == "reference/frames.json" else member
            changed.writestr(member, original_zip.read(replaced))
    inputs["archive"] = substituted
    with pytest.raises(ValueError, match="digest"):
        classify_frozen_reference(**inputs)


@pytest.mark.parametrize("scenario", ["attach-memory-metric", "smoke-evaluation/nested", "smoke-evaluation/stopped"])
def test_unknown_cell_fails_before_archive_read(scenario):
    with pytest.raises(ValueError, match="cell"):
        classify_frozen_reference(Path("missing.zip"), scenario=scenario, pin={}, identity={"platform": "linux-x64"},
                                  fixture_dir=Path("missing"), arguments={})
