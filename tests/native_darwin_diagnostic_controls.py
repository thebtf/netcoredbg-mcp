"""Exercise explicit app_diagnostics waits over an installed POSIX stdio peer."""

from __future__ import annotations

import asyncio
import json
from os import link
from uuid import uuid4

from . import native_posix_smoke_controls as controls
from .native_install_runner import require

CONDITION = "$.observations[0].value.ready"
MISSING = "diagnostic JSON not observed"
INVALID_PATH = "diagnostic JSON path is invalid"
UNREADABLE = "diagnostic JSON is not readable"
REQUIRED_TOOLS = {controls.START, controls.BUNDLE, controls.WAIT, controls.RESULT,
                  controls.STOP, controls.DELTA, controls.CLEAN, controls.plans.STATE}


def plan(path, scenario, timeout, *, condition=False):
    value = controls.held_plan(path)
    value["name"] = f"darwin-diagnostic-{scenario}"
    source = value["cases"][0]["transitions"][0]["probes"][0]["wait_json"]
    source["timeout_ms"] = timeout
    if condition:
        source["condition"] = {"jsonpath": CONDITION, "expected": True}
    return value


def admission(result):
    run = controls.plans.run_id_of(result)
    require(isinstance(run, str) and bool(run) and controls.state.active_result(result, run),
            f"explicit app_diagnostics wait was not admitted: {result.get('reason')}")
    return run


def terminal_probe(packet, run):
    require(packet.get("run_id") == run and packet.get("final") is True,
            "diagnostic result did not belong to the completed run")
    controls.require_clean_terminal(packet)
    case, = packet["cases"]
    transition, = case["transitions"]
    probe, = transition["probes"]["after"]
    require(case["id"] == "pending" and transition["id"] == "hold"
            and probe["kind"] == "app_diagnostics" and probe["name"] == "pending",
            "diagnostic result lost its request origin")
    return probe


def require_observed(probe, requested, resolved, document, modified, *, delayed=False):
    value = probe["value"]
    source = value["wait_json"]
    manifest, = value["manifest"]["sources"]
    require(probe["status"] == "PASS" and source.get("observed") is True
            and source.get("path") == str(requested) and source.get("matched_path") == str(resolved)
            and source.get("cursor") == {"mtime_ns": modified, "name": resolved.name}
            and value.get("observations") == document["observations"]
            and manifest.get("classification") == "APP_DIAGNOSTICS_OBSERVED",
            "diagnostic reply did not come from the published fixture")
    if delayed:
        require(source["polls"] >= 2 and source.get("condition") == {
            "jsonpath": CONDITION, "expected": True, "value": True, "matched": True,
        }, "a pre-publication condition was accepted")


def require_denied(probe, reason, marker=None):
    value = probe["value"]
    source = value["wait_json"]
    require(probe["status"] == "BLOCKED" and probe.get("reason") == reason and source.get("observed") is False
            and not source.get("matched_path") and not source.get("cursor") and value.get("observations") == []
            and (marker is None or marker not in json.dumps(probe)), "a refused diagnostic exposed the file")


