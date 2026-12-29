"""Read retained NCD-047 profile families without running an installed peer."""

from __future__ import annotations

import hashlib
import json
import re
import stat
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from . import native_protocol_content as content

CARD = "NCD-047"
CATALOG = Path(__file__).parent / "fixtures/installed_python_0.23.17/catalog.json"
CATALOG_SHA = "3c4fdba602662411ee264d4b885bf4ba187de27a8b0087a180c1b515969ed418"
WHEEL_SHA = "84f2623d8b641247bb981a61c7458519330cd197390e37790ddf4eb218114cb2"
RELEASE = "0532ba3b77daf7b1604d86d54c91b7a05a0d7e50"
MEMBER_LIMIT = 4 * 1024**2
ARCHIVE_LIMIT = 256 * 1024**2
TRACE_BUDGET = 64 * 1024**2
HOST = "NetCoreDbg.Mcp.Stateless.exe"
SERVER = "NetCoreDbg.Mcp.Stateless.dll"
BRIDGE = "bridge/FlaUIBridge.exe"
COMMON = {SERVER, "YamlDotNet.dll"}
LINUX = COMMON | {"libcoreclr.so", "netcoredbg-mcp-linux-launch", "netcoredbg-adapter-stdout"}
MACOS = COMMON | {"libcoreclr.dylib"}
PLATFORMS = {
    "windows-x64": COMMON | {"coreclr.dll", BRIDGE},
    "linux-x64": LINUX,
    "linux-arm64": LINUX,
    "macos-x64": MACOS
    | {f"intel-net8-debugger-3.1.3-1062/{n}" for n in ("netcoredbg", "libdbgshim.dylib")},
    "macos-arm64": MACOS,
}
STAMP = ("card", "platform", "sourceSha", "runId", "attempt")
FINGERPRINT = ("hostSha256", "packageSha256", "payloadSha256", "packageMembers")
REGISTRATION = (
    *STAMP,
    "producerJobId",
    "packageArtifact",
    "packageArtifactId",
    "packageFile",
    "packageArchiveSha256",
    *FINGERPRINT,
)
FAMILIES = {
    "debugger": ("Installed debugger", "candidate.json", {"AC-007-1", "AC-007-2"}, 212),
    "smoke": ("Installed smoke", "qualification.json", {"AC-009-1", "AC-009-2"}, 58),
    "ui": ("Installed UI", "ui-family.json", {"AC-006-1", "AC-006-2"}, 273),
}
LISTS = {
    "tools": ("tools/list", "name", 135),
    "prompts": ("prompts/list", "name", 8),
    "resources": ("resources/list", "uri", 4),
    "resourceTemplates": ("resources/templates/list", "uriTemplate", 0),
}


@dataclass(frozen=True)
class FamilyUpload:
    """Evidence ZIP plus trusted metadata from its completed Actions observer job.

    Resolve the artifact ID, name and ZIP SHA-256 out of band. Do not copy the job
    or upload identity from inside the ZIP. Bytes are accepted for offline controls.
    """

    family: str
    archive: Path | bytes
    artifact_id: int
    artifact_name: str
    archive_sha256: str
    job: Mapping


def need(ok, message):
    if not ok:
        raise ValueError(message)


def hex_digest(value, size=64):
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{size}}}", value) is not None


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def json_bytes(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def unique_object(items):
    result = dict(items)
    need(len(result) == len(items), "duplicate JSON key")
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique_object)


def same_keys(observed, expected, keys):
    return all(
        key in observed
        and type(observed[key]) is type(expected[key])
        and observed[key] == expected[key]
        for key in keys
    )


def positive(value):
    return type(value) is int and value > 0


def profile_ids(catalog):
    groups = {name: set() for name in FAMILIES}
    for name, tool in catalog["tools"].items():
        family = (
            "ui"
            if name.startswith("ui_")
            else "smoke"
            if name == "run_runtime_smoke" or name.startswith("runtime_smoke_")
            else "debugger"
        )
        groups[family].update(
            (f"tool:{name}", *(f"tool:{name}/{arg}" for arg in tool["inputSchema"]["properties"]))
        )
    for name, prompt in catalog["prompts"].items():
        groups["debugger"].update(
            (f"prompt:{name}", *(f"prompt:{name}/{arg['name']}" for arg in prompt["arguments"]))
        )
    groups["debugger"].update(f"resource:{uri}" for uri in catalog["resources"])
    return groups


