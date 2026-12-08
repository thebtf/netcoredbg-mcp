"""Qualify the nine durable smoke calls from a single installed bundle per runner."""

import argparse
import asyncio
import json
import os
import re
from pathlib import Path

from . import native_output_parity as parity
from .native_inspection_runner import tool_body
from .native_install_runner import admit, prepare, require, save, sha256

CARD = "NCD-045"
PROFILES = {
    "runtime_smoke_start": {"plan": "start-held-run"},
    "runtime_smoke_stop": {"run_id": "stop-owned-held-run"},
    "runtime_smoke_mark_event_cursor": {
        "run_id": "implicit-source-defaults", "agent_mode": "implicit-source-defaults",
        "include_debug_output": "explicit-source-defaults", "include_app_diagnostics": "explicit-source-defaults",
        "include_trace_source": "explicit-trace-exclusion",
    },
    "runtime_smoke_get_event_delta": {
        "cursor": "live-source-page-0", "event_limit": "live-source-page-0", "agent_mode": "compact-cursor-read",
    },
    "runtime_smoke_tail_events": {"run_id": "tail-held-run", "after_cursor": "bounded-tail", "limit": "bounded-tail"},
    "runtime_smoke_wait_for_result": {
        "run_id": "wait-after-release", "timeout_ms": "wait-after-release", "poll_interval_ms": "zero-wait-held",
        "after_cursor": "zero-wait-held", "event_limit": "zero-wait-held", "agent_mode": "zero-wait-held",
    },
    "runtime_smoke_get_result": {"run_id": "get-original-verdict"},
    "runtime_smoke_evidence_bundle": {
        "run_id": "get-original-bundle", "after_cursor": "bounded-bundle", "event_limit": "bounded-bundle",
        "agent_mode": "bounded-bundle",
    },
    "runtime_smoke_cleanup_contract": {"": "cleanup-after-stop"},
}


def load(path):
    return json.loads(path.read_bytes())


class InstalledExchange:
    def __init__(self, evidence, directory):
        self.directory = directory
        self.observation = load(evidence / directory / "observation.json")
        cleanup = self.observation["cleanup"]
        require(self.observation["exit"] == 0 and self.observation["eof"] is True
                and self.observation["forced"] is False and self.observation["failure"] is None
                and cleanup["complete"] is True and cleanup["remaining"] == [],
                f"{directory}: original fixture or MCP peer did not drain")
        self.wire = f"{directory}/frames.json"
        original = evidence / self.wire
        self.digest = sha256(original)
        self.requests, self.replies = {}, {}
        for frame in load(original):
            body = json.loads(frame["text"])
            if "id" not in body:
                continue
            index = self.requests if frame["direction"] == "sent" else self.replies
            key = body["id"]
            require(type(key) is int and key not in index, f"{directory}: ambiguous original wire id")
            index[key] = body
        require(self.requests.keys() == self.replies.keys(), f"{directory}: original call has no matching reply")

    def schemas(self):
        schemas = {}
        for key, request in self.requests.items():
            if request.get("method") != "tools/list":
                continue
            for item in self.replies[key]["result"]["tools"]:
                name = item["name"]
                if name in PROFILES:
                    require(name not in schemas, f"{self.directory}: duplicate advertised tool {name}")
                    schemas[name] = item["inputSchema"]
        require(schemas.keys() == PROFILES.keys(), f"{self.directory}: missing installed durable smoke tools")
        return schemas

    def call(self, label, tool=None, operand="", *, refusal=False):
        ids = [key for name, key in self.observation["calls"].items() if name.partition(":")[2] == label]
        require(len(ids) == 1, f"{self.directory}: expected one original call labelled {label}")
        key = ids[0]
        request = self.requests[key]
        params = request["params"]
        arguments = params["arguments"]
        body = tool_body(self.replies[key])
        require(request["method"] == "tools/call" and (tool is None or params["name"] == tool)
                and (not operand or operand in arguments)
                and (("error" in body and "data" not in body) if refusal else "data" in body and "error" not in body),
                f"{self.directory}: the observed request or response does not match {label}")
        return {"wire": self.wire, "wireSha256": self.digest, "requestId": key, "arguments": arguments}


