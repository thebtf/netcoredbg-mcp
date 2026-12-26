"""Observe launch, restart and stop of the owned NativePauseApp fixture through a peer.

Both installed peers (the native stateless host in its implicit ``--legacy-compat`` route
and the released Python CLI) are driven with the same snake_case request and judged by the
fixture's own output, not by the reply alone:

* the fixture prints one ``NCD037_FACTS`` line per opt-in launch, carrying its PID, its own
  start time, its current directory, its argv and three fixed environment values;
* each fact is compared with an independently retained identity: the exact
  ``(pid, create_time)`` of a descendant of the one peer process this observer spawned,
  proven by its immediate-parent chain, whose command line names the staged assembly and
  whose working directory is read from the OS, never from the reply;
* redaction is checked on the whole ``start_debug`` reply: launch metadata may name the
  variables, never quote a value, and an ambient canary must not appear anywhere;
* ``restart_debug`` with and without rebuild is observed on the same owned console: the
  saved configuration is reused, so the generation nonce stays the same and only the
  process identity and the fixture's own facts may change a lifetime. A restart that
  rebuilds must show a public build result from this restart and a re-emitted assembly,
  never the result of an earlier build.

Nothing here stands in for the card's judged run; this module is the callable observer the
hosted runner drives. It refuses before any subprocess is created unless the machine is a
disposable GitHub-hosted Linux x64 or Windows x64 runner for this repository at the given
SHA, so a developer workstation never starts the product or the fixture.

    python -m tests.native_lifecycle_launch --peer native --platform windows-x64 \\
        --entry <installed host> --debugger <stock netcoredbg> \\
        --program <built NativePauseApp.dll> --sha <checkout sha> \\
        --root <fresh dir> --output <fresh dir> -- --legacy-compat
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, TypeVar

import psutil

from .native_debugger_platforms import (
    ADDITIONAL, admit_assembled, darwin_adjacent_shim, replay_platform, shim_name, shim_source,
)
from .native_installed_pair import sha256, stream_sha256

from . import native_lifecycle_observations as observations
from . import native_lifecycle_port_custody as ports
from . import native_lifecycle_shim_alternate as alternate_shim
from . import native_lifecycle_startup_failure as startup_failure

T = TypeVar("T")

# The implicit session route this observer is written against. Both peers speak it.
PROTOCOL = "2025-11-25"
CLIENT = {"name": "native-lifecycle-launch", "version": "1"}
MUX_OWNER = "agent-A"
MUX_OTHER = "agent-B"
ATTACH_RETRY_WITNESS = "retained-retry.json"
ATTACH_RETRY_MARKER = "ncd037-stage-cleanup-marker"
ATTACH_RETAINED_ERROR = "CLR detach is unconfirmed; the attach owner is retained until safe cleanup."
REQUIRED_TOOLS = (
    "debuggee_activity",
    "get_build_diagnostics",
    "get_debug_state",
    "get_output",
    "inspect_debug_launch_compatibility",
    "restart_debug",
    "start_debug",
    "stop_debug",
    "verify_debug_freshness",
)

FACTS_PREFIX = "NCD037_FACTS "
FACT_ENVIRONMENT = ("NCD037_ENV_A", "NCD037_ENV_B", "NCD037_ENV_C")
GENERATION_VARIABLE = "NCD037_FACTS"
CANARY_VARIABLE = "NCD037_CANARY"
CANARY_VALUE = "ncd037-ambient-canary"
INHERITED_ENV_NAME = "NCD037_INHERITED_ENV"
INHERITED_ENV_VALUE = "ncd037-private-inherited-value"
INHERITED_ENV_REMOVAL = {INHERITED_ENV_NAME: None}

# The staged fixture project. A rebuild is only observable where the peer's own build
# writes, so the assembly lives at the path `dotnet build -c Debug` emits for this project
# inside the project the peer is pinned to.
PROJECT_FILE = "NativePauseApp.csproj"
PROJECT_SOURCE = "Program.cs"
BUILD_CONFIGURATION = "Debug"
BUILD_TARGET = "net8.0"
# .NET assembly version components stop at 65534, so the rebuilding restart bumps the
# staged project to one fixed, valid version instead of a random one.
PROJECT_VERSION = "1.0.37"
STARTUP_FAILURE_MARKER = "NCD037 deliberate prebuild failure"
# The repository fixture the driver builds once. Its project and single source are staged
# into the peer's project root so the peer's own build has something in scope to rebuild.
FIXTURE_DIRECTORY = Path(__file__).resolve().parent / "fixtures" / "NativePauseApp"

PROFILE_FILE = ".netcoredbg-mcp.launch.json"
PROFILE_NAME = "lifecycle"
MISSING_PROFILE = "ncd037-absent-profile"
PROFILE_VALUE_A = "ncd037-profile-a"
PROFILE_VALUE_C = "ncd037-profile-c"
TOOL_VALUE_B = "ncd037-tool-b"
TOOL_VALUE_C = "ncd037-tool-c"

ARMED_ENVIRONMENT = FACT_ENVIRONMENT + (GENERATION_VARIABLE,)
SECRET_VALUES = (PROFILE_VALUE_A, PROFILE_VALUE_C, TOOL_VALUE_B, TOOL_VALUE_C, CANARY_VALUE)
ARGUMENTS = ("ncd037-arg-alpha", "ncd037 arg beta")

PLATFORMS = {"windows-x64": ("Windows", "X64"), "linux-x64": ("Linux", "X64")}
SHIM_ALTERNATE = "shim-alternate"
LAUNCH_OPTIONS = "launch-options"
ATTACH_METRIC = "attach-metric"
ATTACH_CASE_MEMORY = "attach-case-memory"
ATTACH_METRIC_WAIT_MS = 200
JOURNEYS = ("full", "observations", "restart", "attach", ATTACH_METRIC, ATTACH_CASE_MEMORY, "owner-tools", "cleanup", "startup-failure",
            "stop-overlap", "mux", SHIM_ALTERNATE, LAUNCH_OPTIONS)
MACHINES = {"amd64": "X64", "x86_64": "X64", "arm64": "ARM64", "aarch64": "ARM64"}

# States a launched session may report while the debuggee is alive. ``unknown``, ``idle``
# and a missing state are never accepted as evidence of a running launch.
LIVE_STATES = ("running", "continued", "launch")
TERMINAL_STATES = ("idle", "terminated", "exited")

# ``Process.StartTime`` (fixture side) and ``psutil`` create time (observer side) read the
# same OS record at different resolutions; a second is generous without admitting another
# process, and the exact PID plus the live handle carry the identity.
BIRTH_TOLERANCE_MS = 1000
BOOT_TIMEOUT = 45.0
CALL_TIMEOUT = 180.0
FACT_TIMEOUT = 90.0
STATE_TIMEOUT = 60.0
EXIT_TIMEOUT = 60.0
# A restart that rebuilds runs restore and build inside the reply, so it is allowed the
# build budget the peers use instead of the ordinary call budget.
RESTART_TIMEOUT = 420.0
# Two activity windows of at most 30 s each are the only calls with their own delay.
# The observations journey also waits out one entry stop and one resume: the resume's own
# bounded wait is 30 s and each of the two state polls stops at STATE_TIMEOUT, so one more
# CALL_TIMEOUT covers that route without changing what any other route may spend.
JOURNEY_TIMEOUT = BOOT_TIMEOUT + 9 * CALL_TIMEOUT + 2 * RESTART_TIMEOUT + 62.0


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def need(value: T | None, message: str) -> T:
    if value is None:
        raise ValueError(message)
    return value


def same_path(left: str | Path, right: str | Path) -> bool:
    return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(
        os.path.abspath(str(right))
    )


def same_program(left: str | Path, right: str | Path) -> bool:
    """True only for the same staged target: the identical file or its own apphost.

    The .NET build emits ``App.dll`` and ``App.exe`` for one target, so those two may be
    compared. Any other pairing (``App.pdb``, ``Other.dll``, ``App.runtimeconfig.json``) is
    a different file and is rejected here.
    """
    left_path = os.path.abspath(str(left))
    right_path = os.path.abspath(str(right))
    if os.path.normcase(left_path) == os.path.normcase(right_path):
        return True
    left_stem, left_extension = os.path.splitext(left_path)
    right_stem, right_extension = os.path.splitext(right_path)
    allowed = {".dll", ".exe"}
    left_extension = left_extension.lower()
    right_extension = right_extension.lower()
    if left_extension not in allowed or right_extension not in allowed:
        return False
    if left_extension == right_extension:
        return False
    return os.path.normcase(left_stem) == os.path.normcase(right_stem)


# ------------------------------------------------------------------ admission


def admit(platform_label: str, sha: str) -> None:
    """Refuse before a subprocess or a directory exists on a non-disposable machine."""
    require(
        platform_label in PLATFORMS,
        f"Only windows-x64 and linux-x64 are supported, not {platform_label!r}",
    )
    expected_os, expected_arch = PLATFORMS[platform_label]
    env = os.environ
    require(
        env.get("GITHUB_ACTIONS") == "true" and env.get("RUNNER_ENVIRONMENT") == "github-hosted",
        "A disposable GitHub-hosted runner is required; this refuses to start anything locally",
    )
    require(
        env.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp",
        "The runner does not belong to this repository",
    )
    require(
        (env.get("RUNNER_OS"), env.get("RUNNER_ARCH")) == (expected_os, expected_arch),
        f"Runner labels {env.get('RUNNER_OS')}/{env.get('RUNNER_ARCH')} are not {platform_label}",
    )
    require(
        MACHINES.get(platform.machine().lower()) == expected_arch,
        f"Process architecture {platform.machine()} is not {platform_label}",
    )
    require(
        platform.system() == expected_os,
        f"Process OS {platform.system()} is not {expected_os}",
    )
    require(env.get("GITHUB_SHA") == sha, "The runner checkout does not match the requested SHA")


# ------------------------------------------------------------- facts contract


def _fact_lines(text: str):
    # get_output is a growing DAP snapshot; its last chunk can end mid-line.
    lines = text.split("\n")
    lines.pop()
    for raw in lines:
        line = raw.strip()
        if not line.startswith(FACTS_PREFIX):
            continue
        try:
            facts = json.loads(line[len(FACTS_PREFIX) :])
        except json.JSONDecodeError as error:
            raise ValueError(f"Malformed facts line: {line!r}") from error
        yield line, validate_facts(facts)


def parse_facts(text: str, generation: str) -> list[dict[str, Any]]:
    """Return complete facts lines carrying ``generation``."""
    return [facts for _, facts in _fact_lines(text) if facts["generation"] == generation]


def validate_facts(facts: Any) -> dict[str, Any]:
    """Reject facts that do not describe a process identity and the fixed three names."""
    require(isinstance(facts, dict), f"Facts are not an object: {facts!r}")
    fields = set(facts) - {"inheritedEnvironmentAbsent"}
    require(
        fields == {"generation", "pid", "startedUnixMs", "cwd", "argv", "env"},
        f"Unexpected facts fields: {sorted(facts)}",
    )
    if "inheritedEnvironmentAbsent" in facts:
        require(type(facts["inheritedEnvironmentAbsent"]) is bool, "Invalid inherited environment absence marker")
    require(isinstance(facts["generation"], str) and facts["generation"], "Empty generation")
    require(
        type(facts["pid"]) is int and facts["pid"] > 0,
        f"Facts carry no positive PID: {facts['pid']!r}",
    )
    require(
        type(facts["startedUnixMs"]) is int and facts["startedUnixMs"] > 0,
        "Facts carry no process start time",
    )
    require(
        isinstance(facts["cwd"], str) and os.path.isabs(facts["cwd"]),
        f"Facts carry no absolute current directory: {facts['cwd']!r}",
    )
    require(
        isinstance(facts["argv"], list)
        and facts["argv"]
        and all(isinstance(item, str) for item in facts["argv"]),
        "Facts carry no argv",
    )
    environment = facts["env"]
    require(isinstance(environment, dict), "Facts carry no environment object")
    require(
        set(environment) == set(FACT_ENVIRONMENT),
        "The fixture reported environment names outside the fixed contract: "
        f"{sorted(environment)}",
    )
    for name, value in environment.items():
        require(
            value is None or isinstance(value, str),
            f"Environment value {name} is neither a string nor null",
        )
    return facts


def fact_environment(facts: dict[str, Any]) -> dict[str, str | None]:
    return {name: facts["env"][name] for name in FACT_ENVIRONMENT}


def compare_observation(facts: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    """Name every mismatch between the fixture's own facts and the requested launch."""
    problems: list[str] = []
    if not same_path(facts["cwd"], expected["cwd"]):
        problems.append(f"cwd {facts['cwd']!r} is not the requested {expected['cwd']!r}")
    # The fixture may name itself directly (argv[0] is the apphost) or through the .NET host
    # (argv[0] is the host, the next element the assembly). The exact staged path, the parent
    # chain and the retained identity are proven separately, so the base name is enough here.
    name = Path(str(expected["program"])).stem.lower()
    if not any(Path(str(argument)).stem.lower() == name for argument in facts["argv"][:2]):
        problems.append(
            f"argv {facts['argv'][:2]!r} does not start the owned fixture {expected['program']}"
        )
    tail = facts["argv"][-len(ARGUMENTS) :]
    if list(ARGUMENTS) != tail:
        problems.append(f"argv tail {tail!r} is not the requested {list(ARGUMENTS)!r}")
    environment = fact_environment(facts)
    for name, value in expected["env"].items():
        if environment.get(name) != value:
            problems.append(f"{name} is {environment.get(name)!r}, expected {value!r}")
    return problems


# --------------------------------------------------------- launch metadata


def launch_metadata(body: dict[str, Any]) -> dict[str, Any] | None:
    """Read the launch metadata of either peer, whose field spelling differs."""
    candidates = [body]
    nested = body.get("data")
    if isinstance(nested, dict):
        candidates.append(nested)
    for candidate in candidates:
        for key in ("launch_environment", "launchEnvironment"):
            value = candidate.get(key)
            if isinstance(value, dict):
                return value
    return None


def metadata_names(metadata: dict[str, Any] | None) -> list[str] | None:
    if metadata is None:
        return None
    for key in ("variable_names", "variableNames"):
        value = metadata.get(key)
        if isinstance(value, list):
            return sorted(item for item in value if isinstance(item, str))
    return None


def metadata_count(metadata: dict[str, Any] | None) -> int | None:
    if metadata is None:
        return None
    for key in ("applied_count", "appliedCount"):
        value = metadata.get(key)
        if type(value) is int:
            return value
    return None


def redaction_problems(
    reply: dict[str, Any], metadata: dict[str, Any] | None, observed: dict[str, Any], *,
    fixture_environment: Mapping[str, str | None] | None = None,
) -> list[str]:
    """Environment values must never be quoted by the start reply or the fixture facts."""
    problems: list[str] = []
    serialized = json.dumps(reply, ensure_ascii=False)
    extra = fixture_environment or {}
    for value in (*SECRET_VALUES, *extra.values()):
        if value is not None and json.dumps(value, ensure_ascii=False)[1:-1] in serialized:
            problems.append(f"The start reply quotes the environment value {value!r}")
    observed_env = json.dumps(observed, ensure_ascii=False)
    if INHERITED_ENV_VALUE in serialized or INHERITED_ENV_VALUE in observed_env:
        problems.append("The launch reply or fixture facts leaked the private inherited value")
    if CANARY_VALUE in observed_env:
        problems.append("The fixture reported a variable outside the fixed three-name contract")
    if metadata is None:
        return problems
    names = metadata_names(metadata)
    expected = sorted(set(ARMED_ENVIRONMENT).union(extra))
    if names != expected:
        problems.append(f"Launch metadata names {names!r}, expected {expected!r}")
    if metadata_count(metadata) != len(expected):
        problems.append(f"Launch metadata counts {metadata_count(metadata)!r} applied variables")
    return problems


# ------------------------------------------------------------- reply shapes


def requested_generation(tool: str, arguments: dict[str, Any]) -> str | None:
    environment = arguments.get("env")
    if tool == "start_debug" and isinstance(environment, dict):
        generation = environment.get(GENERATION_VARIABLE)
        if isinstance(generation, str) and generation:
            return generation
    return None


def tool_payload(tool: str, reply: dict[str, Any], *, launch_generation: str | None = None) -> tuple[bool, dict[str, Any]]:
    if tool in ("start_debug", "restart_debug"):
        reply_projections = [json.dumps(reply, ensure_ascii=False)]
        for block in reply.get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "text" or not isinstance(text := block.get("text"), str):
                continue
            try:
                reply_projections.append(json.dumps(json.loads(text), ensure_ascii=False))
            except json.JSONDecodeError:
                continue
        values = (*SECRET_VALUES, INHERITED_ENV_VALUE, launch_generation)
        require(not any(value and value in text for text in reply_projections for value in values),
                "The raw launch reply exposed a fixture environment value")
    return payload(reply)