def frozen_catalog(path):
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    need(sha(raw) == CATALOG_SHA, "catalog differs from the pinned 0.23.17 catalog")
    catalog = decode(raw)["catalog"]
    groups = profile_ids(catalog)
    need(
        all(len(catalog[key]) == count for key, (_, _, count) in LISTS.items())
        and sum(len(tool["inputSchema"]["properties"]) for tool in catalog["tools"].values()) == 391
        and all(len(groups[family]) == spec[3] for family, spec in FAMILIES.items()),
        "wrong frozen catalog counts",
    )
    return catalog, groups


def check_registration(registration):
    platform = registration.get("platform")
    need(
        isinstance(platform, str)
        and platform in PLATFORMS
        and registration.get("card") == CARD
        and hex_digest(registration.get("sourceSha"), 40),
        "invalid candidate registration",
    )
    need(
        all(
            positive(registration.get(key))
            for key in ("runId", "attempt", "producerJobId", "packageArtifactId")
        ),
        "missing registered producer job or upload identity",
    )
    suffix = f"{platform}-{registration['runId']}-{registration['attempt']}"
    need(
        registration.get("packageArtifact") == f"package-{CARD}-{suffix}"
        and registration.get("packageFile")
        == ("candidate.zip" if platform == "windows-x64" else "candidate.tar.gz")
        and all(
            hex_digest(registration.get(key)) for key in (*FINGERPRINT[:-1], "packageArchiveSha256")
        ),
        "invalid registered package identity",
    )
    members = registration.get("packageMembers")
    need(
        isinstance(members, dict)
        and members.keys() == PLATFORMS[platform]
        and all(hex_digest(value) for value in members.values()),
        "invalid registered package members",
    )


def observer_stamp(upload, registration, current):
    family, job, platform = upload.family, upload.job, registration["platform"]
    need(
        family in FAMILIES and (family == "debugger" or platform == "windows-x64"),
        "no indexed producer for this profile family/platform",
    )
    need(
        positive(upload.artifact_id)
        and upload.artifact_id != registration["packageArtifactId"]
        and hex_digest(upload.archive_sha256),
        "missing source artifact identity",
    )
    need(
        job.get("name") == f"{FAMILIES[family][0]} / {platform}"
        and job.get("status") == "completed"
        and job.get("conclusion") == "success"
        and all(positive(job.get(key)) for key in ("id", "run_id", "run_attempt"))
        and job["id"] != registration["producerJobId"]
        and hex_digest(job.get("head_sha"), 40),
        "missing or foreign Actions observer job",
    )
    observer = dict(
        card=CARD,
        platform=platform,
        sourceSha=job["head_sha"],
        runId=job["run_id"],
        attempt=job["run_attempt"],
    )
    if current:
        need(
            same_keys(observer, registration, STAMP),
            "observer is not in the current candidate run and attempt",
        )
    else:
        need(
            not same_keys(observer, registration, ("runId", "attempt")),
            "diagnostic observer and candidate producer share a reservation",
        )
    suffix = f"{platform}-{observer['runId']}-{observer['attempt']}"
    prefix = (
        f"profiles-{family}-{CARD}"
        if current
        else (
            f"{CARD}-diagnostic-candidate-smoke"
            if family == "smoke"
            else f"diagnostic-{family}-{CARD}"
        )
    )
    need(upload.artifact_name == f"{prefix}-{suffix}", "wrong family upload name or evidence mode")
    return {
        **observer,
        "packageArtifact": f"package-{CARD}-{suffix}",
        "packageFile": registration["packageFile"],
    }


def safe_name(name):
    return (
        isinstance(name, str)
        and "\\" not in name
        and ":" not in name
        and all(part not in ("", ".", "..") for part in name.split("/"))
    )


class Archive:
    def __init__(self, archive):
        self.zip = archive
        self.entries = {}
        folded = set()
        for entry in archive.infolist():
            name = entry.filename.removesuffix("/")
            need(safe_name(name) and name.casefold() not in folded, f"ambiguous ZIP member: {name}")
            folded.add(name.casefold())
            if not entry.is_dir():
                need(
                    stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG),
                    f"non-file ZIP member: {name}",
                )
                self.entries[name] = entry
        self.digests = {}
        self.documents = {}
        self.wires = {}

    def read(self, name):
        entry = self.entries.get(name)
        need(
            entry is not None and 0 < entry.file_size <= MEMBER_LIMIT,
            f"missing or oversized original member: {name}",
        )
        raw = self.zip.read(entry)
        self.digests[name] = sha(raw)
        return raw

    def json(self, name):
        if name not in self.documents:
            self.documents[name] = decode(self.read(name))
        return self.documents[name]

    def wire(self, name):
        if name not in self.wires:
            self.wires[name] = wire_messages(self.json(name))
        return self.wires[name]


