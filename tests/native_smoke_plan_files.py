"""Compare installed plan-file handling on the isolated NCD-044 hosted matrix."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import psutil

from . import native_installed_pair as pair
from .installed_python_reference import DIGEST, RELEASE, fetch_wheel, install_reference, release_dependencies
from .installed_reference_consumer import PROTOCOL, require
from .native_expression_consumer import Owned, Peer, file_json_plan, same_path, spawn_options, tool_envelope
from .native_expression_family import consumer_family, family_empty

LABEL = "044-smoke-plans"
VALIDATE = "runtime_smoke_validate_plan"
RUN = "runtime_smoke_run_plan"
RESULT = "runtime_smoke_get_result"
STATE = "get_debug_state"
EXPRESSION = "$.run_id"
POSITIVE = ("inline", "json", "yaml", "relative-in-project")
NEGATIVE = {
    "bad-json": "plan_path JSON parse failed",
    "bad-yaml": "plan_path YAML parse failed",
    "outside": "plan_path validation failed: Plan path outside project root",
    "relative-outside": "plan_path validation failed: Plan path outside project root",
}
ROW_NAMES = tuple(f"{name}/{step}" for name in (*POSITIVE, *NEGATIVE) for step in ("validate", "run"))


def plan_source(path: Path, kind: str) -> dict:
    return {"kind": "file", "path": str(path), "format": kind}


def run_id_of(data: dict) -> str | None:
    key = data.get("run_id")
    return key if isinstance(key, str) and key else None


def validation_error(data: dict, source: dict | None, refusal: str | None = None) -> str | None:
    if any(data.get(key) is not None for key in ("run_id", "active_run_id")) or data.get("run_created") is True:
        return "response disclosed a run identity or reported run creation"
    if ("plan_source" in data if source is None else data.get("plan_source") != source):
        return "plan_source does not exactly describe the submitted input"
    errors = data.get("validation_errors")
    if refusal is not None:
        if (data.get("status") != "INVALID_SETUP" or data.get("can_run") is not False or
                not isinstance(errors, list) or not any(isinstance(item, str) and item.startswith(refusal) for item in errors)):
            return f"expected INVALID_SETUP for {refusal}"
    elif (data.get("status") != "PASS" or data.get("can_run") is not True or
          type(data.get("case_count")) is not int or data["case_count"] != 1 or errors != []):
        return "expected validate-only readiness for one case"
    return None


def result_error(data: dict, run_id: str, marker: Path, value: str) -> str | None:
    if data.get("final") is not True or data.get("run_id") != run_id or data.get("status") != "PASS":
        return "durable result did not finish successfully for the returned run ID"
    try:
        (case,) = data["cases"]
        (transition,) = case["transitions"]
        (probe,) = transition["probes"]["after"]
        if transition["probes"]["before"]:
            return "the durable result included an unexpected before probe"
        if data["cleanup"]["status"] != "PASS":
            return "the durable result did not confirm cleanup"
        if any(probe.get(key) != expected for key, expected in (
            ("kind", "file.json"), ("status", "PASS"), ("jsonpath", EXPRESSION),
            ("resolved_path", str(marker)), ("value", value),
        )):
            return "the durable result did not observe $.run_id from the sentinel file"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "the durable result did not contain one complete after probe and cleanup"
    return None


def compare_row(native: dict | None, reference: dict | None) -> str:
    if native is None or reference is None:
        return "UNPROVEN"
    if native["error"] is None and reference["error"] is None:
        return "MATCH"
    if (native["error"] is None) != (reference["error"] is None):
        return "COMPATIBILITY_GAP"
    return "UNPROVEN"


def make_inputs(workspace: Path, evidence: Path, marker: Path, safe_marker: Path) -> dict:
    project = marker.parent
    plan = file_json_plan({"id": "plan-file-sentinel", "expression": EXPRESSION}, marker)
    plan["cases"][0]["transitions"][0]["settle"] = {"idle_ms": 0}
    outside_plan = file_json_plan({"id": "outside-safe-sentinel", "expression": EXPRESSION}, safe_marker)
    inputs: dict[str, tuple[dict, dict | None]] = {"inline": ({"plan": plan}, None)}
    for name, path, kind, text in (
        ("json", project / "plan.json", "json", json.dumps(plan)),
        ("yaml", project / "plan.yaml", "yaml",
         f"schema: {plan['schema']}\ncases:\n  - {json.dumps(plan['cases'][0])}\n"),
        ("bad-json", project / "bad.json", "json", "{"),
        ("bad-yaml", project / "bad.yaml", "yaml", "schema: ["),
        ("outside", workspace / "outside.json", "json", json.dumps(outside_plan)),
    ):
        path.write_bytes(text.encode("utf-8"))
        shutil.copyfile(path, evidence / path.name)
        inputs[name] = ({"plan_path": str(path)}, plan_source(path, kind))
    inside = project / "plan.json"
    inputs["relative-in-project"] = ({"plan_path": str(inside.relative_to(workspace))}, plan_source(inside, "json"))
    shadow = workspace / inside.name
    shutil.copyfile(workspace / "outside.json", shadow)
    shutil.copyfile(shadow, evidence / "outside-relative-plan.json")
    inputs["relative-outside"] = ({"plan_path": shadow.name}, plan_source(Path(shadow.name), "json"))
    return inputs


async def call(peer: Peer, tool: str, arguments: dict) -> tuple[int, dict, dict]:
    exchange = await peer.call_raw(tool, arguments)
    reply = exchange["response"].get("result")
    data, envelope = tool_envelope(reply) if isinstance(reply, dict) and reply.get("isError") is not True else ({}, {})
    return exchange["request"]["id"], data, envelope


async def durable(peer: Peer, run_id: str, row: dict) -> dict:
    ids = row["resultRequestIds"] = []
    deadline = time.monotonic() + 10
    while True:
        request, data, _ = await call(peer, RESULT, {"run_id": run_id})
        ids.append(request)
        if data.get("final") is not False or time.monotonic() >= deadline:
            row["durableResult"] = data
            return data
        await asyncio.sleep(0.1)


async def idle(peer: Peer) -> dict:
    request, _, envelope = await call(peer, STATE, {})
    state = envelope.get("state")
    return {"requestId": request, "state": state.get("event") if isinstance(state, dict) else state}


async def exercise(peer: Peer, owned: Owned, inputs: dict, marker: Path, safe_marker: Path,
                   record: dict, value: str) -> None:
    rows = record["rows"]
    record["beforeValidation"] = await idle(peer)
    for name in POSITIVE:
        arguments, source = inputs[name]
        absent_before = not marker.exists()
        request, data, _ = await call(peer, VALIDATE, arguments)
        absent_after = not marker.exists()
        samples = owned.observe()
        error = validation_error(data, source)
        if not (absent_before and absent_after):
            error = "validation did not leave the sentinel absent"
        rows[f"{name}/validate"] = {
            "requestId": request, "error": error, "data": data,
            "sentinelAbsentBefore": absent_before, "sentinelAbsentAfter": absent_after,
            "observedProcesses": samples,
        }
    record["afterValidation"] = await idle(peer)
    pair.save(marker, {"run_id": value})
    safe_value = f"safe-outside-control-{value}"
    pair.save(safe_marker, {"run_id": safe_value})
    record["sentinels"] = {str(marker): {"run_id": value}, str(safe_marker): {"run_id": safe_value}}
    seen_run_ids = set()
    for name in (*POSITIVE, *NEGATIVE):
        arguments, source = inputs[name]
        refusal = NEGATIVE.get(name)
        if refusal:
            request, data, _ = await call(peer, VALIDATE, arguments)
            rows[f"{name}/validate"] = {"requestId": request, "data": data, "error": validation_error(data, source, refusal)}
        request, data, _ = await call(peer, RUN, arguments)
        row = rows[f"{name}/run"] = {"requestId": request, "data": data, "error": "durable result not captured"}
        run_id = run_id_of(data)
        if refusal:
            row["error"] = validation_error(data, source, refusal)
            if run_id:
                result = await durable(peer, run_id, row)
                if name in {"outside", "relative-outside"}:
                    row["safeMarkerObserved"] = result_error(result, run_id, safe_marker, safe_value) is None
            continue
        if not run_id or run_id in seen_run_ids:
            row["error"] = "run_plan did not return a fresh durable run ID"
            continue
        seen_run_ids.add(run_id)
        validation = data.get("validation")
        admission_error = validation_error(validation, source) if isinstance(validation, dict) else "missing run admission validation"
        result = await durable(peer, run_id, row)
        row["error"] = admission_error or result_error(result, run_id, marker, value)
    record["afterRuns"] = await idle(peer)


async def sample(owned: Owned) -> None:
    while True:
        owned.capture()
        await asyncio.sleep(0.02)


async def close_peer(process: asyncio.subprocess.Process, owned: Owned, cleanup: dict) -> None:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.close()
    tail = asyncio.create_task(process.stdout.read())
    try:
        cleanup["exitCode"] = await asyncio.wait_for(process.wait(), 15)
        cleanup["stdoutTail"] = (await asyncio.wait_for(tail, 5)).decode("utf-8", errors="replace")
    finally:
        if not tail.done():
            tail.cancel()
            await asyncio.gather(tail, return_exceptions=True)
        deadline = time.monotonic() + 5
        while any(owned.live(identity) is not None for identity in owned.rows) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        cleanup.update(owned.cleanup())
        await asyncio.wait_for(process.wait(), 5)


async def observe(side: str, executable: Path, adapter: Path, workspace: Path, evidence: Path,
                  stamp: dict) -> dict:
    workspace.mkdir()
    evidence.mkdir()
    project = workspace / "project"
    project.mkdir()
    marker = project / "sentinel.json"
    safe_marker = project / "safe-outside-sentinel.json"
    record = {"rows": {}, "cleanup": {}, "issues": []}
    frames = []
    try:
        inputs = make_inputs(workspace, evidence, marker, safe_marker)
        env = pair.environment(workspace, executable, adapter)
        command = [str(executable)]
        if side == "candidate":
            directories = pair.require_no_python(env)
            lookups = {name: shutil.which(name, path=env["PATH"]) for name in sorted(pair.PYTHON_NAMES)}
            require(not any(lookups.values()), "a Python entry is discoverable on candidate PATH")
            record["pythonPathProbe"] = {"directories": directories, "lookups": lookups}
            command.append("--legacy-compat")
        command += ["--project", str(project)]
        record["command"] = command
        record["project"] = str(project)
        record["cwd"] = str(workspace)
        owned = Owned(executable, adapter, project / "unused-debuggee.dll")
        with (evidence / "stderr.txt").open("xb") as stderr:
            process = await asyncio.create_subprocess_exec(
                *command, cwd=workspace, env=env, stdin=-1, stdout=-1, stderr=stderr,
                limit=4 * 1024 * 1024, **spawn_options(),
            )
            sampler = None
            try:
                owned.bind(process.pid)
                if side == "candidate":
                    (server,) = owned.rows.values()
                    require(same_path(server["executable"], executable),
                            "candidate PID does not identify the unpacked executable")
                sampler = asyncio.create_task(sample(owned))
                peer = Peer(process, project)
                frames = peer.frames
                async with asyncio.timeout(120):
                    init = await peer.initialize()
                    require(init.get("protocolVersion") == PROTOCOL, "protocol negotiation failed")
                    tools = await peer.load_tools()
                    require(all(tool in tools for tool in (VALIDATE, RUN, RESULT, STATE)),
                            "peer did not advertise the required public tools")
                    value = f"ncd044-{stamp['runId']}-{stamp['attempt']}-{side}"
                    await exercise(peer, owned, inputs, marker, safe_marker, record, value)
                    require(not peer.late_replies, "uncorrelated late public replies")
            finally:
                try:
                    await close_peer(process, owned, record["cleanup"])
                finally:
                    if sampler is not None:
                        sampler.cancel()
                        try:
                            await sampler
                        except asyncio.CancelledError:
                            pass
    except (OSError, ValueError, RuntimeError, psutil.Error) as error:
        record["issues"].append(f"{type(error).__name__}: {error}")
    finally:
        pair.save(evidence / "frames.json", frames)
        cleanup = record["cleanup"]
        if (cleanup.get("exitCode") != 0 or cleanup.get("stdoutTail") != "" or
                cleanup.get("remaining") != 0 or cleanup.get("forced_terminations") != 0 or
                cleanup.get("unowned_suspects") != 0 or not cleanup.get("lookalike_scan", {}).get("performed")):
            record["issues"].append("natural MCP EOF and observed process cleanup not confirmed")
        if {"debugger", "debuggee"}.intersection(cleanup.get("roles", [])):
            record["issues"].append("adapter or debuggee activity was observed in the peer's process tree")
        for name in ("beforeValidation", "afterValidation", "afterRuns"):
            if record.get(name, {}).get("state") != "idle":
                record["issues"].append(f"{name}: public debugger state was not idle")
        pair.save(evidence / "observations.json", record)
    return record


async def observe_pair(entries: dict, adapter: Path, work: Path, archive: Path, stamp: dict) -> dict:
    return {side: await observe(side, executable, adapter, work / side, archive / side, stamp)
            for side, executable in entries.items()}


def run(args: argparse.Namespace) -> int:
    checkout = Path(__file__).resolve().parent.parent
    require(os.environ.get("GITHUB_ACTIONS") == "true", "a hosted GitHub Actions job is required")
    stamp = pair.admission("NCD-044", args.platform, checkout, args.source_sha,
                           run_id=args.run_id, attempt=args.attempt, owned_children=2)
    scratch = pair.owned_scratch(LABEL, args.platform, args.run_id, args.attempt)
    archive = pair.owned_evidence(LABEL, args.platform, args.run_id, args.attempt)
    archive.mkdir()
    summary = {
        **stamp, "diagnostic": True, "productStatus": "NOT_QUALIFIED", "receipt": None,
        "observationScope": "Public MCP state and sampled process identities; kernel process-family check at EOF.",
    }
    try:
        scratch.mkdir()
        try:
            package = pair.build(args.platform, checkout, scratch)
            host = pair.HOSTS[args.platform]
            candidate = pair.unpack(package, scratch / "native-install", host)
            host_hash = pair.sha256(candidate)
            require(host_hash == pair.packaged_host_sha(package, host), "installed host differs from package")
            wheel = fetch_wheel(scratch)
            wheel_hash = pair.sha256(wheel)
            require(wheel_hash == DIGEST, "wheel is not the pinned v0.23.17 release")
            interpreter, reference = install_reference(scratch / "wheel-install", wheel, release_dependencies(scratch))
            require(interpreter.is_file() and reference.is_file(), "reference install did not produce the public CLI")
            adapter = pair.stock_adapter(args.platform, scratch)
            identity = {**stamp, "package": package.name, "packageSha256": pair.sha256(package),
                        "hostSha256": host_hash, "wheel": wheel.name, "wheelSha256": wheel_hash,
                        "referenceVersion": "0.23.17", "referenceReleaseCommit": RELEASE,
                        "referenceEntrySha256": pair.sha256(reference), "stockRelease": pair.STOCK_RELEASE,
                        "stockAdapterSha256": pair.sha256(adapter)}
            pair.save(archive / "identity.json", identity)
            with consumer_family() as family:
                observed = asyncio.run(observe_pair({"candidate": candidate, "reference": reference},
                                                   adapter, scratch, archive, stamp))
                summary["processFamily"] = family()
            native, released = observed["candidate"], observed["reference"]
            summary["rows"] = {name: compare_row(native["rows"].get(name), released["rows"].get(name)) for name in ROW_NAMES}
            summary["issues"] = {side: item["issues"] for side, item in observed.items()}
            summary["matchesExpectedDiagnostic"] = (
                all(value == "MATCH" for value in summary["rows"].values())
                and not any(summary["issues"].values())
                and family_empty(args.platform, summary["processFamily"])
            )
        finally:
            shutil.rmtree(scratch)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        summary.update(matchesExpectedDiagnostic=False, error=f"{type(error).__name__}: {error}")
    finally:
        pair.save(archive / "summary.json", summary)
    print(json.dumps(summary, sort_keys=True))
    return 0 if summary.get("matchesExpectedDiagnostic") else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=tuple(pair.HOSTS), required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