def payload(reply: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Return ``(is_error, payload)`` for either peer's tool result envelope."""
    is_error = reply.get("isError") is True
    structured = reply.get("structuredContent")
    content = reply.get("content") or []
    text = None
    if len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == "text":
        text = content[0].get("text")
    if isinstance(structured, dict):
        parsed = structured
        if isinstance(text, str) and text.strip().startswith("{"):
            require(
                json.dumps(json.loads(text), sort_keys=True) == json.dumps(parsed, sort_keys=True),
                "The text mirror and the structured content disagree",
            )
    elif isinstance(text, str):
        parsed = json.loads(text)
        require(isinstance(parsed, dict), "Tool text is not a JSON object")
    else:
        raise ValueError(f"Tool result carries no payload: {reply}")
    return is_error, parsed


def data_of(body: dict[str, Any]) -> dict[str, Any]:
    nested = body.get("data")
    if isinstance(nested, dict) and ("error" in body or "state" in body):
        return nested
    return body


def refusal_of(is_error: bool, body: dict[str, Any]) -> str | None:
    """Return the observed refusal text when the request started nothing."""
    if is_error:
        return str(body.get("error") or body.get("message") or body.get("kind"))
    if "error" in body:
        return str(body["error"])
    if body.get("success") is False:
        return str(body.get("error") or "unsuccessful reply")
    return None


def state_event(body: dict[str, Any]) -> str | None:
    state = body.get("state")
    if isinstance(state, dict):
        return state.get("event")
    if isinstance(state, str):
        return state
    return None


def output_text(body: dict[str, Any]) -> str:
    value = data_of(body).get("output")
    return value if isinstance(value, str) else ""


def facts_line(text: str, facts: dict[str, Any]) -> str:
    """The exact wire line one lifetime emitted, kept as observed rather than reformatted."""
    wanted = (facts["pid"], facts["startedUnixMs"])
    for line, candidate in _fact_lines(text):
        if (candidate["pid"], candidate["startedUnixMs"]) == wanted:
            return line
    raise ValueError(f"No facts line on the wire carries the identity {wanted}")


def launch_request(
    program: Path,
    cwd: Path,
    generation: str,
    project: Path | None = None,
    stop_at_entry: bool = False, *, stealth_mode: bool | None = None,
    fixture_environment: Mapping[str, str | None] | None = None, pre_build: bool = False,
) -> dict[str, Any]:
    """The snake_case launch both released peers accept on the implicit route.

    A saved project supports the later rebuild. A pre-build additionally produces
    symbols for the staged source path before a scope binds one of its lines.

    ``stop_at_entry`` is saved with the launch configuration, so a restart of
    that launch must also stop at entry.
    """
    request: dict[str, Any] = {
        "program": str(program),
        "cwd": str(cwd),
        "args": list(ARGUMENTS),
        "env": {
            GENERATION_VARIABLE: generation,
            "NCD037_ENV_B": TOOL_VALUE_B,
            "NCD037_ENV_C": TOOL_VALUE_C,
            **(fixture_environment or {}),
        },
        "launch_profile": PROFILE_NAME,
        "pre_build": pre_build,
        "stop_at_entry": stop_at_entry,
    }
    if stealth_mode is not None:
        request["stealth_mode"] = stealth_mode
    if project is not None:
        request["build_project"] = str(project / PROJECT_FILE)
        request["build_configuration"] = BUILD_CONFIGURATION
    return request


def restart_request(rebuild: bool) -> dict[str, Any]:
    """The only knob a restart takes; everything else comes from the saved launch."""
    return {"rebuild": rebuild}


# ------------------------------------------------------------------ transport


class Peer:
    """One line-delimited MCP peer with request correlation and a recorded trace."""

    def __init__(
        self, process: asyncio.subprocess.Process, frames: list[dict[str, Any]],
        *, mux_session: str | None = None,
    ):
        self.mux_session = mux_session
        self.process = process
        self.stdin = need(process.stdin, "Peer stdin is unavailable")
        self.stdout = need(process.stdout, "Peer stdout is unavailable")
        self.frames = frames
        self.next_id = 1
        self.notifications: list[dict[str, Any]] = []

    async def send(self, **fields: Any) -> None:
        line = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=True) + "\n"
        self.stdin.write(line.encode("utf-8"))
        await self.stdin.drain()
        self.frames.append({"direction": "sent", **json.loads(line)})

    async def receive(self, timeout: float = CALL_TIMEOUT) -> dict[str, Any]:
        line = await asyncio.wait_for(self.stdout.readline(), timeout)
        require(bool(line), "The peer closed stdout while a reply was expected")
        message = json.loads(line)
        require(message.get("jsonrpc") == "2.0", f"Non-protocol stdout: {line!r}")
        self.frames.append({"direction": "received", **message})
        return message

    async def await_response(
        self, request_id: int, timeout: float = CALL_TIMEOUT
    ) -> dict[str, Any]:
        while True:
            message = await self.receive(timeout)
            if "method" in message:
                self.notifications.append(message)
                if "id" in message:
                    await self.send(
                        id=message["id"],
                        error={"code": -32601, "message": "Not supported by the observer"},
                    )
                continue
            require(
                type(message.get("id")) is int and message["id"] == request_id,
                f"Unexpected reply {message.get('id')} while waiting for {request_id}",
            )
            return message

    async def initialize(self) -> dict[str, Any]:
        request_id = self.next_id
        self.next_id += 1
        await self.send(
            id=request_id,
            method="initialize",
            params={"protocolVersion": PROTOCOL, "clientInfo": CLIENT, "capabilities": {}},
        )
        reply = await self.await_response(request_id)
        require("result" in reply, f"initialize failed: {reply.get('error')}")
        await self.send(method="notifications/initialized", params={})
        return reply["result"]

    async def catalog(self) -> list[str]:
        request_id = self.next_id
        self.next_id += 1
        await self.send(id=request_id, method="tools/list", params={})
        reply = await self.await_response(request_id)
        require("result" in reply, f"tools/list failed: {reply.get('error')}")
        tools = reply["result"].get("tools") or []
        return [
            name
            for tool in tools
            if isinstance(tool, dict) and isinstance(name := tool.get("name"), str)
        ]

    async def begin_tool(
        self, name: str, arguments: dict[str, Any], *, mux_session: str | None = None,
    ) -> int:
        request_id = self.next_id
        self.next_id += 1
        params = {"name": name, "arguments": arguments}
        session = self.mux_session if mux_session is None else mux_session
        if session is not None:
            params["_meta"] = {"muxSessionId": session}
        await self.send(id=request_id, method="tools/call", params=params)
        return request_id

    async def call(
        self, name: str, arguments: dict[str, Any], timeout: float = CALL_TIMEOUT, *,
        launch_generation: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        reply = await self.await_response(await self.begin_tool(name, arguments), timeout)
        require("result" in reply, f"{name} failed at protocol level: {reply.get('error')}")
        return tool_payload(name, reply["result"],
                            launch_generation=requested_generation(name, arguments) or launch_generation)


# ------------------------------------------------------------ process owners


def identity(process: psutil.Process) -> tuple[int, float]:
    return int(process.pid), float(process.create_time())


def live(pid: int, birth: float) -> psutil.Process | None:
    """A fresh object each call: a cached ``create_time`` cannot prove no PID reuse."""
    try:
        process = psutil.Process(pid)
        if process.create_time() != birth or process.status() == psutil.STATUS_ZOMBIE:
            return None
        return process if process.is_running() else None
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return None


class Owned:
    """Track exactly the peer this observer spawned and the descendants it creates.

    The anchor is the one PID ``spawn`` returned, read immediately, so nothing here depends
    on a pre-launch snapshot or on a process name. Ownership of every other row is proven by
    walking immediate-parent links up to that anchor identity. Reads are not atomic: an
    observed reuse or reparenting is rejected and reported, and nothing is ever signalled by
    name.
    """

    MAX_DEPTH = 32

    def __init__(
        self, anchor: tuple[int, float], parent: tuple[int, float], host: Path,
        debugger: Path, program: Path,
    ) -> None:
        self.anchor = anchor
        self.parent = parent
        self.host = host
        self.debugger = debugger
        self.program = program
        self.known: dict[tuple[int, float], dict[str, Any]] = {
            anchor: {
                "pid": anchor[0],
                "birth": anchor[1],
                "role": "peer",
                "parent": parent,
                "image": str(host),
                "arguments": [],
            }
        }
        self.latest: dict[int, tuple[int, float]] = {anchor[0]: anchor}
        self.generations: dict[str, tuple[int, float]] = {}

    @classmethod
    def anchor_at(
        cls, pid: int, host: Path, debugger: Path, program: Path
    ) -> Owned:
        """Read the spawned peer's own identity before anything else is awaited."""
        process = need(live_pid_any(pid), f"The spawned peer PID {pid} is already gone")
        anchor = identity(process)
        parent_pid = int(process.ppid())
        require(
            parent_pid == os.getpid(),
            f"The spawned peer's parent is {parent_pid}, not this observer {os.getpid()}",
        )
        parent = need(
            live_pid_any(parent_pid), f"This observer's own PID {parent_pid} is gone"
        )
        return cls(anchor, identity(parent), host, debugger, program)

    def names_program(self, process: psutil.Process, arguments: list[str]) -> bool:
        """True when the command line names the staged assembly and the cwd agrees.

        A relative argument only counts from the staged program's own directory, so a
        same-named assembly somewhere else is never mistaken for the owned fixture.
        """
        for argument in arguments:
            if os.path.isabs(argument):
                if same_program(argument, self.program):
                    return True
                continue
            if Path(argument).name.lower() != self.program.name.lower():
                continue
            try:
                working = process.cwd()
            except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied, OSError):
                continue
            if not same_path(working, self.program.parent):
                continue
            if same_program(os.path.join(working, argument), self.program):
                return True
        return False

    def sample(self) -> list[dict[str, Any]]:
        """Admit every new descendant of the anchor, breadth-first, while it is alive."""
        fresh: list[dict[str, Any]] = []
        queue = [self.anchor]
        seen: set[tuple[int, float]] = set()
        depth = 0
        while queue and depth <= self.MAX_DEPTH:
            depth += 1
            next_queue: list[tuple[int, float]] = []
            for parent_id in queue:
                parent = live(*parent_id)
                if parent is None:
                    continue
                try:
                    children = parent.children()
                except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
                    continue
                for child in children:
                    try:
                        child_id = identity(child)
                    except (psutil.NoSuchProcess, psutil.ZombieProcess):
                        continue
                    if child_id in seen:
                        continue
                    seen.add(child_id)
                    existing = self.known.get(child_id)
                    if existing is not None:
                        if existing["parent"] == parent_id:
                            next_queue.append(child_id)
                        continue
                    row = self.admit(child_id, parent_id)
                    if row is not None:
                        fresh.append(row)
                        next_queue.append(child_id)
            queue = next_queue
        return fresh

    def admit(
        self, candidate: tuple[int, float], parent: tuple[int, float]
    ) -> dict[str, Any] | None:
        process = live(*candidate)
        if process is None:
            return None
        try:
            executable = process.exe()
            arguments = process.cmdline()
            if int(process.ppid()) != parent[0]:
                return None
        except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied, OSError):
            return None
        if same_path(executable, self.host):
            role = "peer"
        elif same_path(executable, self.debugger):
            role = "adapter"
        elif self.names_program(process, arguments):
            role = "fixture"
        else:
            role = "descendant"
        # Re-read after the metadata calls: the identity must be unchanged.
        if live(*candidate) is None or live(*parent) is None:
            return None
        row = {
            "pid": candidate[0],
            "birth": candidate[1],
            "role": role,
            "parent": parent,
            "image": executable,
            "arguments": arguments,
        }
        self.known[candidate] = row
        self.latest[candidate[0]] = candidate
        return row

    def current(self, pid: int) -> dict[str, Any] | None:
        """Resolve a PID-only public reply to a proven, independently live incarnation."""
        candidate = self.latest.get(pid)
        if candidate is None:
            return None
        row = self.known[candidate]
        if candidate == self.anchor:
            return row if live(*candidate) is not None else None
        # A fork can be observed before exec. Recheck the image and arguments against
        # the same birth and originally admitted parent when binding a reported PID.
        return self.admit(candidate, row["parent"])

    def ancestry(self, candidate: tuple[int, float]) -> bool:
        """Walk the immediate-parent chain from ``candidate`` up to the anchor identity."""
        current = candidate
        for _ in range(self.MAX_DEPTH):
            process = live(*current)
            if process is None:
                return False
            if current == self.anchor:
                return True
            row = self.known.get(current)
            if row is None or process.ppid() != row["parent"][0]:
                return False
            current = row["parent"]
        return False

    def live_fixtures(self) -> list[dict[str, Any]]:
        return [
            row
            for row in self.known.values()
            if row["role"] == "fixture" and live(row["pid"], row["birth"]) is not None
        ]

    def retain(self, facts: dict[str, Any], generation: str, *,
               arguments: tuple[str, ...] = ARGUMENTS) -> dict[str, Any]:
        """Bind one launched generation to exactly one retained, proven fixture identity."""
        row = need(
            self.current(facts["pid"]),
            f"Fixture PID {facts['pid']} is not an independently live descendant of the peer",
        )
        require(
            row["role"] == "fixture",
            f"PID {row['pid']} runs {row['image']!r}, not the staged fixture {self.program}",
        )
        require(
            self.ancestry((row["pid"], row["birth"])),
            f"PID {row['pid']} is not linked to the spawned peer {self.anchor[0]}",
        )
        require(
            (row["arguments"][-len(arguments):] == list(arguments) if arguments else
             bool(row["arguments"]) and same_program(row["arguments"][-1], self.program)),
            f"PID {row['pid']} was not started with the requested arguments",
        )
        require(
            abs(facts["startedUnixMs"] - row["birth"] * 1000.0) <= BIRTH_TOLERANCE_MS,
            f"Fixture start time {facts['startedUnixMs']} disagrees with the retained "
            f"{row['birth'] * 1000.0:.0f}",
        )
        require(
            (row["pid"], row["birth"]) not in self.generations.values(),
            f"Generation {generation} reuses an already retained process identity",
        )
        self.generations[generation] = (row["pid"], row["birth"])
        return row

    def admit_bound(self, pid: int) -> dict[str, Any] | None:
        """The already-admitted row for ``pid``, proven to be this run's own fixture.

        ``stop_at_entry`` stops before the fixture prints its facts, so the PID can only
        come from the public stopped state. This method supplies the identity proof that
        the facts line would otherwise carry: the row must have been admitted as a
        descendant of this run's peer, must still be alive at the same identity, must run
        the staged assembly, and must still be linked to the peer's ancestry.
        """
        row = self.current(pid)
        if row is None or row["role"] != "fixture":
            return None
        candidate = (row["pid"], row["birth"])
        process = live(*candidate)
        if process is None:
            return None
        arguments = [str(item) for item in row["arguments"]]
        if not self.names_program(process, arguments):
            return None
        # ``names_program`` accepts a relative argument from the program's own directory,
        # which is how the assembly is launched. The staged program itself must also be
        # named by the image the OS reports, so a same-named assembly elsewhere cannot pass.
        if not any(same_program(argument, self.program) for argument in arguments):
            return None
        if not self.ancestry(candidate):
            return None
        return row

    def remaining(self) -> list[dict[str, Any]]:
        return [
            {
                "pid": row["pid"],
                "birth": row["birth"],
                "role": row["role"],
            }
            for row in self.known.values()
            if live(row["pid"], row["birth"]) is not None
        ]

    async def gone(self, generation: str, timeout: float = EXIT_TIMEOUT) -> bool:
        bound = need(
            self.generations.get(generation), f"Generation {generation} was never retained"
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if live(*bound) is None:
                return True
            await asyncio.sleep(0.1)
        return False

    async def settled(self, timeout: float = EXIT_TIMEOUT) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.sample()
            alive = self.remaining()
            if not alive:
                return []
            await asyncio.sleep(0.1)
        return self.remaining()


def live_pid_any(pid: int) -> psutil.Process | None:
    """Read a PID that was just created, before its creation time is known."""
    try:
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        return process if process.is_running() else None
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return None


# ------------------------------------------------------------------ the journey


def write_profile(project: Path) -> Path:
    path = project / PROFILE_FILE
    path.write_text(
        json.dumps(
            {
                "defaultProfile": PROFILE_NAME,
                "profiles": {
                    PROFILE_NAME: {
                        "env": {
                            "NCD037_ENV_A": PROFILE_VALUE_A,
                            "NCD037_ENV_C": PROFILE_VALUE_C,
                        }
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def build_output(project: Path) -> Path:
    """Where the peer's own ``dotnet build`` writes this project's assembly."""
    return project / "bin" / BUILD_CONFIGURATION / BUILD_TARGET / "NativePauseApp.dll"


def stage_project(program: Path, project: Path, fixture: Path) -> tuple[Path, Path]:
    """Stage the owned fixture as a buildable project inside the peer's project root.

    The assembly is placed where ``dotnet build -c Debug`` emits it, so a restart that
    rebuilds overwrites the exact file the launch started. The project file and its single
    source are the repository fixture's own bytes; the fixed ``--project`` pin already
    covers this directory, so the rebuild runs inside it instead of beside it.
    """
    require(program.suffix.lower() == ".dll", f"A .NET assembly is required, not {program}")
    require(
        program.with_suffix(".runtimeconfig.json").is_file(),
        f"Missing owned prerequisite: {program.with_suffix('.runtimeconfig.json')}",
    )
    project_file = fixture / PROJECT_FILE
    source_file = fixture / PROJECT_SOURCE
    require(project_file.is_file(), f"Missing owned prerequisite: {project_file}")
    require(source_file.is_file(), f"Missing owned prerequisite: {source_file}")
    staged_project = project / PROJECT_FILE
    if not same_path(staged_project, project_file):
        shutil.copyfile(project_file, staged_project)
    staged_source = project / PROJECT_SOURCE
    if not same_path(staged_source, source_file):
        shutil.copyfile(source_file, staged_source)
    staged = build_output(project)
    staged.parent.mkdir(parents=True, exist_ok=True)
    for source in (
        program,
        program.with_suffix(".runtimeconfig.json"),
        program.with_suffix(".deps.json"),
        program.with_suffix(".pdb"),
    ):
        if source.is_file():
            shutil.copyfile(source, staged.parent / source.name)
    return staged, staged_project


def mark_project_revision(project: Path, revision: str) -> Path:
    """Give the staged project a new assembly version so a rebuild is visible in bytes."""
    path = project / PROJECT_FILE
    text = path.read_text(encoding="utf-8")
    element = f"<Version>{revision}</Version>"
    if "<Version>" in text:
        text = re.sub(r"<Version>[^<]*</Version>", element, text)
    else:
        text = text.replace("<PropertyGroup>", f"<PropertyGroup>\n    {element}", 1)
    require(element in text, f"The staged project file could not carry {revision}")
    path.write_text(text, encoding="utf-8")
    return path


def artifact(path: Path) -> dict[str, Any]:
    """The bytes the launch actually runs, read from disk rather than from a reply."""
    require(path.is_file(), f"The staged assembly is missing: {path}")
    stat = path.stat()
    return {
        "path": str(path),
        "sha256": sha256(path),
        "size": stat.st_size,
        "modifiedNs": stat.st_mtime_ns,
    }


SDK_VARIABLES = (
    # Nonsecret machine-location value an ordinary Windows SDK restore requires. Measured
    # on a Windows 11 x64 SDK 10.0.115: dropping it makes `dotnet restore` fail with
    # "Value cannot be null. (Parameter 'path1')" inside NuGet's _GetRestoreSettings,
    # while every other location variable is droppable. APPDATA is the second required
    # name and is redirected into the owned home below, so no operator profile is read.
    "ProgramW6432",
)
NUGET_VARIABLES = ("NUGET_HTTP_CACHE_PATH", "NUGET_PLUGINS_CACHE_PATH")


def child_environment(
    root: Path, entry: Path, debugger: Path, dotnet: Path | None
) -> dict[str, str]:
    """A private environment: owned home and NuGet caches, no inherited credentials.

    The child gets an owned home, its own NuGet package store and cache, and only the
    machine-location values a .NET SDK needs to run at all. Everything that decides where
    user state goes (``APPDATA``, ``LOCALAPPDATA``, ``USERPROFILE``) points inside the
    owned root, so an SDK build cannot read or write the operator's profile or store.
    """
    allowed = (
        "SystemRoot",
        "WINDIR",
        "SYSTEMDRIVE",
        "COMSPEC",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "USERNAME",
        "USERDOMAIN",
        "COMPUTERNAME",
        "LD_LIBRARY_PATH",
        "LANG",
        "LC_ALL",
        *SDK_VARIABLES,
    )
    env = {name: os.environ[name] for name in allowed if name in os.environ}
    home = root / "home"
    temporary = root / "tmp"
    appdata = home / "AppData"
    nuget = root / "nuget"
    directories = (
        home,
        temporary,
        appdata / "Roaming",
        appdata / "Local",
        root / "dotnet-home",
        nuget / "packages",
        nuget / "http-cache",
        nuget / "plugins-cache",
    )
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
    search = [entry.parent]
    if dotnet is not None:
        search += [dotnet.parent, dotnet.parent / "shared"]
    if os.name == "nt":
        search.append(Path(env["SystemRoot"]) / "System32")
    env.update(
        {
            "PATH": os.pathsep.join(str(item) for item in search),
            "HOME": str(home),
            "USERPROFILE": str(home),
            "TEMP": str(temporary),
            "TMP": str(temporary),
            "TMPDIR": str(temporary),
            # Both are inside the owned home: an SDK restore reads and writes only here.
            "APPDATA": str(appdata / "Roaming"),
            "LOCALAPPDATA": str(appdata / "Local"),
            "DOTNET_CLI_HOME": str(root / "dotnet-home"),
            "DOTNET_ADD_GLOBAL_TOOLS_TO_PATH": "false",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_NOLOGO": "1",
            "DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER": "1",
            "MSBUILDDISABLENODEREUSE": "1",
            "UseSharedCompilation": "false",
            # A private package store and cache: no shared or operator-wide NuGet state.
            "NUGET_PACKAGES": str(nuget / "packages"),
            "NUGET_HTTP_CACHE_PATH": str(nuget / "http-cache"),
            "NUGET_PLUGINS_CACHE_PATH": str(nuget / "plugins-cache"),
            "PYTHONUTF8": "1",
            "PYTHONNOUSERSITE": "1",
            "NETCOREDBG_PATH": str(debugger),
            "LOG_LEVEL": "WARNING",
            # Present in the peer's environment only. The fixture must never report it.
            CANARY_VARIABLE: CANARY_VALUE,
        }
    )
    if dotnet is not None:
        env["DOTNET_ROOT"] = str(dotnet.parent)
    return env


async def spawn(
    entry: Path, arguments: list[str], project: Path, env: dict[str, str], *,
    stderr: int | BinaryIO = asyncio.subprocess.PIPE,
) -> asyncio.subprocess.Process:
    options: dict[str, Any] = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"] = True
    return await asyncio.create_subprocess_exec(
        str(entry),
        *arguments,
        cwd=str(project),
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=stderr,
        limit=4 * 1024 * 1024,
        **options,
    )


async def recover(process: asyncio.subprocess.Process) -> str:
    if process.stderr is None:
        return ""
    try:
        chunk = await asyncio.wait_for(process.stderr.read(), 10)
    except (asyncio.TimeoutError, ValueError):
        return ""
    return chunk.decode("utf-8", "replace")[-4000:]


def read_diagnostics(log: Path) -> str:
    with log.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - 16_000))
        return stream.read(16_000).decode("utf-8", "replace")[-4000:]


async def await_facts(
    peer: Peer,
    generation: str,
    timeout: float = FACT_TIMEOUT,
    replaced: tuple[int, int] | None = None,
) -> tuple[dict[str, Any], str]:
    """Wait for one facts line of ``generation`` from a lifetime other than ``replaced``.

    A restart replays the saved environment, so the generation nonce is deliberately the
    same. The replaced lifetime is identified by its PID *and* its own start time: a
    recycled PID in a new process is a different lifetime and must not be filtered out.
    """
    deadline = time.monotonic() + timeout
    text = ""
    while time.monotonic() < deadline:
        is_error, body = await peer.call("get_output", {})
        require(not is_error and not refusal_of(is_error, body), f"Output read refused: {body}")
        text = output_text(body)
        found = [
            facts
            for facts in parse_facts(text, generation)
            if replaced is None or (facts["pid"], facts["startedUnixMs"]) != replaced
        ]
        if found:
            require(
                len(found) == 1,
                f"Generation {generation} reported {len(found)} facts lines",
            )
            return found[0], text
        if state_event(body) in TERMINAL_STATES and state_event(body) != "idle":
            raise ValueError(f"Generation {generation} terminated before it reported facts")
        await asyncio.sleep(0.1)
    raise ValueError(f"Generation {generation} never reported its facts; tail {text[-800:]!r}")


async def state_body(peer: Peer) -> dict[str, Any]:
    """One public state read, with a refusal reported rather than folded into the record."""
    is_error, body = await peer.call(observations.STATE, observations.request_state())
    require(not is_error, f"get_debug_state refused: {body}")
    refusal = refusal_of(is_error, body)
    require(refusal is None, f"get_debug_state was refused: {refusal}")
    return body


async def await_state(
    peer: Peer, wanted: str, timeout: float = STATE_TIMEOUT
) -> dict[str, Any]:
    """Poll the public state until it names ``wanted``, or refuse with the last one."""
    deadline = time.monotonic() + timeout
    observed = "absent"
    while time.monotonic() < deadline:
        body = await state_body(peer)
        observed = observations.stopped_state(body)["state"]
        if observed == wanted:
            return body
        await asyncio.sleep(0.1)
    raise ValueError(f"The session never reached {wanted!r}; last state was {observed!r}")


async def await_idle(peer: Peer, timeout: float = STATE_TIMEOUT) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        is_error, body = await peer.call("get_debug_state", {})
        require(not is_error, f"get_debug_state refused: {body}")
        if state_event(body) == "idle":
            return body
        await asyncio.sleep(0.1)
    raise ValueError("The session never returned to idle")


async def await_running(peer: Peer, generation: str, timeout: float = STATE_TIMEOUT) -> str:
    """Require an explicitly live state; ``unknown`` or a missing state is not evidence."""
    deadline = time.monotonic() + timeout
    observed: str | None = None
    while time.monotonic() < deadline:
        is_error, body = await peer.call("get_debug_state", {})
        require(not is_error, f"get_debug_state refused after {generation}: {body}")
        observed = state_event(body)
        if observed in LIVE_STATES:
            return observed
        require(
            observed not in TERMINAL_STATES,
            f"Generation {generation} is not in a live session; state is {observed!r}",
        )
        await asyncio.sleep(0.1)
    raise ValueError(
        f"Generation {generation} never reported a live state; last state was {observed!r}"
    )


async def start_session(
    peer: Peer, program: Path, cwd: Path, generation: str, project: Path | None = None,
    stop_at_entry: bool = False, *, stealth_mode: bool | None = None,
    fixture_environment: Mapping[str, str | None] | None = None, pre_build: bool = False,
) -> dict[str, Any]:
    """Issue one launch and admit the processes it creates while they are alive."""
    is_error, body = await peer.call(
        "start_debug", launch_request(program, cwd, generation, project, stop_at_entry,
                                      stealth_mode=stealth_mode, fixture_environment=fixture_environment,
                                      pre_build=pre_build),
        timeout=RESTART_TIMEOUT if pre_build else CALL_TIMEOUT,
    )
    refusal = refusal_of(is_error, body)
    require(refusal is None, f"Launch {generation} was refused: {refusal}")
    return body


async def entry_stop(
    peer: Peer, owned: Owned, program: Path
) -> dict[str, Any]:
    """The launch's real entry stop, bound to the fixture process this run owns.

    ``stop_at_entry`` stops the debuggee before its first managed instruction, so the
    fixture has printed nothing and no facts line exists yet. The PID therefore comes from
    the public stopped state, and it is checked against the OS: exactly one new descendant
    of this run's peer is running the staged assembly, and it is that PID. A reply that
    names no PID, or one the OS shows running something else, is refused here rather than
    accepted on shape.
    """
    # The stopped event lands after the launch reply and the fixture process is created
    # between two reads, so both are re-taken together until the state is a stop *and* the
    # PID it names has been admitted as this run's own descendant.
    deadline = time.monotonic() + STATE_TIMEOUT
    record: dict[str, Any] | None = None
    row: dict[str, Any] | None = None
    pid: int | None = None
    last = "absent"
    while time.monotonic() < deadline:
        owned.sample()
        body = await state_body(peer)
        record = observations.stopped_state(body)
        last = record["state"]
        if record["state"] != "stopped":
            await asyncio.sleep(0.1)
            continue
        candidate = record["debuggeePid"]
        if type(candidate) is not int or candidate <= 0:
            raise ValueError(
                f"The entry stop names no debuggee PID ({candidate!r}); "
                "it cannot be bound to this target"
            )
        pid = candidate
        row = owned.admit_bound(pid)
        if row is not None:
            break
        await asyncio.sleep(0.1)
    require(
        record is not None and record["state"] == "stopped",
        f"The launch never reported an entry stop; last state was {last!r}",
    )
    require(
        row is not None and pid is not None,
        f"The entry-stopped PID {pid!r} is not a descendant of this run running {program}",
    )
    stopped = observations.require_entry_stop(record, pid, program)
    return {
        "pid": pid,
        "birth": row["birth"],
        "state": stopped,
        "image": row["image"],
        "arguments": [str(item) for item in row["arguments"]],
    }


async def resume_to_running(
    peer: Peer, program: Path, at_entry: dict[str, Any]
) -> dict[str, Any]:
    """Resume through the ordinary tool, then read the state that actually follows.

    The fixture never returns to a breakpoint, so the resume call's own bounded wait can
    elapse. Its reply is judged for what it says, and the session state is then re-read:
    the same owned PID must be executing this target.
    """
    pid = int(at_entry["pid"])
    is_error, body = await peer.call(observations.CONTINUE, observations.request_continue())
    require(not is_error, f"continue_execution refused: {body}")
    refusal = refusal_of(is_error, body)
    require(refusal is None, f"continue_execution was refused: {refusal}")
    outcome = observations.require_resume(observations.resume_outcome(body))
    # One bounded poll, then the record that actually satisfied it: a second read would be
    # a different observation and could disagree with the one that was judged.
    body = await await_state(peer, "running")
    record = observations.stopped_state(body)
    resumed = observations.require_resumed_lifetime(record, pid, program)
    return {"call": outcome, "state": resumed, "pid": pid}


def require_entry_identity(entry: dict[str, Any], row: dict[str, Any]) -> None:
    require((entry["pid"], entry["birth"]) == (row["pid"], row["birth"]),
            "The resumed fixture is not the entry-stopped lifetime")


async def collect_lifetime(
    peer: Peer,
    owned: Owned,
    program: Path,
    generation: str,
    at_entry: dict[str, Any],
) -> dict[str, Any]:
    """The facts and identity of the lifetime that stopped at entry and then resumed."""
    facts, text = await await_facts(peer, generation)
    owned.sample()
    observations.require_same_lifetime(facts, int(at_entry["pid"]), program)
    row = need(owned.admit_bound(facts["pid"]), "The resumed fixture is not independently live")
    require_entry_identity(at_entry, row)
    return {"facts": facts, "text": text}


async def finish_launch(
    peer: Peer,
    owned: Owned,
    program: Path,
    cwd: Path,
    generation: str,
    collected: dict[str, Any],
    body: dict[str, Any],
    *, fixture_environment: Mapping[str, str | None] | None = None,
) -> dict[str, Any]:
    """Retain the proven lifetime and record the launch both routes return."""
    facts, text = collected["facts"], collected["text"]
    if fixture_environment == INHERITED_ENV_REMOVAL:
        require(facts.get("inheritedEnvironmentAbsent") is True, "The launch fixture retained the inherited value")
    row = owned.retain(facts, generation)
    process = need(live(row["pid"], row["birth"]), "The retained fixture identity is not live")

    # Independent OS reads of the same identity: working directory and command line.
    observed_cwd = need(process.cwd(), "The retained fixture's cwd is unreadable")
    require(
        same_path(observed_cwd, facts["cwd"]),
        f"OS cwd {observed_cwd!r} disagrees with the fixture's {facts['cwd']!r}",
    )
    observed_arguments = process.cmdline()
    require(
        [str(item) for item in observed_arguments[-len(ARGUMENTS) :]] == list(ARGUMENTS),
        f"OS argv tail {observed_arguments[-len(ARGUMENTS):]!r} is not the requested arguments",
    )

    expected_environment = {
        "NCD037_ENV_A": PROFILE_VALUE_A,
        "NCD037_ENV_B": TOOL_VALUE_B,
        "NCD037_ENV_C": TOOL_VALUE_C,
    }
    problems = compare_observation(
        facts, {"cwd": str(cwd), "program": program, "env": expected_environment}
    )
    require(not problems, "; ".join(problems))

    metadata = launch_metadata(body)
    problems = redaction_problems(body, metadata, facts["env"], fixture_environment=fixture_environment)
    require(not problems, "; ".join(problems))

    state = await await_running(peer, generation)
    return {
        "label": generation,
        "generation": generation,
        "pid": row["pid"],
        "birth": row["birth"],
        "startedUnixMs": facts["startedUnixMs"],
        "program": str(program),
        "cwd": facts["cwd"],
        "argv": facts["argv"],
        "environment": fact_environment(facts),
        "metadata": (
            {
                "available": True,
                "names": metadata_names(metadata),
                "count": metadata_count(metadata),
                "source": metadata.get("source"),
                "profile": metadata.get("profile"),
            }
            if metadata is not None
            else {
                "available": False,
                "reason": "this peer returns no launch metadata in its reply",
            }
        ),
        "state": state,
        "factsLine": facts_line(text, facts),
        "osProcess": {**row, "cwd": observed_cwd, "arguments": observed_arguments},
    }


async def launch_and_observe(
    peer: Peer,
    owned: Owned,
    program: Path,
    cwd: Path,
    generation: str,
    project: Path | None = None, *, fixture_environment: Mapping[str, str | None] | None = None,
    pre_build: bool = False,
) -> dict[str, Any]:
    """Start, wait for fixture facts, then prove the original process lifetime."""
    body = await start_session(peer, program, cwd, generation, project,
                               fixture_environment=fixture_environment, pre_build=pre_build)
    # Admit the adapter and the fixture while both are alive: a later read cannot prove it.
    owned.sample()
    facts, text = await await_facts(peer, generation)
    owned.sample()
    return await finish_launch(
        peer, owned, program, cwd, generation, {"facts": facts, "text": text}, body,
        fixture_environment=fixture_environment,
    )


def build_report(body: dict[str, Any]) -> dict[str, Any]:
    """Normalize either peer's ``get_build_diagnostics`` reply to the public fields.

    A failure's captured stdout/stderr, argv and working directory are kept verbatim when
    the peer returns them, so the recorded cause is the peer's own output rather than text
    this observer inferred from the refusal kind.
    """

    data = data_of(body)
    project = data.get("projectPath", data.get("project_path"))
    if not isinstance(project, str) or not project:
        message = data.get("message")
        return {
            "available": False,
            "message": message if isinstance(message, str) else None,
        }
    duration = data.get("durationMs", data.get("duration_ms"))
    report: dict[str, Any] = {
        "available": True,
        "success": data.get("success"),
        "state": data.get("state"),
        "command": data.get("command"),
        "projectPath": project,
        "configuration": data.get("configuration"),
        "durationMs": duration,
        "exitCode": data.get("exitCode", data.get("exit_code")),
    }
    for key in ("errorCount", "warningCount", "stdout", "stderr", "commandLine"):
        if key in data:
            report[key] = data[key]
    working = data.get("workingDirectory", data.get("working_directory"))
    if working is not None:
        report["workingDirectory"] = working
    return report


def names_project(report: dict[str, Any], project_file: Path) -> bool:
    path = report.get("projectPath")
    return isinstance(path, str) and same_path(path, project_file)


async def read_build_report(peer: Peer) -> dict[str, Any]:
    is_error, body = await peer.call("get_build_diagnostics", {})
    require(not is_error, f"get_build_diagnostics refused: {body}")
    return build_report(body)


async def restart_and_observe(
    peer: Peer,
    owned: Owned,
    previous: dict[str, Any],
    project_file: Path,
    rebuild: bool,
    label: str,
    stages: dict[str, Any],
    *,
    stop_at_entry: bool = False,
    remove_inherited: bool = False,
) -> dict[str, Any]:
    """Restart the saved launch and prove both what persisted and what was replaced.

    The saved environment is replayed, so the generation nonce is unchanged by design: the
    new lifetime is told apart by its exact identity, its facts PID and the prior identity
    being gone. A restart that rebuilds must show a public build result naming this staged
    project and an assembly whose bytes changed during this restart; one that does not
    rebuild must show neither.

    A refused restart is recorded before this function raises: the peer's own refusal text
    and the public build diagnostics it returns afterwards both travel in ``stages``, so a
    failure keeps the raw reason instead of only the exception message.
    """
    before = artifact(Path(previous["program"]))
    diagnostics_before = await read_build_report(peer)

    is_error, body = await peer.call(
        "restart_debug", restart_request(rebuild), timeout=RESTART_TIMEOUT,
        launch_generation=previous["generation"],
    )
    refusal = refusal_of(is_error, body)
    if refusal is not None:
        # Read the diagnostics while the peer still holds this attempt, then record both
        # the released refusal text and the public build state as they were reported. A
        # diagnostics read that itself fails is recorded as such, never as a lost refusal.
        try:
            diagnostics = await read_build_report(peer)
        except (ValueError, OSError, json.JSONDecodeError) as error:
            diagnostics = {"available": False, "reason": f"diagnostics read failed: {error}"}
        stages["refusals"].append(
            {
                "case": label,
                "tool": "restart_debug",
                "rebuild": rebuild,
                "refusal": refusal,
                "isError": is_error,
                "body": body,
                "build": diagnostics,
                "buildBeforeRestart": diagnostics_before,
                "artifact": {"before": before, "after": artifact(Path(previous["program"]))},
            }
        )
        require(False, f"restart_debug(rebuild={rebuild}) was refused: {refusal}")
    replaced = (previous["pid"], previous["birth"])
    require(owned.generations.get(previous["label"]) == replaced, "Restart predecessor was not retained")
    require(await owned.gone(previous["label"]),
            f"The replaced fixture {previous['pid']} survived restart_debug(rebuild={rebuild})")
    replaced_exit = {"pid": replaced[0], "birth": replaced[1], "exited": True, "beforeRequestId": peer.next_id}
    entry = None
    if stop_at_entry:
        program = Path(previous["program"])
        attempt = stages.setdefault("restartEntries", {})[label] = {}
        entry = attempt["entry"] = await entry_stop(peer, owned, program)
        require((entry["pid"], entry["birth"]) != (previous["pid"], previous["birth"]),
                "Restart stopped the old target at entry instead of replacing it")
        attempt["resume"] = await resume_to_running(peer, program, entry)
    owned.sample()
    facts, text = await await_facts(
        peer,
        previous["generation"],
        replaced=(previous["pid"], previous["startedUnixMs"]),
    )
    owned.sample()

    identity_now = (facts["pid"], facts["startedUnixMs"])
    require(
        identity_now != (previous["pid"], previous["startedUnixMs"]),
        "The restart reported the replaced lifetime's own start time, so this is stale output",
    )

    row = owned.retain(facts, label)
    if entry is not None:
        require_entry_identity(entry, row)
    require(
        (row["pid"], row["birth"]) != replaced,
        f"The restart kept the replaced process identity {replaced}",
    )
    process = need(live(row["pid"], row["birth"]), "The restarted fixture identity is not live")
    observed_cwd = need(process.cwd(), "The restarted fixture's cwd is unreadable")
    require(
        same_path(observed_cwd, facts["cwd"]),
        f"OS cwd {observed_cwd!r} disagrees with the restarted fixture's {facts['cwd']!r}",
    )

    problems = compare_observation(
        facts,
        {
            "cwd": previous["cwd"],
            "program": previous["program"],
            "env": previous["environment"],
        },
    )
    require(not problems, "; ".join(problems))
    require(
        facts["argv"] == previous["argv"],
        f"Restart argv {facts['argv']!r} is not the saved {previous['argv']!r}",
    )
    # The saved environment is replayed verbatim, so the restarted fixture reads the same
    # nonce. That equality is the evidence of reuse, not a uniqueness token for a lifetime.
    require(
        facts["generation"] == previous["generation"],
        f"The restart changed the saved generation {previous['generation']!r} "
        f"to {facts['generation']!r}",
    )

    metadata = launch_metadata(body)
    if remove_inherited:
        require(facts.get("inheritedEnvironmentAbsent") is True, "The restarted fixture retained the inherited value")
    problems = redaction_problems(body, metadata, facts["env"],
                                  fixture_environment=INHERITED_ENV_REMOVAL if remove_inherited else None)
    require(not problems, "; ".join(problems))

    state = await await_running(peer, previous["generation"])
    diagnostics_after = await read_build_report(peer)
    after = artifact(Path(previous["program"]))

    if rebuild:
        require(
            diagnostics_after["available"] and names_project(diagnostics_after, project_file),
            "restart_debug(rebuild=true) reported no build for this project: "
            f"{diagnostics_after}",
        )
        require(
            diagnostics_after.get("success") is True and diagnostics_after.get("command") == "build"
            and diagnostics_after.get("configuration") == BUILD_CONFIGURATION,
            f"The saved configuration did not report a successful restart build: {diagnostics_after}",
        )
        require(
            after["sha256"] != before["sha256"],
            "restart_debug(rebuild=true) left the assembly bytes unchanged",
        )
    else:
        require(
            not diagnostics_after["available"],
            f"restart_debug(rebuild=false) reported a build: {diagnostics_after}",
        )
        require(
            after["sha256"] == before["sha256"],
            "restart_debug(rebuild=false) rewrote the assembly",
        )

    return {
        "label": label,
        "generation": previous["generation"],
        "rebuild": rebuild,
        "pid": row["pid"],
        "birth": row["birth"],
        "startedUnixMs": facts["startedUnixMs"],
        "replacedPid": previous["pid"],
        "replacedBirth": previous["birth"],
        "replacedExit": replaced_exit,
        "program": previous["program"],
        "cwd": facts["cwd"],
        "argv": facts["argv"],
        "environment": fact_environment(facts),
        "metadata": (
            {
                "available": True,
                "names": metadata_names(metadata),
                "count": metadata_count(metadata),
                "source": metadata.get("source"),
                "profile": metadata.get("profile"),
            }
            if metadata is not None
            else {
                "available": False,
                "reason": "this peer returns no launch metadata on a restart reply",
            }
        ),
        "build": {"before": diagnostics_before, "after": diagnostics_after},
        "artifact": {"before": before, "after": after},
        "state": state,
        "factsLine": facts_line(text, facts),
        "osProcess": {**row, "cwd": observed_cwd},
    }


async def stop_and_confirm(peer: Peer, owned: Owned, generation: str) -> dict[str, Any]:
    """Stop the session, then prove this generation's fixture died and the peer answers."""
    is_error, body = await peer.call("stop_debug", {})
    refusal = refusal_of(is_error, body)
    require(refusal is None and data_of(body).get("success") is True,
            f"stop_debug did not report success: {refusal or body}")
    require(await owned.gone(generation), f"Generation {generation} survived stop_debug")
    idle = await await_idle(peer)
    owned.sample()
    return {
        "kind": body.get("kind") or "stop_debug_success",
        "generation": generation,
        "state": state_event(idle),
        "idleState": idle,
        "remainingOwned": owned.remaining(),
        "liveFixtures": len(owned.live_fixtures()),
    }


async def inspect_before_start(
    peer: Peer, program: Path, inputs: Inputs
) -> dict[str, Any]:
    """The compatibility verdict for the owned assembly, read before anything starts."""
    is_error, body = await peer.call(
        observations.INSPECT, observations.request_inspection(program)
    )
    refusal = refusal_of(is_error, body)
    require(refusal is None, f"inspect_debug_launch_compatibility was refused: {refusal}")
    require(
        state_event(body) == "idle",
        f"The inspection ran outside an idle session: {state_event(body)!r}",
    )
    return observations.require_inspection(
        observations.inspection(body),
        program,
        # Only the released wheel replaces the shared debugger copy. The native host stages a
        # session-private copy under its own install receipt, so its verdict may not claim a
        # shared mutation even when the released tree would.
        mutates_shared=inputs.peer != "native",
    )


def windows_shim_modules(pid: int, module_name: str = shim_name("windows-x64")) -> list[Path]:
    """Read the loader's module list, not data mappings or debuggee memory."""
    import ctypes
    from ctypes import wintypes

    class ModuleEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("th32ModuleID", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("GlblcntUsage", wintypes.DWORD),
            ("ProccntUsage", wintypes.DWORD),
            ("modBaseAddr", ctypes.c_void_p),
            ("modBaseSize", wintypes.DWORD),
            ("hModule", wintypes.HMODULE),
            ("szModule", wintypes.WCHAR * 256),
            ("szExePath", wintypes.WCHAR * wintypes.MAX_PATH),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = kernel.CreateToolhelp32Snapshot
    snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    snapshot.restype = wintypes.HANDLE
    first, next_module = kernel.Module32FirstW, kernel.Module32NextW
    for read_module in (first, next_module):
        read_module.argtypes = (wintypes.HANDLE, ctypes.POINTER(ModuleEntry))
        read_module.restype = wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL

    require(pid > 0, "Module snapshot requires an owned process PID")
    module_name = module_name.casefold()
    for _ in range(5):
        handle = snapshot(0x00000008, pid)  # TH32CS_SNAPMODULE (x64 observer and adapter)
        if handle != ctypes.c_void_p(-1).value:
            break
        if ctypes.get_last_error() != 24:  # ERROR_BAD_LENGTH: loader list changed
            raise ctypes.WinError()
    else:
        raise ctypes.WinError()

    paths: list[Path] = []
    try:
        row = ModuleEntry()
        row.dwSize = ctypes.sizeof(row)
        if not first(handle, ctypes.byref(row)):
            raise ctypes.WinError()
        while True:
            require(row.th32ProcessID == pid, "Module snapshot belongs to another process")
            if row.szModule.casefold() == module_name:
                paths.append(Path(row.szExePath))
            if not next_module(handle, ctypes.byref(row)):
                if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    raise ctypes.WinError()
                return paths
    finally:
        close(handle)


def loaded_shim_paths(process: psutil.Process, platform_key: str) -> list[Path]:
    if platform_key == "windows-x64":
        return windows_shim_modules(process.pid)
    name = shim_name(platform_key)
    return list(dict.fromkeys(
        path for mapping in process.memory_maps(grouped=False)
        if "x" in mapping.perms and (path := Path(mapping.path)).name == name
    ))


def stock_shim_baseline(inputs: Inputs) -> dict[str, str]:
    shim = inputs.debugger.with_name(shim_name(inputs.platform))
    return {"adapterSha256": sha256(inputs.debugger), "path": str(shim), "sha256": sha256(shim)}


def observe_stock_shim(inputs: Inputs, owned: Owned, launch: dict[str, Any],
                       stock: dict[str, str], image_trace=None) -> dict[str, Any]:
    target_id = (launch["pid"], launch["birth"])
    adapter_id = tuple(launch["osProcess"]["parent"])
    adapter = owned.known.get(adapter_id)
    require(adapter is not None and adapter["role"] == "adapter" and owned.ancestry(adapter_id),
            "The launched fixture is not a child of an owned stock adapter")

    def adapter_process() -> psutil.Process:
        target = need(live(*target_id), "The launched fixture identity changed during the shim sample")
        require(target.ppid() == adapter_id[0], "The launched fixture parent changed during the shim sample")
        adapter_live = need(live(*adapter_id), "The adapter identity changed during the shim sample")
        require(same_path(adapter_live.exe(), inputs.debugger),
                "The launched fixture is not a child of the owned stock adapter image")
        return adapter_live

    process = adapter_process()
    loader = None
    if inputs.platform.startswith("macos-"):
        require(image_trace is not None, "Missing the launch-scoped Darwin loader trace")
        loader = image_trace.observe([adapter_id], inputs.debugger)
        darwin_adjacent_shim(loader, adapter_id, inputs.platform)
        module = inputs.debugger.with_name(shim_name(inputs.platform))
    else:
        paths = loaded_shim_paths(process, inputs.platform)
        require(len(paths) == 1, f"Expected exactly one loaded {shim_name(inputs.platform)} in the owned adapter: {paths}")
        module, = paths
    require(module.is_absolute() and same_path(module, stock["path"]),
            f"Loader selected {module}, not the stock adjacent shim {stock['path']}")
    digest = sha256(module)
    require(digest == stock["sha256"] and sha256(inputs.debugger) == stock["adapterSha256"],
            "The observed adapter or shim does not match the pinned stock bytes")
    adapter_process()

    return {
        "source": shim_source(inputs.platform),
        **({"loader": loader} if loader is not None else {}),
        "selection": "stock-adjacent",
        "alternateSelection": "not-exercised",
        "nativePrivateStagingPlatformApplicable": inputs.platform == "windows-x64",
        "stock": stock,
        "adapter": adapter,
        "target": {"pid": target_id[0], "birth": target_id[1]},
        "module": {"path": str(module), "sha256": digest},
    }


async def observe_launched(
    peer: Peer, generation: dict[str, Any], project: Path
) -> dict[str, Any]:
    """Freshness and activity on the running fixture this run already launched."""
    pid = int(generation["pid"])
    project_file = generation["program"]
    require(
        same_path(project_file, build_output(project)),
        f"The staged project {project} does not own {project_file}",
    )

    source = project / "Program.cs"
    matched_request = observations.request_freshness(
        process_id=pid,
        process_name=None,
        workspace=project,
        sources=[source],
        modules=[Path(project_file)],
        artifacts=[Path(project_file)],
        require_active=True,
    )
    is_error, body = await peer.call(observations.FRESHNESS, matched_request)
    refusal = refusal_of(is_error, body)
    require(refusal is None, f"verify_debug_freshness was refused: {refusal}")
    matched = observations.require_matching_freshness(
        observations.freshness(body), pid, Path(project_file), source=source
    )

    # Only the name label differs, and it is compared against this same owned target.
    wrong_request = dict(matched_request)
    wrong_request["expected_process_name"] = observations.MISMATCH_LABEL
    is_error, body = await peer.call(observations.FRESHNESS, wrong_request)
    refusal = refusal_of(is_error, body)
    require(refusal is None, f"The mismatched freshness check was refused: {refusal}")
    mismatched = observations.require_mismatched_freshness(
        observations.freshness(body), pid, observations.MISMATCH_LABEL
    )

    # The output read brackets the activity window, so new lines are the window's own.
    is_error, body = await peer.call("get_output", {"clear": False})
    require(not is_error, f"get_output before the activity window was refused: {body}")
    before = output_text(body)
    is_error, body = await peer.call(
        observations.ACTIVITY, observations.request_activity()
    )
    refusal = refusal_of(is_error, body)
    require(refusal is None, f"debuggee_activity was refused: {refusal}")
    window = observations.activity(body)
    observed = observations.require_activity(
        window, pid, observations.ACTIVITY_WINDOW_MS
    )
    is_error, body = await peer.call("get_output", {"clear": False})
    require(not is_error, f"get_output after the activity window was refused: {body}")
    heartbeat = observations.require_heartbeat(before, output_text(body))

    return {
        "pid": pid,
        "freshness": matched,
        "mismatchedFreshness": mismatched,
        "activity": observed,
        "heartbeat": heartbeat,
        "metadataReason": (
            "The PID is the one this run retained from the fixture's own facts; a recorded "
            "PID is compared as recorded identity, not as proof of liveness."
        ),
    }


async def observe_stopped(peer: Peer) -> dict[str, Any]:
    """The same tools against the idle session an existing stop already produced."""
    stopped = observations.require_not_live(await await_idle(peer))

    is_error, body = await peer.call(
        observations.FRESHNESS,
        observations.request_freshness(require_active=True),
    )
    refusal = refusal_of(is_error, body)
    freshness = ({"refused": refusal} if refusal is not None else
                 observations.require_stopped_freshness(observations.freshness(body)))

    is_error, body = await peer.call(
        observations.ACTIVITY, observations.request_activity()
    )
    refusal = refusal_of(is_error, body)
    require(refusal is not None, "debuggee_activity ran with no live session")
    activity = observations.require_stopped_activity(str(refusal), state_event(body))
    return {"state": stopped, "freshness": freshness, "activity": activity}


async def refusal_case(
    peer: Peer, owned: Owned, program: Path, cwd: Path, profile: str, label: str
) -> dict[str, Any]:
    """An invalid launch setting must be refused while no live fixture is observed."""
    request = launch_request(program, cwd, generation=f"refused-{label}")
    request["launch_profile"] = profile
    is_error, body = await peer.call("start_debug", request)
    refusal = refusal_of(is_error, body)
    require(refusal is not None, f"The invalid launch profile {profile!r} was not refused: {body}")
    owned.sample()
    live_fixtures = owned.live_fixtures()
    require(
        live_fixtures == [],
        f"A live fixture was observed despite the refusal: {live_fixtures}",
    )
    after = await await_idle(peer)
    observations.require_not_live(after)
    return {
        "case": label,
        "stateAfter": after,
        "profile": profile,
        "refusal": refusal,
        "fixtureStartObserved": False,
        "note": "no live fixture was observed after the refusal; a short-lived one is not excluded",
    }


async def corrupt_profile_case(
    peer: Peer, owned: Owned, profile: Path, program: Path, cwd: Path
) -> dict[str, Any]:
    original = profile.read_bytes()
    profile.write_text("{ not json", encoding="utf-8")
    try:
        request = launch_request(program, cwd, generation="refused-corrupt")
        is_error, body = await peer.call("start_debug", request)
        refusal = refusal_of(is_error, body)
        require(refusal is not None, f"A corrupt launch profile was not refused: {body}")
        owned.sample()
        live_fixtures = owned.live_fixtures()
        require(
            live_fixtures == [],
            f"A live fixture was observed despite the refusal: {live_fixtures}",
        )
    finally:
        profile.write_bytes(original)
    after = await await_idle(peer)
    observations.require_not_live(after)
    return {
        "case": "corrupt-profile",
        "stateAfter": after,
        "refusal": refusal,
        "fixtureStartObserved": False,
        "note": "no live fixture was observed after the refusal; a short-lived one is not excluded",
    }


def require_failed_startup(reply, build, project_file, remaining):
    require(refusal_of(*reply) is not None, "The failed startup was not refused")
    require(build.get("success") is False and build.get("state") == "failed" and
            build.get("command") == "build" and names_project(build, project_file) and
            type(build.get("exitCode")) is int and build["exitCode"] != 0 and
            any(STARTUP_FAILURE_MARKER in str(build.get(key, "")) for key in ("stdout", "stderr")),
            f"The injected prebuild failure was not observed: {build}")
    require(not remaining, f"An adapter or fixture survived the failed startup: {remaining}")


async def failed_startup(peer: Peer, owned: Owned, program: Path, cwd: Path,
                         project: Path, nonce: str, stages: dict[str, Any]) -> None:
    project_file = project / PROJECT_FILE
    original = project_file.read_bytes()
    control = original.replace(b"</Project>", (
        '  <Target Name="Ncd037RefuseStartup" BeforeTargets="CoreCompile">\n'
        f'    <Error Text="{STARTUP_FAILURE_MARKER}" />\n'
        '  </Target>\n</Project>'
    ).encode("utf-8"), 1)
    require(control != original, "Could not arm the staged project's build failure")
    request = launch_request(program, cwd, f"{nonce}-failed-prebuild", project=project)
    request["pre_build"] = True
    report = stages["failedStartup"] = {"projectSha256": hashlib.sha256(control).hexdigest(),
                                        "artifactBefore": artifact(program)}
    project_file.write_bytes(control)
    try:
        reply = await peer.call("start_debug", request, timeout=RESTART_TIMEOUT)
        report.update(isError=reply[0], reply=reply[1])
        build = report["build"] = await read_build_report(peer)
        idle = report["stateAfter"] = await await_idle(peer)
        owned.sample()
        remaining = report["remainingDebuggerProcesses"] = [
            row for row in owned.remaining() if row["role"] in ("adapter", "fixture")
        ]
        require_failed_startup(reply, build, project_file, remaining)
        observations.require_not_live(idle)
        report["artifactAfter"] = artifact(program)
        require(report["artifactBefore"]["sha256"] == report["artifactAfter"]["sha256"],
                "The failed prebuild replaced the previously built assembly")
    finally:
        project_file.write_bytes(original)


# ----------------------------------------------------------------------- driver


@dataclass
class Inputs:
    peer: str
    platform: str
    entry: Path
    arguments: list[str]
    debugger: Path
    program: Path
    root: Path
    output: Path
    sha: str
    journey: str = "full"
    shim_inputs: tuple[Path, Path] | None = None
    attach_temp: Path | None = None


def prepare(arguments: argparse.Namespace) -> Inputs:
    assembled = arguments.platform in ADDITIONAL
    if assembled:
        work = admit_assembled(arguments.platform)
        origin = json.loads((work / "evidence/origin.json").read_bytes())
        expected = origin["candidateEntry" if arguments.peer == "native" else "referenceEntry"]
        if arguments.journey in {"startup-failure", "stop-overlap"}:
            identity = json.loads((work / "evidence/lifecycle/identity.json").read_bytes())
            adapter = work / "lifecycle/controlled-adapter/ControlledDapAdapter"
            adapter_digest = identity["controlledAdapterSha256"]
        else:
            adapter = Path(origin["stockAdapter"]["path"])
            adapter_digest = origin["stockAdapter"]["sha256"]
        require(replay_platform(origin) == arguments.platform and origin["sourceSha"] == arguments.sha
                and arguments.sha == os.environ["GITHUB_SHA"]
                and str(arguments.entry) == expected and arguments.debugger == adapter
                and arguments.program.resolve(strict=True).is_relative_to(work / "lifecycle/fixture")
                and arguments.root.resolve(strict=True).is_relative_to(work)
                and arguments.output.resolve(strict=True).is_relative_to(work),
                "Wrong assembled lifecycle inputs")
        require(sha256(arguments.entry) == (origin["hostSha256"] if arguments.peer == "native"
                else origin["referenceEntrySha256"]) and sha256(arguments.debugger) == adapter_digest,
                "The assembled lifecycle entry or stock image changed")
    else:
        admit(arguments.platform, arguments.sha)
    attach_temp = getattr(arguments, "attach_temp", None)
    require((attach_temp is not None) == (assembled and arguments.journey == "attach"),
            "Only assembled POSIX attach needs the private short socket directory")
    if attach_temp is not None:
        require(attach_temp.parent == Path("/tmp").resolve(strict=True) and attach_temp.name.startswith("n47-")
                and attach_temp.resolve(strict=True) == attach_temp and not any(attach_temp.iterdir())
                and attach_temp.stat().st_uid == os.geteuid() and stat.S_IMODE(attach_temp.stat().st_mode) == 0o700,
                "Wrong short private CLR socket namespace")
    entry = arguments.entry.resolve(strict=True)
    debugger = arguments.debugger.resolve(strict=True)
    program = arguments.program.resolve(strict=True)
    require(debugger.is_file(), f"The stock adapter is not a file: {debugger}")
    require(program.is_file(), f"The owned fixture is not a file: {program}")
    require(
        os.access(entry, os.X_OK) or os.name == "nt",
        f"The installed peer is not executable: {entry}",
    )
    root = arguments.root.resolve(strict=True)
    output = arguments.output.resolve(strict=True)
    require(not any(root.iterdir()), f"The project root must be fresh: {root}")
    require(not any(output.iterdir()), f"The output directory must be fresh: {output}")
    peer_arguments = list(arguments.peer_arguments)
    if arguments.peer == "native":
        require(
            "--legacy-compat" in peer_arguments,
            "The native peer must be started in its --legacy-compat implicit route",
        )
    elif "--legacy-compat" in peer_arguments:
        raise ValueError("The Python peer takes no native host flags")
    # The fresh project is pinned by this observer, so a caller-supplied pin would either
    # duplicate the flag or point the peer at a directory that is not the staged one.
    require(
        not any(
            item == "--project" or item.startswith("--project=") or item == "--project-from-cwd"
            for item in peer_arguments
        ),
        "The observer pins --project itself; remove it from the peer arguments",
    )
    shim_inputs = None
    if arguments.journey == SHIM_ALTERNATE:
        require(arguments.platform == alternate_shim.PLATFORM and arguments.shim_inputs is not None,
                "The alternate shim journey requires Windows x64 and both pinned archives")
        stock, alternate = (path.resolve(strict=True) for path in arguments.shim_inputs)
        shim_inputs = (stock, alternate)
    return Inputs(
        peer=arguments.peer,
        platform=arguments.platform,
        entry=entry,
        arguments=peer_arguments,
        debugger=debugger,
        program=program,
        root=root,
        output=output,
        sha=arguments.sha,
        journey=arguments.journey,
        shim_inputs=shim_inputs,
        attach_temp=attach_temp,
    )


def write_evidence(directory: Path, name: str, value: Any) -> None:
    (directory / name).write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


async def quiet(peer: Peer, timeout: float = EXIT_TIMEOUT) -> dict[str, Any]:
    """Close the peer's stdin and let it exit on its own; escalate only to that process."""
    if not peer.stdin.is_closing():
        peer.stdin.close()
        try:
            await peer.stdin.wait_closed()
        except (BrokenPipeError, ConnectionResetError):
            pass
    escalated = False
    try:
        code = await asyncio.wait_for(peer.process.wait(), timeout)
    except asyncio.TimeoutError:
        escalated = True
        try:
            peer.process.kill()
        except ProcessLookupError:
            pass  # It exited between the timeout and escalation.
        code = await asyncio.wait_for(peer.process.wait(), timeout)
    try:
        residual = await asyncio.wait_for(peer.stdout.read(), 10)
    except (asyncio.TimeoutError, ValueError):
        residual = None
    return {
        "exit_code": code,
        "escalated": escalated,
        "residual_stdout": (residual or b"").decode("utf-8", "replace"),
        "stdout_eof": residual is not None,
    }


def validate_attach_sample(record: dict[str, Any], sequence: int, incarnation: tuple[int, float]) -> None:
    pid, birth = incarnation
    require(type(record.get("sequence")) is int and record["sequence"] == sequence and
            type(record.get("pid")) is int and record["pid"] == pid,
            "Attach witness did not answer this request from the spawned process")
    started = record.get("startedUnixMs")
    require(type(started) is int and started > 0 and abs(started - birth * 1000) <= BIRTH_TOLERANCE_MS,
            "Attach witness process birth disagrees with the independent operating system identity")


def managed_attachment_transition(before: dict, attached: dict, after_stop: dict, incarnation: tuple[int, float],
                                  *, after_sequence: int = 3) -> str:
    states = []
    for number, sample in zip((1, 2, after_sequence), (before, attached, after_stop), strict=True):
        validate_attach_sample(sample, number, incarnation)
        state = sample.get("debuggerAttached")
        require(type(state) is bool, "The owned process did not report its managed debugger state")
        states.append(state)
    require(states[0] is False, "The independently launched fixture was already being debugged")
    if not states[1]:
        return "attach-not-observed"
    return "still-attached" if states[2] else "observed-detached"


def attached_adapter_matches(image: Path, original: Path, staged: bool, *, allow_direct: bool = False) -> bool:
    direct = same_path(image, original)
    if direct or not staged:
        return direct and (not staged or allow_direct)
    return (image.name.casefold() == original.name.casefold() and
            image.parent.name.startswith(".native-passive-stage-") and image.is_file() and
            sha256(image) == sha256(original))


def require_installed_passive_stop(attach: dict, stopped: tuple[bool, dict]) -> None:
    require(attach["managedTransition"] == "observed-detached", "The original target did not prove CLR detach")
    require(refusal_of(*stopped) is None and data_of(stopped[1]).get("success") is True and
            state_event(stopped[1]) == state_event(attach["stateAfterStop"]) == "idle",
            "The installed peer did not publish a completed passive stop")
    require(attach["adapterExitedBeforeTarget"] is True and not attach["remainingAttachScratch"],
            "The adapter or attach scratch survived the passive stop")


async def sample_sibling(directory: Path, number: int, incarnation: tuple[int, float]) -> dict:
    (directory / f"sample-{number}.request").touch(exist_ok=False)
    path = directory / f"sample-{number}.json"
    deadline = time.monotonic() + 12
    while not path.is_file():
        require(live(*incarnation) is not None, "The independently owned fixture exited during observation")
        if time.monotonic() >= deadline:
            raise asyncio.TimeoutError(f"The fixture did not publish sample {number}")
        await asyncio.sleep(.05)
    reading = json.loads(path.read_bytes())
    validate_attach_sample(reading, number, incarnation)
    require(live(*incarnation) is not None, "The fixture exited before sample verification")
    return reading


def retry_stat(value: os.stat_result) -> dict[str, int]:
    return {"device": value.st_dev, "inode": value.st_ino, "uid": value.st_uid,
            "mode": value.st_mode, "links": value.st_nlink}


def require_retry_snapshot(resources: dict, phase: str) -> None:
    before, current = resources["beforeStop"], resources[phase]
    uid = resources["uid"]
    ticks = resources["kernelStartTicks"]
    adapter_ticks = resources["adapterKernelStartTicks"]
    require(type(uid) is int and uid >= 0 and all(type(value) is int and value > 0 for value in (ticks, adapter_ticks)),
            "Invalid Linux retry UID or kernel birth")
    prefix = f"clr-debug-pipe-{resources['targetPid']}-{ticks}"
    names = {prefix + "-in", prefix + "-out"}

    def real_inode(info):
        return (type(info["device"]) is int and info["device"] >= 0 and
                type(info["inode"]) is int and info["inode"] > 0)

    initial = phase == "beforeStop"
    retried = phase == "afterRetry"
    marker_removed = phase in ("beforeRetry", "afterRetry")
    original = before["originals"]
    named = current["originals"]
    pinned_originals = current.get("pinnedOriginals", {})
    require(set(original) == names == set(named) == set(pinned_originals),
            "Retry FIFO identity requires both target paths and both pinned originals")
    require(all(real_inode(row) and row["device"] == before["lease"]["device"] and
                row["uid"] == uid and row["mode"] in (stat.S_IFIFO | 0o600, stat.S_IFIFO | 0o700) and
                row["links"] == 2 for row in original.values()) and
            len({row["inode"] for row in original.values()}) == 2,
            "Original CLR FIFO identity or initial two-link count is invalid")
    if initial:
        require(pinned_originals == original, "Pinned CLR FIFO identity differs from the initial target paths")
    elif phase == "afterFailure":
        single_links = {name: {**row, "links": 1} for name, row in original.items()}
        stable = named == single_links and pinned_originals == single_links
        rotated = (
            pinned_originals == {name: {**row, "links": 0} for name, row in original.items()} and
            all(real_inode(row) and row == {**single_links[name], "inode": row["inode"]}
                for name, row in named.items()) and
            len({row["inode"] for row in named.values()}) == 2 and
            {row["inode"] for row in named.values()}.isdisjoint(row["inode"] for row in before["leased"].values())
        )
        require(stable or rotated, "Post-detach CLR FIFO identity must be a stable or fully rotated pair")
    else:
        detached = resources["afterFailure"]
        require(named == detached["originals"] and pinned_originals == detached["pinnedOriginals"],
                "Post-detach CLR FIFO identity changed during the cleanup retry")
    leased = current["leased"]
    if initial:
        require({name: leased.get(name) for name in names} == before["originals"],
                "Private CLR lease did not alias the target originals")
        adapter_lifetime = f"{resources['adapter']['pid']}-{adapter_ticks}"
        socket_name = f"dotnet-diagnostic-{adapter_lifetime}-socket"
        adapter_fifos = set(leased) - names - {socket_name}
        adapter_prefix = f"clr-debug-pipe-{adapter_lifetime}"
        require(not adapter_fifos or adapter_fifos == {adapter_prefix + "-in", adapter_prefix + "-out"},
                "Private CLR lease contains entries outside the target and stock adapter lifetimes")

        def private_endpoint(row):
            return (real_inode(row) and row["device"] == before["lease"]["device"] and
                    row["uid"] == uid and row["links"] == 1)

        require(all(private_endpoint(leased[name]) and
                    leased[name]["mode"] in (stat.S_IFIFO | 0o600, stat.S_IFIFO | 0o700) for name in adapter_fifos),
                "The stock adapter FIFO identities are invalid")
        if socket_name in leased:
            socket = leased[socket_name]
            require(private_endpoint(socket) and socket["mode"] == stat.S_IFSOCK | 0o600,
                    "The stock adapter diagnostic socket identity is invalid")
        require(len({(item["device"], item["inode"]) for item in leased.values()}) == len(leased),
                "The leased endpoints do not have independent owned identities")
    else:
        require(leased == {}, "Private CLR lease was not removed")
    require(current["adapterLive"] is initial, "Exact stock adapter did not exit before the retry")
    for key, removed in (("stage", retried), ("lease", not initial)):
        pinned = before[key]
        require(real_inode(pinned) and pinned["uid"] == uid and pinned["mode"] == stat.S_IFDIR | 0o700 and
                pinned["links"] in (1, 2) and current[key] == {**pinned, "links": 0 if removed else pinned["links"]},
                f"Pinned private {key} has the wrong identity or removal state")
    marker = before["marker"]
    require(real_inode(marker) and marker["uid"] == uid and marker["mode"] == stat.S_IFREG | 0o600 and
            marker["size"] == 0 and
            marker["links"] == 1 and marker["device"] == before["stage"]["device"] and
            current["marker"] == {**marker, "links": 0 if marker_removed else 1},
            "The exact bounded marker did not persist until observer removal")
    entries = current["stageEntries"]
    require((ATTACH_RETRY_MARKER in entries and "netcoredbg" in entries) if initial else
            entries == ([] if marker_removed else [ATTACH_RETRY_MARKER]),
            "The pinned stock stage did not retain only the marker until retry")


def kernel_start_ticks(incarnation: tuple[int, float]) -> int:
    pid = incarnation[0]
    require(live(*incarnation) is not None, "The retained process exited before kernel birth sampling")
    proc_stat = (Path("/proc") / str(pid) / "stat").read_text(encoding="ascii")
    # Fields following the parenthesized command begin at field 3. Field 22 is kernel start time.
    ticks = int(proc_stat.rsplit(")", 1)[1].split()[19])
    require(ticks > 0 and live(*incarnation) is not None, "The retained process vanished during kernel birth sampling")
    return ticks


async def linux_attach_retry(
    inputs: Inputs, peer: Peer, owned: Owned, adapter: dict, incarnation: tuple[int, float],
    temporary: Path, directory: Path, stages: dict[str, Any], result: dict[str, Any],
) -> tuple[bool, dict]:
    adapter_id = adapter["pid"], adapter["birth"]
    image = Path(adapter["image"])
    stage = image.parent
    require(stage.parent == Path("/tmp") and re.fullmatch(r"\.native-passive-stage-[0-9a-f]{32}", stage.name) is not None,
            "The verified stock executable is not in its private stage")
    process = need(live(*adapter_id), "The exact stock adapter is no longer live")
    require(owned.ancestry(adapter_id) and Path(process.exe()) == image and peer.mux_session == MUX_OWNER,
            "Cannot bind the stage to the original owned adapter and MCP session")
    env = process.environ()
    lease = Path(need(env.get("TMPDIR"), "The owned stock adapter has no CLR FIFO lease"))
    require(lease.parent == temporary and re.fullmatch(r"netcoredbg-clr-[0-9a-f]{32}", lease.name) is not None,
            "The stock adapter is not using the fixture's exact private CLR lease")
    pid = incarnation[0]
    ticks = kernel_start_ticks(incarnation)
    adapter_ticks = kernel_start_ticks(adapter_id)
    fifo_names = [f"clr-debug-pipe-{pid}-{ticks}-{direction}" for direction in ("in", "out")]
    uid = os.geteuid()
    retry = result["retainedRetry"] = {}
    resources = retry["resources"] = {"adapter": adapter, "targetPid": pid, "kernelStartTicks": ticks,
                                       "adapterKernelStartTicks": adapter_ticks, "uid": uid, "stagePath": str(stage), "leasePath": str(lease)}
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

    async def stop(key, session):
        request = retry[key] = await peer.begin_tool("stop_debug", {}, mux_session=session)
        await peer.await_response(request)
        return mux_reply(peer.frames, request, "stop_debug", {}, session)

    with ExitStack() as stack:
        def pin(path, *, parent=None, private=True):
            handle = os.open(path, flags, dir_fd=parent)
            stack.callback(os.close, handle)
            entry = os.fstat(handle)
            expected = (uid, 0o700) if private else (0, 0o1777)
            require((entry.st_uid, stat.S_IMODE(entry.st_mode)) == expected,
                    "Retry refused to use a directory without its expected owner-only or sticky mode")
            return handle

        temp_handle = pin(temporary)
        lease_handle = pin(lease.name, parent=temp_handle)
        shared_handle = pin(stage.parent, private=False)
        stage_handle = pin(stage.name, parent=shared_handle)
        exe = os.open(image.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=stage_handle)
        with os.fdopen(exe, "rb") as stream:
            executable = os.fstat(exe)
            running = (Path("/proc") / str(adapter_id[0]) / "exe").stat()
            require(stat.S_ISREG(executable.st_mode) and executable.st_uid == uid and executable.st_nlink == 1 and
                    os.path.samestat(executable, running) and live(*adapter_id) is not None and owned.ancestry(adapter_id),
                    "Pinned stage executable does not identify the original live stock adapter")
            resources["adapterSha256"] = stream_sha256(stream)
        require(resources["adapterSha256"] == sha256(inputs.debugger), "Pinned executable bytes differ from the stock adapter")

        def verify_entry(parent, name, handle, *, removed=False):
            pinned = os.fstat(handle)
            try:
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                require(removed and pinned.st_nlink == 0, "Pinned retry resource disappeared before removal")
            else:
                require(not removed and os.path.samestat(current, pinned), "Pinned retry entry was replaced or survived removal")
            return pinned

        verify_entry(shared_handle, stage.name, stage_handle)
        marker = os.open(ATTACH_RETRY_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=stage_handle)
        stack.callback(os.close, marker)
        marker_present = True

        def remove_marker():
            verify_entry(stage_handle, ATTACH_RETRY_MARKER, marker)
            os.unlink(ATTACH_RETRY_MARKER, dir_fd=stage_handle)

        original_handles = {}

        def snapshot(phase):
            initial = phase == "beforeStop"
            final = phase == "afterRetry"
            pinned_marker = verify_entry(stage_handle, ATTACH_RETRY_MARKER, marker,
                                         removed=phase in ("beforeRetry", "afterRetry"))
            lease_stat = verify_entry(temp_handle, lease.name, lease_handle, removed=not initial)
            stage_stat = verify_entry(shared_handle, stage.name, stage_handle, removed=final)
            require(live(*incarnation) is not None and live(*owned.anchor) is not None,
                    "The independently owned fixture or original MCP peer exited during retry sampling")
            owned.sample()
            resources[phase] = {
                "stage": retry_stat(stage_stat), "lease": retry_stat(lease_stat),
                "stageEntries": [] if final else sorted(os.listdir(stage_handle)),
                "marker": {**retry_stat(pinned_marker), "size": pinned_marker.st_size},
                "originals": {name: retry_stat(os.stat(name, dir_fd=temp_handle, follow_symlinks=False))
                              for name in fifo_names},
                "pinnedOriginals": {name: retry_stat(os.fstat(handle)) for name, handle in original_handles.items()},
                "leased": {name: retry_stat(os.stat(name, dir_fd=lease_handle, follow_symlinks=False))
                           for name in os.listdir(lease_handle)} if initial else {},
                "adapterLive": live(*adapter_id) is not None,
            }
            require_retry_snapshot(resources, phase)
            require(not any(row["role"] == "adapter" or Path(row["image"]).name == image.name
                            for key, row in owned.known.items() if key != adapter_id),
                    "A second adapter was observed in the original MCP peer's process tree")

        try:
            for name in fifo_names:
                handle = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=temp_handle)
                stack.callback(os.close, handle)
                original_handles[name] = handle
            snapshot("beforeStop")
            ports.begin(stages, peer.next_id, [ports.owner("peer", owned.anchor), ports.owner("adapter", adapter),
                        ports.owner("external", incarnation)], owned, live)
            custody = stages["portCustody"]
            failure = await stop("failedStopRequestId", MUX_OWNER)
            retry["failedStopReply"] = failure[1]
            require(refusal_of(*failure) == ATTACH_RETAINED_ERROR and state_event(failure[1]) == "unknown",
                    "The blocked stage removal did not retain the original attach owner")
            retry["afterFailedStop"] = await sample_sibling(directory, 3, incarnation)
            require(managed_attachment_transition(result["before"], result["duringAttach"], retry["afterFailedStop"],
                                                   incarnation) == "observed-detached",
                    "The original fixture did not prove CLR detach before the cleanup retry")
            require(live(*adapter_id) is None, "Exact stock adapter did not exit before the retry")
            snapshot("afterFailure")
            ports.snapshot(custody, "afterFailedStop", live)
            foreign = await stop("foreignStopRequestId", MUX_OTHER)
            retry["foreignStopReply"] = foreign[1]
            require_mux_refusal("stop_debug", foreign[1], MUX_OWNER)
            snapshot("afterForeign")
            remove_marker()
            marker_present = False
            snapshot("beforeRetry")
            custody["retryRequestId"] = peer.next_id
            stopped = await stop("retryRequestId", MUX_OWNER)
            result["stopReply"] = stopped[1]
            snapshot("afterRetry")
            result["afterPassiveStop"] = await sample_sibling(directory, 4, incarnation)
            return stopped
        finally:
            try:
                if marker_present:
                    remove_marker()
            finally:
                write_evidence(directory, ATTACH_RETRY_WITNESS, resources)


async def observe_attached_memory(peer: Peer, target: tuple[int, float], adapter_pid: int, record: dict,
                                  *, verify_ownership: bool) -> None:
    pid, _ = target
    record["startTicks"] = kernel_start_ticks(target)
    record["pid"] = pid

    def sample() -> int:
        process = need(live(*target), "The originally attached fixture exited before reading RSS")
        rss = process.memory_info().rss
        require(rss > 0 and kernel_start_ticks(target) == record["startTicks"],
                "No positive independent RSS reading for the original kernel birth")
        return rss

    record["rssBeforeBytes"] = sample()
    observed = await measure_attached_memory(peer, pid, record, "owned")
    record["rssAfterBytes"] = sample()
    require_attached_memory(observed, pid, record["rssBeforeBytes"], record["rssAfterBytes"])
    if verify_ownership:
        refused = await measure_attached_memory(peer, adapter_pid, record, "adapter")
        require_metric_refusal(refused)


async def observe_case_memory(peer: Peer, target: tuple[int, float], cwd: Path, directory: Path, record: dict,
                              *, released: bool, explicit_probe: bool = False) -> None:
    from .native_smoke_state_matrix import watch_relative_payloads

    mib = 1024 * 1024
    pid = target[0]
    ticks = kernel_start_ticks(target) if os.name != "nt" else None
    marker = cwd / "case-memory-baseline.json"
    nonce = secrets.token_hex(16)
    marker.write_text(json.dumps({"nonce": nonce}), encoding="utf-8")
    plan = {"schema": "netcoredbg.runtime_smoke.v2", "metrics_thresholds": {"working_set_delta_mb": {"max": 16}},
            "cases": [{"id": "memory-limits", "transitions": [{"id": "allocation", "settle": {"idle_ms": 0},
                "action": {"kind": "wait", "idle_ms": 2400}, "probes": [{"kind": "file.json", "phase": "before",
                    "name": "baseline", "path": str(marker), "jsonpath": "$.nonce"}]}]}]}
    if explicit_probe:
        plan["cases"][0]["transitions"][0]["probes"].append({
            "kind": "process.metric", "phase": "both", "name": "original-rss", "pid": pid,
        })
    record.update(pid=pid, kernelBirth=ticks, nonce=nonce, plan=plan)

    def sample() -> int:
        process = need(live(*target), "Original attached fixture is no longer live")
        memory = process.memory_info()
        require(ticks is None or kernel_start_ticks(target) == ticks, "The sampled Linux process changed")
        require(memory.rss > 0, "No original-process RSS observation")
        return memory.rss

    validation_id = peer.next_id
    failed, validation = await peer.call("runtime_smoke_validate_plan", {"plan": plan})
    record.update(validationRequestId=validation_id, validation=validation)
    require(not failed and data_of(validation).get("can_run") is True, "The memory case did not validate")
    observations = record["readWitness"] = {}
    record["runRequestId"] = peer.next_id
    task = None
    try:
        with watch_relative_payloads({"marker": marker}, observations) as poll:
            task = asyncio.create_task(peer.call("run_runtime_smoke", {"plan": plan}))
            deadline = time.monotonic() + 10
            while not poll():
                require(not task.done() and time.monotonic() < deadline, "The baseline marker was not opened before the wait")
                await asyncio.sleep(0.025)
            record["markerObservedAtNs"] = time.monotonic_ns()
            record["rssLowBytes"] = sample()
        # The probe completes after the watch releases it; allow the server to sample the low plateau.
        await asyncio.sleep(0.25)
        require(not task.done(), "The transition ended before the allocation was requested")
        (directory / "allocate-memory.request").touch(exist_ok=False)
        receipt = directory / "allocated-memory.json"
        while not receipt.is_file():
            require(not task.done(), "The allocation did not complete before the transition result")
            await asyncio.sleep(0.025)
        require(not task.done(), "The allocation receipt arrived too late to bracket the transition")
        record["allocation"] = json.loads(receipt.read_text(encoding="utf-8"))
        record["rssHighBytes"] = sample()
        failed, reply = await task
    finally:
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)
    record["reply"] = reply
    record["rssAfterBytes"] = sample()
    require(not failed and record["allocation"]["pid"] == pid and record["allocation"]["allocatedBytes"] == 32 * mib,
            "The original fixture did not publish the 32 MiB allocation")
    require(abs(record["allocation"]["startedUnixMs"] - target[1] * 1000) <= BIRTH_TOLERANCE_MS,
            "The allocation receipt belongs to a different process birth")
    record["metricDisposition"] = classify_case_memory(record, released=released, linux=os.name != "nt")
    if explicit_probe:
        transition = data_of(reply)["cases"][0]["transitions"][0]
        before, = [probe for probe in transition["probes"]["before"] if probe["kind"] == "process.metric"]
        after, = transition["probes"]["after"]
        require(all(probe["kind"] == "process.metric" and probe["status"] == "PASS" and probe.get("pid") == pid
                    for probe in (before, after)), "The explicit metric did not read the original target")
        baseline, delta = before["value"], after["value"]
        low, high, settled = (record[key] / mib for key in ("rssLowBytes", "rssHighBytes", "rssAfterBytes"))
        require(abs(baseline["working_set_mb"] - low) <= 2 and
                min(high, settled) - low - 2 <= delta["working_set_delta_mb"] <= max(high, settled) - low + 2 and
                baseline["private_bytes_mb"] is None and delta["private_bytes_delta_mb"] is None,
                "The explicit probe did not measure the independent RSS allocation on this birth")


def classify_case_memory(record: dict, *, released: bool, linux: bool) -> str:
    result = data_of(record["reply"])
    case, = result["cases"]
    transition, = case["transitions"]
    wait, = transition["actions"]
    probe, = [probe for probe in transition["probes"]["before"] if probe["kind"] == "file.json"]
    metrics = case["metrics"]
    mib = 1024 * 1024
    low, high, settled = (record[key] / mib for key in ("rssLowBytes", "rssHighBytes", "rssAfterBytes"))
    require(min(high, settled) - low >= 24, "No independently observed RSS increase on the original target")
    require(result["action_count"] == 1 and result["cleanup"]["status"] == "PASS" and transition["status"] == "PASS" and
            wait["route"] == "wait" and wait["idle_ms"] == 2400 and probe["status"] == "PASS" and
            probe["value"] == record["nonce"] and transition["metrics"] == metrics,
            "The result did not preserve the original transition, marker and measured case")
    require(result["metrics_thresholds"] == record["plan"]["metrics_thresholds"] == {"working_set_delta_mb": {"max": 16}},
            "The reply did not retain the declared threshold")
    rss, private = metrics["working_set_delta_mb"], metrics["private_bytes_delta_mb"]
    if released:
        absent = {"status": "BLOCKED", "reason": "target process id unavailable"}
        require(result["status"] == case["status"] == "PASS" and case["failed_assertions"] == [] and
                rss is None and private is None and metrics["partial"] is True and
                all(metrics["field_status"][field] == absent for field in ("working_set_delta_mb", "private_bytes_delta_mb")),
                "The released attach case did not report the observed target PID limitation")
        return "REFERENCE_TARGET_UNOBSERVED"

    require(type(rss) in (int, float) and min(high, settled) - low - 2 <= rss <= max(high, settled) - low + 2,
            "The case RSS delta does not match the independent observed change on the original target")
    require(result["status"] == case["status"] == "FAIL" and result["reason"] == "metric threshold exceeded" and
            case["failed_assertions"] == [{"kind": "metric_threshold", "metric": "working_set_delta_mb",
                                           "value": rss, "threshold": {"max": 16}}],
            "The native case did not enforce the declared threshold on measured RSS")
    if linux:
        require(private is None and metrics["partial"] is True, "Linux reported nonexistent private-byte samples")
    else:
        require(type(private) in (int, float) and private >= 24 and metrics["partial"] is False,
                "Windows did not observe private-byte growth on the original target")
    return "NATIVE_THRESHOLD_ENFORCED"


async def measure_attached_memory(peer: Peer, pid: int, record: dict, case: str) -> dict:
    plan = {"schema": "netcoredbg.runtime_smoke.v2", "name": case, "cases": [{"id": case, "transitions": [{
        "action": {"kind": "wait", "idle_ms": ATTACH_METRIC_WAIT_MS}, "settle": {"idle_ms": 0},
        "probes": [{"kind": "process.metric", "name": case, "phase": "both", "pid": pid}],
    }]}]}
    entry = record[case] = {"requestId": peer.next_id}
    failed, reply = await peer.call("run_runtime_smoke", {"plan": plan})
    entry["reply"] = reply
    require(not failed and "error" not in reply, f"The metric request did not execute: {reply}")
    return data_of(reply)


def metric_observations(reply: dict) -> tuple[dict, dict]:
    case, = reply["cases"]
    transition, = case["transitions"]
    before, = transition["probes"]["before"]
    after, = transition["probes"]["after"]
    require(before.get("kind") == after.get("kind") == "process.metric",
            "The observations are not both process.metric probes")
    return before, after


def require_attached_memory(reply: dict, pid: int, start: int, end: int) -> None:
    require(reply.get("status") == "PASS" and reply["cleanup"]["status"] == "PASS",
            f"The installed attached probe did not complete cleanly: {reply}")
    before, after = metric_observations(reply)
    require(all(row.get("status") == "PASS" and type(row.get("pid")) is int and row["pid"] == pid
                for row in (before, after)), "An observation did not identify the original attached PID")
    baseline, difference = before["value"], after["value"]
    working_set, delta = baseline["working_set_mb"], difference["working_set_delta_mb"]
    mib = 1024 * 1024
    # The external OS reads bracket both probes. Allow the same 1 MiB drift as the installed Windows check.
    low, high = min(start, end) / mib - 1, max(start, end) / mib + 1
    require(type(working_set) in (int, float) and type(delta) in (int, float) and
            all(value > 0 and low <= value <= high for value in (working_set, working_set + delta)),
            f"RSS {working_set} MiB and delta {delta} MiB do not match original-process reads {start}, {end}")
    latency = difference["action_latency_ms"]
    require(type(latency) is int and latency >= ATTACH_METRIC_WAIT_MS - 32 and
            baseline["private_bytes_mb"] is None and difference["private_bytes_delta_mb"] is None,
            "The Linux metric fabricated private bytes or did not span the requested wait")


def require_metric_refusal(reply: dict) -> None:
    before, after = metric_observations(reply)
    require(reply.get("status") == "BLOCKED" and
            all(row.get("status") == "BLOCKED" and row.get("value") is None and "pid" not in row
                for row in (before, after)) and
            before.get("reason") == "owned target process metrics are unavailable",
            f"The probe did not refuse a process outside its still-attached target: {reply}")


async def attach_sibling(
    inputs: Inputs, peer: Peer, owned: Owned, program: Path, cwd: Path, stages: dict[str, Any],
    *, measure_memory: bool = False,
) -> None:
    from . import native_linux_clr_attach as clr

    dotnet = Path(need(shutil.which("dotnet"), "No SDK for the private console fixture")).resolve(strict=True)
    directory = inputs.root / "attach-oracle"
    directory.mkdir()
    env = child_environment(inputs.root, dotnet, inputs.debugger, dotnet)
    env["NCD037_ATTACH_ORACLE_DIR"] = str(directory)
    if inputs.attach_temp is not None:
        env.update(dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(inputs.attach_temp)))
    temporary = Path(env.get("TMPDIR", str(inputs.root)))
    linux = inputs.platform in ("linux-x64", "linux-arm64")
    linux_arm = inputs.platform == "linux-arm64"
    if linux and "TMPDIR" in env:
        temporary.chmod(0o700)
    scratch_before = {entry.name for entry in temporary.iterdir() if entry.is_dir()}
    result: dict[str, Any] = {}
    stages["attach"] = result
    target_args = [str(program)]
    if linux_arm:
        target_args[:0] = ["exec", "--fx-version", clr.RUNTIME]
    target = await spawn(dotnet, target_args, cwd, env)
    try:
        incarnation = identity(need(live_pid_any(target.pid), "The independently launched fixture is not live"))
        survivor = need(live(*incarnation), "The fixture exited before its owner could be verified")
        require(survivor.ppid() == os.getpid() and owned.names_program(survivor, survivor.cmdline()) and
                live(*incarnation) is not None, "Refusing attach to a PID not bound to the fixture we spawned")
        result["target"] = {"pid": incarnation[0], "birth": incarnation[1], "parent": os.getpid()}

        result["before"] = await sample_sibling(directory, 1, incarnation)
        kernel = clr.child_identity(target) if linux_arm else None
        if kernel is not None:
            result["target"].update(kernel)
            clr.runtime_prerequisites(dotnet, kernel, temporary, result)
            result["originalFifos"] = {}
            with clr.private_dir(temporary) as fd:
                clr.observe_pair(fd, clr.pipe_names(kernel), result["originalFifos"])
        before_children = None
        if linux and inputs.peer == "native":
            require(result["before"].get("debuggerAttached") is False, "The owned fixture is not attested detached before attach")
            result["stateBefore"] = await state_body(peer)
            require(state_event(result["stateBefore"]) == "idle", "The MCP session is not idle before attach")
            owned.sample()
            before_children = {(row["pid"], row["birth"]) for row in owned.known.values()}
        if kernel is not None:
            require(clr.child_identity(target) == kernel, "Target birth changed before installed attach")
        attached = await peer.call("attach_debug", {"process_id": target.pid})
        result["attachReply"] = attached[1]
        refusal = refusal_of(*attached)
        if refusal is not None:
            result["route"] = "refused"
            if inputs.platform == "windows-x64":
                raise ValueError(f"Windows did not attach to the owned console: {refusal}")
            if before_children is not None:
                owned.sample()
            result["afterRefusal"] = await sample_sibling(directory, 2, incarnation)
            if kernel is not None:
                require(clr.child_identity(target) == kernel, "Target birth changed after refused attach")
                result["afterRefusalFifos"] = {}
                with clr.private_dir(temporary) as fd:
                    clr.observe_pair(fd, clr.pipe_names(kernel), result["afterRefusalFifos"])
                require(result["afterRefusalFifos"] == result["originalFifos"],
                        "Refused attach changed the original CLR FIFOs")
                result["remainingAttachScratch"] = sorted(entry.name for entry in temporary.iterdir()
                                                          if entry.is_dir() and entry.name not in scratch_before)
            if before_children is not None:
                result["stateAfterRefusal"] = await state_body(peer)
                owned.sample()
                result["refusalNewDescendants"] = [row for row in owned.known.values()
                                                   if (row["pid"], row["birth"]) not in before_children]
                require(result["afterRefusal"].get("debuggerAttached") is False,
                        "The refused attach changed the target's managed debugger state")
                require(state_event(result["stateAfterRefusal"]) == "idle", "The refused attach changed the MCP session state")
                require(not result["refusalNewDescendants"], "The refused attach created an observed peer descendant")
            return

        require(data_of(attached[1]) == {"success": True, "processId": target.pid},
                "Attach did not identify the independently owned target")
        owned.sample()
        native = inputs.peer == "native"
        allow_direct = native and inputs.platform == "windows-x64" and inputs.journey == ATTACH_CASE_MEMORY
        adapters = [row for row in owned.known.values() if live(row["pid"], row["birth"]) is not None and
                    attached_adapter_matches(Path(row["image"]), inputs.debugger, native, allow_direct=allow_direct)]
        require(len(adapters) == 1 and incarnation not in owned.known,
                "The peer does not own exactly one verified stock adapter separate from the fixture")
        result["adapter"] = adapters[0]
        image = Path(adapters[0]["image"])
        direct = allow_direct and same_path(image, inputs.debugger)
        stage = image.parent if native and not direct else None
        result["stageVerified"] = stage is not None
        if direct:
            result["adapterImageSha256"] = sha256(image)
        if native:
            terminate = await peer.call("terminate_debug", {})
            result["terminateRefusal"] = terminate[1]
            require(refusal_of(*terminate) == "Cannot terminate an externally owned process. Use stop_debug for passive detach.",
                    "External target accepted terminate_debug or returned the wrong refusal")
        result["route"] = "attached"
        case_memory = inputs.journey == ATTACH_CASE_MEMORY
        retry_cleanup = before_children is not None and not (measure_memory or case_memory)
        if retry_cleanup:
            result["duringAttach"] = await sample_sibling(directory, 2, incarnation)
            stopped = await linux_attach_retry(inputs, peer, owned, adapters[0], incarnation,
                                               temporary, directory, stages, result)
        else:
            try:
                result["duringAttach"] = await sample_sibling(directory, 2, incarnation)
                if case_memory:
                    require(result["duringAttach"]["debuggerAttached"] is True,
                            "The original target did not observe an active managed attach")
                    await observe_case_memory(peer, incarnation, cwd, directory, result.setdefault("caseMemory", {}),
                                              released=inputs.peer == "python")
                if measure_memory:
                    require(result["duringAttach"]["debuggerAttached"] is True,
                            "The original target did not observe an active managed attach")
                    await observe_attached_memory(peer, incarnation, adapters[0]["pid"],
                                                  result.setdefault("memory", {}), verify_ownership=inputs.peer == "native")
                ports.begin(stages, peer.next_id, [ports.owner("peer", owned.anchor),
                            ports.owner("adapter", adapters[0]), ports.owner("external", incarnation)], owned, live)
            finally:
                stopped = await peer.call("stop_debug", {})
                result["stopReply"] = stopped[1]
            result["afterPassiveStop"] = await sample_sibling(directory, 3, incarnation)
        result["managedTransition"] = managed_attachment_transition(
            result["before"], result["duringAttach"], result["afterPassiveStop"], incarnation,
            after_sequence=4 if retry_cleanup else 3)
        if direct:
            require(refusal_of(*stopped) == ATTACH_RETAINED_ERROR and state_event(stopped[1]) == "unknown",
                    "Direct stock attach returned an unexpected passive-stop disposition")
            raise ValueError("The configured Windows stock adapter was not staged; passive stop retained its owner.")
        result["stateAfterStop"] = await state_body(peer)
        result["adapterExitedBeforeTarget"] = live(adapters[0]["pid"], adapters[0]["birth"]) is None
        result["remainingAttachScratch"] = (sorted(entry.name for entry in temporary.iterdir()
                                                    if entry.is_dir() and entry.name not in scratch_before)
                                            if linux or inputs.attach_temp is not None else [])
        if stage is not None:
            require(not stage.exists(), "Verified stock adapter stage survived passive stop")
        if native:
            require("CLR detach is unconfirmed" in stopped[1].get("message", ""),
                    "Adapter retirement claimed generic CLR detach confirmation")
        require_installed_passive_stop(result, stopped)
        ports.snapshot(stages["portCustody"], "afterStop", live)
        if measure_memory and inputs.peer == "native":
            refused = await measure_attached_memory(peer, incarnation[0], result["memory"], "detached")
            require_metric_refusal(refused)
            require(kernel_start_ticks(incarnation) == result["memory"]["startTicks"],
                    "The detached refusal was not for the still-live original fixture")
    finally:
        (directory / "finish").touch()
        forced = False
        try:
            code = await asyncio.wait_for(target.wait(), 10)
        except asyncio.TimeoutError:
            forced = True
            try:
                target.kill()
            except ProcessLookupError:
                pass
            code = await asyncio.wait_for(target.wait(), 10)
        result["targetExit"] = {"code": code, "forcedByObserver": forced}


def stop_overlap_reply(frames: list[dict], request_id: int) -> dict:
    replies = []
    for frame in frames:
        require(isinstance(frame, dict) and frame.get("jsonrpc") == "2.0", "Non-protocol stdout after stop")
        if "id" not in frame:
            require(isinstance(frame.get("method"), str) and "result" not in frame and "error" not in frame,
                    "Malformed notification after the stop request")
            continue
        require(type(frame["id"]) is int and frame["id"] == request_id and "method" not in frame,
                "A reply after stdin EOF does not answer this stop request")
        require(("result" in frame) != ("error" in frame), "The stop reply has no unique outcome")
        replies.append(frame)
    require(len(replies) <= 1, "The stop request has duplicate replies")
    if not replies:
        return {"kind": "eof-without-reply", "reply": None}
    reply = replies[0]
    if "error" in reply:
        error = reply["error"]
        require(isinstance(error, dict) and type(error.get("code")) is int and isinstance(error.get("message"), str),
                "Malformed stop RPC error")
        kind = ("cancelled" if error["code"] == -32800 or error["message"].casefold() == "request cancelled"
                else "rpc-error")
    else:
        require(isinstance(reply["result"], dict), "Malformed stop tool result")
        error, body = payload(reply["result"])
        refusal = refusal_of(error, body)
        if refusal is not None:
            require(data_of(body).get("success") is not True, "Stop refusal also claims success")
            kind = "cancelled" if refusal.casefold() == "request cancelled" else "tool-refusal"
        else:
            require(data_of(body).get("success") is True and state_event(body) in TERMINAL_STATES,
                    "Stop result does not report a terminal success")
            kind = "success"
    return {"kind": kind, "reply": reply}


def adapter_transcript(path: Path) -> list[dict]:
    try:
        complete, _, _ = path.read_bytes().rpartition(b"\n")
    except FileNotFoundError:
        return []
    return [json.loads(row) for row in complete.splitlines()]


def only_entry(rows: list[dict], kind: str, command: str | None = None) -> dict:
    selected = [row for row in rows if row.get("kind") == kind and
                (command is None or row.get("command") == command)]
    require(len(selected) == 1, f"Expected one controlled adapter record for {kind}/{command}")
    return selected[0]


def controlled_identity(row: dict, owned: Owned, parent: tuple[int, float] | None = None) -> tuple[int, float]:
    pid, ticks = row.get("processId"), row.get("processStartTimeUtcTicks")
    require(type(pid) is int and type(ticks) is int, "Controlled process transcript has no PID or birth")
    known = need(owned.current(pid), "Controlled process was not observed in the spawned peer tree")
    actual = (pid, known["birth"])
    birth_ms = (ticks - 621355968000000000) / 10_000
    require(abs(birth_ms - actual[1] * 1000) <= BIRTH_TOLERANCE_MS and owned.ancestry(actual),
            "Controlled process transcript does not match the live owned identity")
    require(same_path(known["image"], owned.debugger), "Controlled process image differs from the admitted fixture")
    if parent is not None:
        process = need(live(*actual), "Controlled child exited before admission")
        require(known["parent"] == parent and process.ppid() == parent[0],
                "Controlled child is not a direct descendant of this adapter")
    return actual


async def drain_stop_frames(
    peer: Peer, request_id: int, child: tuple[int, float], proof: dict[str, Any],
) -> None:
    while line := await peer.stdout.readline():
        require(line.endswith(b"\n"), "Partial stop reply on stdout")
        message = json.loads(line)
        require(isinstance(message, dict), "MCP stdout must carry a message object")
        peer.frames.append({"direction": "received", **message})
        if message.get("id") == request_id and "stopReplySample" not in proof:
            proof["stopReplySample"] = {"requestId": request_id, "frameIndex": len(peer.frames) - 1, "child": child,
                                        "childGone": live(*child) is None,
                                        "releaseObserved": "releaseFrameCount" in proof}


async def stop_overlap(inputs: Inputs, peer: Peer, owned: Owned, program: Path, cwd: Path, stages: dict) -> None:
    transcript = inputs.output / "controlled-dap.jsonl"
    release = inputs.root / "graceful-release"
    proof: dict = {}
    stages["stopOverlap"] = proof
    is_error, started = await peer.call("start_debug", {"program": str(program), "cwd": str(cwd), "pre_build": False})
    proof["start"] = started
    require(refusal_of(is_error, started) is None and data_of(started).get("success") is True,
            "The installed peer did not start a controlled owner")
    rows = adapter_transcript(transcript)
    require(only_entry(rows, "startup").get("simpleControlledTree") is True, "Unexpected controlled adapter profile")
    owned.sample()
    adapter = controlled_identity(only_entry(rows, "startup"), owned)
    child = controlled_identity(only_entry(rows, "descendant"), owned, adapter)
    require(child != adapter and child != owned.anchor and adapter != owned.anchor,
            "The owned process witnesses must be distinct")
    proof["adapter"], proof["child"] = adapter, child

    dotnet = Path(need(shutil.which("dotnet"), "No SDK for the private decoy")).resolve(strict=True)
    directory = inputs.root / "overlap-decoy"
    directory.mkdir()
    env = child_environment(inputs.root, dotnet, inputs.debugger, dotnet)
    env["NCD037_ATTACH_ORACLE_DIR"] = str(directory)
    decoy = await spawn(dotnet, [str(program)], cwd, env)
    decoy_id = None
    reader = None
    try:
        process = need(live_pid_any(decoy.pid), "The detached decoy is not live")
        decoy_id = identity(process)
        require(process.ppid() == os.getpid() and owned.names_program(process, process.cmdline())
                and live(*decoy_id) is not None and not owned.ancestry(decoy_id), "Decoy is not an independent fixture")
        proof["decoyIdentity"] = {"pid": decoy_id[0], "birth": decoy_id[1], "parent": os.getpid()}
        proof["decoyBefore"] = await sample_sibling(directory, 1, decoy_id)
        require(not release.exists(), "Disconnect is already released")
        ports.begin(stages, peer.next_id, [ports.owner("peer", owned.anchor), ports.owner("adapter", adapter),
                    ports.owner("fixture", child), ports.owner("external", decoy_id)], owned, live)
        stop_id = await peer.begin_tool("stop_debug", {})
        frame_start = len(peer.frames)
        reader = asyncio.create_task(drain_stop_frames(peer, stop_id, child, proof))
        deadline = time.monotonic() + 12
        while not any(row.get("kind") == "request" and row.get("command") == "disconnect"
                      for row in adapter_transcript(transcript)):
            require(live(*adapter) is not None, "Adapter exited before receiving the stop request")
            if time.monotonic() >= deadline:
                raise asyncio.TimeoutError("Adapter did not receive the stop request")
            await asyncio.sleep(.01)
        disconnect = only_entry(adapter_transcript(transcript), "request", "disconnect")
        args = json.loads(disconnect["arguments"])
        require(args.get("restart", False) is False and args.get("terminateDebuggee") is True,
                "Stop must ask the adapter to terminate its launched target")
        proof["disconnectSequence"] = disconnect["sequence"]
        await peer.send(method="notifications/cancelled", params={"requestId": stop_id})
        peer.stdin.close()
        await peer.stdin.wait_closed()
        proof["writerClosedBeforeRelease"] = True
        held = adapter_transcript(transcript)
        require(live(*owned.anchor) is not None and live(*adapter) is not None and live(*child) is not None
                and not any(row.get("kind") == "disconnect-response" for row in held),
                "A held process exited or replied before its release")
        release.touch(exist_ok=False)
        proof["releaseFrameCount"] = len(peer.frames)
        async def wait_for_exit():
            await reader
            return await peer.process.wait()

        require(await asyncio.wait_for(wait_for_exit(), EXIT_TIMEOUT) == 0,
                "Peer did not exit naturally with code zero after EOF")
        proof["stop"] = stop_overlap_reply(
            [row for row in peer.frames[frame_start:] if row["direction"] == "received"], stop_id
        )
        if proof["stop"]["kind"] == "success":
            sample = proof["stopReplySample"]
            require(sample["releaseObserved"] and sample["childGone"],
                    "The peer claimed stop succeeded before release or while the exact owned child was live")
        rows = adapter_transcript(transcript)
        require(only_entry(rows, "request", "disconnect") == disconnect and
                only_entry(rows, "disconnect-response").get("sequence") == disconnect["sequence"],
                "The fixture did not acknowledge the one held disconnect")
        require(not await owned.settled() and live(*adapter) is None and live(*child) is None,
                "The exact owned process tree survived EOF")
        proof["ownedTerminated"] = True
        proof["decoyAfter"] = await sample_sibling(directory, 2, decoy_id)
        ports.snapshot(stages["portCustody"], "afterStop", live)
    finally:
        if reader is not None:
            if not reader.done():
                reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        (directory / "finish").touch()
        try:
            proof["decoyExit"] = {"exitCode": await asyncio.wait_for(decoy.wait(), 10), "forced": False}
        except asyncio.TimeoutError:
            if decoy_id is not None and live(*decoy_id) is not None:
                try:
                    decoy.kill()
                except ProcessLookupError:
                    pass
            proof["decoyExit"] = {"exitCode": await asyncio.wait_for(decoy.wait(), 10), "forced": True}
    require(proof["decoyExit"] == {"exitCode": 0, "forced": False}, "The decoy did not exit by its own request")


def cleanup_process_scope(processes, peer, roots, baseline):
    children = {}
    for ident, row in processes.items():
        children.setdefault(tuple(row["parent"]), []).append(ident)
    scope = set(roots)
    queue = list(roots)
    for parent in queue:
        for child in children.get(parent, ()):
            if child not in scope:
                scope.add(child)
                queue.append(child)
    for root in roots:
        parent = tuple(processes[root]["parent"])
        for _ in range(Owned.MAX_DEPTH):
            if parent == peer:
                break
            require(parent in processes, "The cleanup owner has no recorded path to the MCP peer")
            if parent not in baseline:
                scope.add(parent)
            parent = tuple(processes[parent]["parent"])
        require(parent == peer, "The cleanup owner's parent chain did not reach the MCP peer")
    return scope


def require_owned_cleanup(reply, remaining, *, repeated=False):
    is_error, body = reply
    result = data_of(body)
    require(refusal_of(is_error, body) is None and result.get("action") == "cleanup" and
            result.get("complete") is True and type(result.get("remaining_owners")) is int and
            result["remaining_owners"] == 0 and result.get("errors") == [],
            f"Cleanup did not report a complete owner drain: {body}")
    require(not remaining, f"Cleanup reported complete with live owned descendants: {remaining}")
    count = result.get("terminated")
    require(type(count) is int and 0 <= count <= (0 if repeated else 1),
            f"Cleanup reported unexpected forced root terminations: {count}")


async def observe_cleanup(peer: Peer, owned: Owned, program: Path, cwd: Path, stages: dict[str, Any]) -> None:
    report = stages["cleanup"] = {"attempts": [], "processes": []}
    recorded = {}

    def sample():
        owned.sample()
        for row in owned.known.values():
            ident = (row["pid"], row["birth"])
            if ident not in recorded:
                record = {key: row[key] for key in ("pid", "birth", "parent", "role", "image")}
                recorded[ident] = record
                report["processes"].append(record)

    sample()
    baseline = set(recorded)
    report["beforeLaunch"] = sorted(baseline)
    target = await launch_and_observe(peer, owned, program, cwd, f"{secrets.token_hex(6)}-cleanup")
    stages["launches"].append(target)
    incarnation = (target["pid"], target["birth"])
    require(live(*incarnation) is not None and incarnation not in baseline, "Cleanup fixture was not the new live launch")
    report["target"] = {"pid": incarnation[0], "birth": incarnation[1]}
    sample()
    adapters = [ident for ident, row in recorded.items() if ident not in baseline and
                row["role"] == "adapter" and live(*ident) is not None]
    require(adapters, "No live adapter identity was established before cleanup")
    roots = (incarnation, *adapters)
    report["adapters"] = [{"pid": pid, "birth": birth} for pid, birth in adapters]
    ports.begin(stages, peer.next_id, [ports.owner("peer", owned.anchor), ports.owner("fixture", incarnation),
                *(ports.owner("adapter", adapter) for adapter in adapters)], owned, live)
    for repeated in (False, True):
        reply = await peer.call("cleanup_processes", {"force": True})
        sample()
        scope = cleanup_process_scope(recorded, owned.anchor, roots, baseline)
        descendants = [row for row in owned.remaining() if (row["pid"], row["birth"]) != owned.anchor]
        remaining = [row for row in descendants if (row["pid"], row["birth"]) in scope]
        report["attempts"].append({"isError": reply[0], "reply": reply[1], "remainingDescendants": descendants,
                                   "remainingCleanupScope": remaining})
        require_owned_cleanup(reply, remaining, repeated=repeated)
        state = await state_body(peer)
        report["attempts"][-1]["state"] = state
        require(state_event(state) == "idle" and data_of(state).get("debuggeePid") != incarnation[0],
                "Successful cleanup did not retire the original debug session")
        if not repeated:
            ports.snapshot(stages["portCustody"], "afterStop", live)


def owner_termination_kind(result: tuple[bool, dict], exited: bool, *, released: bool) -> str:
    require(exited, "Terminate did not prove exit of the exact owned target before peer EOF")
    is_error, body = result
    if refusal_of(*result) is None and data_of(body).get("state") in ("idle", "terminated"):
        return "terminal-reply"
    if released and not is_error and body.get("state") == "running" and body.get("error") == (
        "netcoredbg process died — pending request cancelled"
    ) and "data" not in body:
        return "released-stale-error-after-exit"
    raise ValueError(f"Unexpected terminate reply after the exact owned target exited: {body}")


async def observe_owner_tools(peer: Peer, owned: Owned, program: Path, cwd: Path, stages: dict[str, Any], *,
                              released: bool, oracle: Path) -> None:
    from .native_lifecycle_hygiene import observe_explicit_hygiene

    report: dict[str, Any] = stages.setdefault("ownerTools", {})

    async def read(tool, arguments):
        reply = await peer.call(tool, arguments)
        require(refusal_of(*reply) is None, f"{tool} refused the owned fixture: {reply[1]}")
        return data_of(reply[1])

    target = cwd / PROJECT_SOURCE
    sibling = cwd / "Sibling.cs"
    sibling.write_text("internal sealed class Sibling { }\n", encoding="utf-8")
    for path in (target, sibling):
        added = await read("add_breakpoint", {"file": str(path), "line": 1})
        require(added.get("line") == 1, "Expected a queued breakpoint on the fixture file")

    async def sources():
        points = await read("list_breakpoints", {})
        return [[item["line"] for file, entries in points.items() if isinstance(entries, list)
                 and same_path(file, path) for item in entries] for path in (target, sibling)]

    require(await sources() == [[1], [1]], "Both independent files must have a breakpoint before hygiene")
    scope = {"file": str(target), "clear_breakpoints": False, "clear_trace_log": False, "clear_exception_filters": False}
    disabled = await read("debug_hygiene_preflight", scope)
    report["hygieneDisabled"] = disabled
    require(disabled.get("status") == "FAIL" and await sources() == [[1], [1]],
            "Disabled cleanup must preserve the breakpoints and report the remaining target")
    cleaned = await read("debug_hygiene_preflight", {"file": str(target)})
    report["hygieneScoped"] = cleaned
    require(cleaned.get("status") == "PASS" and cleaned.get("cleared", {}).get("breakpoints") == 1 and
            await sources() == [[], [1]], "Scoped hygiene must remove one breakpoint without touching its sibling")
    reset = await read("debug_hygiene_preflight", {"file": str(sibling)})
    require(reset.get("status") == "PASS" and await sources() == [[], []], "The fixture did not clear its last instrumentation")
    owned.sample()
    require(not any(row["role"] in ("adapter", "fixture") for row in owned.known.values()),
            "The idle hygiene path unexpectedly spawned an adapter or a debuggee")

    oracle.mkdir()
    shutil.copyfile(target, oracle / PROJECT_SOURCE)
    first = await launch_and_observe(peer, owned, program, cwd, f"{secrets.token_hex(6)}-terminate",
                                     project=cwd, pre_build=True,
                                     fixture_environment={"NCD037_HYGIENE_ORACLE_DIR": str(oracle)})
    stages["launches"].append(first)
    status = await read("cleanup_processes", {"force": False})
    report["nonmutatingCleanup"] = status
    state = await state_body(peer)
    require(status.get("action") == "status" and status.get("terminated", 0) == 0 and
            state_event(state) == "running" and data_of(state).get("debuggeePid") == first["pid"] and
            live(first["pid"], first["birth"]) is not None, "Read-only cleanup affected the owned fixture")
    await observe_explicit_hygiene(peer, program, cwd, first, report.setdefault("hygieneExplicit", {}), oracle=oracle)
    result = await peer.call("terminate_debug", {})
    report["terminateReply"] = result[1]
    exited = await owned.gone(first["label"])
    report["targetExitedBeforeEof"] = exited
    if exited:
        report["terminatedIdentity"] = {key: first[key] for key in ("pid", "birth")}
    report["terminationDisposition"] = owner_termination_kind(result, exited, released=released)


def mux_reply(
    frames: list[dict], request_id: int, tool: str, arguments: dict, session: str,
) -> tuple[bool, dict]:
    sent = [(index, frame) for index, frame in enumerate(frames) if frame.get("direction") == "sent" and
            type(frame.get("id")) is int and frame["id"] == request_id and "method" in frame]
    replies = [(index, frame) for index, frame in enumerate(frames) if frame.get("direction") == "received" and
               type(frame.get("id")) is int and frame["id"] == request_id and "method" not in frame]
    require(len(sent) == len(replies) == 1 and sent[0][0] < replies[0][0],
            f"{tool} request {request_id} has no unique ordered MCP exchange")
    request = sent[0][1]
    expected = {"name": tool, "arguments": arguments, "_meta": {"muxSessionId": session}}
    require(request.get("jsonrpc") == "2.0" and request.get("method") == "tools/call" and
            json.dumps(request.get("params"), sort_keys=True) == json.dumps(expected, sort_keys=True),
            f"{tool} request {request_id} does not carry the expected mux identity and operands")
    reply = replies[0][1]
    require(reply.get("jsonrpc") == "2.0" and "error" not in reply and
            isinstance(reply.get("result"), dict),
            f"{tool} request {request_id} did not return a tool result: {reply}")
    return tool_payload(tool, reply["result"], launch_generation=requested_generation(tool, arguments))


def require_mux_refusal(tool: str, body: dict, owner: str) -> str:
    error = body.get("error")
    require(body.get("success") is not True and body.get("data") is None and isinstance(error, str) and (
        error == "Debug session is owned by another agent." or
        error.startswith(f"Debug session is owned by another agent (session {owner}). ") or
        (tool == "attach_debug" and
         error == "A debug session is already active; stop it before starting another.")
    ), f"{tool} did not return a session refusal: {body}")
    return error


def mux_mutations(pid: int) -> tuple[tuple[str, dict], ...]:
    return (("attach_debug", {"process_id": pid}), ("terminate_debug", {}),
            ("cleanup_processes", {"force": True}))


def mux_process(incarnation: tuple[int, float]) -> dict | None:
    process = live(*incarnation)
    if process is None:
        return None
    pid, birth = identity(process)
    return {"pid": pid, "birth": birth}


async def observe_mux(
    peer: Peer, owned: Owned, program: Path, cwd: Path, stages: dict[str, Any],
) -> None:
    owner, other = MUX_OWNER, MUX_OTHER
    report = stages["mux"] = {"launch": {}, "attempts": [], "ownerState": {}, "ownerStop": {}}

    async def exchange(record, session, tool, arguments):
        request_id = await peer.begin_tool(tool, arguments, mux_session=session)
        record["requestId"] = request_id
        await peer.await_response(request_id)
        is_error, body = mux_reply(peer.frames, request_id, tool, arguments, session)
        record.update(isError=is_error, body=body)
        return is_error, body

    generation = f"{secrets.token_hex(6)}-mux"
    arguments = launch_request(program, cwd, generation)
    report["launch"]["arguments"] = arguments
    reply = await exchange(report["launch"], owner, "start_debug", arguments)
    require(refusal_of(*reply) is None, f"Mux owner launch was refused: {reply[1]}")
    owned.sample()
    facts, text = await await_facts(peer, generation)
    owned.sample()
    first = await finish_launch(
        peer, owned, program, cwd, generation, {"facts": facts, "text": text}, reply[1],
    )
    stages["launches"].append(first)
    report["launch"]["lifetime"] = first
    incarnation = owned.generations[generation]
    target = {"pid": incarnation[0], "birth": incarnation[1]}

    def sample_live(record, key, when):
        record[key] = observed = mux_process(incarnation)
        require(observed == target, f"The original owned fixture was not live {when}")

    for tool, arguments in mux_mutations(target["pid"]):
        attempt = {"tool": tool}
        report["attempts"].append(attempt)
        sample_live(attempt, "before", f"before B's {tool}")
        try:
            _, body = await exchange(attempt, other, tool, arguments)
        finally:
            attempt["after"] = mux_process(incarnation)
        require(attempt["after"] == target,
                f"The original owned fixture did not survive B's {tool}")
        attempt["refusal"] = require_mux_refusal(tool, body, owner)

    is_error, state = await exchange(report["ownerState"], owner, "get_debug_state", {})
    pid = data_of(state).get("debuggeePid")
    require(refusal_of(is_error, state) is None and state_event(state) == "running" and
            type(pid) is int and pid == target["pid"], f"A did not see its original fixture running: {state}")
    stopped = report["ownerStop"]
    sample_live(stopped, "before", "before A's stop_debug")
    stop_reply = await exchange(stopped, owner, "stop_debug", {})
    require(refusal_of(*stop_reply) is None and data_of(stop_reply[1]).get("success") is True,
            f"A's stop_debug did not report success: {stop_reply[1]}")
    stopped["targetExitedBeforeEof"] = await owned.gone(generation)
    require(stopped["targetExitedBeforeEof"], "The original owned fixture survived A's stop_debug")
    stopped["exitedIdentity"] = target


async def observe_restarts(peer: Peer, owned: Owned, initial: dict[str, Any], project: Path,
                           stages: dict[str, Any], *, stop_at_entry: bool = False, remove_inherited: bool = False) -> dict[str, Any]:
    require(same_path(initial["program"], build_output(project)),
            "The restartable launch did not use the staged build output")
    project_file = project / PROJECT_FILE
    kept = await restart_and_observe(peer, owned, initial, project_file, rebuild=False,
                                     label=f"{initial['label']}-kept", stages=stages, stop_at_entry=stop_at_entry,
                                     remove_inherited=remove_inherited)
    stages["restarts"].append(kept)
    # Rebuilding unchanged bytes cannot prove that the saved project was rebuilt.
    mark_project_revision(project, PROJECT_VERSION)
    rebuilt = await restart_and_observe(peer, owned, kept, project_file, rebuild=True,
                                        label=f"{initial['label']}-built", stages=stages, stop_at_entry=stop_at_entry,
                                        remove_inherited=remove_inherited)
    stages["restarts"].append(rebuilt)
    return rebuilt


async def journey(
    inputs: Inputs,
    peer: Peer,
    owned: Owned,
    profile: Path,
    program: Path,
    cwd: Path,
    stages: dict[str, Any],
    shim: alternate_shim.Fixture | None = None,
    image_trace=None,
) -> dict[str, Any]:
    initialized = await peer.initialize()
    if inputs.journey == "stop-overlap":
        await stop_overlap(inputs, peer, owned, program, cwd, stages)
        return {"peer": inputs.peer, "platform": inputs.platform, "journey": inputs.journey,
                "protocol": initialized.get("protocolVersion"), "stopOverlap": stages["stopOverlap"], "stops": []}
    tools = await peer.catalog()
    if inputs.journey == LAUNCH_OPTIONS:
        from . import native_lifecycle_launch_options as launch_options

        required = {"start_debug", "get_build_diagnostics", "get_debug_state", "get_output",
                    "verify_debug_freshness", "debuggee_activity", "stop_debug"}
        require(required <= set(tools), f"The installed peer lacks launch options: {sorted(required - set(tools))}")
        await launch_options.observe(peer, owned, profile, program, cwd, stages,
                                     allow_coarse_minimum=inputs.peer == "python" and inputs.platform == "windows-x64")
        return {"peer": inputs.peer, "platform": inputs.platform, "journey": inputs.journey,
                "protocol": initialized.get("protocolVersion"), "launchOptions": stages["launchOptions"],
                "stops": stages["stops"]}
    if shim is not None:
        require({"start_debug", "get_debug_state", "stop_debug"} <= set(tools),
                "The installed peer lacks alternate shim lifecycle tools")
        selection = await alternate_shim.observe(
            shim, peer, owned, program, cwd, secrets.token_hex(6), stages,
            runtime_modules=lambda pid: windows_shim_modules(pid, "coreclr.dll"),
        )
        return {"peer": inputs.peer, "platform": inputs.platform, "journey": inputs.journey,
                "protocol": initialized.get("protocolVersion"), "shimSelection": selection,
                "launches": stages["launches"], "stops": stages["stops"]}
    if inputs.journey == "startup-failure":
        require({"start_debug", "get_debug_state"} <= set(tools), "The installed peer lacks startup failure tools")
        await startup_failure.observe(inputs, peer, owned, program, cwd, stages)
        return {"peer": inputs.peer, "platform": inputs.platform, "journey": inputs.journey,
                "protocol": initialized.get("protocolVersion"), startup_failure.STAGE: stages[startup_failure.STAGE], "stops": []}
    if inputs.journey == "cleanup":
        require("cleanup_processes" in tools, "The installed peer lacks forced cleanup")
        await observe_cleanup(peer, owned, program, cwd, stages)
        return {"peer": inputs.peer, "platform": inputs.platform, "journey": inputs.journey,
                "protocol": initialized.get("protocolVersion"), "cleanup": stages["cleanup"],
                "launches": stages["launches"], "stops": []}
    if inputs.journey == "mux":
        required = {"start_debug", "get_output", "get_debug_state", "attach_debug", "terminate_debug",
                    "cleanup_processes", "stop_debug"}
        missing = required.difference(tools)
        require(not missing, f"The installed peer lacks mux journey tools: {sorted(missing)}")
        await observe_mux(peer, owned, program, cwd, stages)
        return {"peer": inputs.peer, "platform": inputs.platform, "journey": inputs.journey,
                "protocol": initialized.get("protocolVersion"), "mux": stages["mux"],
                "launches": stages["launches"], "stops": []}
    if inputs.journey == "owner-tools":
        await observe_owner_tools(peer, owned, program, cwd, stages, released=inputs.peer == "python",
                                  oracle=inputs.root / "hygiene-oracle")
        return {"peer": inputs.peer, "platform": inputs.platform, "journey": inputs.journey,
                "protocol": initialized.get("protocolVersion"), "ownerTools": stages["ownerTools"], "stops": []}
    if inputs.journey in ("attach", ATTACH_METRIC, ATTACH_CASE_MEMORY):
        measure_memory = inputs.journey == ATTACH_METRIC
        required = {"attach_debug", "stop_debug"}
        if measure_memory:
            require(inputs.platform == "linux-x64", "The attached memory witness runs only on Linux x64")
            required.add("run_runtime_smoke")
        if inputs.journey == ATTACH_CASE_MEMORY:
            required.update(("run_runtime_smoke", "runtime_smoke_validate_plan"))
        require(required <= set(tools), f"The installed peer lacks {sorted(required - set(tools))}")
        await attach_sibling(inputs, peer, owned, program, cwd, stages, measure_memory=measure_memory)
        require(stages["attach"]["route"] == "attached",
                f"The installed peer did not attach to the independently owned console: {stages['attach']['attachReply']}")
        require(stages["attach"]["targetExit"] == {"code": 0, "forcedByObserver": False},
                "The independent target did not clean up naturally")
        return {"peer": inputs.peer, "platform": inputs.platform, "journey": inputs.journey,
                "protocol": initialized.get("protocolVersion"), "attach": stages["attach"], "stops": [],
                "provenance": {"entrySha256": sha256(inputs.entry), "programSha256": sha256(program),
                               "debugger": str(inputs.debugger), "debuggerSha256": sha256(inputs.debugger),
                               "peerPid": owned.anchor[0], "sha": inputs.sha}}
    if inputs.journey == "restart":
        required = ("start_debug", "restart_debug", "get_build_diagnostics", "get_debug_state", "get_output_tail", "stop_debug")
    elif inputs.journey == "full":
        required = REQUIRED_TOOLS
    else:
        required = tuple(name for name in REQUIRED_TOOLS if name not in ("restart_debug", "get_build_diagnostics"))
    missing = [name for name in required if name not in tools]
    require(not missing, f"The installed peer does not advertise {missing}")
    owned.sample()

    nonce = secrets.token_hex(6)
    if inputs.journey == "full":
        cold = stages["cold"] = {"state": await state_body(peer)}
        owned.sample()
        cold["processes"] = list(owned.known.values())
        observations.require_not_live(cold["state"])
        require(not any(row["role"] in ("adapter", "fixture") for row in owned.known.values()),
                "The cold peer already had an observed adapter or fixture")
        target_cwd = cwd / "launch cwd"
        target_cwd.mkdir()
        stages["refusals"].append(
            await refusal_case(peer, owned, program, target_cwd, MISSING_PROFILE, "unknown-profile")
        )
        stages["refusals"].append(await corrupt_profile_case(peer, owned, profile, program, target_cwd))
        initial = await observe_launch_boundary(inputs, peer, owned, program, target_cwd, nonce, stages,
                                                project=cwd, image_trace=image_trace)
        final = await observe_restarts(peer, owned, initial, cwd, stages, stop_at_entry=True, remove_inherited=True)
        owned.sample()
        adapters = [row for row in owned.known.values() if row["role"] == "adapter" and
                    live(row["pid"], row["birth"]) is not None]
        stages["terminalStop"] = terminal = {"target": final["osProcess"], "adaptersBefore": adapters}
        require(live(final["pid"], final["birth"]) is not None and bool(adapters),
                "The final owned fixture and stock adapter were not both live before terminal stop")
        ports.begin(stages, peer.next_id, [ports.owner("peer", owned.anchor), ports.owner("fixture", final),
                    *(ports.owner("adapter", adapter) for adapter in adapters)], owned, live)
        stages["stops"].append(await stop_and_confirm(peer, owned, final["label"]))
        stages["stopped"] = await observe_stopped(peer)
        owned.sample()
        terminal["remainingBeforeEof"] = remaining = owned.remaining()
        require(not any(row["role"] in ("adapter", "fixture") for row in remaining),
                "A stock adapter or fixture survived the terminal stop")
        ports.snapshot(stages["portCustody"], "afterStop", live)
        await failed_startup(peer, owned, program, target_cwd, cwd, nonce, stages)
        selection = stages["shimSelection"]
        selection["stockAfterStops"] = stock_shim_baseline(inputs)
        require(selection["stockAfterStops"] == selection["stock"],
                "The console journey changed the stock debugger or adjacent shim")
    elif inputs.journey == "restart":
        initial = await launch_and_observe(peer, owned, program, cwd, f"{nonce}-g2", project=cwd)
        stages["launches"].append(initial)
        final = await observe_restarts(peer, owned, initial, cwd, stages)
        stages["stops"].append(await stop_and_confirm(peer, owned, final["label"]))
    else:
        first = await observe_launch_boundary(inputs, peer, owned, program, cwd, nonce, stages)
        stages["stops"].append(await stop_and_confirm(peer, owned, first["label"]))
        stages["stopped"] = await observe_stopped(peer)

    return {
        "peer": inputs.peer,
        "platform": inputs.platform,
        "protocol": initialized.get("protocolVersion"),
        "server": initialized.get("serverInfo"),
        "tools": tools,
        **stages,
        "journey": inputs.journey,
        "provenance": {
            "entry": str(inputs.entry),
            "entrySha256": sha256(inputs.entry),
            "program": str(program),
            "programSha256": sha256(program),
            "debugger": str(inputs.debugger),
            "debuggerSha256": sha256(inputs.debugger),
            "peerPid": owned.anchor[0],
            "sha": inputs.sha,
        },
    }


async def observe_launch_boundary(inputs: Inputs, peer: Peer, owned: Owned, program: Path, cwd: Path,
                                  nonce: str, stages: dict[str, Any], *, project: Path | None = None,
                                  image_trace=None) -> dict[str, Any]:
    stock = stock_shim_baseline(inputs) if inputs.journey == "full" else None
    stages["inspection"] = await inspect_before_start(peer, program, inputs)
    stages["artifactBeforeLaunch"] = artifact(program)
    generation = f"{nonce}-g1"
    start_id = peer.next_id
    # A console launch exercises `true` without opening an extra GUI or starting another peer.
    stealth_mode = True if inputs.journey == "full" and inputs.platform != "windows-x64" else None
    removal = None
    if inputs.journey == "full":
        process = need(live(*owned.anchor), "The installed peer exited before its environment sample")
        present = process.environ().get(INHERITED_ENV_NAME) == INHERITED_ENV_VALUE
        stages["peerEnvironmentBeforeLaunch"] = {"peer": owned.anchor, "name": INHERITED_ENV_NAME,
                                                  "expectedValuePresent": present, "requestId": start_id}
        require(present and live(*owned.anchor) is not None, "The exact peer did not have the fixed inherited value")
        removal = INHERITED_ENV_REMOVAL
    body = await start_session(peer, program, cwd, generation, project=project, stop_at_entry=True,
                               stealth_mode=stealth_mode, fixture_environment=removal)
    at_entry = stages["entry"] = await entry_stop(peer, owned, program)
    stages["resume"] = await resume_to_running(peer, program, at_entry)
    collected = await collect_lifetime(peer, owned, program, generation, at_entry)
    first = await finish_launch(peer, owned, program, cwd, generation, collected, body, fixture_environment=removal)
    stages["launches"].append(first)
    if stock is not None:
        stages["shimSelection"] = {"startRequestId": start_id,
                                   **observe_stock_shim(inputs, owned, first, stock, image_trace)}
    stages["observations"] = await observe_launched(peer, first, project if project is not None else cwd)
    return first


async def observe(inputs: Inputs) -> dict[str, Any]:
    project = inputs.root / "project"
    project.mkdir()
    profile = write_profile(project)
    program, project_file = stage_project(inputs.program, project, FIXTURE_DIRECTORY)
    if inputs.journey == LAUNCH_OPTIONS:
        program = project / "bin" / "Release" / BUILD_TARGET / program.name
    require(project_file.is_file(), f"The staged project file is missing: {project_file}")
    dotnet = shutil.which("dotnet")
    env = child_environment(
        inputs.root, inputs.entry, inputs.debugger, Path(dotnet) if dotnet else None
    )
    if inputs.attach_temp is not None:
        env.update(dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(inputs.attach_temp)))
    if (inputs.peer == "native" and inputs.platform == "windows-x64"
            and inputs.journey in ("owner-tools", ATTACH_CASE_MEMORY)):
        env["LOG_LEVEL"] = "DEBUG"
    shim = None
    if inputs.shim_inputs is not None:
        stock, alternate = inputs.shim_inputs
        shim = alternate_shim.prepare(inputs, env, stock_archive=stock, alternate_package=alternate,
                                      trusted_adapter_sha256=sha256(inputs.debugger))
    image_trace = None
    if inputs.journey == "full":
        env[INHERITED_ENV_NAME] = INHERITED_ENV_VALUE
        if inputs.platform.startswith("macos-"):
            from .native_install_target_trace import AdapterImageTrace

            image_trace = AdapterImageTrace(inputs.root)
            env.update(image_trace.environment())
    if inputs.journey == "stop-overlap":
        env.update(CONTROLLED_DAP_OPTIONS="--spawn-descendant;--block-graceful-shutdown;--lifecycle-mode=all-stop",
                   CONTROLLED_DAP_TRANSCRIPT=str(inputs.output / "controlled-dap.jsonl"),
                   CONTROLLED_DAP_GRACEFUL_RELEASE=str(inputs.root / "graceful-release"))
    elif inputs.journey == "startup-failure":
        startup_failure.prepare(inputs, env)
    frames: list[dict[str, Any]] = []
    peer_arguments = inputs.arguments + ["--project", str(project)]
    diagnostic_log = inputs.output / "peer.stderr"
    with diagnostic_log.open("xb") as stderr:
        process = await spawn(inputs.entry, peer_arguments, project, env, stderr=stderr)
    owned = Owned.anchor_at(process.pid, inputs.entry,
                            shim.debugger if shim is not None else inputs.debugger, program)
    mux = inputs.journey == "mux" or (inputs.journey == "attach" and inputs.peer == "native" and
                                     inputs.platform in ("linux-x64", "linux-arm64"))
    peer = Peer(process, frames, mux_session=MUX_OWNER if mux else None)
    outcome: dict[str, Any] | None = None
    failure: BaseException | None = None
    spoken: dict[str, Any] | None = None
    diagnostics = ""
    remaining: list[dict[str, Any]] | None = None
    teardown_errors = []

    def record_teardown(step, error):
        nonlocal failure
        teardown_errors.append(f"{step}: {type(error).__name__}: {error}")
        if failure is None:
            failure = error
    # Every stage is recorded the moment it is proven, so an observation that fails later
    # still carries the starts that already passed instead of only the failure text.
    stages: dict[str, Any] = {
        "launches": [],
        "restarts": [],
        "refusals": [],
        "stops": [],
        "inspection": None,
        "entry": None,
        "resume": None,
        "observations": None,
        "stopped": None,
    }
    try:
        outcome = await asyncio.wait_for(
            journey(inputs, peer, owned, profile, program, project, stages, shim, image_trace), JOURNEY_TIMEOUT
        )
    except BaseException as caught:  # noqa: BLE001 - recorded, then re-raised below
        failure = caught
    finally:
        # One shutdown path: ask the peer to close, let it clean up, then read what it left.
        try:
            spoken = await quiet(peer)
        except (Exception, asyncio.CancelledError) as error:
            record_teardown("peer EOF", error)
        try:
            diagnostics = read_diagnostics(diagnostic_log)
        except (Exception, asyncio.CancelledError) as error:
            record_teardown("peer stderr", error)
        try:
            remaining = await owned.settled()
        except (Exception, asyncio.CancelledError) as error:
            record_teardown("owned process census", error)
        custody = stages.get("portCustody")
        if custody is not None and spoken is not None and spoken["stdout_eof"] and spoken["exit_code"] is not None:
            try:
                ports.snapshot(custody, "afterEof", live)
                custody["residual"] = ports.residual(custody, psutil.net_connections)
            except Exception as error:
                record_teardown("port census", error)
        if failure is None:
            try:
                assert spoken is not None and remaining is not None
                require(not spoken["escalated"] and spoken["exit_code"] == 0 and spoken["stdout_eof"],
                        f"Unclean peer EOF: {spoken['exit_code']} {diagnostics}")
                require(not spoken["residual_stdout"].strip() and
                        (inputs.journey != "mux" or not spoken["residual_stdout"]),
                        "Unexpected stdout after the last reply")
                require(not remaining, f"Owned processes outlived the peer: {remaining}")
                if shim is not None:
                    alternate_shim.require_teardown(shim, stages["shimSelection"], spoken, remaining)
                elif inputs.journey == "startup-failure":
                    startup_failure.require_teardown(stages[startup_failure.STAGE], spoken, remaining)
                if inputs.journey in ports.SCOPES:
                    ports.verify_record(custody, inputs.journey, stages, owned.known[owned.anchor],
                                        owned.known.values(), spoken, remaining, frames)
            except Exception as error:
                record_teardown("verify teardown", error)
        write_evidence(inputs.output, "frames.json", frames)
        write_evidence(
            inputs.output,
            "cleanup.json",
            {
                "eof": spoken,
                "remaining": remaining,
                "peerIdentity": owned.known[owned.anchor],
                "observedProcesses": list(owned.known.values()),
                "diagnostics": diagnostics,
                "stages": stages,
                "teardownErrors": teardown_errors,
                "failure": None if failure is None else f"{type(failure).__name__}: {failure}",
            },
        )
    if failure is not None:
        # The verified stages travel with the failure instead of being dropped with it.
        write_evidence(
            inputs.output,
            "observation.json",
            {
                "peer": inputs.peer,
                "platform": inputs.platform,
                "complete": False,
                "stages": stages,
                "failure": f"{type(failure).__name__}: {failure}",
            },
        )
        raise failure
    assert outcome is not None
    outcome["eof"] = {"exit_code": 0, "remaining": 0}
    if custody is not None:
        outcome["portCustody"] = custody
    write_evidence(inputs.output, "observation.json", outcome)
    return outcome


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--peer", required=True, choices=("native", "python"))
    supported = (*PLATFORMS, *ADDITIONAL) if os.environ.get("GITHUB_JOB") == "candidate-debugger" else PLATFORMS
    parser.add_argument("--platform", required=True, choices=sorted(supported))
    parser.add_argument("--entry", required=True, type=Path)
    parser.add_argument("--debugger", required=True, type=Path)
    parser.add_argument("--program", required=True, type=Path)
    parser.add_argument("--journey", choices=JOURNEYS, default="full")
    parser.add_argument("--sha", required=True)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--shim-inputs", nargs=2, type=Path, metavar=("STOCK_ZIP", "ALTERNATE_NUPKG"))
    parser.add_argument("--attach-temp", type=Path)
    parser.add_argument("peer_arguments", nargs="*", default=[])
    arguments = parser.parse_args(argv)
    inputs = prepare(arguments)
    outcome = asyncio.run(observe(inputs))
    if inputs.journey in ("attach", ATTACH_METRIC, ATTACH_CASE_MEMORY):
        print("NCD037_ATTACH_OBSERVED", outcome["peer"], outcome["attach"]["route"], flush=True)
    else:
        print("NCD037_LIFECYCLE_OBSERVED", json.dumps(outcome["stops"]), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