@contextmanager
def verified_archive(upload):
    if isinstance(upload.archive, bytes):
        stream = BytesIO(upload.archive)
        size = len(upload.archive)
    else:
        size = upload.archive.stat().st_size
        stream = upload.archive.open("rb")
    with stream:
        need(0 < size <= ARCHIVE_LIMIT, "missing or oversized evidence archive")
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024**2), b""):
            digest.update(block)
        need(digest.hexdigest() == upload.archive_sha256, "source artifact ZIP digest differs")
        stream.seek(0)
        try:
            with ZipFile(stream) as archive:
                yield Archive(archive)
        except (BadZipFile, UnicodeError, KeyError, TypeError, AttributeError) as error:
            raise ValueError(f"invalid {upload.family} archive: {error}") from error


def check_header(data, expected, label):
    need(
        isinstance(data, dict) and same_keys(data, expected, expected), f"foreign {label} identity"
    )


def index_rows(rows, expected):
    need(
        isinstance(rows, list)
        and all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in rows),
        "missing profile or case index",
    )
    by_id = {row["id"]: row for row in rows}
    need(
        len(by_id) == len(rows) and by_id.keys() == expected,
        "missing, duplicate or unassigned profile/case",
    )
    return by_id


def message(frame):
    return {key: value for key, value in frame.items() if key != "direction"}


def wire_messages(frames):
    return [
        (frame["direction"], decode(frame["text"]) if "text" in frame else message(frame))
        for frame in frames
    ]


def exchange_matches(req, reply):
    return (
        "id" in req
        and isinstance(reply, dict)
        and req["id"] == reply.get("id")
        and ("result" in reply) != ("error" in reply)
    )


def proves_request(req, ident):
    kind, _, anchor = ident.partition(":")
    method = {"tool": "tools/call", "prompt": "prompts/get", "resource": "resources/read"}[kind]
    params = req.get("params", {})
    if kind == "resource":
        return req.get("method") == method and params.get("uri") == anchor
    name, _, field = anchor.partition("/")
    return (
        req.get("method") == method
        and params.get("name") == name
        and (not field or field in params.get("arguments", {}))
    )


def render_reply_matches(request, reply, kind):
    if not exchange_matches(request, reply) or "method" in reply or reply.get("jsonrpc") != "2.0":
        return False
    if "error" in reply:
        error = reply["error"]
        return (
            isinstance(error, dict)
            and type(error.get("code")) is int
            and isinstance(error.get("message"), str)
        )
    result = reply["result"]
    if not isinstance(result, dict):
        return False
    if kind == "prompt":
        messages = result.get("messages")
        return (
            isinstance(messages, list)
            and bool(messages)
            and all(
                isinstance(item, dict)
                and item.get("role") in ("user", "assistant")
                and isinstance(content := item.get("content"), dict)
                and content.get("type") == "text"
                and isinstance(content.get("text"), str)
                for item in messages
            )
        )
    contents = result.get("contents")
    return (
        isinstance(contents, list)
        and bool(contents)
        and all(
            isinstance(item, dict)
            and item.get("uri") == request["params"]["uri"]
            and isinstance(item.get("text"), str)
            for item in contents
        )
    )


def debugger_renders(capture, wire, side):
    sent, received = {}, {}
    for index, (direction, msg) in enumerate(wire):
        request_id = msg.get("id")
        if request_id is None:
            continue
        if direction == "received" and "method" in msg and not ({"result", "error"} & msg.keys()):
            continue  # Server-initiated requests do not use the client's request IDs.
        need(
            direction in ("sent", "received") and positive(request_id),
            f"invalid {side} render frame ID or direction",
        )
        by_id = sent if direction == "sent" else received
        need(request_id not in by_id, f"duplicate {side} render frame ID: {request_id}")
        by_id[request_id] = index, msg

    renders = defaultdict(dict)
    last_reply = -1
    for kind, family, method, operand in (
        ("prompt", "prompts", "prompts/get", "name"),
        ("resource", "resources", "resources/read", "uri"),
    ):
        for call in capture["capture"][family]:
            request, reply = call["request"], call["response"]
            request_id = request.get("id")
            params = request.get("params")
            need(
                positive(request_id)
                and request_id in sent
                and request_id in received
                and request.get("jsonrpc") == "2.0"
                and request.get("method") == method
                and "result" not in request
                and "error" not in request
                and isinstance(params, dict)
                and isinstance(params.get(operand), str)
                and (kind != "prompt" or isinstance(params.get("arguments", {}), dict)),
                f"invalid or missing {side} {kind} render frames: {request_id}",
            )
            sent_at, wire_request = sent[request_id]
            received_at, wire_reply = received[request_id]
            exchange = {"request": wire_request, "response": wire_reply}
            need(
                last_reply < sent_at < received_at
                and json_bytes(wire_request) == json_bytes(request)
                and json_bytes(wire_reply) == json_bytes(reply)
                and render_reply_matches(wire_request, wire_reply, kind)
                and exchange in capture["exchanges"],
                f"unbound {side} {kind} render frames: {request_id}",
            )
            renders[f"{kind}:{params[operand]}"][str(request_id)] = exchange
            last_reply = received_at
    return renders


