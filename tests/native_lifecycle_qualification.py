"""Emit NCD-037 evidence only after replaying the exact installed lifecycles."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

from . import native_installed_pair as pair
from . import native_lifecycle_managed_evidence as managed_evidence
from .installed_python_reference import DIGEST
from .native_lifecycle_driver import CARD, LABEL, SIDES, compound_scopes
from .native_lifecycle_launch import SHIM_ALTERNATE
from .native_replacement_verify import encoded, frozen, require

CASE_IDS = ("AC-037-1", "AC-037-2")
MAX_INDEXED_MEMBER = 4 * 1024 * 1024
TOOL_SCOPES = {
    "start_debug": ("full", "launch-options", "startup-failure", SHIM_ALTERNATE, "stealth"),
    "attach_debug": ("attach", "mux"),
    "restart_debug": ("full",),
    "stop_debug": ("full", "attach", "mux", "stop-overlap"),
    "terminate_debug": ("owner-tools", "mux"),
    "cleanup_processes": ("owner-tools", "cleanup", "mux"),
    "debug_hygiene_preflight": ("owner-tools",),
    "inspect_debug_launch_compatibility": ("full",),
    "verify_debug_freshness": ("full", "launch-options"),
    "debuggee_activity": ("full", "launch-options"),
    "get_debug_state": ("full", "launch-options", "attach"),
}


def load(path: Path):
    return json.loads(path.read_bytes())


def tools_on_wire(frames: list[dict]) -> dict[str, list[dict]]:
    """Match each public call with its own response, including errors and EOF."""
    by_name: dict[str, list[dict]] = {}
    by_id: dict[int, dict] = {}
    for row in frames:
        direction = row["direction"]
        frame = json.loads(row["text"]) if "text" in row else row
        if direction == "sent" and frame.get("method") == "tools/call":
            request_id = frame["id"]
            require(type(request_id) is int and request_id not in by_id, "Ambiguous tool id")
            call = {"request": frame, "response": None}
            by_id[request_id] = call
            by_name.setdefault(frame["params"]["name"], []).append(call)
        elif (direction == "received" and "method" not in frame
              and type(request_id := frame.get("id")) is int and request_id in by_id
              and (("result" in frame) != ("error" in frame))):
            call = by_id[request_id]
            require(call["response"] is None, "Duplicate tool response")
            call["response"] = frame
    return by_name


def _wire_path(scope: str, side: str) -> Path:
    if scope == "stealth":
        return Path("stealth", f"{side}-positive-wire.json")
    return Path("scopes", scope, "raw", side, "frames.json")


def profile_records(output: Path, platform: str, *, include_stealth: bool = True) -> dict[str, list[dict]]:
    """Use observed calls only after case-specific verdicts have checked their effects."""
    definitions = frozen("catalog")["catalog"]["tools"]
    scope_names = {name for name, _ in compound_scopes(platform)}
    if platform == "windows-x64" and include_stealth:
        scope_names.add("stealth")
    wires = {}
    for scope in sorted(
        scope_names.intersection(name for row in TOOL_SCOPES.values() for name in row)
    ):
        for side, _, _ in SIDES:
            path = _wire_path(scope, side)
            wires[scope, side] = (path.as_posix(), tools_on_wire(load(output / path)))
    records = {}
    for tool, scopes in TOOL_SCOPES.items():
        records[tool] = []
        for option in (None, *definitions[tool]["inputSchema"]["properties"]):
            key = f"tool:{tool}" + (f"/{option}" if option else "")
            samples = {side: {} for side, _, _ in SIDES}
            for scope in scopes:
                if scope not in scope_names:
                    continue
                pair_matches = {}
                for side in samples:
                    path, calls = wires[scope, side]
                    selected = [
                        sample
                        for sample in calls.get(tool, [])
                        if option is None or option in sample["request"]["params"]["arguments"]
                    ]
                    if selected:
                        pair_matches[side] = {"wire": path, "exchanges": selected}
                if len(pair_matches) == len(SIDES):
                    for side, matches in pair_matches.items():
                        samples[side][scope] = matches
            actual, reference = (samples[label] for label in ("candidate", "reference"))
            require(
                bool(actual) and actual.keys() == reference.keys(),
                f"No paired explicit call: {key}",
            )
            records[tool].append(
                {
                    "id": key,
                    "observed": f"{platform}: {tool} in {', '.join(actual)}",
                    "request": {
                        scope: [sample["request"] for sample in row["exchanges"]]
                        for scope, row in actual.items()
                    },
                    "reference": reference,
                    "actual": actual,
                }
            )
    return records


def retain_indexed_trace(path: Path, content: dict, *, store: bool) -> None:
    data = encoded(content) + b"\n"
    require(len(data) <= MAX_INDEXED_MEMBER, f"Oversized indexed trace: {path.name}")
    if store:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(data)
    else:
        with path.open("rb") as stream:
            require(stream.read(len(data) + 1) == data,
                    f"Trace differs from its authentic raw evidence: {path.name}")


def assemble(output: Path, identity: dict, *, store: bool) -> dict:
    from .native_lifecycle_acceptance_launch import prove_launch
    from .native_lifecycle_acceptance_ownership import prove_ownership
    from .native_lifecycle_port_custody import verify_port_custody

    header = {
        field: identity[field] for field in ("card", "sourceSha", "platform", "packageSha256")
    }
    require(
        identity["card"] == CARD and identity["journey"] == "compound",
        "Only the exact compound inventory can qualify the card",
    )
    summary = load(output / "summary.json")
    require(
        summary["identity"] == identity
        and summary["complete"] is True
        and summary["diagnostic"] is True
        and summary["receipt"] is None,
        "The diagnostic inventory is missing or incomplete",
    )
    managed_evidence.verify(output / "managed", identity)
    launch = prove_launch(output, identity)
    ownership = prove_ownership(output, identity)
    gaps = launch["gaps"] + ownership["gaps"]
    if identity["platform"] == "windows-x64":
        from .native_lifecycle_acceptance_stealth import prove_stealth

        stealth = prove_stealth(output, identity)
        gaps += stealth["gaps"]
        for key in ("request", "reference", "actual"):
            launch[key]["stealth"] = stealth[key]
    require(not gaps, f"Required lifecycle behavior was not covered: {gaps}")
    ports = verify_port_custody(output, identity)
    ownership["request"]["portCustodyScopes"] = list(ports["candidate"])
    ownership["actual"]["portCustody"] = ports["candidate"]
    ownership["reference"]["portCustody"] = ports["reference"]

    def retain(name: str, records: list[dict]) -> list[dict]:
        retain_indexed_trace(output / name, {**header, "records": records}, store=store)
        return [
            {
                "id": row["id"],
                "status": "PRODUCT_WORKS",
                "source": name,
                "observed": row["observed"],
            }
            for row in records
        ]

    def case(key: str, text: str, proof: dict):
        return {
            "id": key,
            "observed": text,
            **{name: proof[name] for name in ("request", "reference", "actual")},
        }

    cases = retain(
        "traces/lifecycle-cases.json",
        [
            case(
                CASE_IDS[0],
                "Owned launches, loaded shims, restarts, freshness and scoped attachment",
                {
                    name: {"launch": launch[name], "attach": ownership[name]["attach"]}
                    if name != "request"
                    else {**launch[name], "attach": "attach_debug"}
                    for name in ("request", "reference", "actual")
                },
            ),
            case(
                CASE_IDS[1],
                "Owned and foreign process isolation, failures, retry and stop/cancel/EOF",
                ownership,
            ),
        ],
    )
    profiles = [
        row
        for tool, records in profile_records(output, identity["platform"]).items()
        for row in retain(f"traces/{tool}.json", records)
    ]
    retain_indexed_trace(output / "profiles.json", {**header, "rows": profiles}, store=store)
    return {
        **header,
        **{field: identity[field] for field in ("runId", "attempt", "jobId", "hostSha256")},
        "coverage": {"tools": list(TOOL_SCOPES), "prompts": [], "resources": []},
        "artifact": f"{CARD}-{identity['platform']}-{identity['runId']}-{identity['attempt']}",
        "packageFile": identity["package"],
        "packageArtifact": f"package-{CARD}-{identity['platform']}-{identity['runId']}-{identity['attempt']}",
        "ownedCleanup": True,
        "cases": cases,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("assemble", "receipt"))
    parser.add_argument("platform", choices=tuple(pair.RUNNERS))
    parser.add_argument("job_id", type=int)
    args = parser.parse_args()
    run, attempt = (int(os.environ[key]) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    source = os.environ["GITHUB_SHA"]
    pair.admission(
        CARD,
        args.platform,
        Path(__file__).resolve().parent.parent,
        source,
        run_id=run,
        attempt=attempt,
        owned_children=0,
    )
    require(
        os.environ.get("GITHUB_JOB") == "lifecycle" and args.job_id > 0,
        "Not the active lifecycle job",
    )
    output = pair.owned_evidence(LABEL, args.platform, run, attempt)
    identity = load(output / "identity.json")
    require(
        all(
            identity[field] == value
            for field, value in {
                "sourceSha": source,
                "platform": args.platform,
                "runId": run,
                "attempt": attempt,
                "jobId": args.job_id,
                "wheelSha256": DIGEST,
            }.items()
        ),
        "The installed inventory differs from this exact job, platform or pinned wheel",
    )
    packages = output / "packages"
    (package,) = packages.glob("*.zip")
    host = pair.HOSTS[args.platform]
    require(
        package.name == identity["package"]
        and pair.sha256(package) == identity["packageSha256"]
        and pair.packaged_host_sha(package, host) == identity["hostSha256"],
        "The recorded lifecycle inputs do not match the actual package",
    )
    result = assemble(output, identity, store=args.phase == "assemble")
    if args.phase == "receipt":
        digest = os.environ.get("NCD037_ARCHIVE_DIGEST", "").removeprefix("sha256:")
        package_digest = os.environ.get("NCD037_PACKAGE_ARCHIVE_DIGEST", "").removeprefix("sha256:")
        require(re.fullmatch(r"[0-9a-f]{64}", package_digest) is not None,
                "Missing uploaded candidate package digest")
        require(
            re.fullmatch(r"[0-9a-f]{64}", digest) is not None, "Missing uploaded artifact digest"
        )
        print(
            "NATIVE_REPLACEMENT_EVIDENCE "
            + json.dumps({**result, "archiveSha256": digest, "packageArchiveSha256": package_digest}, separators=(",", ":"))
        )


if __name__ == "__main__":
    main()
