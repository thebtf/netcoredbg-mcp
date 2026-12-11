from pathlib import Path

import pytest

from tests import native_install_arm64_startup as observer


def test_dispatch_rejects_rerun_wrong_job_scope_and_platform():
    env = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_JOB": "linux-arm64-startup-pair",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    event = {
        "inputs": {
            "card": "NCD-010",
            "scope": "linux-arm64-startup-pair",
            "mode": "diagnostic",
            "install_platform": "linux-arm64",
        }
    }
    observer.require_dispatch(env, event)
    for key, value in (
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("GITHUB_JOB", "installed-posix-qualification"),
        ("GITHUB_EVENT_NAME", "push"),
    ):
        with pytest.raises(ValueError):
            observer.require_dispatch(env | {key: value}, event)
    for key, value in (
        ("install_platform", "linux-x64"),
        ("mode", "qualification"),
        ("scope", "posix-qualification"),
        ("card", "NCD-044"),
    ):
        with pytest.raises(ValueError):
            observer.require_dispatch(env, {"inputs": event["inputs"] | {key: value}})


def test_exact_endpoint_names_include_birth_in_each_kernel_format():
    endpoints = observer.endpoint_paths(3428, 7654321, Path("/owned tmp"))
    assert endpoints == {
        "startup": Path("/dev/shm/sem.clrst00000d64000000000074cbb1"),
        "continue": Path("/dev/shm/sem.clrco00000d64000000000074cbb1"),
        "in": Path("/owned tmp/clr-debug-pipe-3428-7654321-in"),
        "out": Path("/owned tmp/clr-debug-pipe-3428-7654321-out"),
    }
    assert observer.endpoint_paths(3428, 7654321, None)["in"] is None


def test_maps_keeps_kernel_identity_for_loaded_files_and_deleted_semaphores():
    raw = """1000-2000 r--p 00000000 08:02 412 /owned with spaces/libcoreclr.so
2000-3000 r-xp 00001000 08:02 412 /owned with spaces/libcoreclr.so
4000-5000 rw-s 00000000 00:28 952 /dev/shm/sem.G1asd (deleted)
6000-7000 r-xp 00000000 08:02 576 /other/libcoreclr.so.backup
7000-8000 rw-p 00000000 00:00 0 [stack]
"""
    assert observer.parse_maps(raw) == {
        ("/owned with spaces/libcoreclr.so", 8, 2, 412),
        ("/dev/shm/sem.G1asd (deleted)", 0, 40, 952),
    }


def test_proc_launch_inputs_keep_empty_arguments_and_omit_non_allowlisted_values(tmp_path):
    (tmp_path / "cmdline").write_bytes(b"dotnet\0fixture.dll\0two words\0\0")
    assert observer.argv_of(tmp_path) == ["dotnet", "fixture.dll", "two words", ""]
    assert observer.parse_environment(
        b"DOTNET_ROOT=/owned dotnet\0NCD_INSTALL_PROFILE=from-tool\0GH_TOKEN=not-for-evidence\0"
    ) == {"DOTNET_ROOT": "/owned dotnet", "NCD_INSTALL_PROFILE": "from-tool"}
    assert observer.parse_environment(None) is None


def target(*, digest: str | None = "runtime", endpoints=(), exe="/sdk/dotnet"):
    return {
        "image": exe,
        "argv": ["dotnet", "/owned/NativePauseApp.dll"],
        "cwd": "/owned",
        "environment": {"NCD_INSTALL_PROFILE": "from-tool"},
        "maps": {"libcoreclr.so": [{"sha256": digest}]} if digest else {},
        "endpoints": {
            name: {"targetMapped": name in ("startup", "continue")} for name in endpoints
        },
    }


def arm(phase, *, reproduced=False, accepted=True):
    return {
        "samples": [{"processes": {"target": phase, "pending": True}}],
        "reproduced": reproduced,
        "accepted": accepted,
        "cleanup": {"confirmed": True},
    }


def test_launch_acknowledgement_and_coreclr_without_endpoints_are_inconclusive():
    stock = arm(target(endpoints=("startup",)))
    native = arm(target(), reproduced=True, accepted=False)
    native["linuxLaunch"] = "ExecChannelClosed"
    native["launchReply"] = "accepted"
    assert observer.classify(native, stock) == "inconclusive"
    native["samples"][0]["processes"]["target"]["endpoints"] = {"startup": {"targetMapped": False}}
    assert observer.classify(native, stock) == "inconclusive"


def test_matching_runtime_and_target_endpoint_separate_attachment_from_early_exit():
    stock = arm(target(endpoints=("startup",)))
    native = arm(target(endpoints=("startup",)), reproduced=True, accepted=False)
    assert observer.classify(native, stock) == "inspect-attachment"
    native["samples"][0]["processes"]["pending"] = False
    assert observer.classify(native, stock) == "inconclusive"
    native["samples"][0]["processes"]["pending"] = True
    native["samples"][0]["processes"]["target"] = target(digest=None)
    assert observer.classify(native, stock) == "inconclusive"
    native.update(configurationWaitMs=5002.986, targetExitMs=5210)
    assert observer.classify(native, stock) == "inconclusive"
    native["targetExitMs"] = 400
    assert observer.classify(native, stock) == "inspect-launch-input-or-early-exit"
    native["reproduced"] = False
    assert observer.classify(native, stock) == "inconclusive"


def test_observed_executable_and_runtime_difference_is_not_attachment_evidence():
    stock = arm(target(endpoints=("in", "out")))
    native = arm(
        target(digest="different", endpoints=("in", "out")), reproduced=True, accepted=False
    )
    assert observer.classify(native, stock) == "inspect-launch-input-or-early-exit"
    native["samples"][0]["processes"]["target"] = target(exe="/other/dotnet")
    assert observer.classify(native, stock) == "inspect-launch-input-or-early-exit"
    native["samples"][0]["processes"]["target"] = target(
        endpoints=("in", "out"), exe="/other/dotnet"
    )
    assert observer.classify(native, stock) == "inspect-attachment"
    native["cleanup"]["confirmed"] = False
    assert observer.classify(native, stock) == "inconclusive"
