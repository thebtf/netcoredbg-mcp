"""NCD-043 receipt assembly. Diagnostics do not call this module."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from zipfile import ZipFile, ZipInfo

from . import native_installed_pair as pair
from . import native_protocol_content as content
from . import native_protocol_content_runner as runner
from . import native_protocol_encoding as encoding
from . import native_protocol_negotiation as negotiation
from . import native_protocol_prompt_grid as grid
from . import native_protocol_replay as replay
from .native_lifecycle_launch import payload, refusal_of
from .native_provider_evidence import original_tool_pairs
from .installed_python_reference import DIGEST, RELEASE, TESTS, WHEEL
from .native_replacement_verify import encoded, load, require, target_path

CARD = runner.CARD
CATALOG = TESTS / "fixtures/installed_python_0.23.17/catalog.json"
CASES = ("AC-043-1", "AC-043-2")
PROTOCOL = (
    "negotiation", "pagination", "annotations-encoding", "roots-fallback", "roots-eof",
    "progress-log", "cancellation", "mux-receivers", "mux-non-owner-stop",
)
GUI = ("grid", "file-picker", "persistent-modifiers", "annotated-click", "drag")
TRACE_LIMIT = 4 * 1024 * 1024
TRACE_TOTAL_LIMIT = 64 * 1024 * 1024


def sha(value, length=64):
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{length}}}", value) is not None


@dataclass(frozen=True)
class HostedJob:
    source: str
    platform: str
    run: int
    attempt: int
    job: int

    def __post_init__(self):
        require(sha(self.source, 40) and self.platform in pair.HOSTS
                and all(type(value) is int and value > 0 for value in (self.run, self.attempt, self.job)),
                "Invalid qualification job identity")

    @property
    def header(self):
        return {"card": CARD, "sourceSha": self.source, "platform": self.platform,
                "runId": self.run, "attempt": self.attempt, "jobId": self.job}

    @property
    def artifact(self):
        return f"{CARD}-{self.platform}-{self.run}-{self.attempt}"


def package_members(platform):
    return ("NetCoreDbg.Mcp.Stateless.dll", "coreclr.dll", "bridge/FlaUIBridge.exe") if platform == "windows-x64" else (
        "NetCoreDbg.Mcp.Stateless.dll", "libcoreclr.so", "netcoredbg-adapter-stdout",
    )


def read_member(archive: ZipFile, name: str, limit: int, *, execute=False) -> ZipInfo:
    matches = [info for info in archive.infolist() if info.filename.casefold() == name.casefold()]
    require(len(matches) == 1, f"Missing or ambiguous archive member: {name}")
    info = matches[0]
    mode = info.external_attr >> 16
    require(info.filename == name and not info.is_dir() and stat.S_IFMT(mode) in (0, stat.S_IFREG)
            and (not execute or mode & 0o111) and 0 < info.file_size <= limit,
            f"Invalid archive member: {name}")
    return info


@dataclass(frozen=True)
class CandidateInstall:
    job: HostedJob
    package: Path
    executable: Path
    package_sha: str
    host_sha: str
    members: tuple[tuple[str, str], ...]

    @classmethod
    def observe(cls, job: HostedJob, package: Path, executable: Path):
        host = pair.HOSTS[job.platform]
        require(package.name == f"netcoredbg-mcp-native-{job.platform}.zip" and executable.name == host
                and package.is_absolute() and executable.is_absolute() and executable.parent != package.parent,
                "Expected the package and its separate installed candidate")
        require(not executable.is_symlink() and not package.is_symlink(), "Candidate inputs cannot be links")
        reported = package_members(job.platform)
        linux_exec = (host, *pair.LINUX_HELPERS) if job.platform == "linux-x64" else ()
        required = {host, *reported, *linux_exec}
        digests = {}
        with ZipFile(package) as bundle:
            members = bundle.infolist()
            require(len({info.filename.casefold() for info in members}) == len(members),
                    "Duplicate or ambiguous archive member")
            names = {info.filename for info in members}
            require(required <= names,
                    f"Missing required archive members: {sorted(required - names)}")
            for info in members:
                name, mode = info.filename, info.external_attr >> 16
                path = PurePosixPath(name)
                require(path.as_posix() == name and not path.is_absolute()
                        and ".." not in path.parts and "\\" not in name and ":" not in name
                        and not info.is_dir() and stat.S_IFMT(mode) in (0, stat.S_IFREG)
                        and 0 <= info.file_size <= 256 * 1024 * 1024
                        and (name not in required or info.file_size > 0)
                        and (name not in linux_exec or mode & 0o111),
                        f"Invalid archive member: {name}")
                installed = executable.parent / name
                require(installed.resolve() == installed and installed.is_file(), f"Missing installed member: {name}")
                if job.platform == "linux-x64":
                    require(installed.stat().st_mode & 0o111 == mode & 0o111,
                            f"Installed execute bits differ from package: {name}")
                with bundle.open(info) as stream:
                    digest = pair.stream_sha256(stream)
                require(pair.sha256(installed) == digest, f"Installed member differs from package: {name}")
                if name in required:
                    digests[name] = digest
            for installed in executable.parent.rglob("*"):
                name = installed.relative_to(executable.parent).as_posix()
                require(installed.resolve() == installed and (installed.is_dir() or name in names),
                        f"Unexpected installed member: {name}")
        return cls(job, package, executable, pair.sha256(package), digests[host],
                   tuple((name, digests[name]) for name in reported))

    @property
    def header(self):
        return {**self.job.header, "packageSha256": self.package_sha, "hostSha256": self.host_sha,
                "packageMembers": dict(self.members)}

    def verify(self):
        require(self == self.observe(self.job, self.package, self.executable), "Candidate install changed")


@dataclass(frozen=True)
class ReleasedWheel:
    wheel: Path
    executable: Path

    def verify(self):
        require(self.wheel.name == WHEEL and pair.sha256(self.wheel) == DIGEST and self.executable.is_file(),
                "Expected the separately installed pinned reference wheel")
        require(self.executable.is_absolute()
                and self.executable.resolve(strict=True) == self.executable,
                "The reference entry point must be absolute and unlinked")

    def entry_digest(self):
        return pair.sha256(self.executable)

    def package_files(self, platform):
        venv = self.executable.parent.parent
        if platform == "windows-x64":
            site = venv / "Lib/site-packages"
        else:
            sites = list((venv / "lib").glob("python*/site-packages"))
            require(len(sites) == 1, "The installed reference package location is ambiguous")
            site = sites[0]
        require(site.is_dir() and site.resolve(strict=True) == site, "The installed reference package is missing or linked")
        files = {}
        with ZipFile(self.wheel) as archive:
            for member in archive.infolist():
                if member.is_dir() or not member.filename.startswith("netcoredbg_mcp/"):
                    continue
                relative = PurePosixPath(member.filename)
                require(".." not in relative.parts and member.filename not in files, "Invalid reference package member")
                installed = site.joinpath(*relative.parts)
                with archive.open(member) as source:
                    expected = pair.stream_sha256(source)
                require(installed.is_file() and installed.resolve(strict=True) == installed
                        and pair.sha256(installed) == expected,
                        f"The installed reference package changed: {member.filename}")
                files[member.filename] = expected
        require(bool(files), "The pinned wheel has no reference package files")
        return files


def profile_catalog():
    catalog = load(CATALOG)["catalog"]
    prompts = catalog["prompts"]
    resources = catalog["resources"]
    profiles = {}
    for name, args in content.declared_arguments(prompts).items():
        profiles[f"prompt:{name}"] = (name, None)
        profiles.update({f"prompt:{name}/{arg}": (name, arg) for arg in args})
    profiles.update({f"resource:{uri}": (uri, None) for uri in resources})
    require((len(prompts), len(resources), len(profiles)) == (8, 4, 17), "Wrong frozen profile inventory")
    return {"tools": [], "prompts": list(prompts), "resources": list(resources)}, profiles


def runtime_requirements(platform, profiles):
    ui = GUI if platform == "windows-x64" else ("negotiated-ui-absence-or-refusal",)
    return {*PROTOCOL, *profiles, *(f"debug-gui/{journey}" for journey in ui)}


def qualification_origin(candidate, reference):
    return {**candidate.header, "scope": "qualification", "candidateEntry": str(candidate.executable),
            "referenceEntry": str(reference.executable), "wheelSha256": DIGEST, "referenceCommit": RELEASE}


class Originals:
    """Read only originals stamped during capture. An upload is checked again before printing."""

    def __init__(self, directory: Path, candidate: CandidateInstall, reference: ReleasedWheel):
        self.directory = directory.resolve(strict=True)
        self.origin = qualification_origin(candidate, reference)
        self.members = {}
        self.read("origin.json", self.origin)

    def read(self, name, expected=None):
        require(name == "origin.json" or re.fullmatch(r"raw/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.json", name),
                f"Not an original member: {name}")
        path = self.directory / name
        require(path.is_file() and path.resolve() == path, f"Missing or linked original member: {name}")
        require(0 < path.stat().st_size <= pair.MAX_ARTIFACT_BYTES, f"Invalid original member size: {name}")
        with path.open("rb") as stream:
            payload = stream.read(pair.MAX_ARTIFACT_BYTES + 1)
        require(len(payload) <= pair.MAX_ARTIFACT_BYTES, f"Oversized original member: {name}")
        digest = hashlib.sha256(payload).hexdigest()
        require(self.members.setdefault(name, digest) == digest, f"Original member changed: {name}")

        def unique(items):
            result = dict(items)
            require(len(result) == len(items), f"Duplicate JSON field in original member: {name}")
            return result

        row = json.loads(payload, object_pairs_hook=unique)
        if name == "origin.json":
            require(encoded(row) == encoded(expected), "Original archive belongs to a different install or job")
            return row
        require(encoded(row["origin"]) == encoded(self.origin), f"Foreign original member: {name}")
        return row["capture"]

    def check_negotiation(self, record, side, profile, dialect):
        work = target_path(self.origin["candidateEntry"]).parents[1]
        command = [self.origin[f"{side}Entry"]]
        if side == "candidate":
            command.append("--legacy-compat")
        if profile == negotiation.ENCODING:
            command.extend(("--project", str(work / "fixture")))
        workspace = (work / f"linux-ui-{side}" if profile == negotiation.PLATFORM_REFUSAL
                     else work / "run" / f"{side}-{profile}")
        require(record.get("command") == command and record.get("startupCwd") == str(workspace),
                f"{side} {profile} used a different installed registration or workspace")
        negotiation.require_owned_lifetime(record, f"{side} {profile}", self.origin["platform"],
                                           profile=profile, dialect=dialect)

    def paired_protocol(self, names, observer):
        def verify(*captures):
            for side, name, capture in zip(runner.SIDES * (len(names) // 2), names, captures, strict=True):
                expected = self.origin[f"{side}Entry"]
                profile = next((profile for profile in negotiation.PROFILES
                                if name == f"raw/{side}-{profile}.json"), None)
                dialects = profile is not None or "command" not in capture
                records = capture.items() if dialects else ((None, capture),)
                for dialect, record in records:
                    require(isinstance(record, dict), f"Invalid original connection for {name}")
                    if profile is not None:
                        self.check_negotiation(record, side, profile, dialect)
                        continue
                    command = record.get("command")
                    require(isinstance(command, list) and bool(command) and command[0] == expected,
                            f"{side} protocol capture used a different install")
                    prefix = ["--legacy-compat"] if side == "candidate" else []
                    tail = command[1 + len(prefix):]
                    require(command[1:1 + len(prefix)] == prefix and (not tail or (
                        len(tail) == 2 and tail[0] == "--project" and target_path(tail[1]).is_absolute())),
                        f"{side} used a different installed MCP entry mode")
                    if dialects:
                        negotiation.require_owned_lifetime(record, f"{side} negotiation", self.origin["platform"])
            return observer(*captures)

        return self.replay(names, verify)

    def replay(self, names, observer):
        """Invoke a code-side semantic observer, never deserialize a pass or a replay result."""
        require(bool(names) and len(set(names)) == len(names) and "origin.json" not in names,
                "An observation needs distinct raw members")
        captures = [self.read(name) for name in names]
        for name, capture in zip(names, captures, strict=True):
            side = "reference" if re.search(r"(?:^|/|-)reference(?:[.-])", name) else "candidate"
            if "command" not in capture and name != f"raw/linux-ui-{side}.json":
                continue
            command = capture["command"]
            require(isinstance(command, list) and bool(command) and command[0] == self.origin[f"{side}Entry"],
                    f"Original {name} ran a different {side} install")
            if name == f"raw/linux-ui-{side}.json":
                self.check_negotiation(capture, side, negotiation.PLATFORM_REFUSAL, "legacy")
        request, reference, actual = observer(*captures)
        require(all(isinstance(value, dict) and value for value in (request, reference, actual)),
                "The observer must return the request, reference and actual evidence")
        return {
            "request": request, "reference": reference, "actual": actual,
            "originals": {name: self.members[name] for name in names},
        }


def begin_qualification(directory, candidate, reference, *, expected_source, owned_children):
    job = candidate.job
    require(expected_source == job.source == os.environ.get("GITHUB_SHA")
            and os.environ.get("GITHUB_ACTIONS") == "true", "Expected exact hosted qualification source")
    admission = pair.admission(CARD, job.platform, TESTS.parent, job.source, run_id=job.run,
                               attempt=job.attempt, owned_children=owned_children)
    scratch = pair.owned_scratch(runner.SCRATCH_LABEL, job.platform, job.run, job.attempt).resolve(strict=True)
    require(all(path.resolve(strict=True).is_relative_to(scratch) for path in (
        candidate.package, candidate.executable, reference.wheel, reference.executable,
    )), "The formal job must use one private candidate and one private reference install")
    expected = pair.owned_evidence("043-qualification", job.platform, job.run, job.attempt)
    require(directory == expected and not directory.exists(), "Expected fresh exact qualification evidence directory")
    candidate.verify()
    reference.verify()
    pair.save(directory / "origin.json", qualification_origin(candidate, reference))
    retain_original(directory, "raw/admission.json", candidate, reference, admission)
    retain_original(directory, "raw/reference-install.json", candidate, reference,
                    {"entrySha256": reference.entry_digest(), "packageFiles": reference.package_files(job.platform)})


def retain_original(directory, name, candidate, reference, capture):
    """Called by the live producer at capture time, not by diagnostic archive replay."""
    require(re.fullmatch(r"raw/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.json", name), "Invalid raw member name")
    origin = qualification_origin(candidate, reference)
    require(encoded(load(directory / "origin.json")) == encoded(origin), "Live capture does not own this archive")
    pair.save(directory / name, {"origin": origin, "capture": capture})


def console_child_count():
    mux_spawns = 2 * len(runner.SIDES) * sum(runner.mux.OWNED_PER_SIDE.values())
    stdio_spawns = len(runner.SIDES) * (2 + 2 + 1 + 3) + 2 * sum(map(len, runner.PROMPT_PAGINATION_CONNECTIONS.values()))
    return stdio_spawns + mux_spawns


def capture_console(output, candidate, reference, *, expected_source, adapter, additional_children, diagnostics):
    """Collect the fixed protocol observations from the admitted installed pair."""
    job = candidate.job
    work = pair.owned_scratch(runner.SCRATCH_LABEL, job.platform, job.run, job.attempt) / "work"
    host = pair.HOSTS[job.platform]
    script = "Scripts/netcoredbg-mcp.exe" if job.platform == "windows-x64" else "bin/netcoredbg-mcp"
    require(candidate.executable == work / "install" / host and reference.executable == work / "reference/env" / script
            and adapter.resolve(strict=True).is_relative_to(work) and adapter.is_file(),
            "Console capture requires the admitted private installs and debugger")
    begin_qualification(output, candidate, reference, expected_source=expected_source,
                        owned_children=console_child_count() + additional_children)
    retain_original(output, "raw/stock-input.json", candidate, reference,
                    {"adapter": str(adapter), "sha256": pair.sha256(adapter)})
    sides = {"reference": (reference.executable, [], work / "run/reference"),
             "candidate": (candidate.executable, ["--legacy-compat"], work / "run/candidate")}

    def retain(name, capture):
        retain_original(output, name, candidate, reference, capture)

    (diagnostics / "raw").mkdir(parents=True)
    runner.capture_console_observers(job.platform, sides, adapter, TESTS.parent, work, diagnostics, retain)


def prompt_sites(reply, catalog):
    return {row["call"]: row for message in reply.get("result", {}).get("messages", [])
            for row in content.references(message["content"].get("text", ""), catalog)
            if row["kind"] != "unrecognised"}


def literal_at(result, message_index, line, literal):
    messages = result["messages"]
    require(type(message_index) is int and 0 <= message_index < len(messages) and type(line) is int and line > 0,
            "Invalid prompt occurrence locator")
    lines = messages[message_index]["content"]["text"].splitlines(keepends=True)
    first_line = literal.splitlines()[0]
    column = lines[line - 1].find(first_line) if line <= len(lines) else -1
    return column >= 0 and "".join(lines[line - 1:])[column:].startswith(literal)


def prompt_tool_payload(result):
    blocks = result.get("content", [])
    if [block.get("type") for block in blocks] == ["image", "text"] and not result.get("isError"):
        body = json.loads(blocks[1]["text"])
        require(isinstance(body, dict), "Invalid annotated screenshot data")
        return False, body
    return payload(result)


def prior_operand(origin, frames, rendered_at, sent_at):
    reply_id, path = origin["replyId"], origin["path"]
    require(type(reply_id) is int and isinstance(path, list) and bool(path), "Invalid prompt operand source")
    position, reply = frames["received", reply_id]
    require(rendered_at < position < sent_at and "result" in reply and not reply["result"].get("isError"),
            "Prompt operand did not come from an earlier successful reply on this connection")
    value = reply["result"]
    if frames["sent", reply_id][1]["method"] == "tools/call":
        require(refusal_of(*prompt_tool_payload(value)) is None, "Prompt operand source tool refused the request")
    for index, key in enumerate(path):
        if isinstance(value, str) and path[:index] in (["content", 0, "text"], ["content", 1, "text"]):
            value = json.loads(value)
        if isinstance(value, dict) and isinstance(key, str) and key in value:
            value = value[key]
        elif isinstance(value, list) and type(key) is int and 0 <= key < len(value):
            value = value[key]
        else:
            raise ValueError("Prompt operand source is absent from its original reply")
    return value


def bind_prompt_uses(originals, profile, fresh, runtime, catalog):
    """Bind journey observations to actual render occurrences, not every illustrative mention."""
    entries = [*fresh.values(), *runtime["actual"].get("pairedRuntimeRenders", [])]
    fresh_results = [entry["response"].get("result") for entry in entries if "result" in entry["response"]]
    uses = runtime["actual"].get("promptUses", [])
    require(uses or runtime["actual"].get("platformOnly") is True
            or not any(prompt_sites(entry["response"], catalog) for entry in fresh.values()),
            f"Missing original runtime calls for {profile}")
    seen = set()
    verified = []
    wires = {}
    for use in uses:
        member, render_id, call_id, literal = (use[key] for key in ("member", "renderId", "callId", "literal"))
        require(member in runtime["originals"] and isinstance(literal, str) and bool(literal)
                and type(render_id) is int and type(call_id) is int and render_id != call_id,
                f"Unbound runtime prompt use for {profile}")
        if member not in wires:
            wire = originals.read(member)
            require(wire["command"][0] == originals.origin["candidateEntry"], "Prompt use ran a different candidate")
            runner.verify_frames(wire, profile)
            wires[member] = {(direction, message["id"]): (index, message)
                             for index, (direction, message) in enumerate(replay.messages(wire["frames"]))
                             if "id" in message and (direction == "sent" or "method" not in message)}
        frames = wires[member]
        start, prompt = frames["sent", render_id]
        rendered_at, rendered = frames["received", render_id]
        sent_at, request = frames["sent", call_id]
        received_at, reply = frames["received", call_id]
        require(start < rendered_at < sent_at < received_at and prompt["method"] == "prompts/get"
                and prompt["params"]["name"] == profile.split(":", 1)[1].split("/", 1)[0],
                f"Wrong original prompt or call order for {profile}")
        site = prompt_sites(rendered, catalog).get(literal)
        result = rendered.get("result")
        message_index, line = use["messageIndex"], use["line"]
        if site is None or not isinstance(result, dict) or result not in fresh_results:
            raise ValueError(f"Call does not follow an original prompt render: {literal}")
        require(literal_at(result, message_index, line, literal),
                f"Call does not follow the original prompt occurrence: {literal}")
        raw_line = result["messages"][message_index]["content"]["text"].splitlines()[line - 1]
        columns = [match.start() + 1 for match in re.finditer(re.escape(literal.splitlines()[0]), raw_line)]
        column = use.get("column", columns[0] if len(columns) == 1 else None)
        require(column in columns, f"Ambiguous prompt occurrence: {literal}")
        occurrence = (member, render_id, message_index, line, column, literal)
        require(occurrence not in seen, f"Repeated prompt occurrence: {literal}")
        seen.add(occurrence)
        kind = site["kind"]
        method = {"tool": "tools/call", "resource": "resources/read", "prompt": "prompts/get"}[kind]
        selector = "uri" if kind == "resource" else "name"
        invoked = request["params"]
        arguments = invoked.get("arguments", {})
        sources = use.get("operandSources", {})
        require(request["method"] == method and invoked.get(selector) == site["name"]
                and set(sources) <= set(site["arguments"]) <= set(arguments),
                f"Wrong original request for {literal}")
        for key, origin in sources.items():
            require(encoded(arguments[key]) == encoded(prior_operand(origin, frames, rendered_at, sent_at)),
                    f"Wrong literal argument {key} in {literal}: value differs from its original source")
        if kind != "resource":
            try:
                expression = ast.parse(literal, mode="eval").body
            except SyntaxError:
                expression = None
            if isinstance(expression, ast.Call):
                for keyword in expression.keywords:
                    if keyword.arg is None or keyword.arg in sources:
                        continue
                    try:
                        value = ast.literal_eval(keyword.value)
                    except (ValueError, TypeError):
                        continue
                    if value is not Ellipsis:
                        require(encoded(arguments[keyword.arg]) == encoded(value),
                                f"Wrong literal argument {keyword.arg} in {literal}")
        if "error" in reply:
            refusal = reply["error"].get("message")
            require(isinstance(refusal, str) and bool(refusal), "Prompt reply has an empty JSON-RPC error")
        else:
            refusal = refusal_of(*prompt_tool_payload(reply["result"])) if kind == "tool" else None
        require(refusal == use.get("refusal"), f"Prompt refusal differs for {literal}: {refusal!r}")
        verified.append({**use, "arguments": arguments, "refusal": refusal, "column": column,
                         "renderSha256": content.digest(result),
                         "renderResponseIndex": rendered_at, "callResponseIndex": received_at})
    return verified


def prompt_occurrences(entries, catalog, uses, *, platform, released_unresolved=None):
    unique = {}
    for use in uses:
        key = (use["member"], use["renderId"], use["callId"])
        require(unique.setdefault(key, use) == use, f"Conflicting prompt call provenance: {key}")
    evidence = []
    for entry in entries:
        render = entry["response"].get("result")
        if render is None:
            continue
        digest = content.digest(render)
        for message_index, message in enumerate(render["messages"]):
            text = message["content"]["text"]
            positions = [match.start() for expression in (content.IDENTITY, content.URI) for match in expression.finditer(text)]
            for offset, site in zip(positions, content.references(text, catalog), strict=True):
                if site["kind"] == "unrecognised":
                    continue
                line, column = text.count("\n", 0, offset) + 1, offset - text.rfind("\n", 0, offset)
                linked = [use for use in unique.values() if (use["renderSha256"], use["messageIndex"], use["line"], use["column"], use["literal"])
                          == (digest, message_index, line, column, site["call"])]
                diagnostics = {}
                legacy = released_unresolved.get(content.reference_key(site)) if released_unresolved else None
                if legacy is not None:
                    require(not linked and not legacy["blocks"] and content.resolve(site, catalog) == legacy["released_state"],
                            f"Historical reference disposition differs for {site['call']}")
                    disposition, reason = "released-unresolved", legacy["note"]
                    diagnostics = {"missingArguments": legacy["released_state"]["missing_arguments"],
                                   **{key: legacy[key] for key in ("correctedReference", "supersededBy") if legacy.get(key)}}
                elif linked:
                    disposition = "expected-refusal" if linked[0]["refusal"] is not None else "runtime-use"
                    reason = "Original request and outcome on the rendered connection"
                elif platform == "linux-x64" and site["name"].startswith("ui_"):
                    disposition, reason = "platform-inapplicable", "Windows desktop effect; see negotiated Linux UI disposition"
                else:
                    disposition, reason = "illustrative", "Catalog name recognized; not a registered effect"
                evidence.append({"renderId": entry["request"]["id"], "messageIndex": message_index, "line": line, "column": column,
                                 "kind": site["kind"], "literal": site["call"], "disposition": disposition, "reason": reason,
                                 **diagnostics,
                                 **({"uses": [{key: row[key] for key in ("member", "renderId", "callId")} for row in linked]} if linked else {})})
    return evidence


def require_stale_uses(uses):
    wrong = [row for row in uses if row["literal"] == "get_variables(variables_reference=42)"]
    require(len(wrong) == 2 and wrong[0]["renderSha256"] == wrong[1]["renderSha256"]
            and (wrong[0]["line"], wrong[0]["column"]) < (wrong[1]["line"], wrong[1]["column"])
            and wrong[0]["callResponseIndex"] < wrong[1]["callResponseIndex"]
            and wrong[0]["refusal"] is None and wrong[1]["refusal"] is not None
            and wrong[0]["operandSources"] == wrong[1]["operandSources"],
            "Missing original current/stale pair bound to the same handle")


def renders(reference, candidate, expected_entries, profiles):
    sides = {"reference": reference, "candidate": candidate}
    for name, record in sides.items():
        require(record["command"][0] == expected_entries[name], f"{name} render used a different install")
        eof = record["eof"]
        require(eof["natural"] is True and eof["forced"] is False and type(eof["exit_code"]) is int
                and eof["exit_code"] == 0 and eof["remaining_observed_processes"] == 0
                and eof["stdout_residue"] == "" and not record["children"]["unnamedPids"],
                f"{name} render did not drain its original owner")
        runner.verify_frames(record, name)
        content.verify_capture(record["capture"], record["exchanges"])
    comparison = content.compare(reference["capture"], candidate["capture"])
    require(not comparison["findings"], f"Installed render or resource differs: {comparison['findings']}")
    views = {side: content.rendered(record["capture"]) for side, record in sides.items()}
    result = {}
    for profile, (name, arg) in profiles.items():
        family = "prompts" if profile.startswith("prompt:") else "resources"
        selected = {}
        for side, view in views.items():
            rows = [row for row in view[family] if row.get("name", row.get("uri")) == name]
            if arg is not None:
                require(any(arg in (row["params"].get("arguments") or {}) for row in rows)
                        and any(arg not in (row["params"].get("arguments") or {}) for row in rows),
                        f"{side} did not exercise both presence and omission of {profile}")
            require(bool(rows), f"Missing {side} renders or reads for {profile}")
            selected[side] = {str(row["request"]["id"]): {"request": row["request"], "response": row["response"]}
                              for row in rows}
        result[profile] = selected
    return result, comparison["references"]["released_unresolved"]


def replay_pagination(reference, candidate, prompt_reference, prompt_candidate):
    evidence = {}
    request = {}
    peers = {"reference": reference, "candidate": candidate}
    comparison = runner.prompt_pagination_observation(peers, catalog_guidance=True)
    for side, records in peers.items():
        require(records.keys() == set(runner.PROMPT_PAGINATION_CONNECTIONS[side]), f"Wrong {side} pagination connections")
        evidence[side] = {}
        request[side] = {}
        for dialect, record in records.items():
            modern = dialect == "modern"
            observed = comparison[side][dialect]
            require("error" not in observed, f"{side}/{dialect} catalog guidance failed: {observed.get('error')}")
            require(not any("error" in page for page in observed["catalog"].values()),
                    f"{side}/{dialect} has an invalid cursor or listing")
            guidance = observed.get("guidance", {})
            if not modern:
                require(guidance.keys() == negotiation.INVESTIGATE_VARIANTS.keys(), f"{side} missing legacy guidance")
                for symptom, render in guidance.items():
                    require("error" not in render and (side == "reference" or "documentedChanges" in render),
                            f"{side} {symptom} guidance failed: {render.get('error')}")
            _, exchanges = negotiation.pagination_exchanges(record["frames"], modern)
            request[side][dialect] = [sent for sent, _ in exchanges]
            evidence[side][dialect] = {"replies": [reply for _, reply in exchanges], "close": record["afterClose"]}
            if guidance:
                evidence[side][dialect]["guidance"] = guidance
    for symptom in negotiation.INVESTIGATE_VARIANTS:
        require(evidence["reference"]["legacy"]["guidance"][symptom]["description"]
                == evidence["candidate"]["legacy"]["guidance"][symptom]["description"],
                f"Paired {symptom} guidance description differs")
    for side, records in (("reference", prompt_reference), ("candidate", prompt_candidate)):
        require(records.keys() == set(runner.PROMPT_PAGINATION_CONNECTIONS[side]), f"Wrong {side} prompt connections")
        for dialect, record in records.items():
            modern = dialect == "modern"
            negotiation.prompt_pagination_summary(record, modern=modern)
            _, pages = negotiation.pagination_exchanges(record["frames"], modern)
            request[side][dialect].extend(sent for sent, _ in pages)
            evidence[side][dialect]["promptReplies"] = [reply for _, reply in pages]
            evidence[side][dialect]["promptClose"] = record["afterClose"]
    return request, evidence["reference"], evidence["candidate"]


def replay_encoding(reference, candidate):
    peers = {"reference": reference, "candidate": candidate}
    discovery = {}
    for side, records in peers.items():
        require(records.keys() == {"legacy", "modern"}, "Missing installed encoding dialect")
        for dialect, record in records.items():
            negotiation.require_clean_pagination_eof(record)
            observed = record["observation"]
            wire = list(replay.bound_calls(record["frames"], observed.get("calls", {})).values())
            meta = {"_meta": encoding.META} if dialect == "modern" else {}
            if dialect == "modern":
                replay.matches(wire[0]["request"], "server/discover", meta)
                discovery[side] = wire[0]
                if side == "reference":
                    require(len(wire) == 1 and wire[0]["response"] == observed["discovery"],
                            "Wheel encoding discovery did not come from its own wire")
                    continue
                require(negotiation.MODERN in wire[0]["response"].get("result", {}).get("supportedVersions", []),
                        "Native encoding discovery did not negotiate modern")
            else:
                replay.matches(wire[0]["request"], "initialize", {"protocolVersion": negotiation.PROTOCOL,
                    "clientInfo": {"name": "encoding-consumer", "version": "1"}, "capabilities": {}})
                require(wire[0]["response"].get("result", {}).get("protocolVersion") == negotiation.PROTOCOL,
                        "Encoding did not negotiate the released dialect")
            descriptors = {tool["name"]: tool.get("outputSchema") for row in wire[1:] if row["request"]["method"] == "tools/list"
                           for tool in row["response"]["result"]["tools"]}
            require(descriptors == observed["tools"], "Output schemas were not read from the original catalog")
            for label, name, args in encoding.PROBES:
                replay.matches(observed["calls"][label]["request"], "tools/call", {**meta, "name": name, "arguments": args})
            replay.matches(observed["calls"]["unknown-method"]["request"], "encoding_unknown_method", meta)
    result = encoding.compare(peers)
    differences = {field: result[field] for field in (
        "schemaDifferences", "encodingDifferences", "missingTools", "extraTools", "annotationContractDifferences",
        "stateChangeDifferences", "retainedReadDifferences",
    ) if result[field]}
    require(not differences and result.get("promptArgumentContainerErrors", {}).keys() == peers.keys(),
            f"Exact installed wire encoding or tool annotation evidence differs: {differences}")
    calls = {side: {dialect: row["observation"]["calls"] for dialect, row in records.items()
                    if "calls" in row["observation"]} for side, records in peers.items()}
    return {"legacy": {name: row["request"] for name, row in calls["candidate"]["legacy"].items()},
            "modernDiscovery": {side: row["request"] for side, row in discovery.items()}}, {
        "calls": calls["reference"], "modernDiscovery": discovery["reference"]["response"],
    }, {"calls": calls["candidate"], "modernDiscovery": discovery["candidate"]["response"], "comparison": result}


def replay_roots_fallback(reference, candidate):
    evidence = {}
    requests = {}
    for side, records in (("reference", reference), ("candidate", candidate)):
        require(records.keys() == {"legacy"}, f"Unexpected {side} fallback connections")
        record = records["legacy"]
        negotiation.require_clean_pagination_eof(record)
        require("observationError" not in record, f"{side} roots fallback did not finish")
        replay.messages(record["frames"])
        reads = negotiation.roots_fallback_summary(record["frames"], record["startupCwd"])
        require(all(row["observedStartupCwd"] for row in reads.values()), f"{side} did not read the fallback sources")
        requests[side] = [json.loads(frame["text"]) for frame in record["frames"] if frame["direction"] == "sent"]
        evidence[side] = {"reads": reads, "close": record["afterClose"]}
    return requests, evidence["reference"], evidence["candidate"]


def replay_grid(candidate, samples, processes, retirement, *,
                program, oracle_dir, program_sha, wire_member):
    frames = candidate["frames"]
    result = grid.replay(frames, samples, processes, retirement, program, oracle_dir,
                         program_sha=program_sha)
    require(result["observedHit"] == "direct-provider-cell-text", "Grid example missed the passive provider cell")
    pairs = original_tool_pairs(frames)
    exchanges = [pairs[step["toolRequestId"]] for step in result["bindings"]]
    return {"render": result["bindings"], "calls": [row["request"] for row in exchanges]}, {
        "originalItem": samples[0]["observation"]["virtualGrid"]["target"],
        "decoy": [sample["decoy"]["virtualGrid"]["target"] for sample in samples],
    }, {
        "replies": [row["response"] for row in exchanges], "receiver": result, "retirement": retirement,
        "promptUses": [{"member": wire_member, "renderId": step["promptRequestId"],
                        "callId": step["toolRequestId"], "literal": step["literal"],
                        "messageIndex": step["messageIndex"], "line": step["line"]} for step in result["bindings"]],
    }


def console_observers():
    def entries(label=""):
        suffix = f"-{label}" if label else ""
        return tuple(f"raw/{side}{suffix}.json" for side in runner.SIDES)

    return {
        "negotiation": (entries("negotiation"), replay.negotiated),
        "pagination": (entries("catalog-guidance") + entries("prompt-pagination"), replay_pagination),
        "annotations-encoding": (entries("encoding"), replay_encoding),
        "roots-fallback": (entries("roots-fallback"), replay_roots_fallback),
        "roots-eof": (entries("negotiation"), replay.roots_eof),
        "progress-log": (entries() + entries("execution"), replay.progress),
        "cancellation": (entries("execution"), replay.cancellation),
        "mux-receivers": (entries(runner.mux_active.JOURNEY), replay.mux_receivers),
        "mux-non-owner-stop": (entries(runner.mux_active.STOP_JOURNEY), replay.mux_non_owner_stop),
        "resource:debug://breakpoints": (entries() + entries("breakpoints"), replay.breakpoints),
        **{f"resource:{uri}": (entries(), partial(replay.active_resource, uri=uri))
           for uri in runner.active_stage.STAGE_URIS},
    }


def replay_console(originals):
    """Report independently replayable console observations without issuing a qualification receipt."""
    observations, gaps = {}, {}
    for key, observer in console_observers().items():
        try:
            observations[key] = originals.paired_protocol(*observer)
        except (ValueError, KeyError, TypeError) as error:
            gaps[key] = f"{type(error).__name__}: {error}"
    return {"observations": observations, "gaps": gaps}


def prepare_receipt(output, candidate, reference, observers, *, store):
    """Rebuild formal rows from paired renders and explicitly registered raw semantic replay.

    Each key in observers names an independently required effect or protocol check. A producer
    cannot opt it out, add a diagnostic result or substitute a render for the runtime observer.
    """
    coverage, profiles = profile_catalog()
    fixed = console_observers()
    require(not fixed.keys() & observers.keys(), "Cannot replace a formal protocol observer")
    observers = {**observers, **fixed}
    required = runtime_requirements(candidate.job.platform, profiles)
    require(observers.keys() == required,
            f"Incomplete runtime observers; missing {sorted(required - observers.keys())}; "
            f"unexpected {sorted(observers.keys() - required)}")
    candidate.verify()
    reference.verify()
    require(not reference.executable.is_relative_to(candidate.executable.parent),
            "The reference and candidate must use different installs")
    originals = Originals(output, candidate, reference)
    reference_install = originals.read("raw/reference-install.json")
    require(reference_install.get("entrySha256") == reference.entry_digest(),
            "The installed reference entry changed after capture")
    package_files = reference.package_files(candidate.job.platform)
    require(reference_install.get("packageFiles") == package_files,
            "The installed reference package changed after capture")
    render_paths = ("raw/reference.json", "raw/candidate.json")
    expected_entries = {side: originals.origin[f"{side}Entry"] for side in ("reference", "candidate")}
    left, right = (originals.read(name) for name in render_paths)
    render_rows, released_unresolved = renders(left, right, expected_entries, profiles)
    admission = originals.read("raw/admission.json")
    require(all(admission.get(key) == candidate.header[key] for key in ("sourceSha", "runId", "attempt", "platform"))
            and type(admission.get("ownedChildren")) is int and admission["ownedChildren"] > console_child_count(),
            "Missing exact admission for the full qualification cohort")
    stock = originals.read("raw/stock-input.json")
    adapter = Path(stock["adapter"])
    require(adapter.is_absolute() and adapter.resolve(strict=True) == adapter
            and sha(stock["sha256"]) and pair.sha256(adapter) == stock["sha256"],
            "The stock debugger changed after the installed capture")
    render_origins = {name: originals.members[name] for name in render_paths}
    live = {key: (originals.paired_protocol if key in fixed else originals.replay)(*observers[key])
            for key in sorted(required)}
    catalog = content.catalog_of(right["capture"])
    for key, rows in render_rows.items():
        if key.startswith("prompt:"):
            observed = live[key]
            observed["actual"]["promptUses"] = bind_prompt_uses(originals, key, rows["candidate"], observed, catalog)
    require_stale_uses(live["prompt:debug-mistakes"]["actual"]["promptUses"])
    for key in sorted(required):
        if key.startswith("debug-gui/"):
            observed = live[key]
            profile = observed["actual"]["promptProfile"]
            observed["actual"]["promptUses"] = bind_prompt_uses(
                originals, profile, render_rows[profile]["candidate"], observed, catalog
            )
    documents = {}
    left_catalog = content.catalog_of(left["capture"])
    for profile, rows in render_rows.items():
        if not profile.startswith("prompt:") or "/" in profile:
            continue
        observations = [live[profile]["actual"], *(live[key]["actual"] for key in sorted(required)
                        if key.startswith("debug-gui/") and live[key]["actual"].get("promptProfile") == profile)]
        uses = [use for row in observations for use in row["promptUses"]]
        name = profile.split(":", 1)[1]
        path = f"occurrences/{name}.json"
        dynamic = {row["request"]["id"]: row for observation in observations
                   for row in observation.get("pairedRuntimeRenders", [])}
        documents[path] = {**candidate.header,
                           "reference": prompt_occurrences(rows["reference"].values(), left_catalog, (),
                                                           platform=candidate.job.platform, released_unresolved=released_unresolved),
                           "candidate": prompt_occurrences(rows["candidate"].values(), catalog, uses, platform=candidate.job.platform),
                           "runtimeVariants": prompt_occurrences(dynamic.values(), catalog, uses, platform=candidate.job.platform)}
        live[profile]["actual"]["occurrences"] = path

    def emit(key, checks):
        location = f"traces/{key.replace('://', '-').replace(':', '-').replace('/', '-')}.json"
        observed = f"{candidate.job.platform}: " + ", ".join(checks)
        row = {"id": key, "observed": observed}
        record = {**row, **{field: {check: live[check][field] for check in checks}
                            for field in ("request", "reference", "actual", "originals")}}
        if key in profiles:
            peer_renders = render_rows[key]
            record["request"]["renderOrRead"] = [row["request"] for row in peer_renders["candidate"].values()]
            for field, side in (("reference", "reference"), ("actual", "candidate")):
                record[field]["renderOrRead"] = peer_renders[side]
            record["originals"]["renderOrRead"] = render_origins
        documents[location] = {**candidate.header, "records": [record]}
        return {**row, "status": "PRODUCT_WORKS", "source": location}

    profile_rows = [emit(key, (key,)) for key in profiles]
    documents["profiles.json"] = {**candidate.header, "rows": profile_rows}
    gui = tuple(key for key in sorted(required) if key.startswith("debug-gui/"))
    cases = [emit(CASES[0], PROTOCOL), emit(CASES[1], (*profiles, *gui))]
    receipt = {**candidate.header, "artifact": candidate.job.artifact, "coverage": coverage,
               "ownedCleanup": True, "cases": cases}
    documents["qualification.json"] = receipt
    traces = {row["source"] for row in (*profile_rows, *cases)}
    trace_bytes = 0
    members = dict(originals.members)
    for name, value in documents.items():
        payload = encoded(value) + b"\n"
        size = len(payload)
        require(size <= TRACE_LIMIT, f"Qualification member exceeds verifier limit: {name}")
        if name in traces:
            trace_bytes += size
        members[name] = hashlib.sha256(payload).hexdigest()
    require(trace_bytes <= TRACE_TOTAL_LIMIT, "Total qualification traces exceed verifier limit")
    if store:
        for name, value in documents.items():
            pair.save(output / name, value)
    return receipt, members


def check_uploaded_members(evidence, evidence_sha, members):
    require(sha(evidence_sha) and 0 < evidence.stat().st_size <= pair.MAX_ARTIFACT_BYTES
            and pair.sha256(evidence) == evidence_sha, "Wrong hosted evidence ZIP digest or size")
    with ZipFile(evidence) as archive:
        for name, digest in members.items():
            with archive.open(read_member(archive, name, pair.MAX_ARTIFACT_BYTES)) as stream:
                require(pair.stream_sha256(stream) == digest, f"Uploaded original or derived member differs: {name}")


def uploaded_receipt(output, candidate, reference, observers, *, evidence, evidence_sha, package, package_sha):
    """Return the judge's log line only after exact uploaded ZIPs match independent replay."""
    receipt, members = prepare_receipt(output, candidate, reference, observers, store=False)
    check_uploaded_members(evidence, evidence_sha, members)
    require(sha(package_sha) and pair.sha256(package) == package_sha, "Wrong hosted package ZIP digest")
    with ZipFile(package) as archive:
        require(len(archive.infolist()) == 1, "Expected one installed bundle in the package upload")
        with archive.open(read_member(archive, candidate.package.name, 256 * 1024 * 1024)) as stream:
            require(pair.stream_sha256(stream) == candidate.package_sha, "Uploaded bundle is not the installed package")
    return "NATIVE_REPLACEMENT_EVIDENCE " + encoded({
        **receipt, "archiveSha256": evidence_sha, "packageArchiveSha256": package_sha,
        "packageFile": candidate.package.name, "packageArtifact": f"package-{candidate.job.artifact}",
    }).decode("utf-8")
