"""Assemble the NCD-006 evidence index and receipt from replayed originals.

A coordinator calls :func:`write_evidence` with the exact run/package identity and the
replayed records grouped by stable group ID, then :func:`link_upload` once the evidence
archive is uploaded::

    receipt = write_evidence(output, stamp, groups, owned_cleanup=cleaned)
    print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps(link_upload(receipt, digest, package_digest)))

The archive indexes one row per frozen ``tool:<name>`` and ``tool:<name>/<property>`` of
the 55 released UI tools, and one row per acceptance case in its own group. Records
arrive with the caller's replay verdict. This unit refuses any record not proved
and checks the exact frozen row and group identities. The receipt echoes the manifest, whose NCD-006 coverage lists no tools, prompts
or resources, so those three arrays stay empty while the 273 catalog rows live in
``profiles.json``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from .native_replacement_verify import encoded, frozen, require, save

__all__ = ["CARD", "CASES", "MEMBERS", "PLATFORM", "link_upload", "write_evidence"]

CARD = "NCD-006"
PLATFORM = "windows-x64"
CASES = ("AC-006-1", "AC-006-2")
PACKAGE = f"netcoredbg-mcp-native-{PLATFORM}.zip"
MEMBERS = ("NetCoreDbg.Mcp.Stateless.dll", "coreclr.dll", "bridge/FlaUIBridge.exe")
DIGEST = re.compile(r"[0-9a-f]{64}")
SOURCE = re.compile(r"[0-9a-f]{40}")
LOCATOR = re.compile(r"traces/[A-Za-z0-9_/-]+\.json")
TRACE_LIMIT = 4 * 1024**2
TRACE_BUDGET = 64 * 1024**2


def write_evidence(
    output: Path, stamp: Mapping, groups: Mapping[str, Sequence[Mapping]], *, owned_cleanup: bool
) -> dict:
    """Write the index and one trace per group, refusing anything but the frozen rows."""
    require(owned_cleanup is True, "owned cleanup was not proved")
    if stamp.get("card") != CARD or stamp.get("platform") != PLATFORM:
        raise ValueError("wrong qualification cell")
    source = stamp.get("sourceSha")
    if not isinstance(source, str) or not SOURCE.fullmatch(source):
        raise ValueError("wrong qualification source")
    run_id, attempt, job_id = stamp.get("runId"), stamp.get("attempt"), stamp.get("jobId")
    if not all(type(value) is int and value > 0 for value in (run_id, attempt, job_id)):
        raise ValueError("missing qualification run identity")
    for label in ("hostSha256", "packageSha256"):
        value = stamp.get(label)
        if not isinstance(value, str) or not DIGEST.fullmatch(value):
            raise ValueError(f"missing package identity: {label}")
    members = stamp.get("packageMembers")
    if not isinstance(members, dict):
        raise ValueError("missing package member digest map")
    if set(members) != set(MEMBERS) or not all(
        isinstance(value, str) and DIGEST.fullmatch(value) for value in members.values()
    ):
        raise ValueError("wrong package member digest map")

    required: list[str] = list(CASES)
    for name, definition in frozen("catalog")["catalog"]["tools"].items():
        if name.startswith("ui_"):
            required.append(f"tool:{name}")
            required.extend(
                f"tool:{name}/{field}" for field in definition["inputSchema"]["properties"]
            )

    if not isinstance(groups, Mapping) or not groups:
        raise ValueError("no replayed evidence groups")
    locators = {}
    owner = {}
    observed = {}
    for group, records in groups.items():
        require(isinstance(group, str) and bool(group), "no stable group ID")
        locator = "traces/" + group.replace(":", "-").replace("/", "-") + ".json"
        require(
            bool(LOCATOR.fullmatch(locator)) and "//" not in locator,
            f"invalid group locator for {group}",
        )
        require(locator not in locators.values(), f"duplicate group locator: {locator}")
        locators[group] = locator
        if not isinstance(records, Sequence) or isinstance(records, (str, bytes)) or not records:
            raise ValueError(f"no replayed records for {group}")
        for record in records:
            require(isinstance(record, Mapping), f"invalid record in {group}")
            ident = record.get("id")
            require(isinstance(ident, str) and bool(ident), f"missing record ID in {group}")
            require(
                group not in CASES or ident == group,
                f"catalog row inside an acceptance group: {ident}",
            )
            require(ident not in owner, f"duplicate evidence ID: {ident}")
            require(record.get("status") == "PRODUCT_WORKS", f"replay did not prove {ident}")
            require(
                isinstance(record.get("observed"), str) and bool(record["observed"].strip()),
                f"missing observation: {ident}",
            )
            for side in ("request", "reference", "actual"):
                require(
                    isinstance(record.get(side), Mapping) and bool(record[side]),
                    f"missing {side} for {ident}",
                )
            owner[ident] = locator
            observed[ident] = record["observed"]
    for case in CASES:
        require(
            owner.get(case) == locators.get(case),
            f"acceptance case outside its own group: {case}",
        )
    missing = [ident for ident in required if ident not in owner]
    extra = sorted(set(owner) - set(required))
    require(not missing and not extra, f"missing rows: {missing[:5]}; unexpected: {extra[:5]}")

    header = {
        "card": CARD,
        "sourceSha": source,
        "platform": PLATFORM,
        "packageSha256": stamp.get("packageSha256"),
    }
    pending = {}
    budget = TRACE_BUDGET
    for group, records in groups.items():
        trace = {**header, "records": [dict(record) for record in records]}
        size = len(encoded(trace))
        require(size <= TRACE_LIMIT, f"oversized trace for {group}")
        budget -= size
        require(budget >= 0, "trace indexes exceed the evidence budget")
        pending[locators[group]] = trace

    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    (output / "traces").mkdir(exist_ok=True)
    for locator, trace in pending.items():
        save(output / locator, trace)
    rows = [
        {
            "id": ident,
            "source": owner[ident],
            "observed": observed[ident],
            "status": "PRODUCT_WORKS",
        }
        for ident in required
        if ident not in CASES
    ]
    index = {**header, "rows": rows}
    require(len(encoded(index)) <= TRACE_LIMIT, "oversized evidence index")
    save(output / "profiles.json", index)

    artifact = f"{CARD}-{PLATFORM}-{run_id}-{attempt}"
    cases = [
        {
            "id": ident,
            "source": owner[ident],
            "observed": observed[ident],
            "status": "PRODUCT_WORKS",
        }
        for ident in CASES
    ]
    return {
        **header,
        "runId": run_id,
        "attempt": attempt,
        "jobId": job_id,
        "hostSha256": stamp.get("hostSha256"),
        "coverage": {"tools": [], "prompts": [], "resources": []},
        "ownedCleanup": True,
        "artifact": artifact,
        "packageArtifact": f"package-{artifact}",
        "packageFile": PACKAGE,
        "packageMembers": dict(members),
        "cases": cases,
    }


def link_upload(receipt: Mapping, archive_sha256: str, package_archive_sha256: str) -> dict:
    """Link both registered upload digests only after both archives exist."""
    require(
        isinstance(receipt, Mapping)
        and receipt.get("card") == CARD
        and receipt.get("platform") == PLATFORM,
        "wrong qualification receipt",
    )
    require(
        receipt.get("artifact")
        == f"{CARD}-{PLATFORM}-{receipt.get('runId')}-{receipt.get('attempt')}",
        "receipt does not name its run",
    )
    require(
        isinstance(archive_sha256, str) and bool(DIGEST.fullmatch(archive_sha256)),
        "missing uploaded archive digest",
    )
    require(
        isinstance(package_archive_sha256, str) and bool(DIGEST.fullmatch(package_archive_sha256)),
        "missing uploaded package digest",
    )
    require(receipt.get("packageArtifact") == f"package-{receipt['artifact']}", "wrong package upload locator")
    return {**receipt, "archiveSha256": archive_sha256, "packageArchiveSha256": package_archive_sha256}