async def capture(peer, project, folder, record, *, side):
    """Use a fresh already-connected peer and private project; caller owns EOF and process witnesses."""
    require(side in ("reference", "candidate") and REQUIRED_TOOLS <= set(peer.tools), "missing installed diagnostic controls")
    wire = controls.Live(peer, record)
    publications = record["diagnosticPublications"] = {}
    outcomes = record["diagnosticOutcomes"] = {}
    boundaries = record["diagnosticScopeBoundaries"] = {}
    marker = uuid4().hex

    def publish(path, label, *, ready=True, replace=False):
        doc = {"observations": [{"status": "PASS", "value": {"marker": f"{marker}-{label}", "ready": ready}}]}
        payload = json.dumps(doc).encode("utf-8")
        target = path.with_suffix(".next") if replace else path
        with target.open("xb") as output:
            output.write(payload)
        if replace:
            target.replace(path)
        resolved = path.resolve(strict=True)
        mtime = resolved.stat().st_mtime_ns
        with (folder / f"{label}.json").open("xb") as output:
            output.write(payload)
        publications[label] = {"path": str(path), "resolved": str(resolved), "mtime_ns": mtime}
        return resolved, doc, mtime

    async def start(label, path, timeout=0, *, condition=False):
        return admission(await wire.call(label + "-start", controls.START, plan=plan(path, label, timeout, condition=condition)))

    async def result(label, run):
        waited = await wire.call(label + "-wait", controls.WAIT, run_id=run, timeout_ms=8000)
        require(waited.get("run_id") == run and waited.get("final") is True, "wait did not finish its diagnostic run")
        controls.require_clean_terminal(waited)
        probe = terminal_probe(await wire.call(label + "-result", controls.RESULT, run_id=run), run)
        outcomes[label] = {"status": probe["status"], "reason": probe.get("reason")}
        return probe

    async def wait_for_progress(label, run, *, initial=None):
        async with asyncio.timeout(6):
            index = 0
            while True:
                current = await wire.call(f"{label}-progress-{index}", controls.BUNDLE, run_id=run)
                require(controls.state.active_result(current, run), "diagnostic wait stopped before the controlled action")
                source = current["event_cursor"].get("sources", {}).get("app_diagnostics", {})
                if source.get("entry_count"):
                    if initial is None:
                        return
                    delta = await wire.call(f"{label}-condition-{index}", controls.DELTA,
                                           cursor={"run_id": run, "after_cursor": 0,
                                                   "sources": {"app_diagnostics": {"after_index": 0,
                                                                                  "entry_count": source["entry_count"]}}})
                    for entry in delta.get("source_deltas", {}).get("app_diagnostics", {}).get("entries", []):
                        metadata = entry.get("progress", {}).get("metadata", {})
                        if metadata.get("candidate_observed") is True and metadata.get("condition", {}).get("matched") is False:
                            path, _, modified = initial
                            require(metadata.get("matched_path") == str(path) and metadata.get("cursor") == {
                                "mtime_ns": modified, "name": path.name,
                            }, "the held condition was not evaluated on the original publication")
                            return
                index += 1
                await wire.poll()

    await controls.check_idle(wire, "before")
    ready = project / "darwin-ready.json"
    published = publish(ready, "ready")
    require_observed(await result("ready", await start("ready", ready)), ready, *published)

    missing = project / "darwin-missing.json"
    wire.absent("missing-before", missing)
    require_denied(await result("missing", await start("missing", missing)), MISSING)
    wire.absent("missing-after", missing)

    changing = project / "darwin-changing.json"
    initial = publish(changing, "initial", ready=False)
    run = await start("changing", changing, 10000, condition=True)
    await wait_for_progress("changing", run, initial=initial)
    published = publish(changing, "changed", replace=True)
    require_observed(await result("changing", run), changing, *published, delayed=True)

    pending = project / "darwin-cancelled.json"
    wire.absent("cancelled-before", pending)
    run = await start("cancelled", pending, 10000)
    await wait_for_progress("cancelled", run)
    timed = await wire.call("cancelled-client-timeout", controls.WAIT, run_id=run, timeout_ms=controls.WAIT_MS,
                           poll_interval_ms=10)
    controls.require_timeout(timed, run, controls.elapsed(wire, "cancelled-client-timeout"))
    stopped = await wire.call("cancelled-stop", controls.STOP, run_id=run)
    retained = await wire.call("cancelled-result", controls.RESULT, run_id=run)
    controls.require_stopped(stopped, retained, run)
    wire.absent("cancelled-after", pending)
    outcomes["cancelled"] = {"status": retained["status"], "lifecycle_status": retained["lifecycle_status"]}

    outside = project.parent / "darwin-outside.json"
    published = publish(outside, "outside")
    symlink = project / "darwin-linked.json"
    symlink.symlink_to(outside)
    hardlink = project / "darwin-hardlink.json"
    link(outside, hardlink)
    for label, path, reason in (("outside", outside, INVALID_PATH), ("symlink", symlink, UNREADABLE),
                                ("hardlink", hardlink, UNREADABLE)):
        probe = await result(label, await start(label, path))
        boundaries[label] = {"qualificationCredit": False, "outcome": outcomes[label]}
        if side == "candidate":
            require_denied(probe, reason, marker)
        else:
            # Canonicalization in the pinned reference is not project confinement. Keep its actual result.
            reference_origin = (hardlink, *published[1:]) if label == "hardlink" else published
            if probe["status"] == "PASS":
                require_observed(probe, path, *reference_origin)
            else:
                require(probe["status"] == "BLOCKED" and probe["value"]["wait_json"].get("observed") is False
                        and marker not in json.dumps(probe), "reference returned neither evidence nor a refusal")
    require((folder / "outside.json").read_bytes() == outside.read_bytes(), "out-of-project fixture was modified")
    clean = await wire.call("clean", controls.CLEAN)
    require(clean.get("status") == "PASS" and clean.get("contaminated") is False, "diagnostic worker cleanup was not confirmed")
    await controls.check_idle(wire, "after")
