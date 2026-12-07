"""Read only synthetic target text on an owned hosted Windows desktop. Never call set_text."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

from .installed_python_reference import DIGEST, RELEASE
from .installed_reference_consumer import provenance
from .native_provider_fields import UnsafeToContinue, provider_locations, run_cell
from .native_replacement_bootstrap import unpack
from .native_replacement_verify import require, save, sha256
from .native_window_discovery_runner import fixture_runtime, installed_entry, private_environment
from .provider_attach_consumer import provider_transition


HISTORICAL_SCOPED_READ_TIMEOUT = {"error": "timed out"}


def check_read(label, data, before, after, fallback, *, published=False):
    provider_transition(before, after, before["target"])
    require(all(before[k] == after[k] for k in ("selectionStart", "selectionLength", "selectedText")), "a read changed selection")
    if published and fallback and label == "selector" and data == HISTORICAL_SCOPED_READ_TIMEOUT:
        return
    if label in ("read", "selector", "xpath"):
        require(data.get("text") == after["target"] and data.get("source") == "ValuePattern" and data.get("status") == "PASS", f"wrong text/source: {data}")
    elif label == "absent":
        require(data.get("status") == "BLOCKED" and data.get("reason") == "selector not found", f"absence was not reported: {data}")
    elif fallback:
        require(data.get("unsupported") is True and data.get("backend") == "pywinauto" and data.get("status") == "BLOCKED", f"unsupported state not reported: {data}")
    else:
        start, length = after["selectionStart"], after["selectionLength"]
        require((start, length, after["selectedText"]) == (1, 4, "niti"), "fixture did not retain its selection")
        if label in ("state", "alias"):
            require(data.get("status") == "PASS" and data.get("value") == after["target"], f"wrong field: {data}")
            require(data.get("enabled") is True and data.get("visible") is True and data.get("focus_within") is after["fieldFocused"], f"wrong field state: {data}")
            selection = data["selection"]
        else:
            matched = label == "exact"
            require(data.get("matched") is matched and data.get("status") == ("PASS" if matched else "FAIL"), f"wrong selection verdict: {data}")
            selection = data["actual_selection"]
        require(selection.get("selected_text") == after["selectedText"] and selection.get("start") == start and selection.get("end") == start + length, f"selection differs from fixture: {selection}")


def read_observation(label, body, before, after, fallback, *, published):
    historical_timeout = (published and fallback and label == "selector"
                          and "data" not in body and body.get("error") == "timed out")
    require(historical_timeout or "error" not in body, f"{label}: explicit provider error")
    data = HISTORICAL_SCOPED_READ_TIMEOUT if historical_timeout else body.get("data")
    require(isinstance(data, dict), f"{label}: {body}")
    check_read(label, data, before, after, fallback, published=historical_timeout)
    return data


def compare_cell(key, pair):
    require(pair["published"].keys() == pair["native"].keys(), f"{key}: read cases differ")
    for case in pair["native"]:
        left, right = (dict(pair[side][case]) for side in ("published", "native"))
        if key.startswith("fallback-") and case == "selector" and left == HISTORICAL_SCOPED_READ_TIMEOUT:
            require("error" not in right, f"{key}: native scoped read did not succeed")
            continue
        # Focus is verified against the receiver in each process, not across sessions.
        if case in ("state", "alias"):
            left.pop("focus_within", None)
            right.pop("focus_within", None)
        require(left == right, f"{key}/{case} responses differ: {left!r} vs {right!r}")


def observation(fallback, *, published):
    async def read_fields(call, sample, oracle, pid, first, record, facts):
        previous = first
        cases = {
            "read": {"action": "read", "automation_id": "providerAttachTarget"},
            "state": {"action": "get_state", "automation_id": "providerAttachTarget"},
            "alias": {"action": "state", "automation_id": "providerAttachTarget"},
            "exact": {"action": "assert_selection", "automation_id": "providerAttachTarget", "selection_start": 1, "selection_end": 5},
            "different": {"action": "assert_selection", "automation_id": "providerAttachTarget", "selection_start": 1, "selection_end": 6},
            "absent": {"action": "read", "automation_id": "providerAbsentTarget"},
        }
        if os.environ["PARITY_MODE"] == "qualification":
            cases["selector"] = {"action": "read", "name": "Provider proof target", "control_type": "Edit", "root_id": "providerTextRoot"}
            if not fallback:
                cases["xpath"] = {"action": "read", "xpath": "//*[@AutomationId='providerAttachTarget']"}
        for label, args in cases.items():
            before = await sample(oracle, pid, previous["sequence"])
            record({"case": label, "before": before})
            body = await call("ui_text", args)
            watermark = (await sample(oracle, pid))["sequence"]
            after = await sample(oracle, pid, watermark)
            record({"case": label, "after": after})
            data = read_observation(label, body, before, after, fallback, published=published)
            facts[label] = {"before": before, "after": after, "data": data}
            previous = after
        return previous
    return read_fields


def main(*, clipboard=False, prompt_bound=False):
    sha = os.environ["GITHUB_SHA"]
    scratch, work_root, output, ref = provider_locations("clipboard" if clipboard else "reads")
    if clipboard:
        from .native_provider_clipboard import require_host_admission

        try:
            if prompt_bound:
                require(os.environ["GITHUB_JOB"] == "parity" and os.environ["PARITY_CARD"] == "NCD-043"
                        and os.environ["PARITY_MODE"] == "provider-clipboard", "wrong prompt clipboard diagnostic scope")
            admission = json.loads((output / "host-admission.json").read_text(encoding="utf-8-sig"))
            require_host_admission(admission, os.environ)
        except (OSError, KeyError, ValueError) as error:
            if prompt_bound:
                raise UnsafeToContinue("same-job hosted clipboard admission not proven") from error
            raise
    else:
        output.mkdir()
    package, debugger, wheel = (Path(os.environ[key]).resolve(strict=True) for key in ("PARITY_PACKAGE", "PARITY_DEBUGGER", "PROVIDER_REFERENCE_WHEEL"))
    fixture = scratch / "ProviderAttachFixture" / "ProviderAttachFixture.dll"
    reference_bridge = ref / "maintained-bridge" / "FlaUIBridge.exe"
    require(all(p.resolve(strict=True).is_relative_to(scratch) for p in (fixture, reference_bridge, debugger, package, wheel)), "inputs outside scratch")
    require(os.environ["PROVIDER_REFERENCE_SHA"] == RELEASE and sha256(wheel) == DIGEST, "reads must use the published wheel")
    native = unpack(package, work_root / "native")
    native_bridge = native.parent / "bridge" / "FlaUIBridge.exe"
    cli = shutil.which("dotnet")
    if cli is None:
        raise ValueError("fixture runtime missing")
    runtime = fixture_runtime(Path(cli).resolve(strict=True), work_root / "runtime")
    save(output / "identity.json", {"sha": sha, "referenceSource": RELEASE, "reference": provenance(wheel), "hostSha256": sha256(native),
         "packageSha256": sha256(package), "fixtureSha256": sha256(fixture), "adapterSha256": sha256(debugger),
         "referenceBridgeSha256": sha256(reference_bridge), "bridgeSha256": sha256(native_bridge)})
    reference = Path(sys.prefix) / "Scripts" / "netcoredbg-mcp.exe"
    pairs, failures = {}, {}
    close_only = os.environ["PARITY_MODE"] == "provider-read-close"
    for profile in (("primary",) if prompt_bound else ("primary", "fallback")):
        fallback = profile == "fallback"
        parked = work_root / "parked-bridge.exe"
        if fallback:
            native_bridge.rename(parked)
        try:
            for side, exe, supplied in (("native", native, native_bridge), ("published", reference, reference_bridge)):
                if close_only and side != "published":
                    continue
                bridge = None if fallback else supplied
                work = work_root / f"{side}-{profile}"
                work.mkdir()
                env = private_environment(work, exe, debugger, bridge if side == "published" else None, runtime)
                if side == "native":
                    require(shutil.which("python", path=env["PATH"]) is None, "native PATH resolves Python")
                    command, env = installed_entry(exe, env, fixture, bridge, output / f"{profile}-setup.json")
                else:
                    command = [str(exe), "--project", str(fixture.parent)]
                lifecycles = ("launch",) if prompt_bound else ("attach",) if close_only else ("launch", "attach")
                for lifecycle in lifecycles:
                    label = f"{side}-{profile}-{lifecycle}"
                    try:
                        async def witness_close(call, sample, directory, pid, first, record, facts):
                            before = await sample(directory, pid, first["sequence"])
                            provider_transition(first, before, first["target"])
                            record({"beforeStop": before})
                            return before
                        driver = witness_close if close_only else observation(fallback, published=side == "published")
                        if clipboard:
                            from .native_provider_clipboard import observation as clipboard_observation
                            driver = clipboard_observation(fallback)
                        answer = asyncio.run(run_cell(f"{side}-{profile}", lifecycle, command, env, debugger, bridge, fixture, work, output, read_fields=driver, expect_ui_helper=not close_only, clipboard=clipboard, prompt_name="debug-gui" if prompt_bound else None))
                    except UnsafeToContinue:
                        raise
                    except Exception as error:
                        if clipboard:
                            raise
                        failures[label] = repr(error)
                        save(output / f"{label}-failure.json", {"error": repr(error)})
                        print(f"PROVIDER_READ_FAILED {label}: {error!r}", flush=True)
                        continue
                    if close_only:
                        print(f"PROVIDER_REFERENCE_CLOSE {label}: target observed alive after stop and SDK close", flush=True)
                        continue
                    count = 2 if prompt_bound else (4 if fallback else 8) if clipboard else 6
                    if not clipboard and os.environ["PARITY_MODE"] == "qualification":
                        count += 1 if fallback else 2
                    require(len(answer) == count, f"missing installed cases in {label}")
                    pairs.setdefault(f"{profile}-{lifecycle}", {})[side] = answer
                    print(f"{'PROVIDER_CLIPBOARD' if clipboard else 'PROVIDER_READ'} {label}: {count} cases with independent observations", flush=True)
        finally:
            if fallback:
                parked.rename(native_bridge)
    require(not failures, f"installed read failures: {failures}")
    if close_only:
        return  # No field calls were made; no second field-parity receipt.
    for key, pair in pairs.items():
        compare_cell(key, pair)
    save(output / "compared.json", pairs)


if __name__ == "__main__":
    main()
