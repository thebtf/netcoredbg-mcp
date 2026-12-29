"""Platform-specific inputs for the assembled debugger observer, separate from NCD-007 admission."""

import os
import platform
import re
import sys

from .native_replacement_verify import require

STANDALONE = ("windows-x64", "linux-x64")
ADDITIONAL = ("linux-arm64", "macos-arm64", "macos-x64")
ASSEMBLED = (*STANDALONE, *ADDITIONAL)


def debugger_qualification(label, env):
    if env.get("CANDIDATE_MODE") != "qualification" and env.get("CANDIDATE_SCOPE") != "candidate-assembled":
        return False

    from .native_assembled_candidate import require_assembly_dispatch

    require_assembly_dispatch(env)
    require(env.get("GITHUB_ACTIONS") == "true" and env.get("GITHUB_JOB") == "candidate-debugger"
            and label in ASSEMBLED and env.get("INSTALL_PLATFORM") == label
            and assembled_label(env.get("RUNNER_OS"), env.get("RUNNER_ARCH")) == label,
            "Expected the exact assembled debugger matrix job")
    return True


def admit_assembled(label):
    from .native_install_runner import admit

    env = os.environ
    require(label in ASSEMBLED and env.get("GITHUB_JOB") == "candidate-debugger"
            and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch",
            "Expected the registered debugger consumer")
    qualification = debugger_qualification(label, env)
    if label in ADDITIONAL:
        require(extra_host(label) and (qualification or env.get("CANDIDATE_SCOPE") in (
                    "candidate-debugger", "candidate-lifecycle", "candidate-exception"))
                and env.get("INSTALL_PLATFORM") == label
                and os.getuid() == os.geteuid() != 0,
                "Expected an unprivileged assembled debugger reservation")
        if label.startswith("macos-"):
            from .native_install_journey import running_translated

            require(sys.platform == "darwin" and running_translated() is False,
                    "Expected a native, untranslated Darwin debugger observer")
    return admit(label)


def extra_host(label):
    from .native_install_runner import PLATFORMS

    system, arch, _, _ = PLATFORMS[label]
    return (platform.system() == ("Darwin" if system == "macOS" else system)
            and architecture(platform.machine()) == arch)


def architecture(machine):
    return {"amd64": "X64", "x86_64": "X64", "arm64": "ARM64", "aarch64": "ARM64"}.get(machine.lower())


def assembled_label(operating_system, arch):
    from .native_install_runner import PLATFORMS

    return next((label for label, (system, machine, _, _) in PLATFORMS.items()
                 if (system, machine) == (operating_system, arch)), None)


def replay_platform(origin):
    label = origin.get("platform")
    if label in STANDALONE and "assembly" not in origin:
        return label
    assembly = origin.get("assembly")
    observer = assembly.get("observer") if isinstance(assembly, dict) else None
    require(label in ASSEMBLED and origin.get("card") == "NCD-007"
            and isinstance(observer, dict) and observer.get("card") == "NCD-047"
            and assembly.get("card") == "NCD-047" and assembly.get("platform") == label
            and observer.get("platform") == label
            and all(key in origin and origin[key] == observer.get(key)
                    for key in ("sourceSha", "runId", "attempt"))
            and all(key in origin and origin[key] == assembly.get(key)
                    for key in ("jobId", "hostSha256", "packageSha256", "packageMembers"))
            and assembly.get("host") == origin.get("candidateEntry"),
            "Expected an assembled debugger origin for this platform and observer")
    return label


def linux_attach_retry(platform):
    return platform in ("linux-x64", "linux-arm64")


def shim_name(platform):
    if platform == "windows-x64":
        return "dbgshim.dll"
    return "libdbgshim.dylib" if platform.startswith("macos-") else "libdbgshim.so"


def shim_source(platform):
    if platform == "windows-x64":
        return "windows-toolhelp-modules"
    return "owned-peer-loader-file" if platform.startswith("macos-") else "linux-executable-mappings"


def darwin_adjacent_shim(trace, identity, platform):
    name = shim_name(platform)
    sample = trace["loaded"][name]
    require(trace["source"] == shim_source(platform) and trace["adapterLifetimeCount"] == 1
            and isinstance(sample, dict) and (sample["pid"], sample["birth"]) == tuple(identity)
            and sample["image"] == name and sample["adjacentToAdapter"] is True
            and re.fullmatch(r"[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}", sample["uuid"]),
            "The owned adapter did not prove loading the adjacent stock shim")