def debugger_protocol(archive, origin, catalog):
    captures = {}
    bound_captures = {}
    for side in ("candidate", "reference"):
        member = f"raw/{side}.json"
        raw = archive.json(member)
        need(raw["origin"] == origin, "debugger MCP originals belong to another pair")
        capture = raw["capture"]
        installed = capture["catalog"]
        need(
            capture["command"][:1] == [origin[f"{side}Entry"]]
            and all(isinstance(frame.get("text"), str) for frame in capture["frames"]),
            f"foreign {side} render connection or missing frame text",
        )
        wire = wire_messages(capture["frames"])
        exchanges = capture["exchanges"]
        for key, (method, identity, _) in LISTS.items():
            pages = capture["capture"]["lists"][key]["exchanges"]
            entries = {}
            need(bool(pages), f"missing {side} catalog list exchange for {key}")
            for call in pages:
                req, reply = call["request"], call["response"]
                need(
                    req.get("method") == method
                    and exchange_matches(req, reply)
                    and call in exchanges
                    and ("sent", req) in wire
                    and ("received", reply) in wire,
                    f"unbound {side} {key} catalog response",
                )
                for entry in reply["result"][key]:
                    ident = entry[identity]
                    need(ident not in entries, f"duplicate {side} {key} catalog entry")
                    entries[ident] = entry
            need(
                entries == installed[key] and entries.keys() == catalog[key].keys(),
                f"incorrect installed {side} {key} catalog",
            )
            if side == "reference":
                need(entries == catalog[key], f"wrong released {key} catalog")
        expected = profile_ids(catalog)
        actual = profile_ids(installed)
        need(
            all(expected[family] <= actual[family] for family in FAMILIES),
            f"{side} catalog omitted a released option",
        )
        captures[side] = debugger_renders(capture, wire, side)
        bound_captures[side] = capture["capture"]
        content.verify_capture(bound_captures[side], exchanges)
    comparison = content.compare(bound_captures["reference"], bound_captures["candidate"])
    need(not comparison["findings"], f"Installed render or resource differs: {comparison['findings']}")
    return captures


def inline_debugger_wire(archive, arm, request, reply):
    roots = (
        "output",
        "source-edit/build",
        "source-edit/enc",
        "source-edit/source",
        "values/buffer",
        "values/stock",
    )
    matches = []
    for root in roots:
        member = f"{root}/{arm}/frames.json"
        wire = archive.wire(member)
        if ("sent", request) in wire and ("received", reply) in wire:
            matches.append(member)
    need(len(matches) == 1, "inline debugger exchange does not identify a unique original wire")
    return matches[0]


def resource_originals(archive, row):
    from .native_protocol_qualification import console_observers

    ident = row["id"]
    names, replay = console_observers()[ident]
    origin = archive.json("origin.json")
    captures = []
    for name in names:
        raw = archive.json(name)
        arm = "candidate" if name.startswith("raw/candidate") else "reference"
        capture = raw["capture"]
        need(
            raw["origin"] == origin and capture["command"][:1] == [origin[f"{arm}Entry"]],
            f"foreign {arm} resource capture: {name}",
        )
        captures.append(capture)
    _, reference, actual = replay(*captures)
    for side, observed in (("reference", reference), ("actual", actual)):
        need(
            observed and json_bytes(row[side].get("runtime")) == json_bytes(observed),
            f"unbound {side} active resource observation: {ident}",
        )
    return names