def profile_records(candidate, reference):
    left, right = candidate.schemas(), reference.schemas()
    for tool, labels in PROFILES.items():
        label = next(iter(labels.values()))
        yield profile_record(candidate, reference, tool, "", label)
        actual, frozen = left[tool], right[tool]
        properties, baseline = actual["properties"], frozen["properties"]
        require(properties.keys() == baseline.keys() == labels.keys() - {""}
                and set(actual.get("required", ())) == set(frozen.get("required", ())),
                f"Advertised operands differ from the installed wheel: {tool}")
        defaults = {key: value["default"] for key, value in baseline.items() if "default" in value}
        require({key: value["default"] for key, value in properties.items() if "default" in value} == defaults,
                f"Advertised defaults differ from the installed wheel: {tool}")
        for operand, probe in labels.items():
            if operand:
                yield profile_record(candidate, reference, tool, operand, probe)


def profile_record(candidate, reference, tool, operand, label):
    name = f"{tool}/{operand}" if operand else tool
    return {"id": f"tool:{name}", "observed": f"Both installed peers accepted {name} in {label}.",
            "request": {"tool": tool, "call": label, **({"operand": operand} if operand else {})},
            "reference": reference.call(label, tool, operand), "actual": candidate.call(label, tool, operand)}


def cases(evidence, candidate, reference, owner):
    original = ("start-held-run", "implicit-source-defaults", "explicit-trace-exclusion", "live-source-page-0",
                "tail-held-run", "wait-after-release", "get-original-verdict", "get-original-bundle")
    controls = ("plain-wait-deadline", "zero-wait-held", "stop-owned-held-run", "fetch-stopped-run",
                "tail-stopped-run", "bounded-tail", "bounded-bundle", "cleanup-after-stop")
    require(all(peer.observation["fixture"]["cursors"]["pageCount"] > 1 for peer in (candidate, reference)),
            "Neither lifecycle-only output nor one empty page can prove original source paging")
    own = ("same-owner-actual-token", "cancel-only-the-held-plan", "retrieve-stopped-original",
           "actual-original-token-after-replacement", "wait-for-real-cleanup-refusal",
           "same-owner-confirmed-cleanup-recovery")
    retired = load(evidence / owner.directory / "retired-host-observation.json")
    owner_run = owner.observation["fixture"]
    require(owner_run["original"]["liveBeforeStop"] != owner_run["replacement"]["liveBeforeStop"]
            and retired["forced"] is False and retired["exit"] == 0
            and retired["reply"]["run_id"] == owner_run["stoppedRunId"]
            and retired["reply"]["status"] == "FAIL", "Original owner/replacement/EOF evidence is not disjoint")
    return [
        {"id": "AC-045-1", "observed": "The held console published independent output, a trace hit, and JSON. Bounded pages retained those entries and the original run completed.",
         "request": {"journey": parity.cursors.JOURNEY, "calls": original},
         "reference": {label: reference.call(label) for label in original},
         "actual": {label: candidate.call(label) for label in original}},
        {"id": "AC-045-2", "observed": "A live wait did not cancel the run. Only the owner stopped it and recovered cleanup; the replacement process and retired host boundaries held.",
         "request": {"journeys": [parity.cursors.JOURNEY, parity.custody.JOURNEY], "calls": [*controls, *own]},
         "reference": {"calls": {label: reference.call(label) for label in controls},
                       "waitClock": f"{reference.directory}/cursor-wait-clock.json"},
         "actual": {"paired": {label: candidate.call(label) for label in controls},
                    "waitClock": f"{candidate.directory}/cursor-wait-clock.json",
                    "owner": {label: owner.call(label) for label in own},
                    "foreign": {label: owner.call(label, refusal=True)
                                for label in ("foreign-actual-token", "foreign-cleanup-refusal")},
                    "retiredWire": f"{owner.directory}/retired-host-frames.json"}},
    ]


