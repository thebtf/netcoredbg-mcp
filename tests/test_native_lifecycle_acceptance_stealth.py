import base64
import hashlib
import io
import json
from pathlib import PureWindowsPath

import pytest
from PIL import Image

from .installed_python_reference import DIGEST
from .native_lifecycle_acceptance_stealth import prove_stealth, wire_calls
from .native_stealth_launch_consumer import FRAME, MARKER, TRACE

EPOCH = 621355968000000000
SIZE = (64, 48)
HEX = "9" * 64


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(("plain", "structured"), [(True, 1), (False, 0), (1.0, 1)])
def test_wire_mirrors_do_not_coerce_nested_json_types(tmp_path, plain, structured):
    wire = tmp_path / "wire.json"
    request = {"id": 3, "method": "tools/call", "params": {"name": "read", "arguments": {}}}
    result = {"structuredContent": {"data": [structured]},
              "content": [{"type": "text", "text": json.dumps({"data": [plain]})}]}
    save(wire, [
        {"direction": "sent", "text": json.dumps(request), "monotonicNs": 1},
        {"direction": "received", "text": json.dumps({"id": 3, "result": result}), "monotonicNs": 2},
    ])
    with pytest.raises(ValueError, match="Inconsistent raw read reply encodings"):
        wire_calls(wire, [("read", {})])


def pixel_art(fmt, color=MARKER):
    stream = io.BytesIO()
    with Image.new("RGB", SIZE, FRAME) as image:
        image.paste(color, (10, 8, 54, 40))
        image.save(stream, format=fmt)
    return stream.getvalue()