def debugger_record(archive, row, protocol):
    ident = row["id"]
    originals = set()
    if not ident.startswith("tool:"):
        need(
            row["request"].keys() == {"candidate", "reference"},
            f"missing paired MCP requests: {ident}",
        )
        profile, _, field = ident.partition("/") if ident.startswith("prompt:") else (ident, "", "")
        for side, arm in (("actual", "candidate"), ("reference", "reference")):
            part = row[side]
            member = f"raw/{arm}.json"
            renders = protocol[arm].get(profile, {})
            requests = [call["request"] for call in renders.values()]
            need(
                part["originals"][member] == archive.digests[member]
                and renders
                and json_bytes(part["renders"]) == json_bytes(renders)
                and json_bytes(row["request"][arm]) == json_bytes(requests),
                f"unbound {arm} MCP render: {ident}",
            )
            if ident.startswith("prompt:"):
                need(
                    any(
                        "result" in call["response"] and proves_request(call["request"], ident)
                        for call in renders.values()
                    )
                    and (not field or any(not proves_request(request, ident) for request in requests)),
                    f"missing {arm} MCP render variant: {ident}",
                )
            originals.add(member)
        if ident.startswith("resource:"):
            originals.update(resource_originals(archive, row))
        return originals
    for side, arm in (("actual", "candidate"), ("reference", "reference")):
        observations = row[side]
        linked = set(observations) - row["request"].keys()
        need(
            (
                not linked
                or linked == {"frames", "journal", "observation", "source"}
                and ident.split("/")[0] == "tool:apply_code_change"
            )
            and row["request"].keys() <= observations.keys(),
            f"unpaired debugger groups: {ident}",
        )
        for key in linked - {"frames"}:
            member = observations[key]
            originals.add(member)
            if member not in archive.digests:
                archive.read(member)
        matched = False
        for label, requested in row["request"].items():
            item = observations[label]
            if isinstance(item, list):
                calls, wire_member = item, observations.get("frames")
            else:
                calls, wire_member = (
                    (item["exchanges"], item["wire"]) if "wire" in item else ([item], None)
                )
            need(bool(calls), f"missing original debugger exchange: {ident}/{label}")
            raw_requests = [message(call["request"]) for call in calls]
            if side == "actual":
                listed = (
                    [message(req) for req in requested]
                    if isinstance(requested, list)
                    else [message(requested)]
                )
                need(
                    raw_requests == listed,
                    f"debugger request differs from the observed exchange: {ident}/{label}",
                )
            wire = None
            if wire_member is not None:
                wire = archive.wire(wire_member)
                originals.add(wire_member)
            for req, call in zip(raw_requests, calls, strict=True):
                reply = call["response"]
                if reply is None:
                    need(
                        ident == "tool:stop_debug"
                        and side == "actual"
                        and label == "stop-overlap"
                        and wire is not None
                        and ("sent", req) in wire
                        and not any(
                            direction == "received" and msg.get("id") == req["id"]
                            for direction, msg in wire
                        ),
                        "unwitnessed debugger EOF",
                    )
                    continue
                need(
                    exchange_matches(req, reply)
                    and (
                        wire is None
                        or (("sent", req) in wire and ("received", message(reply)) in wire)
                    ),
                    f"uncorrelated debugger exchange: {ident}",
                )
                if wire is None:
                    originals.add(inline_debugger_wire(archive, arm, req, message(reply)))
                matched |= proves_request(req, ident)
        need(matched, f"missing literal debugger request and response for {side} {ident}")
    return originals


