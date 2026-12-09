"""Write the archive index used by the independent installed-product verifier."""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from .native_replacement_verify import encoded, require

TRACE_LIMIT = 4 * 1024**2
TRACE_BUDGET = 64 * 1024**2
GROUP = re.compile(r"[A-Za-z0-9_-]+")
DIGEST = re.compile(r"[0-9a-f]{64}")


def write_index(
    output: Path,
    header: Mapping,
    groups: Mapping[str, Sequence[Mapping]],
    *,
    profiles: Sequence[str],
    cases: Sequence[str],
) -> list[dict]:
    """Index a complete set of replayed profiles and cases and return the case locators."""
    required = set((*profiles, *cases))
    require(len(profiles) + len(cases) == len(required), "Duplicate expected evidence row")
    entries, traces = {}, {}
    for group, records in groups.items():
        require(
            isinstance(group, str) and GROUP.fullmatch(group) is not None,
            "Invalid evidence group ID",
        )
        require(bool(records), f"No replayed originals for {group}")
        path = f"traces/{group}.json"
        for record in records:
            ident = record.get("id")
            require(
                isinstance(ident, str) and ident not in entries,
                f"Duplicate or missing evidence ID: {ident}",
            )
            require(record.get("status") == "PRODUCT_WORKS", f"Replay did not prove {ident}")
            observed = record.get("observed")
            require(
                isinstance(observed, str) and observed.strip(), f"Missing observation for {ident}"
            )
            for side in ("request", "reference", "actual"):
                require(
                    isinstance(record.get(side), Mapping) and bool(record[side]),
                    f"Missing {side} for {ident}",
                )
            entries[ident] = {
                "id": ident,
                "observed": observed,
                "status": "PRODUCT_WORKS",
                "source": path,
            }
        traces[path] = {**header, "records": records}
    missing = required - entries.keys()
    extra = entries.keys() - required
    require(
        not missing and not extra,
        f"Missing rows: {sorted(missing)[:6]}; unexpected: {sorted(extra)[:6]}",
    )
    payload = encoded({**header, "rows": [entries[ident] for ident in profiles]})
    require(len(payload) <= TRACE_LIMIT, "Oversized evidence index")
    (output / "traces").mkdir(parents=True)
    remaining = TRACE_BUDGET
    for name, trace in traces.items():
        raw = encoded(trace)
        remaining -= len(raw)
        require(len(raw) <= TRACE_LIMIT and remaining >= 0, f"Oversized trace: {name}")
        with (output / name).open("xb") as stream:
            stream.write(raw)
    with (output / "profiles.json").open("xb") as stream:
        stream.write(payload)
    return [entries[ident] for ident in cases]


def link_upload(receipt: Mapping, evidence_digest: str, package_digest: str) -> dict:
    """Attach the two archive digests from the registered artifact uploads."""
    require(
        all(
            isinstance(value, str) and DIGEST.fullmatch(value) is not None
            for value in (evidence_digest, package_digest)
        ),
        "Missing exact artifact upload digest",
    )
    require(
        receipt.get("packageArtifact") == f"package-{receipt['artifact']}",
        "Wrong package artifact locator",
    )
    return {**receipt, "archiveSha256": evidence_digest, "packageArchiveSha256": package_digest}