def archive_cell(directory, label, case, slot, *, historical):
    candidate = label.startswith("candidate-")
    root = PureWindowsPath(f"D:/runner/ncd-037-lifecycle-windows-x64-{47575296081 if historical else 765}-1")
    workspace = root / "installed-stealth-witness" / label
    program = root / "work/wpf/ProviderAttachFixture.dll"
    host = root / ("work/install/NetCoreDbg.Mcp.Stateless.exe" if candidate else
                   "work/reference/env/Scripts/netcoredbg-mcp.exe")
    stock = root / "work/stock/netcoredbg/netcoredbg.exe"
    offset = slot * 10_000
    birth = EPOCH + (1_700_000_000 + offset) * 10**7
    missing = historical and label == "reference-positive"

    def window(n):
        return {"hwnd": offset + 100 + n, "threadId": offset + 200 + n,
                "pid": offset + n, "birthUtcTicks": birth + (10013 * 10000 if n == 3 else n * 10**7)}

    original, foreign, target = (window(n) for n in range(1, 4))
    replacement = {**original, "hwnd": original["hwnd"] + 10}
    rows, frames = [], []
    fixtures = {role: [] for role in ("original", "foreign", "target")}
    proof = {"original": original, "target": target, "targetExitCode": 0}

    def utc(ms):
        return birth + (10_000 + ms) * 10_000

    def view(ms, win, stage=None):
        row = {"window": win, "stage": stage, "monotonicNs": (offset + ms) * 10**6,
               "utcTicks": utc(ms), "stable": True, "cursor": [8, 8]}
        rows.append(row)
        return row

    def fixture(role, ms, stage, win, foreground, *, visible=True, **extra):
        log = fixtures[role]
        row = {"role": role, "sequence": len(log) + 1, "stage": stage, "pid": win["pid"],
               "birthUtcTicks": win["birthUtcTicks"], "hwnd": win["hwnd"] if visible else 0,
               "visible": visible, "utcTicks": utc(ms), "keys": 0, "pointerButtons": 0, "guard": None,
               "foregroundHwnd": foreground["hwnd"], "foregroundPid": foreground["pid"],
               "foregroundThreadId": foreground["threadId"], **extra}
        log.append(row)
        return row

    def exchange(ms, name, args, envelope, *, end=None, raw=False):
        seq = 3 + len(frames) // 2
        result = envelope if raw else {"content": [{"type": "text", "text": json.dumps(envelope)}]}
        frames.extend([{"direction": "sent", "monotonicNs": (offset + ms) * 10**6,
                        "text": json.dumps({"id": seq, "method": "tools/call", "params": {"name": name, "arguments": args}})},
                       {"direction": "received", "monotonicNs": (offset + (end or ms + 1)) * 10**6,
                        "text": json.dumps({"id": seq, "result": result})}])
        return seq

    fixture("original", 2, "ready", original, original)
    fixture("foreign", 3, "ready", foreign, original, visible=False)
    view(5, original, "original-ready")
    before = view(10, original, "before-launch")
    proof["launchRequest"] = exchange(12, "start_debug", {"program": str(program), "cwd": str(program.parent),
        "stealth_mode": True, "pre_build": False, "stop_at_entry": False, "env": {"GITHUB_ACTIONS": "true",
            "RUNNER_ENVIRONMENT": "github-hosted", "NATIVE_STEALTH_FIXTURE_ROLE": "target",
            "NATIVE_STEALTH_FIXTURE_DIR": str(workspace / "target")}}, {"data": {"success": True, "program": str(program)}})
    view(15, original, "after-launch-reply")
    fixture("target", 20, "ready", target, original, visible=False)
    if case == "foreign":
        fixture("foreign", 25, "released", foreign, foreign)
        view(27, foreign, "foreign-became-foreground")
        view(33, foreign, "foreign-before-target-release")
        proof["foreign"] = foreign
    if case == "destination":
        fixture("original", 25, "replacement-staged", replacement, original)
        view(30, original, "replacement-staged-without-activation")
    view(40, foreign if case == "foreign" else original, "release-held-debuggee")
    saw_target = view(50, target)
    fixture("target", 55, "released", target, target)
    if case == "destination":
        proof.update(replacement=replacement, retirement=fixture("original", 60, "retired", replacement,
                                                                  target, retiredHwnd=original["hwnd"]))
    end_window = original if case == "positive" else target
    restored = view(65, original) if case == "positive" else None
    proof["stateRequest"] = exchange(5500, "get_debug_state", {}, {"state": "running", "data": {"processId": target["pid"]}})
    settled = view(5510, end_window, "after-restore-window")
    proof["path"] = [before, saw_target, restored or settled]
    if candidate:
        receipt = {"requestId": "3", "sessionId": label, "dispatches": int(case == "positive"),
                   "reason": dict(positive="restored", foreign="foreign_foreground", destination="destination_changed")[case],
                   "destination": original, "foreground": foreign if case == "foreign" else target,
                   "targetPid": target["pid"], "targetIdentity": f"process_{target['pid']}_start_{target['birthUtcTicks']}"}
        stderr = TRACE + json.dumps(receipt)
        proof["restore"] = receipt
    else:
        proof["restore"] = None
        if case == "foreign":
            wheel = [None, None, str(foreign["pid"])]
            trace = f"skipped; foreground moved to pid={foreign['pid']}"
        else:
            wheel = [str(original["hwnd"]), str(case == "positive"), None]
            trace = f"hwnd={wheel[0]} restored={wheel[1]}"
        proof["wheelRestoreLog"] = [wheel]
        stderr = "[launch] stealth foreground restore " + trace
    (directory / f"{label}-peer.stderr").write_text(stderr + "\n", encoding="utf-8")
    if case == "positive":
        pointer = {"automation_id": "HostedStealthAbsentHoverControl"}
        refused = {"error": "Stealth mode requires ui_bring_to_front"}
        view(5511, original, "before-stealth-hover")
        proof["hoverRequest"] = exchange(5512, "ui_hover", pointer, refused)
        view(5514, original, "after-stealth-hover")
        png_before = view(5515, original, "before-png")
        exchange(5516, "ui_find_element", {"automation_id": "HostedStealthWitness"},
                 {"data": {"found": True, "automationId": "HostedStealthWitness"}})
        archived_inline = candidate and historical
        fmt = "PNG" if archived_inline else "WEBP"
        pixels, hd = pixel_art(fmt), pixel_art("PNG")
        digest = hashlib.sha256(hd).hexdigest()
        metadata = {"format": "png", "width": SIZE[0], "height": SIZE[1], "preview_width": SIZE[0]}
        png = {"status": "marker-decoded", "sha256": digest}
        if candidate:
            metadata.update(process_id=target["pid"], hwnd=target["hwnd"], sha256=digest)
            if not archived_inline:
                metadata.update(hd_path=str(workspace / "artifacts" / ("R" * 43 + ".png")),
                                preview_sha256=hashlib.sha256(pixels).hexdigest())
        else:
            metadata.update(mode="stealth", hd_path=str(workspace / "cache/screenshot_abcd1234.png"))
        if not archived_inline:
            retained = directory / f"{label}-hd.png"
            png.update(previewMime="image/webp", previewSha256=hashlib.sha256(pixels).hexdigest(),
                       hdArtifact=retained.name)
            if not missing:
                retained.write_bytes(hd)
        proof["pngRequest"] = exchange(5519, "ui_take_screenshot", {"format": "png", "max_width": 1568},
            {"content": [{"type": "image", "mimeType": f"image/{fmt.lower()}", "data": base64.b64encode(pixels).decode()},
                         {"type": "text", "text": json.dumps(metadata)}]}, raw=True)
        proof.update(png=png, coveredTargetSize=list(SIZE), pngBracket=[png_before, view(5521, original, "after-png")])
        if candidate:
            def activation(ms, succeeded):
                fg = target if succeeded else original
                data = {"activated": succeeded, "hwnd": target["hwnd"], "stealth_mode": not succeeded,
                        "activation_attempted": True, "activation_api_result": succeeded, "foreground_matches_target": succeeded,
                        "target": {"hwnd": target["hwnd"], "expected_pid": target["pid"], "observed_pid": target["pid"]},
                        "foreground": {"hwnd": fg["hwnd"], "pid": fg["pid"]}}
                return exchange(ms, "ui_bring_to_front", {}, {"data": data})

            for ms, guard in ((5523, "locked"), (5529, "locked"), (5532, "released")):
                fixture("original", ms, "sample", original, original, guard={"state": guard, "keyboardHwnd": original["hwnd"]})
            view(5524, original, "before-guarded-denial")
            proof["denialRequest"] = activation(5525, False)
            proof["retainedStealthRequest"] = exchange(5527, "ui_hover", pointer, refused)
            view(5530, original, "after-guarded-denial")
            first = view(5533, original, "before-explicit-activation")
            proof["activationRequest"] = activation(5534, True)
            proof["activationBracket"] = [first, view(5536, target, "after-explicit-activation")]
            ordinary_hover = {"data": {"status": "BLOCKED", "pointerMutationState": "not_started",
                                       "reason": "The hover target selector did not resolve within the selected window before the deadline."}}
            proof["postStealthHoverRequest"] = exchange(5537, "ui_hover", pointer, ordinary_hover)
    else:
        for role, win in zip(fixtures, (replacement if case == "destination" else original, foreign, target)):
            fixture(role, 5540, "sample", win, target)
    if not missing:
        fixture("target", 5550, "exit", target, target)
        proof["stopRequest"] = exchange(5560, "stop_debug", {}, {"state": "idle", "data": {"success": True}})
        save(directory / f"{label}-proof.json", proof)
    fixture("original", 5570, "exit", replacement if case == "destination" else original, original)
    fixture("foreign", 5571, "exit", foreign, original)
    for role, entries in fixtures.items():
        (directory / f"{label}-{role}-fixture.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in entries), encoding="utf-8")

    def process(n, image, parent):
        row = {"pid": offset + n, "birth": (window(n)["birthUtcTicks"] - EPOCH) / 10**7,
               "parent": parent, "image": image.name}
        if not historical:
            row["imagePath"] = str(image)
        return row

    def custody(pid, images, inventory):
        row = {"pid": pid, "forced": False, "exit_code": 0, "remaining_observed_processes": 0,
               "images": list(map(str, images)), "inventory": inventory,
               "wait_outcomes": {"beforeForcedCleanup": [], "afterForcedCleanup": []}}
        if missing:
            row["journeyFailure"] = "ObservationError: invalid PNG result"
        return row

    launcher = program.with_suffix(".exe")
    save(directory / f"{label}-custody.json", {"original": custody(original["pid"], [launcher], [process(1, launcher, 7)]),
         "foreign": custody(foreign["pid"], [launcher], [process(2, launcher, 7)]),
         "peer": custody(offset + 4, [host, stock], [process(4, host, 7), process(5, stock, offset + 4),
                                                   process(3, PureWindowsPath("dotnet.exe"), offset + 5)])})
    save(directory / f"{label}-foreground.json", rows)
    save(directory / f"{label}-wire.json", frames)
    return None if missing else proof


def archive(root, *, historical=False):
    directory = root / "stealth"
    directory.mkdir()
    source = "1631189281f46e5d08c70f897735df0e48e9ea7d" if historical else "a" * 40
    identity = {"card": "NCD-037", "platform": "windows-x64", "sourceSha": source, "hostSha256": HEX,
                "wheelSha256": DIGEST, "referenceEntrySha256": "8" * 64, "stockAdapterSha256": HEX,
                "runId": 47575296081 if historical else 765, "jobId": 145847133473 if historical else 32, "attempt": 1}
    save(directory / "identity.json", {**identity, "stockDebuggerSha256": HEX, "fixtureSha256": HEX,
         "fixtureLauncherSha256": HEX, "candidateBridgeSha256": HEX, "referenceBridgeSha256": HEX})
    cases, failures = {}, {}
    for n, (side, case) in enumerate(((side, case) for side in ("reference", "candidate")
                                      for case in ("positive", "foreign", "destination")), 1):
        label = f"{side}-{case}"
        result = archive_cell(directory, label, case, n, historical=historical)
        if result is not None:
            cases[label] = result
        else:
            failures[label] = "ObservationError: invalid PNG result"
            save(directory / f"{label}-failure.json", {"error": failures[label]})
    save(directory / "results.json", {"status": "UNQUALIFIED" if historical else "OBSERVED", "cases": cases, "failures": failures})
    return identity


def alter_wire(directory, label, request, direction, mutate):
    path = directory / f"{label}-wire.json"
    rows = read(path)
    for row in rows:
        frame = json.loads(row["text"])
        if row["direction"] == direction and frame["id"] == request:
            mutate(frame)
            row["text"] = json.dumps(frame)
            break
    save(path, rows)


def test_complete_replay_proves_six_cases_without_embedding_samples_or_bytes(tmp_path):
    result = prove_stealth(tmp_path, archive(tmp_path))
    assert result["gaps"] == []
    for side in ("actual", "reference"):
        assert set(result[side]) == {"positive", "foreign", "destination"}
        assert all("stopRequest" in case["requests"] for case in result[side].values())
    assert result["actual"]["positive"]["requests"]["denialRequest"] == 8
    assert result["reference"]["positive"]["png"]["previewMime"] == "image/webp"
    assert result["reference"]["positive"]["png"]["hdPath"] == "stealth/reference-positive-hd.png"
    assert result["actual"]["positive"]["png"]["hdPath"] == "stealth/candidate-positive-hd.png"
    assert '"cursor"' not in json.dumps(result) and '"data"' not in json.dumps(result)


def test_exact_historic_preview_never_substitutes_for_hd_and_terminal_stop(tmp_path):
    result = prove_stealth(tmp_path, archive(tmp_path, historical=True))
    assert "reference-positive-hd.png" in result["gaps"][0] and "terminal stop_debug" in result["gaps"][0]
    assert result["reference"]["positive"]["png"]["status"] == "preview-only-historical-gap"
    assert "stopRequest" not in result["reference"]["positive"]["requests"]
    assert result["actual"]["positive"]["png"]["mime"] == "image/png"


@pytest.mark.parametrize("mutation, expected", [
    ("start", "launch the hosted target in stealth"),
    ("request id", "mismatched|Mismatched"),
    ("denial", "Raw activation"),
    ("stop", "Incomplete stealth wire"),
    ("candidate missing", "actual image"),
    ("candidate altered", "original bytes"),
    ("candidate HD missing", "Missing independent candidate"),
    ("candidate HD altered", "original bytes"),
    ("wheel preview", "Wheel WebP"),
    ("wheel HD missing", "Missing independent"),
    ("wheel HD altered", "capture receipt"),
])
def test_receipts_cannot_replace_the_raw_action_response_or_image(tmp_path, mutation, expected):
    identity = archive(tmp_path)
    directory = tmp_path / "stealth"
    if mutation == "start":
        alter_wire(directory, "candidate-positive", 3, "sent", lambda f: f["params"]["arguments"].update(stealth_mode=False))
    elif mutation == "request id":
        alter_wire(directory, "candidate-positive", 8, "received", lambda f: f.update(id=9))
    elif mutation == "denial":
        alter_wire(directory, "candidate-positive", 8, "received", lambda f: f["result"]["content"][0].update(
            text=json.dumps({"data": {"activated": True, "stealth_mode": False}})))
    elif mutation == "stop":
        path = directory / "candidate-positive-wire.json"
        save(path, read(path)[:-2])
    elif mutation == "candidate missing":
        alter_wire(directory, "candidate-positive", 7, "received", lambda f: f["result"]["content"].pop(0))
    elif mutation == "candidate altered":
        altered = base64.b64encode(pixel_art("PNG", (255, 0, 0))).decode()
        alter_wire(directory, "candidate-positive", 7, "received", lambda f: f["result"]["content"][0].update(data=altered))
    elif mutation == "candidate HD missing":
        (directory / "candidate-positive-hd.png").unlink()
    elif mutation == "candidate HD altered":
        (directory / "candidate-positive-hd.png").write_bytes(pixel_art("PNG") + b"changed")
    elif mutation == "wheel preview":
        altered = base64.b64encode(pixel_art("WEBP", (255, 0, 0))).decode()
        alter_wire(directory, "reference-positive", 7, "received", lambda f: f["result"]["content"][0].update(data=altered))
    elif mutation == "wheel HD missing":
        (directory / "reference-positive-hd.png").unlink()
    elif mutation == "wheel HD altered":
        (directory / "reference-positive-hd.png").write_bytes(pixel_art("PNG") + b"changed")
    with pytest.raises(ValueError, match=expected):
        prove_stealth(tmp_path, identity)


@pytest.mark.parametrize("key", ["hwnd", "birthUtcTicks"])
def test_replayed_original_receipt_is_rejected_even_with_matching_results_index(tmp_path, key):
    identity = archive(tmp_path)
    directory = tmp_path / "stealth"
    proof_path = directory / "candidate-positive-proof.json"
    results_path = directory / "results.json"
    proof, index = read(proof_path), read(results_path)
    proof["original"][key] = index["cases"]["reference-positive"]["original"][key]
    index["cases"]["candidate-positive"] = proof
    save(proof_path, proof)
    save(results_path, index)
    with pytest.raises(ValueError, match="different original"):
        prove_stealth(tmp_path, identity)


@pytest.mark.parametrize("mode", ["initial-reacquire", "foreign", "late-reacquire", "pointer"])
def test_positive_launch_restoration_tracks_the_entire_owned_startup(tmp_path, mode):
    identity = archive(tmp_path)
    path = tmp_path / "stealth/candidate-positive-foreground.json"
    rows = read(path)
    index = next(i for i, row in enumerate(rows) if row["stage"] == "after-restore-window")
    restored = rows[index - 1]
    target = next(row["window"] for row in rows[:index] if row["window"] != restored["window"])
    replacement = read(path.with_name("candidate-foreign-proof.json"))["foreign"] if mode == "foreign" else target
    delay = 100 if mode == "late-reacquire" else 3
    retake = {**restored, "window": replacement, "monotonicNs": restored["monotonicNs"] + delay * 10**6,
              "utcTicks": restored["utcTicks"] + delay * 10**4}
    if mode == "pointer":
        retake["cursor"] = [9, 8]
    final = {**restored, "monotonicNs": retake["monotonicNs"] + 10**6, "utcTicks": retake["utcTicks"] + 10**4}
    rows[index:index] = [retake, final]
    save(path, rows)
    if mode == "initial-reacquire":
        proof = prove_stealth(tmp_path, identity)["actual"]["positive"]
        assert [entry["window"]["hwnd"] for entry in proof["path"]] == [
            restored["window"]["hwnd"], target["hwnd"], restored["window"]["hwnd"],
            target["hwnd"], restored["window"]["hwnd"]]
    else:
        with pytest.raises(ValueError, match={"foreign": "unrelated foreground", "late-reacquire": "after startup",
                                             "pointer": "pointer moved"}[mode]):
            prove_stealth(tmp_path, identity)


def test_foreground_must_stay_original_when_denial_guard_releases(tmp_path):
    identity = archive(tmp_path)
    directory = tmp_path / "stealth"
    path = directory / "candidate-positive-foreground.json"
    rows = read(path)
    index = next(i for i, row in enumerate(rows) if row["stage"] == "before-explicit-activation")
    target = read(directory / "candidate-positive-proof.json")["target"]
    rows.insert(index, {**rows[index], "stage": None, "window": target})
    save(path, rows)
    with pytest.raises(ValueError, match="foreground or pointer moved"):
        prove_stealth(tmp_path, identity)


@pytest.mark.parametrize(("side", "before_stage"), [
    ("candidate", "before-stealth-hover"), ("candidate", "before-png"),
    ("candidate", "before-guarded-denial"), ("reference", "before-stealth-hover"),
    ("reference", "before-png"),
])
def test_positive_foreground_cannot_switch_between_live_tool_brackets(tmp_path, side, before_stage):
    identity = archive(tmp_path)
    path = tmp_path / f"stealth/{side}-positive-foreground.json"
    proof = read(path.with_name(f"{side}-positive-proof.json"))
    rows = read(path)
    index = next(i for i, row in enumerate(rows) if row["stage"] == before_stage)
    rows.insert(index, {**rows[index], "stage": None, "window": proof["target"]})
    save(path, rows)
    with pytest.raises(ValueError, match="foreground or pointer moved"):
        prove_stealth(tmp_path, identity)


def test_guarded_denial_must_close_before_explicit_activation_even_with_tied_clocks(tmp_path):
    identity = archive(tmp_path)
    directory = tmp_path / "stealth"
    path = directory / "candidate-positive-foreground.json"
    proof_path = directory / "candidate-positive-proof.json"
    results_path = directory / "results.json"
    rows, proof, results = read(path), read(proof_path), read(results_path)
    guard = next(i for i, row in enumerate(rows) if row["stage"] == "after-guarded-denial")
    active = next(i for i, row in enumerate(rows) if row["stage"] == "before-explicit-activation")
    rows[guard].update({key: rows[active][key] for key in ("monotonicNs", "utcTicks")})
    rows[guard], rows[active] = rows[active], rows[guard]
    proof["activationBracket"][0] = rows[guard]
    results["cases"]["candidate-positive"] = proof
    save(path, rows)
    save(proof_path, proof)
    save(results_path, results)
    with pytest.raises(ValueError, match="guarded denial.*explicit activation"):
        prove_stealth(tmp_path, identity)


@pytest.mark.parametrize("historical", [False, True])
def test_unrelated_stock_process_cannot_vouch_for_a_same_name_target_ancestor(tmp_path, historical):
    identity = archive(tmp_path, historical=historical)
    path = tmp_path / "stealth/candidate-positive-custody.json"
    custody = read(path)
    peer = custody["peer"]
    adapter = next(row for row in peer["inventory"] if row["image"] == "netcoredbg.exe")
    stock = next(image for image in peer["images"] if PureWindowsPath(image).name == "netcoredbg.exe")
    foreign = str(PureWindowsPath(stock).parent.parent / "foreign" / "netcoredbg.exe")
    peer["images"].append(foreign)
    peer["inventory"].append({**adapter, "pid": adapter["pid"] + 1})
    if not historical:
        adapter["imagePath"] = foreign
    save(path, custody)
    with pytest.raises(ValueError, match="installed stock adapter"):
        prove_stealth(tmp_path, identity)


def test_current_custody_cannot_fall_back_to_a_basename_only_stock_ancestor(tmp_path):
    identity = archive(tmp_path)
    path = tmp_path / "stealth/candidate-positive-custody.json"
    custody = read(path)
    for row in custody["peer"]["inventory"]:
        del row["imagePath"]
    save(path, custody)
    with pytest.raises(ValueError, match="installed stock adapter"):
        prove_stealth(tmp_path, identity)


def test_foreign_window_must_remain_foreground_until_target_release(tmp_path):
    identity = archive(tmp_path)
    directory = tmp_path / "stealth"
    path = directory / "candidate-foreign-foreground.json"
    rows = read(path)
    preserved = next(n for n, row in enumerate(rows) if row["stage"] == "foreign-before-target-release")
    sample = {**rows[preserved], "stage": None, "window": rows[0]["window"]}
    rows.insert(preserved, sample)
    save(path, rows)
    with pytest.raises(ValueError, match="foreground or pointer moved"):
        prove_stealth(tmp_path, identity)


def test_clean_aggregate_cannot_hide_an_unresolved_custody_wait(tmp_path):
    identity = archive(tmp_path)
    path = tmp_path / "stealth/reference-destination-custody.json"
    custody = read(path)
    custody["peer"]["wait_outcomes"]["beforeForcedCleanup"] = [{"pid": custody["peer"]["pid"], "state": "unknown"}]
    save(path, custody)
    with pytest.raises(ValueError, match="unresolved wait"):
        prove_stealth(tmp_path, identity)


@pytest.mark.parametrize("field, wrong", [("jobId", 99), ("platform", "linux-x64"), ("stockAdapterSha256", "1" * 64)])
def test_wrong_installed_identity_cannot_qualify(tmp_path, field, wrong):
    identity = archive(tmp_path)
    with pytest.raises(ValueError, match="identity"):
        prove_stealth(tmp_path, {**identity, field: wrong})