def smoke_record(archive, row, historical):
    ident = row["id"]
    name, _, field = ident.removeprefix("tool:").partition("/")
    request = row["request"]
    need(
        request["tool"] == name and request.get("profile", request.get("operand", "")) == field,
        f"mislabeled smoke request: {ident}",
    )
    originals = set()
    for side, arm in (("actual", "candidate"), ("reference", "reference")):
        observation = row[side]
        if "wire" in observation:
            relative = observation["wire"]
            need(relative == f"sources/{arm}/frames.json", "foreign durable smoke wire")
            member, expected = f"installed-profiles/{relative}", observation["wireSha256"]
            wire = archive.wire(member)
            request_id = observation["requestId"]
        elif "originals" in observation:
            original = observation["originals"]
            need(
                original["directory"] == f"scenarios/{request['case']}/{arm}",
                "foreign smoke scenario wire",
            )
            member = f"installed-profiles/{original['directory']}/frames.json"
            wire = archive.wire(member)
            expected, request_id = original["members"]["frames.json"], observation["call"]["id"]
        else:
            need(
                side == "reference" and request.get("case") == "debug-preflight",
                "missing smoke original",
            )
            from .native_smoke_qualification_capture import historical_reference

            pin = historical_reference("windows-x64", request["case"])
            check_header(
                observation,
                {key: pin[key] for key in ("sourceSha", "runId", "attempt", "jobId", "artifactId", "member")},
                "frozen reference smoke",
            )
            original = observation["original"]
            member = f"installed-profiles/{original['member']}"
            nested = observation["member"]
            expected, request_id = observation["archiveSha256"], observation["call"]["id"]
            need(
                original["member"] == f"frozen-reference/{observation['artifactId']}.zip"
                and original["sha256"] == expected == pin["artifactSha256"]
                and observation["installation"]["releaseCommit"] == RELEASE
                and observation["installation"]["wheelSha256"] == WHEEL_SHA,
                "foreign frozen reference smoke original",
            )
            if member not in historical:
                with ZipFile(BytesIO(archive.read(member))) as frozen_zip:
                    frozen = Archive(frozen_zip)
                    historical[member] = frozen.wire(nested), frozen.digests[nested]
            wire, digest = historical[member]
            need(digest == observation["memberSha256"], "frozen smoke wire digest differs")
        originals.add(member)
        need(
            archive.digests[member] == expected and positive(request_id),
            "smoke original digest or request ID differs",
        )
        pair = [(direction, msg) for direction, msg in wire if msg.get("id") == request_id]
        need(
            [direction for direction, _ in pair] == ["sent", "received"],
            f"missing, repeated or reversed {side} smoke exchange: {ident}",
        )
        (_, sent), (_, received) = pair
        need(
            positive(sent["id"]) and positive(received["id"])
            and exchange_matches(sent, received)
            and proves_request(sent, ident)
            and sent["params"]["arguments"] == observation["arguments"],
            f"unbound {side} smoke exchange: {ident}",
        )
        need(smoke_reply_succeeded(received), f"unsuccessful {side} smoke reply: {ident}")
    return originals


def smoke_reply_succeeded(reply):
    from .native_inspection_wire_replay import tool_body

    # All indexed smoke profiles expect a successful call, which can report a blocked or stopped run.
    result = reply.get("result")
    if (
        reply.get("jsonrpc") != "2.0"
        or "method" in reply
        or not isinstance(result, dict)
        or result.get("isError", False) is not False
    ):
        return False
    try:
        envelope = tool_body(reply)
        if "structuredContent" in result and json_bytes(result["structuredContent"]) != json_bytes(envelope):
            return False
    except ValueError:
        return False
    return (
        "error" not in envelope
        and "protocolError" not in envelope
        and isinstance(data := envelope.get("data"), dict)
        and isinstance(status := data.get("status"), str)
        and bool(status.strip())
        and status != "INVALID_SETUP"
    )