def trace_index(evidence, identity, name, records):
    source = f"traces/{name}.json"
    save(evidence / source, {**identity, "records": records})
    return [{"id": row["id"], "observed": row["observed"], "status": "PRODUCT_WORKS", "source": source}
            for row in records]


def verify(evidence, identity):
    candidate = InstalledExchange(evidence, "sources/candidate")
    reference = InstalledExchange(evidence, "sources/reference")
    owner = InstalledExchange(evidence, "ownership/candidate")
    case_records = cases(evidence, candidate, reference, owner)
    profiles = list(profile_records(candidate, reference))
    (evidence / "traces").mkdir()
    save(evidence / "profiles.json", {**identity, "rows": trace_index(evidence, identity, "profiles", profiles)})
    save(evidence / "cases.json", {**identity, "rows": trace_index(evidence, identity, "criteria", case_records)})


def identity(inputs):
    return {"card": CARD, **{key: inputs[key] for key in ("sourceSha", "platform", "packageSha256")}}


async def capture(platform):
    root, inputs = prepare(platform, parity.FIXTURE, qualification_zip=True)
    evidence = root / "evidence"
    prepared = await parity.prepare_smoke_inputs(root, inputs, platform, Path(inputs["host"]), Path(inputs["buildSdk"]))
    failures = []
    for cell, journey in (("sources", parity.cursors.JOURNEY), ("ownership", parity.custody.JOURNEY)):
        destination = evidence / cell
        destination.mkdir()
        failures.extend(await parity.observe_cells(root / cell, destination, inputs, prepared, journey,
                                                   discover_tools=cell == "sources"))
    require(not failures, "; ".join(failures))
    verify(evidence, identity(inputs))


def emit(platform):
    evidence = admit(platform) / "evidence"
    inputs = load(evidence / "inputs.json")
    cases_index = load(evidence / "cases.json")
    package = Path(inputs["package"])
    binding = identity(inputs)
    require(binding == {key: cases_index[key] for key in binding}
            and binding["sourceSha"] == os.environ["GITHUB_SHA"] and binding["platform"] == platform
            and sha256(package) == binding["packageSha256"]
            and sha256(Path(inputs["host"])) == inputs["hostSha256"]
            and sha256(Path(inputs["server"])) == inputs["serverSha256"],
            "Installed package, application, or case index changed")
    run, attempt, job = (int(os.environ[name]) for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "NCD045_JOB_ID"))
    artifact = f"{CARD}-{platform}-{run}-{attempt}"

    def digest(env):
        value = os.environ[env].removeprefix("sha256:")
        require(re.fullmatch(r"[0-9a-f]{64}", value), f"Missing exact artifact digest: {env}")
        return value

    receipt = {**binding, "runId": run, "attempt": attempt, "jobId": job, "ownedCleanup": True,
               "hostSha256": inputs["hostSha256"], "packageMembers": inputs["packageMembers"],
               "coverage": {"tools": list(PROFILES), "prompts": [], "resources": []}, "cases": cases_index["rows"],
               "artifact": artifact, "archiveSha256": digest("NCD045_EVIDENCE_DIGEST"),
               "packageArtifact": f"package-{artifact}", "packageFile": package.name,
               "packageArchiveSha256": digest("NCD045_PACKAGE_DIGEST")}
    print("NATIVE_REPLACEMENT_EVIDENCE", json.dumps(receipt, separators=(",", ":")))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=parity.PLATFORMS)
    parser.add_argument("--receipt", action="store_true")
    options = parser.parse_args()
    if options.receipt:
        emit(options.platform)
    else:
        asyncio.run(capture(options.platform))
