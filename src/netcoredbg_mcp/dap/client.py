"""DAP Client - communicates with netcoredbg process."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..posix_process_owner import PosixCleanupResult, PosixOwnedProcess
from ..windows_process_owner import (
    DrainStatus,
    OwnedProcessRef,
    OwnerDrainReceipt,
    WindowsOwnedProcess,
)
from .protocol import (
    Commands,
    DAPEvent,
    DAPRequest,
    DAPResponse,
    parse_message,
)

logger = logging.getLogger(__name__)

# Limits for security
MAX_CONTENT_LENGTH = 10_000_000  # 10MB max DAP message size
REDACTED_ENV_VALUE = "<redacted>"
TERMINAL_STDERR_LIMIT = 16 * 1024
TERMINAL_PREVIEW_LIMIT = 2 * 1024
NATURAL_EXIT_TIMEOUT = 0.25
STREAM_DRAIN_TIMEOUT = 0.25
TERMINATE_TIMEOUT = 5.0
KILL_TIMEOUT = 2.0
TERMINAL_EVENT_NAME_LIMIT = 256
TERMINAL_EVENT_SEQ_MAX = 2_147_483_647
TERMINAL_CONTAINER_ITEM_LIMIT = 64
TERMINAL_CONTAINER_DEPTH_LIMIT = 8

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:[A-Za-z0-9]+[_-])*(?:authorization|access[_-]?token|token|password|secret|api[_-]?key)"
)

# Authorization headers are multi-word and diagnostics often quote values with
# spaces. Consume their entire value before retained terminal text can expose a
# credential fragment to logs, transport-terminal records, or resource views.
_AUTHORIZATION_VALUE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(authorization)(\s*[:=]\s*)"
    r'(?:(?:"(?:\\.|[^"\\])*")|(?:\'(?:\\.|[^\'\\])*\')|[^\r\n,;]+)'
)
_CREDENTIAL_VALUE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"((?:[A-Za-z0-9]+[_-])*(?:authorization|access[_-]?token|token|password|secret|api[_-]?key))"
    r"(\s*[:=]\s*)"
    r'(?:(?:"(?:\\.|[^"\\])*")|(?:\'(?:\\.|[^\'\\])*\')|[^\s,;]+)'
)
_JSON_CREDENTIAL_VALUE_RE = re.compile(
    r'(?i)("(?:[A-Za-z0-9]+[_-])*(?:authorization|access[_-]?token|token|password|secret|api[_-]?key)"'
    r'\s*:\s*")[^"]*(")'
)
_ESCAPED_JSON_CREDENTIAL_VALUE_RE = re.compile(
    r'(?i)((?:\\+)"(?:[A-Za-z0-9]+[_-])*(?:authorization|access[_-]?token|token|password|secret|api[_-]?key)'
    r'(?:\\+)"\s*:\s*(?:\\+)")([^"\\]*)((?:\\+)")'
)
_BEARER_VALUE_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_POSIX_PATH_RE = re.compile(r"(?<![\w:/])/(?!/)[^\s\"']+")
_WINDOWS_PATH_RE = re.compile(r"(?i)(?:[A-Z]:[\\/]|\\\\)[^\s\"'<>|]+")


def format_request_arguments_for_log(
    command: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Return request arguments safe for debug logging."""

    if command != Commands.LAUNCH or "env" not in arguments:
        return dict(arguments)

    redacted = dict(arguments)
    env = arguments["env"]
    if isinstance(env, dict):
        redacted["env"] = f"<{len(env)} environment variables>"
    else:
        redacted["env"] = REDACTED_ENV_VALUE
    return redacted


def build_launch_environment(
    overrides: dict[str, str | None] | None = None,
) -> dict[str, str]:
    """Build Samsung's string-only launch map without changing inherited state."""

    if os.name == "nt":
        launch_env = build_windows_launch_environment(os.environ, overrides)
    else:
        launch_env = dict(os.environ)
        if overrides:
            launch_env.update(overrides)
    return {name: value for name, value in launch_env.items() if value is not None}


def build_windows_launch_environment(
    process_env: Mapping[str, str],
    overrides: Mapping[str, str | None] | None = None,
) -> dict[str, str | None]:
    """Build a Windows launch environment with case-insensitive override semantics."""

    launch_env: dict[str, str | None] = {name.upper(): value for name, value in process_env.items()}
    explicit_keys: set[str] = set()
    if overrides:
        normalized_overrides = {name.upper(): value for name, value in overrides.items()}
        explicit_keys = set(normalized_overrides)
        launch_env.update(normalized_overrides)

    sync_windows_environment_aliases(launch_env, explicit_keys)
    return launch_env


def sync_windows_environment_aliases(
    env: dict[str, str | None],
    explicit_keys: set[str],
) -> None:
    """Populate Windows aliases without overriding explicit caller values."""

    sync_windows_environment_alias_group(env, ("WINDIR", "SYSTEMROOT"), explicit_keys)


def sync_windows_environment_alias_group(
    env: dict[str, str | None],
    names: tuple[str, ...],
    explicit_keys: set[str],
) -> None:
    explicit_value = first_env_value(
        env,
        *(name for name in names if name in explicit_keys),
    )
    value = explicit_value
    if value is None:
        value = first_env_value(env, *names)
    if value is None:
        return

    for name in names:
        if name not in explicit_keys:
            env[name] = value


def first_env_value(env: Mapping[str, str | None], *names: str) -> str | None:
    for name in names:
        if name in env and env[name] is not None:
            value = env[name]
            return value
    return None


class DapTerminalTrigger(str, Enum):
    """The first observed fact that made one adapter run terminal."""

    DAP_TERMINATED = "dap_terminated"
    STDOUT_EOF = "stdout_eof"
    READER_FAILURE = "reader_failure"
    PROCESS_EXIT = "process_exit"
    EXPLICIT_STOP = "explicit_stop"


class DapCleanupOutcome(str, Enum):
    """How the elected finalizer completed adapter cleanup."""

    NATURAL_EXIT = "natural_exit"
    TERMINATED = "terminated"
    KILLED = "killed"
    EXIT_UNOBSERVED = "exit_unobserved"


class _RunPhase(str, Enum):
    """Private lifecycle state for one adapter subprocess generation."""

    ACTIVE = "active"
    FINALIZING = "finalizing"
    FINALIZED = "finalized"