def family_reader(archive, upload, observer, registration, catalog, expected):
    family = upload.family
    _, summary_name, case_ids, _ = FAMILIES[family]
    candidate = archive.json("candidate.json")
    check_header(
        candidate, {key: registration[key] for key in REGISTRATION}, "candidate registration"
    )
    job_id = upload.job["id"]
    check_header(candidate, {"jobId": job_id}, "candidate observer job")
    check_header(candidate.get("observer"), observer, "candidate observer")
    observer_header = {key: observer[key] for key in STAMP}
    observer_header.update(
        jobId=job_id,
        packageSha256=registration["packageSha256"],
        hostSha256=registration["hostSha256"],
    )
    summary = archive.json(summary_name)
    need(summary.get("ownedCleanup") is True, "missing family cleanup observation")
    context = {"candidate.json", summary_name}
    if family == "debugger":
        trace_header = {**observer, "jobId": job_id, "packageSha256": registration["packageSha256"]}
        origin = archive.json("origin.json")
        check_header(
            origin,
            {
                **observer_header,
                "card": "NCD-007",
                "wheelSha256": WHEEL_SHA,
                "referenceCommit": RELEASE,
                "packageMembers": registration["packageMembers"],
            },
            "debugger origin",
        )
        need(
            origin["assembly"]
            == {k: v for k, v in candidate.items() if k not in ("cases", "ownedCleanup")}
            and origin["candidateEntry"] == candidate["host"]
            and hex_digest(origin["referenceEntrySha256"]),
            "debugger origin did not observe the registered entry",
        )
        protocol = debugger_protocol(archive, origin, catalog)
        context.add("origin.json")
    elif family == "smoke":
        trace_header = observer_header
        check_header(
            summary,
            {**observer_header, "packageMembers": registration["packageMembers"], "gaps": {}},
            "smoke summary",
        )
        identity = archive.json("installed-profiles/identity.json")
        check_header(
            identity,
            {
                **observer_header,
                "wheelSha256": WHEEL_SHA,
                "referenceReleaseCommit": RELEASE,
                "referenceVersion": "0.23.17",
                "host": candidate["host"],
                "package": candidate["package"],
            },
            "smoke profile origin",
        )
        replayed = archive.json("installed-profiles/replayed.json")
        check_header(replayed, {**observer_header, "gaps": {}}, "smoke paired replay")
        replayed_rows = index_rows(replayed["rows"], expected)
        historical = {}
        context.update(("installed-profiles/identity.json", "installed-profiles/replayed.json"))
    else:
        trace_header = {
            key: observer_header[key] for key in ("card", "platform", "sourceSha", "packageSha256")
        }
        trace_header["card"] = "NCD-006"
        members = {n: registration["packageMembers"][n] for n in (SERVER, "coreclr.dll", BRIDGE)}
        check_header(
            summary,
            {**observer_header, "card": "NCD-006", "packageMembers": members},
            "UI family summary",
        )
        prepared = archive.json("prepared-pair.json")
        check_header(
            prepared,
            {**{k: summary[k] for k in (*STAMP, "jobId")}, "purpose": "qualification"},
            "UI prepared pair",
        )
        package = prepared["package"]
        need(
            package["sha256"] == registration["packageSha256"]
            and package["path"] == candidate["package"]
            and package["members"] == {**members, HOST: registration["hostSha256"]}
            and prepared["wheel"]["sha256"] == WHEEL_SHA
            and hex_digest(prepared["wheel"]["entrySha256"]),
            "UI prepared package or reference differs",
        )
        need(prepared["profiles"].keys() == {"primary", "fallback"}, "missing UI install profiles")
        for role, install in prepared["profiles"].items():
            need(
                install["hostSha256"] == registration["hostSha256"]
                and install["bridgeSha256"] == members[BRIDGE]
                and install["members"]
                == {k: v for k, v in package["members"].items() if k != BRIDGE}
                and bool(install["bridge"]) == (role == "primary")
                and bool(install["parkedBridge"]) == (role == "fallback"),
                f"wrong installed UI {role} profile",
            )
        context.add("prepared-pair.json")
    index = archive.json("profiles.json")
    check_header(index, trace_header, "profile index")
    groups = defaultdict(dict)
    for ident, row in {
        **index_rows(index["rows"], expected),
        **index_rows(summary["cases"], case_ids),
    }.items():
        locator = row.get("source")
        need(
            isinstance(locator, str)
            and re.fullmatch(r"traces/[A-Za-z0-9_-]+\.json", locator) is not None
            and row.get("status") == "PRODUCT_WORKS"
            and isinstance(row.get("observed"), str)
            and row["observed"].strip(),
            f"invalid or unproved family index row: {ident}",
        )
        groups[locator][ident] = row
    need(
        groups.keys() == {member for member in archive.entries if member.startswith("traces/")},
        "missing, duplicate or unindexed trace member",
    )
    need(
        sum(archive.entries[loc].file_size for loc in groups) <= TRACE_BUDGET,
        "source trace set exceeds budget",
    )
    sources, rows = {}, []
    for locator, indexed in groups.items():
        trace = archive.json(locator)
        check_header(trace, trace_header, "original trace")
        for ident, row in index_rows(trace["records"], indexed.keys()).items():
            need(
                row.get("observed") == indexed[ident]["observed"]
                and (
                    row.get("status") == "PRODUCT_WORKS"
                    or family == "smoke"
                    and "status" not in row
                )
                and all(
                    isinstance(row.get(side), dict) and row[side]
                    for side in ("request", "reference", "actual")
                ),
                f"unproved or missing original request/reference/actual: {ident}",
            )
            if ident in case_ids:
                continue
            if family == "debugger":
                originals = debugger_record(archive, row, protocol)
            elif family == "smoke":
                need(
                    row == replayed_rows[ident], f"smoke trace differs from paired replay: {ident}"
                )
                originals = smoke_record(archive, row, historical)
                for member in (*originals, *context, "profiles.json"):
                    if member != summary_name:
                        need(
                            summary["originalMembers"][member] == archive.digests[member],
                            f"unsealed smoke member: {member}",
                        )
            else:
                owner = ident.removeprefix("tool:").partition("/")[0]
                root = row.get("evidenceRoot")
                need(
                    locator == f"traces/{owner}.json"
                    and isinstance(root, str)
                    and safe_name(root)
                    and any(name.startswith(f"{root}/") for name in archive.entries),
                    f"missing UI original family root: {ident}",
                )
                originals = set()
            pointer = {
                "artifactId": upload.artifact_id,
                "artifact": upload.artifact_name,
                "archiveSha256": upload.archive_sha256,
                "observer": {**observer, "jobId": job_id},
                "indexMember": "profiles.json",
                "traceMember": locator,
                "members": {
                    n: archive.digests[n]
                    for n in sorted(originals | context | {"profiles.json", locator})
                },
            }
            rows.append(
                {**{k: v for k, v in row.items() if k != "status"}, "sourceEvidence": pointer}
            )
            sources[ident] = locator
        if family == "smoke":
            need(
                summary["originalMembers"][locator] == archive.digests[locator],
                f"unsealed smoke member: {locator}",
            )
    return rows, sources


