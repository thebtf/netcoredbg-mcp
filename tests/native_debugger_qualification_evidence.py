"""The complete original non-UI, non-smoke index for the installed debugger pair."""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from .installed_python_reference import DIGEST as WHEEL_DIGEST
from .native_debugger_qualification_pair import CARD, PLATFORMS
from .native_installed_pair import LINUX_HELPERS
from .native_qualification_evidence import DIGEST, TRACE_BUDGET, TRACE_LIMIT, write_index
from .native_replacement_verify import frozen, require

CASES = ("AC-007-1", "AC-007-2")


def required_profiles() -> tuple[str, ...]:
    catalog = frozen("catalog")["catalog"]
    result = []
    for name, definition in catalog["tools"].items():
        if name.startswith(("ui_", "runtime_smoke_")) or name == "run_runtime_smoke":
            continue
        result.append(f"tool:{name}")
        result.extend(f"tool:{name}/{field}" for field in definition["inputSchema"]["properties"])
    for name, definition in catalog["prompts"].items():
        result.append(f"prompt:{name}")
        result.extend(f"prompt:{name}/{arg['name']}" for arg in definition["arguments"])
    result.extend(f"resource:{uri}" for uri in catalog["resources"])
    return tuple(result)


def _structured_budget(output: Path) -> None:
    left = TRACE_BUDGET
    for member in output.rglob("*"):
        if member.suffix.lower() in (".json", ".jsonl") and member.is_file():
            size = member.stat().st_size
            require(size <= TRACE_LIMIT, f"Oversized structured debugger original: {member.name}")
            left -= size
            require(left >= 0, "Structured debugger originals exceed the aggregate budget")


def receipt(
    output: Path, origin: Mapping, groups: Mapping[str, Sequence[Mapping]], *, owned_cleanup: bool
) -> dict:
    platform = origin.get("platform")
    require(
        origin.get("card") == CARD
        and "assembly" not in origin
        and origin.get("scope") == "qualification"
        and platform in PLATFORMS,
        "Wrong installed debugger qualification",
    )
    require(owned_cleanup is True, "Owned cleanup was not proved")
    require(origin.get("wheelSha256") == WHEEL_DIGEST, "Wrong installed Python reference")
    source = origin.get("sourceSha")
    require(
        isinstance(source, str) and re.fullmatch(r"[0-9a-f]{40}", source) is not None,
        "Wrong source identity",
    )
    ids = {label: origin.get(label) for label in ("runId", "attempt", "jobId")}
    require(
        all(type(value) is int and value > 0 for value in ids.values()),
        "Missing hosted run identity",
    )
    digests = {label: origin.get(label) for label in (
        "hostSha256", "packageSha256", "referenceEntrySha256",
    )}
    require(
        all(
            isinstance(value, str) and DIGEST.fullmatch(value) is not None
            for value in digests.values()
        ),
        "Missing exact installed entry or native package digest",
    )
    entries = {label: origin.get(label) for label in ("candidateEntry", "referenceEntry")}
    require(
        all(isinstance(value, str) and value.strip() for value in entries.values())
        and len(set(entries.values())) == 2,
        "Missing distinct installed debugger entry paths",
    )
    names = {"NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll"}
    names.update(("libcoreclr.so", *LINUX_HELPERS) if platform == "linux-x64" else ("coreclr.dll",))
    members = origin.get("packageMembers")
    require(
        isinstance(members, dict)
        and members.keys() == names
        and all(
            isinstance(value, str) and DIGEST.fullmatch(value) is not None
            for value in members.values()
        ),
        "Wrong exact native package members",
    )
    header = {
        "card": CARD,
        "sourceSha": source,
        "platform": platform,
        "packageSha256": digests["packageSha256"],
    }
    cases = write_index(output, header, groups, profiles=required_profiles(), cases=CASES)
    _structured_budget(output)
    artifact = f"{CARD}-{platform}-{ids['runId']}-{ids['attempt']}"
    return {
        **header,
        **ids,
        **entries,
        "hostSha256": digests["hostSha256"],
        "referenceEntrySha256": digests["referenceEntrySha256"],
        "ownedCleanup": True,
        "coverage": {"tools": [], "prompts": [], "resources": []},
        "artifact": artifact,
        "packageArtifact": f"package-{artifact}",
        "packageFile": f"netcoredbg-mcp-native-{platform}.zip",
        "packageMembers": members,
        "cases": cases,
    }