@dataclass(frozen=True, slots=True)
class DapTransportTerminal:
    """Immutable, bounded facts from one completed adapter transport run.

    The record separates DAP protocol facts from adapter-process and stream
    observations. Missing return codes or incomplete drains remain explicit
    unknowns; they are never converted into a guessed crash or debuggee exit.
    """

    generation: object
    first_trigger: DapTerminalTrigger
    adapter_pid: int
    process_exited: bool
    returncode: int | None
    protocol_terminated: bool
    debuggee_exit_code: int | None
    stdout_eof: bool
    last_dap_event: tuple[int | None, str] | None
    last_dap_event_body_preview: str | None
    stderr_tail: bytes
    stderr_truncated: bool
    stderr_drained: bool
    reader_error: str | None
    cleanup_outcome: DapCleanupOutcome


TransportTerminalHandler = Callable[[DapTransportTerminal], None]


@dataclass(slots=True)
class _DapRun:
    """Mutable facts and task ownership for exactly one adapter generation.

    All observers capture this object instead of reading client-global process
    state. That fence prevents a late task from an older run from settling
    requests, cleaning up, or publishing terminal facts for a newer adapter.
    """

    generation: object
    process: asyncio.subprocess.Process | WindowsOwnedProcess | PosixOwnedProcess
    pending: dict[int, asyncio.Future[DAPResponse]]
    response_observers: dict[int, tuple[str, Callable[[DAPResponse], None]]] = field(
        default_factory=dict
    )
    phase: _RunPhase = _RunPhase.ACTIVE
    first_trigger: DapTerminalTrigger | None = None
    protocol_terminated: bool = False
    debuggee_exit_code: int | None = None
    stdout_eof: bool = False
    last_dap_event: tuple[int | None, str] | None = None
    last_dap_event_body_preview: str | None = None
    reader_error: str | None = None
    stderr_tail: bytearray = field(default_factory=bytearray)
    stderr_truncated: bool = False
    stderr_drained: bool = False
    process_exited: bool = False
    returncode: int | None = None
    cleanup_outcome: DapCleanupOutcome = DapCleanupOutcome.EXIT_UNOBSERVED
    owner: WindowsOwnedProcess | None = None
    owner_drain_receipt: OwnerDrainReceipt | None = None
    posix_owner: PosixOwnedProcess | None = None
    posix_cleanup_result: PosixCleanupResult | None = None
    stdout_task: asyncio.Task[None] | None = None
    stderr_task: asyncio.Task[None] | None = None
    process_task: asyncio.Task[None] | None = None
    finalizer_task: asyncio.Task[DapTransportTerminal] | None = None
    terminal: DapTransportTerminal | None = None
    attach_safe: bool = False
    attach_preparation: asyncio.Task[None] | None = None
    attach_dispatched: bool = False
    detach_request_seq: int | None = None
    attach_restoring: bool = False
    attach_policy_uncertain: bool = False
    attach_restoration_done: asyncio.Event | None = None
    pre_attach_restored_after_terminal: bool = False


def _sanitize_terminal_text(value: object) -> str:
    """Normalize terminal diagnostics after redacting secrets, paths, and controls."""

    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
    text = _ESCAPED_JSON_CREDENTIAL_VALUE_RE.sub(
        lambda match: f"{match.group(1)}<redacted>{match.group(3)}", text
    )
    text = _JSON_CREDENTIAL_VALUE_RE.sub(
        lambda match: f"{match.group(1)}<redacted>{match.group(2)}", text
    )
    text = _AUTHORIZATION_VALUE_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}<redacted>", text
    )
    text = _CREDENTIAL_VALUE_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}<redacted>", text
    )
    text = _BEARER_VALUE_RE.sub("Bearer <redacted>", text)
    text = _WINDOWS_PATH_RE.sub("<path>", text)
    text = _POSIX_PATH_RE.sub("<path>", text)

    normalized: list[str] = []
    named_controls = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
    for character in text:
        category = unicodedata.category(character)
        if character in named_controls:
            normalized.append(named_controls[character])
        elif category.startswith("C"):
            normalized.append(f"\\u{ord(character):04x}")
        else:
            normalized.append(character)
    return "".join(normalized)


def _truncate_terminal_text(
    text: str,
    limit: int,
    *,
    keep_tail: bool,
) -> tuple[str, bool]:
    """Apply a terminal field's public bound and record whether it truncated text."""

    if len(text) <= limit:
        return text, False
    marker = "... [truncated]"
    retained = max(0, limit - len(marker))
    if keep_tail:
        return marker + (text[-retained:] if retained else ""), True
    return text[:retained] + marker, True


def sanitize_terminal_text(
    value: object,
    limit: int = TERMINAL_PREVIEW_LIMIT,
) -> str:
    """Return a bounded public diagnostic preview with secrets and controls removed."""

    text = _sanitize_terminal_text(value)
    return _truncate_terminal_text(text, limit, keep_tail=False)[0]


def sanitize_terminal_tail(
    value: object,
    limit: int = TERMINAL_PREVIEW_LIMIT,
) -> tuple[str, bool]:
    """Return a bounded public diagnostic tail and whether its public view truncated text."""

    text = _sanitize_terminal_text(value)
    return _truncate_terminal_text(text, limit, keep_tail=True)


def _sanitize_terminal_value(value: object, depth: int = 0) -> object:
    """Redact nested adapter data before serializing a terminal preview.

    DAP output frequently embeds JSON as a string inside another JSON event.
    Sanitizing each value before the outer `json.dumps` prevents escaped quotes
    from hiding credential keys from text-level patterns. Container depth and
    item counts are capped so diagnostic preparation cannot amplify a frame.
    """

    if depth >= TERMINAL_CONTAINER_DEPTH_LIMIT:
        return "<depth-limit>"
    if isinstance(value, Mapping):
        sanitized: dict[str, object] = {}
        for index, (raw_key, item) in enumerate(value.items()):
            if index >= TERMINAL_CONTAINER_ITEM_LIMIT:
                sanitized["<truncated>"] = True
                break
            key = sanitize_terminal_text(raw_key, 128)
            sanitized[key] = (
                "<redacted>"
                if _SENSITIVE_KEY_RE.fullmatch(str(raw_key))
                else _sanitize_terminal_value(item, depth + 1)
            )
        return sanitized
    if isinstance(value, (list, tuple)):
        items = [
            _sanitize_terminal_value(item, depth + 1)
            for item in value[:TERMINAL_CONTAINER_ITEM_LIMIT]
        ]
        if len(value) > TERMINAL_CONTAINER_ITEM_LIMIT:
            items.append("<truncated>")
        return items
    if isinstance(value, (str, bytes)):
        return sanitize_terminal_text(value)
    if value is None or type(value) in {bool, int, float}:
        return value
    return sanitize_terminal_text(value)


def _bounded_text(value: object, limit: int = TERMINAL_PREVIEW_LIMIT) -> str:
    """Normalize one internal diagnostic field for terminal retention."""

    return sanitize_terminal_text(value, limit)