def read_diagnostic_family(
    registration: Mapping, upload: FamilyUpload, *, catalog_path: Path = CATALOG
) -> dict:
    """Return observations from one isolated diagnostic, with no qualification index."""
    check_registration(registration)
    observer = observer_stamp(upload, registration, current=False)
    catalog, expected = frozen_catalog(catalog_path)
    with verified_archive(upload) as archive:
        records, _ = family_reader(
            archive, upload, observer, registration, catalog, expected[upload.family]
        )
    return {
        "mode": "diagnostic",
        "family": upload.family,
        "producer": {key: registration[key] for key in REGISTRATION},
        "observer": {**observer, "jobId": upload.job["id"]},
        "observations": records,
        "missingProfiles": sorted(set.union(*expected.values()) - expected[upload.family]),
    }


def compose_current_profiles(
    registration: Mapping,
    uploads: Sequence[FamilyUpload],
    *,
    current: Mapping,
    catalog_path: Path = CATALOG,
) -> dict[str, dict]:
    """Return one platform's profiles.json and traces/ for the authenticated current reservation.

    The caller supplies the current NCD-047 Origin.stamp() and the upload metadata for
    completed family jobs. Use profiles-<family>-NCD-047-<platform>-<run>-<attempt>
    for these uploads. The caller must retain the source ZIPs and verify their hosted
    registration. Case receipts, platform matrix acceptance and release are separate.
    """
    check_registration(registration)
    need(
        registration["attempt"] == 1 and same_keys(current, registration, (*STAMP, "packageArtifact", "packageFile")),
        "registration is not the selected current candidate",
    )
    catalog, expected = frozen_catalog(catalog_path)
    need(
        len(uploads) == len(FAMILIES) and {upload.family for upload in uploads} == FAMILIES.keys(),
        "missing or duplicate current profile family",
    )
    need(
        len({upload.artifact_id for upload in uploads}) == len(uploads)
        and len({upload.job.get("id") for upload in uploads}) == len(uploads),
        "duplicate source upload or observer job",
    )
    observers = [observer_stamp(upload, registration, current=True) for upload in uploads]
    header = {key: registration[key] for key in (*STAMP, *FINGERPRINT)}
    output, index = {}, []
    for upload, observer in sorted(
        zip(uploads, observers, strict=True), key=lambda pair: pair[0].family
    ):
        with verified_archive(upload) as archive:
            records, sources = family_reader(
                archive, upload, observer, registration, catalog, expected[upload.family]
            )
            if upload.family == "ui":
                from .native_assembled_contract import _windows_ui

                verified = _windows_ui(archive, upload, records, expected["ui"], observer)
                need(verified.keys() == expected["ui"], "incomplete Windows UI replay")
                records = verified.values()
        for row in records:
            name = sources[row["id"]].removeprefix("traces/")
            locator = f"traces/{upload.family}-{name}"
            normalized = {**row, "status": "PRODUCT_WORKS"}
            output.setdefault(locator, {**header, "records": []})["records"].append(normalized)
            index.append(
                {
                    "id": row["id"],
                    "source": locator,
                    "observed": row["observed"],
                    "status": "PRODUCT_WORKS",
                }
            )
    ids = {row["id"] for row in index}
    need(
        len(index) == len(ids) == 543 and ids == set.union(*expected.values()),
        "incomplete current platform profile set",
    )
    sizes = [len(json_bytes(trace)) for trace in output.values()]
    need(
        max(sizes) <= MEMBER_LIMIT and sum(sizes) <= TRACE_BUDGET,
        "normalized trace set exceeds judge budget",
    )
    output["profiles.json"] = {**header, "rows": sorted(index, key=lambda row: row["id"])}
    need(
        len(json_bytes(output["profiles.json"])) <= MEMBER_LIMIT,
        "normalized profile index exceeds judge budget",
    )
    return output