def _append_stderr(run: _DapRun, chunk: bytes) -> None:
    """Append bytes to the fixed-capacity stderr tail for one run."""

    if not chunk:
        return
    combined = bytes(run.stderr_tail) + chunk
    if len(combined) > TERMINAL_STDERR_LIMIT:
        run.stderr_truncated = True
        combined = combined[-TERMINAL_STDERR_LIMIT:]
    run.stderr_tail[:] = combined


class DAPClient:
    """Async DAP client for netcoredbg communication."""

    def __init__(self, netcoredbg_path: str | None = None):
        """Create a client with no active adapter generation.

        Process, observer, request, and terminal facts are rebound for every
        adapter start. The legacy private fields remain the current-run views
        used by focused tests; `_DapRun` is the lifecycle authority.
        """

        self.netcoredbg_path = netcoredbg_path or self._find_netcoredbg()
        self._seq = 0
        self._request_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[DAPResponse]] = {}
        self._event_handlers: dict[str, list[Callable[[DAPEvent], None]]] = {}
        self._process: (
            asyncio.subprocess.Process | WindowsOwnedProcess | PosixOwnedProcess | None
        ) = None
        self._read_task: asyncio.Task[None] | None = None
        self._capabilities: dict[str, Any] = {}
        self._run: _DapRun | None = None
        self._generation_counter = 0
        self._transport_terminal_handler: TransportTerminalHandler | None = None

    @property
    def capabilities(self) -> dict[str, Any]:
        """Get the adapter capabilities from initialize response."""
        return dict(self._capabilities)

    def update_capabilities(
        self,
        capabilities: dict[str, Any],
    ) -> tuple[list[str], list[str], int, int]:
        """Shallow-merge a capabilities event delta into adapter capabilities."""
        current = dict(self._capabilities)
        before_keys = set(current)
        changed_keys = [key for key, value in capabilities.items() if current.get(key) != value]
        merged = {**current, **capabilities}
        self._capabilities = merged
        after_keys = set(merged)
        return (
            sorted(after_keys - before_keys),
            sorted(changed_keys),
            len(before_keys),
            len(after_keys),
        )

    def _find_netcoredbg(self) -> str:
        """Find netcoredbg executable.

        Delegates to setup.netcoredbg.find_netcoredbg() which handles:
        NETCOREDBG_PATH → ~/.netcoredbg-mcp/netcoredbg/ → PATH → auto-download
        """
        from ..setup.netcoredbg import find_netcoredbg

        return find_netcoredbg()

    @property
    def is_running(self) -> bool:
        """Check if DAP client is connected."""
        return self._process is not None and self._process.returncode is None

    @property
    def active_generation(self) -> object | None:
        return self._run.generation if self._run is not None else None

    @property
    def adapter_pid(self) -> int | None:
        """Return the PID of the current adapter process, when one exists."""

        return self._process.pid if self._process is not None else None

    @property
    def adapter_owner(self) -> OwnedProcessRef | None:
        """Return the current private Windows capability observation, if any."""

        run = self._run
        return run.owner.owner if run is not None and run.owner is not None else None

    @property
    def adapter_cleanup_owner(self) -> WindowsOwnedProcess | PosixOwnedProcess | None:
        """Return the retained producer object, never an owner reconstructed from PID."""
        run = self._run
        return (run.owner or run.posix_owner) if run is not None else None

    def _active_run_for_generation(self, generation: object | None) -> _DapRun | None:
        """Return the current run only while its requested generation is active."""
        run = self._run
        if (
            generation is None
            or run is None
            or run.process is not self._process
            or run.generation != generation
            or run.phase is not _RunPhase.ACTIVE
        ):
            return None
        try:
            if run.owner is not None:
                if run.owner is not run.process or run.owner.observe_liveness() is not True:
                    return None
            elif run.posix_owner is not None:
                if (
                    run.posix_owner is not run.process
                    or run.posix_owner.returncode is not None
                    or run.posix_owner._control_failed
                    or run.posix_owner._control_eof
                    or run.posix_owner._closed
                ):
                    return None
            elif isinstance(run.process, (WindowsOwnedProcess, PosixOwnedProcess)):
                return None
            elif run.process.returncode is not None:
                return None
        except Exception:
            return None
        return run

    @property
    def adapter_cleanup_result(self) -> OwnerDrainReceipt | PosixCleanupResult | None:
        """Return native finalizer evidence without converting group results to Job facts."""
        run = self._run
        if run is None:
            return None
        return run.owner_drain_receipt if run.owner is not None else run.posix_cleanup_result

    def set_transport_terminal_handler(self, handler: TransportTerminalHandler | None) -> None:
        """Install the sole synchronous sink for immutable terminal facts.

        `SessionManager` installs this sink before process startup. The client
        never awaits manager policy, and the sink must not perform blocking or
        asynchronous work.
        """

        self._transport_terminal_handler = handler

    def attach_may_have_dispatched(self, generation: object) -> bool:
        run = self._run
        return run is None or run.generation != generation or run.attach_dispatched

    async def prepare_attach_safe(self, generation: object) -> None:
        run = self._run
        if run is None or run.generation != generation or run.phase is not _RunPhase.ACTIVE:
            raise RuntimeError("adapter is not active for attach safety preparation")
        if run.attach_restoring or run.attach_policy_uncertain:
            raise RuntimeError("adapter cleanup policy restoration is unresolved")
        if run.attach_preparation is None:
            async def prepare() -> None:
                owner = run.owner or run.posix_owner
                if owner is None:
                    raise RuntimeError("adapter has no retained owner for safe attach")
                if run.posix_owner is not None:
                    run.attach_safe = True
                    run.attach_policy_uncertain = True
                await owner.prepare_attach_safe()
                run.attach_safe = True
                run.attach_policy_uncertain = False

            run.attach_preparation = asyncio.create_task(prepare())
        await asyncio.shield(run.attach_preparation)
        if self._run is not run or run.phase is not _RunPhase.ACTIVE:
            raise RuntimeError("adapter terminated during attach safety preparation")

    async def restore_pre_attach(self, generation: object) -> None:
        run = self._run
        if run is None or run.generation != generation or run.attach_dispatched:
            raise RuntimeError("cannot restore policy after a possible attach write")
        if run.attach_preparation is None:
            return
        if run.phase is not _RunPhase.ACTIVE:
            finalizer = run.finalizer_task
            if finalizer is None:
                raise RuntimeError("terminal adapter finalizer is unavailable")
            await asyncio.shield(finalizer)
            if self._run is not run or run.attach_dispatched:
                raise RuntimeError("cannot restore policy after a possible attach write")
            receipt = run.owner_drain_receipt
            if (
                (receipt is not None and receipt.status is DrainStatus.DRAINED
                 and receipt.active_processes == 0)
                or (run.posix_cleanup_result is not None
                    and run.posix_cleanup_result.complete)
            ):
                run.attach_safe = False
                run.attach_preparation = None
                return
            owner = run.owner or run.posix_owner
            if owner is None:
                raise RuntimeError("adapter owner is missing during policy restoration")
            await owner.restore_pre_attach()
            run.attach_safe = False
            run.attach_preparation = None
            run.pre_attach_restored_after_terminal = True
            return
        run.attach_restoring = True
        run.attach_policy_uncertain = True
        run.attach_restoration_done = asyncio.Event()
        try:
            try:
                await asyncio.shield(run.attach_preparation)
            except Exception:
                pass
            if self._run is not run or run.attach_dispatched:
                raise RuntimeError("cannot restore policy after a possible attach write")
            owner = run.owner or run.posix_owner
            if owner is None:
                raise RuntimeError("adapter owner is missing during policy restoration")
            await owner.restore_pre_attach()
            run.attach_safe = False
            run.attach_preparation = None
            run.attach_policy_uncertain = False
        finally:
            run.attach_restoring = False
            run.attach_restoration_done.set()

    async def observe_attach_cleanup(self) -> OwnerDrainReceipt | PosixCleanupResult:
        run = self._run
        if run is None or not run.attach_safe:
            raise RuntimeError("no attach-safe adapter owner")
        if run.owner is not None:
            receipt = await run.owner.observe_passive()
            self._apply_owner_drain_receipt(run, receipt)
            if receipt.status is DrainStatus.DRAINED and receipt.active_processes == 0:
                await run.owner.aclose()
            return receipt
        if run.posix_owner is not None:
            result = await run.posix_owner.observe_passive()
            run.posix_cleanup_result = result
            return result
        raise RuntimeError("attach-safe adapter owner is missing")

    async def start(
        self,
        *,
        generation: object | None = None,
        env: dict[str, str | None] | None = None,
    ) -> object:
        """Start one netcoredbg generation and its three lifecycle observers.

        Args:
            generation: Manager-issued identity used to reject terminal facts
                from an older adapter run. Direct client callers may omit it;
                the client then creates a process-local monotonic identity.
            env: Launch overrides whose null entries are removed from the new
                adapter child's environment. String overrides stay debuggee-only.

        Returns:
            The exact identity bound to the new adapter run.
        """

        if self.is_running and self._run is not None:
            return self._run.generation

        if generation is None:
            self._generation_counter += 1
            generation = self._generation_counter

        adapter_argv0 = self.netcoredbg_path
        adapter_env = None
        if env:
            overrides = (
                {name.upper(): value for name, value in env.items()} if os.name == "nt" else env
            )
            removals: dict[str, str | None]
            removals = {name: None for name, value in overrides.items() if value is None}
            if removals:
                if not os.path.dirname(adapter_argv0):
                    resolved = shutil.which(adapter_argv0)
                    if resolved is not None:
                        adapter_argv0 = os.path.abspath(resolved)
                # Samsung merges DAP env into its own inherited environment.
                adapter_env = build_launch_environment(removals)

        logger.info("Starting netcoredbg: %s", self.netcoredbg_path)
        owner: WindowsOwnedProcess | None = None
        posix_owner: PosixOwnedProcess | None = None
        if os.name == "nt":
            # Windows must never launch an executing asyncio child and then try
            # to admit it. The private boundary returns only after admission.
            owner = await WindowsOwnedProcess.launch(
                qualify_provider_adapter=True,
                generation=generation,
                argv=(adapter_argv0, "--interpreter=vscode"),
                cwd=None,
                env=adapter_env,
                stdin_mode="pipe",
            )
            process: asyncio.subprocess.Process | WindowsOwnedProcess | PosixOwnedProcess = owner
        else:
            posix_owner = await PosixOwnedProcess.launch(
                generation=generation,
                argv=(adapter_argv0, "--interpreter=vscode"),
                cwd=None,
                env=adapter_env,
                stdin_mode="pipe",
            )
            process = posix_owner
        pending: dict[int, asyncio.Future[DAPResponse]] = {}
        run = _DapRun(
            generation=generation,
            process=process,
            pending=pending,
            owner=owner,
            posix_owner=posix_owner,
        )
        self._run = run
        self._process = process
        self._pending = pending

        # Task creation has no intervening await. The manager binds the issued
        # generation before calling start, so even eager observers cannot make
        # an older run authoritative for the session.
        run.stderr_task = asyncio.create_task(self._drain_stderr(run))
        run.process_task = asyncio.create_task(self._wait_process(run))
        run.stdout_task = asyncio.create_task(self._read_loop(run))
        self._read_task = run.stdout_task
        logger.info("netcoredbg started with PID %s", process.pid)
        return generation

    async def stop(
        self,
        *,
        expected_owner: OwnedProcessRef | None = None,
    ) -> OwnerDrainReceipt | PosixCleanupResult | None:
        """Join the current generation's guarded finalizer.

        An expected owner is a stale-call fence, not cleanup authority. The
        retained capability remains in the selected run, and a matching call
        joins its existing Wave-1 finalizer instead of opening another shutdown
        branch.
        """
        run = self._run
        if expected_owner is not None and (
            run is None or run.owner is None or run.owner.owner != expected_owner
        ):
            return OwnerDrainReceipt(
                owner=expected_owner,
                status=DrainStatus.STALE,
                forced=False,
                root_returncode=None,
                active_processes=None,
            )
        if run is None:
            self._settle_pending(self._pending, cancel=True)
            logger.info("netcoredbg stopped")
            return None

        finalizer, _ = self._request_finalization(run, DapTerminalTrigger.EXPLICIT_STOP)
        await asyncio.shield(finalizer)
        logger.info("netcoredbg stopped")
        if run.posix_owner is not None:
            result = run.posix_cleanup_result
            if result is None or not result.complete:
                result = await run.posix_owner.cleanup(
                    grace_timeout=NATURAL_EXIT_TIMEOUT,
                    force_timeout=TERMINATE_TIMEOUT + KILL_TIMEOUT,
                )
                run.posix_cleanup_result = result
                if result.complete:
                    await run.posix_owner.aclose()
            return result
        owner = run.owner
        if owner is None:
            return None

        receipt = run.owner_drain_receipt
        if (run.pre_attach_restored_after_terminal and not run.attach_dispatched
                and (receipt is None or receipt.status is not DrainStatus.DRAINED
                     or receipt.active_processes != 0)):
            receipt = await owner.drain_after_grace(
                grace_timeout=NATURAL_EXIT_TIMEOUT,
                force_timeout=TERMINATE_TIMEOUT + KILL_TIMEOUT,
            )
            run.owner_drain_receipt = receipt
            if receipt.status is DrainStatus.DRAINED and receipt.active_processes == 0:
                await owner.aclose()
        if receipt is not None:
            return receipt
        return OwnerDrainReceipt(
            owner=owner.owner,
            status=DrainStatus.FAILED,
            forced=False,
            root_returncode=None,
            active_processes=None,
        )

    def _run_for_direct_reader(self) -> _DapRun:
        """Bind legacy direct-reader tests to a real run-scoped authority."""

        if self._process is None:
            raise RuntimeError("Process not running")
        if self._run is not None and self._run.process is self._process:
            return self._run
        self._generation_counter += 1
        run = _DapRun(
            generation=self._generation_counter,
            process=self._process,
            pending=self._pending,
        )
        self._run = run
        return run

    async def _drain_stderr(self, run: _DapRun) -> None:
        """Drain stderr chunks into a fixed-capacity run-local tail."""

        stream = run.process.stderr
        if stream is None:
            run.stderr_drained = True
            return
        try:
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    run.stderr_drained = True
                    return
                _append_stderr(run, chunk)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.debug("Adapter stderr drain failed: %s", error)

    async def _wait_process(self, run: _DapRun) -> None:
        """Observe adapter completion without publishing a second outcome."""

        try:
            run.returncode = await run.process.wait()
            run.process_exited = True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.debug("Adapter process wait failed: %s", error)
        self._request_finalization(run, DapTerminalTrigger.PROCESS_EXIT)

    def _request_finalization(
        self,
        run: _DapRun,
        trigger: DapTerminalTrigger,
    ) -> tuple[asyncio.Task[DapTransportTerminal], bool]:
        """Elect one finalizer without awaiting or acquiring another lock."""

        if run.finalizer_task is not None:
            return run.finalizer_task, False
        run.phase = _RunPhase.FINALIZING
        run.first_trigger = trigger
        run.finalizer_task = asyncio.create_task(self._finalize_run(run))
        return run.finalizer_task, True

    @staticmethod
    def _apply_owner_drain_receipt(run: _DapRun, receipt: OwnerDrainReceipt) -> None:
        """Publish the latest bounded owner result for this elected finalizer."""

        run.owner_drain_receipt = receipt
        if receipt.root_returncode is not None:
            run.returncode = receipt.root_returncode
        if receipt.status is DrainStatus.DRAINED and receipt.active_processes == 0:
            run.process_exited = True
            if receipt.root_was_forced is True:
                run.cleanup_outcome = DapCleanupOutcome.KILLED
            elif receipt.root_was_forced is False:
                run.cleanup_outcome = DapCleanupOutcome.NATURAL_EXIT
            else:
                run.cleanup_outcome = DapCleanupOutcome.EXIT_UNOBSERVED
            return
        logger.error(
            "Owned adapter drain did not reach zero accounting: status=%s active=%s",
            receipt.status.value,
            receipt.active_processes,
        )

    async def _finalize_run(self, run: _DapRun) -> DapTransportTerminal:
        """Settle work, join bounded observations, clean up, and publish once."""

        drain_stdout = run.first_trigger in {
            DapTerminalTrigger.PROCESS_EXIT,
            DapTerminalTrigger.DAP_TERMINATED,
        }
        detach_seq = run.detach_request_seq if drain_stdout else None
        detach = run.pending.pop(detach_seq, None) if detach_seq is not None else None
        self._settle_pending(run.pending)
        if detach is not None and detach_seq is not None:
            # Only a real attached disconnect reply can survive the process-exit
            # race. All unrelated requests still fail at generation finalization.
            run.pending[detach_seq] = detach
        if run.attach_preparation is not None:
            try:
                await asyncio.shield(run.attach_preparation)
            except Exception:
                pass
        if run.attach_restoration_done is not None:
            await run.attach_restoration_done.wait()
        process = run.process

        if run.attach_safe:
            if run.owner is not None:
                receipt = await run.owner.observe_passive()
                self._apply_owner_drain_receipt(run, receipt)
            elif run.posix_owner is not None:
                run.posix_cleanup_result = await run.posix_owner.observe_passive()
        elif run.owner is not None:
            # This is deliberately inside the elected Wave-1 finalizer. No
            # observer or manager branch can publish terminal state before the
            # retained Job has reported its accounting drain outcome.
            receipt = await run.owner.drain_after_grace(
                grace_timeout=NATURAL_EXIT_TIMEOUT,
                force_timeout=TERMINATE_TIMEOUT + KILL_TIMEOUT,
            )
            self._apply_owner_drain_receipt(run, receipt)
        elif run.posix_owner is not None:
            result = await run.posix_owner.cleanup(
                grace_timeout=NATURAL_EXIT_TIMEOUT,
                force_timeout=TERMINATE_TIMEOUT + KILL_TIMEOUT,
            )
            run.posix_cleanup_result = result
            run.returncode = result.root_returncode
            run.process_exited = result.root_returncode is not None
            if result.complete:
                run.cleanup_outcome = (
                    DapCleanupOutcome.TERMINATED
                    if result.group_signal_sent
                    else DapCleanupOutcome.NATURAL_EXIT
                )
        else:
            # Direct-reader fixtures have no launch authority. Observe their exit,
            # but never promote an asyncio process/PID to cleanup capability.
            if process.returncode is not None:
                run.process_exited = True
                run.returncode = process.returncode
                run.cleanup_outcome = DapCleanupOutcome.NATURAL_EXIT

        # A process exit or DAP termination can precede buffered stdout EOF.
        # Let the reader contribute those facts within a fixed bound. Raw EOF
        # and reader-failure finalizers never await their own observer.
        if drain_stdout:
            await self._join_observer(run.stdout_task, STREAM_DRAIN_TIMEOUT)
        if detach is not None:
            self._settle_pending(run.pending)
        await self._join_observer(run.stderr_task, STREAM_DRAIN_TIMEOUT)

        if run.stderr_task is not None and not run.stderr_task.done():
            run.stderr_task.cancel()
        if (
            run.first_trigger
            in {
                DapTerminalTrigger.PROCESS_EXIT,
                DapTerminalTrigger.DAP_TERMINATED,
                DapTerminalTrigger.EXPLICIT_STOP,
            }
            and run.stdout_task is not None
            and not run.stdout_task.done()
        ):
            run.stdout_task.cancel()
        if run.attach_safe:
            if (run.owner is not None and run.owner_drain_receipt is not None
                    and run.owner_drain_receipt.status is DrainStatus.DRAINED
                    and run.owner_drain_receipt.active_processes == 0):
                await run.owner.aclose()
        elif run.owner is not None:
            close_receipt = await run.owner.aclose()
            if close_receipt is not None:
                self._apply_owner_drain_receipt(run, close_receipt)
        elif run.posix_owner is not None and (
            run.posix_cleanup_result is not None and run.posix_cleanup_result.complete
        ):
            await run.posix_owner.aclose()

        terminal = DapTransportTerminal(
            generation=run.generation,
            first_trigger=run.first_trigger or DapTerminalTrigger.PROCESS_EXIT,
            adapter_pid=process.pid,
            process_exited=run.process_exited,
            returncode=run.returncode,
            protocol_terminated=run.protocol_terminated,
            debuggee_exit_code=run.debuggee_exit_code,
            stdout_eof=run.stdout_eof,
            last_dap_event=run.last_dap_event,
            last_dap_event_body_preview=run.last_dap_event_body_preview,
            stderr_tail=bytes(run.stderr_tail),
            stderr_truncated=run.stderr_truncated,
            stderr_drained=run.stderr_drained,
            reader_error=run.reader_error,
            cleanup_outcome=run.cleanup_outcome,
        )
        run.terminal = terminal
        run.phase = _RunPhase.FINALIZED

        if self._run is run:
            self._process = None
            self._read_task = None

        handler = self._transport_terminal_handler
        if handler is not None:
            try:
                handler(terminal)
            except Exception:
                logger.exception("Transport terminal handler failed")
        return terminal

    @staticmethod
    async def _join_observer(
        task: asyncio.Task[None] | None,
        timeout: float,
    ) -> None:
        """Join a different observer within a fixed lifecycle bound."""

        if task is None or task.done() or task is asyncio.current_task():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            return
        except asyncio.CancelledError:
            return

    @staticmethod
    def _settle_pending(
        pending: dict[int, asyncio.Future[DAPResponse]],
        *,
        cancel: bool = False,
    ) -> None:
        """Complete every pending request exactly once, then clear the map."""

        for future in pending.values():
            if future.done():
                continue
            if cancel:
                future.cancel()
            else:
                future.set_exception(
                    RuntimeError("netcoredbg process died — pending request cancelled")
                )
        pending.clear()

    def on_event(self, event_name: str, handler: Callable[[DAPEvent], None]) -> None:
        """Register event handler."""
        if event_name not in self._event_handlers:
            self._event_handlers[event_name] = []
        self._event_handlers[event_name].append(handler)

    def off_event(self, event_name: str, handler: Callable[[DAPEvent], None]) -> None:
        """Unregister event handler."""
        if event_name in self._event_handlers:
            try:
                self._event_handlers[event_name].remove(handler)
            except ValueError:
                pass  # Handler not registered

    async def send_request(
        self,
        command: str,
        arguments: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> DAPResponse:
        """Send one request while the current adapter run accepts work."""
        return await self._send_request(command, arguments, timeout)

    async def _send_request(
        self,
        command: str,
        arguments: dict[str, Any] | None = None,
        timeout: float = 30.0,
        *,
        admission: Callable[[], bool] | None = None,
        on_response: Callable[[DAPResponse], None] | None = None,
    ) -> DAPResponse:
        """Send one request only while the current adapter run accepts work."""
        run = self._run
        if not self.is_running or run is None or run.phase is not _RunPhase.ACTIVE:
            raise RuntimeError("DAP client not running")

        future: asyncio.Future[DAPResponse] | None = None
        seq = 0
        try:
            async with self._request_lock:
                if self._run is not run or run.phase is not _RunPhase.ACTIVE:
                    raise RuntimeError("DAP client not running")
                if admission is not None and (
                    self._process is not run.process or run.process.stdin is None
                ):
                    raise RuntimeError("DAP client has no writable adapter")
                if admission is not None and not admission():
                    raise RuntimeError("Tracepoint operation is no longer current")
                self._seq += 1
                seq = self._seq
                future = asyncio.get_running_loop().create_future()
                run.pending[seq] = future
                if (
                    run.attach_safe and command == Commands.DISCONNECT
                    and arguments is not None and arguments.get("terminateDebuggee") is False
                ):
                    run.detach_request_seq = seq
                if on_response is not None:
                    run.response_observers[seq] = (command, on_response)
                    future.add_done_callback(lambda _future: run.response_observers.pop(seq, None))
                self._pending = run.pending
                request = DAPRequest(
                    seq=seq, command=command, arguments=arguments or {}
                )
                # Admission and the actual write are contiguous under this lock.
                if admission is not None:
                    self._write(request)

            if admission is None:
                await self._send(request)
            else:
                assert run.process.stdin is not None
                await run.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError):
            if future is None:
                raise
            run.pending.pop(seq, None)
            run.response_observers.pop(seq, None)
            if not future.done():
                future.set_exception(
                    RuntimeError("netcoredbg process died — pending request cancelled")
                )
            return await future
        except BaseException:
            if future is not None:
                run.pending.pop(seq, None)
                run.response_observers.pop(seq, None)
                if not future.done():
                    future.cancel()
            raise

        assert future is not None

        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            run.pending.pop(seq, None)
            run.response_observers.pop(seq, None)
            raise TimeoutError(
                f"Request {command} timed out after {timeout}s"
            ) from None
        except asyncio.CancelledError:
            run.pending.pop(seq, None)
            run.response_observers.pop(seq, None)
            raise

    def _write(self, request: DAPRequest) -> None:
        if not self._process or not self._process.stdin:
            raise RuntimeError("Process not running")
        data = request.to_bytes()
        logger.debug(
            ">>> %s: %s",
            request.command,
            format_request_arguments_for_log(request.command, request.arguments),
        )
        if request.command == Commands.ATTACH:
            run = self._run
            if (run is None or run.process is not self._process
                    or run.phase is not _RunPhase.ACTIVE or not run.attach_safe
                    or run.attach_restoring or run.attach_policy_uncertain):
                raise RuntimeError("attach request has no active safety binding")
            run.attach_dispatched = True
        self._process.stdin.write(data)

    async def _send(self, request: DAPRequest) -> None:
        """Send request to netcoredbg."""
        self._write(request)
        assert self._process is not None and self._process.stdin is not None
        await self._process.stdin.drain()

    async def _read_loop(self, run: _DapRun | None = None) -> None:
        """Parse DAP stdout and request one bounded terminal finalization."""

        run = run or self._run_for_direct_reader()
        stream = run.process.stdout
        assert stream is not None

        while True:
            try:
                header_line = await stream.readline()
                if not header_line:
                    logger.warning("netcoredbg stdout closed")
                    run.stdout_eof = True
                    finalizer, created = self._request_finalization(
                        run, DapTerminalTrigger.STDOUT_EOF
                    )
                    if created:
                        await asyncio.shield(finalizer)
                    return

                header = header_line.decode("utf-8").strip()
                if not header.startswith("Content-Length:"):
                    continue

                content_length = int(header.split(":")[1].strip())
                if content_length < 0 or content_length > MAX_CONTENT_LENGTH:
                    logger.error("Invalid Content-Length: %s", content_length)
                    raise ValueError(f"Invalid Content-Length: {content_length}")

                await stream.readline()
                content = await stream.readexactly(content_length)
                data = json.loads(content.decode("utf-8"))
                self._handle_message(data, run)

                if run.protocol_terminated:
                    self._request_finalization(run, DapTerminalTrigger.DAP_TERMINATED)
                    # Continue draining stdout. The elected finalizer owns the
                    # bounded join and will cancel this observer if EOF stalls.
                    continue
            except asyncio.CancelledError:
                return
            except Exception as error:
                run.reader_error = _bounded_text(f"{error.__class__.__name__}: {error}")
                logger.exception("Error reading DAP message")
                finalizer, created = self._request_finalization(
                    run, DapTerminalTrigger.READER_FAILURE
                )
                if created:
                    await asyncio.shield(finalizer)
                return

    def _handle_message(self, data: dict[str, Any], run: _DapRun | None = None) -> None:
        """Handle one DAP message and retain bounded protocol facts."""

        try:
            message = parse_message(data)

            if isinstance(message, DAPResponse):
                logger.debug("<<< Response %s: success=%s", message.command, message.success)
                response_run = run if run is not None else self._run
                pending = run.pending if run is not None else self._pending
                future = pending.pop(message.request_seq, None)
                observer = (
                    response_run.response_observers.pop(message.request_seq, None)
                    if response_run is not None else None
                )
                if future and not future.done():
                    try:
                        expected = observer[0] if observer is not None else None
                        if (
                            response_run is not None
                            and message.request_seq == response_run.detach_request_seq
                        ):
                            expected = Commands.DISCONNECT
                        if expected is not None and expected != message.command:
                            raise RuntimeError(
                                f"DAP response command mismatch: expected {expected}, "
                                f"received {message.command}"
                            )
                        if (observer is not None and response_run is not None
                                and response_run is self._run
                                and response_run.phase is _RunPhase.ACTIVE):
                            observer[1](message)
                    except Exception as error:
                        future.set_exception(error)
                    else:
                        future.set_result(message)

            elif isinstance(message, DAPEvent):
                event_name = sanitize_terminal_text(message.event, TERMINAL_EVENT_NAME_LIMIT)
                body_json = json.dumps(
                    _sanitize_terminal_value(message.body),
                    default=str,
                    separators=(",", ":"),
                )
                body_preview = _bounded_text(body_json)
                logger.debug("<<< Event %s: %s", event_name, body_preview)
                if run is not None:
                    event_seq = (
                        message.seq
                        if type(message.seq) is int and 0 <= message.seq <= TERMINAL_EVENT_SEQ_MAX
                        else None
                    )
                    run.last_dap_event = (event_seq, event_name)
                    run.last_dap_event_body_preview = body_preview
                    if message.event == "terminated":
                        run.protocol_terminated = True
                    elif message.event == "exited":
                        exit_code = message.body.get("exitCode")
                        if type(exit_code) is int:
                            run.debuggee_exit_code = exit_code

                if run is not None and run is not self._run:
                    # A former reader may finish after `start` installs a newer
                    # run. Retain its local terminal facts above, but never call
                    # handlers: manager callbacks have no generation argument,
                    # so they would otherwise let old transport state mutate the
                    # current session solely because the client object matches.
                    return

                handlers = (
                    self._event_handlers.get(message.event, [])
                    if isinstance(message.event, str)
                    else []
                )
                if not handlers:
                    logger.warning(
                        "Unhandled DAP event '%s' dropped: body_size=%d body_preview=%s",
                        event_name,
                        len(body_json.encode("utf-8")),
                        body_preview,
                    )
                for handler in handlers:
                    try:
                        handler(message)
                    except Exception:
                        logger.exception("Event handler error")

        except Exception:
            logger.exception("Error handling message, data: %s", data)

    # High-level DAP commands

    async def initialize(self) -> dict[str, Any]:
        """Initialize DAP session."""
        response = await self.send_request(
            Commands.INITIALIZE,
            {
                "clientID": "netcoredbg-mcp",
                "clientName": "NetCoreDbg MCP Server",
                "adapterID": "coreclr",
                "pathFormat": "path",
                "linesStartAt1": True,
                "columnsStartAt1": True,
                "supportsVariableType": True,
                "supportsVariablePaging": False,
                "supportsRunInTerminalRequest": False,
                "supportsProgressReporting": True,
                "supportsMemoryReferences": True,
            },
        )
        if response.success:
            self._capabilities = response.body
        return self._capabilities

    async def launch(
        self,
        program: str,
        cwd: str | None = None,
        args: list[str] | None = None,
        env: dict[str, str | None] | None = None,
        stop_at_entry: bool = False,
        just_my_code: bool = False,
    ) -> DAPResponse:
        """Launch program for debugging."""
        launch_cwd = cwd or os.path.dirname(program)
        launch_args = args or []
        if env and program.lower().endswith(".dll"):
            overrides = (
                {name.upper(): value for name, value in env.items()} if os.name == "nt" else env
            )
            if "PATH" in overrides and overrides["PATH"] is None:
                resolved = shutil.which("dotnet")
                if resolved is not None:
                    launch_args = [program, *launch_args]
                    program = os.path.abspath(resolved)
        arguments = {
            "program": program,
            "cwd": launch_cwd,
            "args": launch_args,
            "env": build_launch_environment(env),
            "stopAtEntry": stop_at_entry,
            "justMyCode": just_my_code,
        }
        return await self.send_request(Commands.LAUNCH, arguments)

    async def attach(self, process_id: int, just_my_code: bool = False) -> DAPResponse:
        """Attach to running process."""
        return await self.send_request(
            Commands.ATTACH, {"processId": process_id, "justMyCode": just_my_code}
        )

    async def configuration_done(self) -> DAPResponse:
        """Signal that configuration is complete."""
        return await self.send_request(Commands.CONFIGURATION_DONE)

    async def disconnect(self, terminate: bool = True) -> DAPResponse:
        """Disconnect from debuggee."""
        return await self.send_request(Commands.DISCONNECT, {"terminateDebuggee": terminate})

    async def set_breakpoints(
        self, source_path: str, breakpoints: list[dict[str, Any]]
    ) -> DAPResponse:
        """Set breakpoints in a source file."""
        return await self.send_request(
            Commands.SET_BREAKPOINTS,
            {
                "source": {"path": source_path},
                "breakpoints": breakpoints,
            },
        )

    async def set_function_breakpoints(self, breakpoints: list[dict[str, Any]]) -> DAPResponse:
        """Set function breakpoints."""
        return await self.send_request(
            Commands.SET_FUNCTION_BREAKPOINTS,
            {"breakpoints": breakpoints},
        )

    async def set_variable(self, variables_reference: int, name: str, value: str) -> DAPResponse:
        """Set a variable's value."""
        return await self.send_request(
            Commands.SET_VARIABLE,
            {
                "variablesReference": variables_reference,
                "name": name,
                "value": value,
            },
        )

    async def set_hot_reload(self, enable: bool) -> DAPResponse:
        """Enable or disable netcoredbg Hot Reload before launch."""
        return await self.send_request("setHotReload", {"enable": enable})

    async def set_exception_breakpoints(self, filters: list[str] | None = None) -> DAPResponse:
        """Set exception breakpoints."""
        return await self.send_request(
            Commands.SET_EXCEPTION_BREAKPOINTS,
            {"filters": filters or []},
        )

    async def continue_execution(
        self, thread_id: int, *, admission: Callable[[], bool] | None = None
    ) -> DAPResponse:
        """Continue execution, optionally fencing the DAP write against stale state."""
        if admission is None:
            return await self.send_request(Commands.CONTINUE, {"threadId": thread_id})
        return await self._send_request(
            Commands.CONTINUE, {"threadId": thread_id}, admission=admission
        )

    async def step_over(self, thread_id: int) -> DAPResponse:
        """Step over (next line)."""
        return await self.send_request(Commands.NEXT, {"threadId": thread_id})

    async def step_in(self, thread_id: int, target_id: int | None = None) -> DAPResponse:
        """Step into function."""
        args: dict[str, Any] = {"threadId": thread_id}
        if target_id is not None:
            args["targetId"] = target_id
        return await self.send_request(Commands.STEP_IN, args)

    async def step_in_targets(self, frame_id: int) -> DAPResponse:
        """Get possible step-in targets for a frame."""
        return await self.send_request(Commands.STEP_IN_TARGETS, {"frameId": frame_id})

    async def step_out(self, thread_id: int) -> DAPResponse:
        """Step out of function."""
        return await self.send_request(Commands.STEP_OUT, {"threadId": thread_id})

    async def pause(self, thread_id: int) -> DAPResponse:
        """Pause execution."""
        return await self.send_request(Commands.PAUSE, {"threadId": thread_id})

    async def terminate(self) -> DAPResponse:
        """Send terminate request for graceful shutdown."""
        return await self.send_request(Commands.TERMINATE)

    async def threads(self) -> DAPResponse:
        """Get all threads."""
        return await self.send_request(Commands.THREADS)

    async def stack_trace(
        self, thread_id: int, start_frame: int = 0, levels: int = 20
    ) -> DAPResponse:
        """Get stack trace for thread."""
        return await self.send_request(
            Commands.STACK_TRACE,
            {"threadId": thread_id, "startFrame": start_frame, "levels": levels},
        )

    async def scopes(self, frame_id: int) -> DAPResponse:
        """Get scopes for stack frame."""
        return await self.send_request(Commands.SCOPES, {"frameId": frame_id})

    async def variables(
        self,
        variables_reference: int,
        filter: str | None = None,
        start: int | None = None,
        count: int | None = None,
    ) -> DAPResponse:
        """Get variables for scope/variable."""
        args: dict[str, Any] = {"variablesReference": variables_reference}
        if filter is not None:
            args["filter"] = filter  # "indexed" or "named"
        if start is not None:
            args["start"] = start
        if count is not None:
            args["count"] = count
        return await self.send_request(Commands.VARIABLES, args)

    async def read_memory(
        self,
        memory_reference: str,
        offset: int = 0,
        count: int = 0,
    ) -> DAPResponse:
        """Read bytes from a memory reference."""
        return await self.send_request(
            Commands.READ_MEMORY,
            {
                "memoryReference": memory_reference,
                "offset": offset,
                "count": count,
            },
        )

    async def write_memory(
        self,
        memory_reference: str,
        data: str,
        offset: int = 0,
        allow_partial: bool = False,
    ) -> DAPResponse:
        """Write base64-encoded bytes to a memory reference."""
        return await self.send_request(
            Commands.WRITE_MEMORY,
            {
                "memoryReference": memory_reference,
                "offset": offset,
                "data": data,
                "allowPartial": allow_partial,
            },
        )

    async def loaded_sources(
        self, *, on_response: Callable[[DAPResponse], None] | None = None
    ) -> DAPResponse:
        """Get all sources currently loaded by the debugged process."""
        if on_response is None:
            return await self.send_request(Commands.LOADED_SOURCES)
        return await self._send_request(Commands.LOADED_SOURCES, on_response=on_response)

    async def disassemble(
        self,
        memory_reference: str,
        offset: int = 0,
        instruction_offset: int = 0,
        instruction_count: int = 64,
        resolve_symbols: bool = True,
    ) -> DAPResponse:
        """Disassemble instructions from a memory reference."""
        return await self.send_request(
            Commands.DISASSEMBLE,
            {
                "memoryReference": memory_reference,
                "offset": offset,
                "instructionOffset": instruction_offset,
                "instructionCount": instruction_count,
                "resolveSymbols": resolve_symbols,
            },
        )

    async def locations(self, location_reference: int) -> DAPResponse:
        """Resolve a DAP locationReference into source coordinates."""
        return await self.send_request(
            Commands.LOCATIONS,
            {"locationReference": location_reference},
        )

    async def evaluate(
        self, expression: str, frame_id: int | None = None, context: str = "watch",
        *, admission: Callable[[], bool] | None = None,
    ) -> DAPResponse:
        """Evaluate expression."""
        args: dict[str, Any] = {"expression": expression, "context": context}
        if frame_id is not None:
            args["frameId"] = frame_id
        if admission is None:
            return await self.send_request(Commands.EVALUATE, args)
        return await self._send_request(Commands.EVALUATE, args, admission=admission)

    async def exception_info(self, thread_id: int) -> DAPResponse:
        """Get exception info for thread."""
        return await self.send_request(Commands.EXCEPTION_INFO, {"threadId": thread_id})
