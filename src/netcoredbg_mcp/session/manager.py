"""Debug session manager - orchestrates DAP client and state."""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..build import BuildError, BuildManager, BuildResult
from ..build.cleanup import (
    NoOwnedAdapter,
    OwnedAdapterCleanup,
    PreBuildOwner,
    PreBuildOwnerError,
    PreBuildOwnerOutcome,
)
from ..dap import DAPClient, DAPEvent, DAPResponse
from ..dap.client import DapTransportTerminal, sanitize_terminal_tail
from ..dap.events import (
    BreakpointEventBody,
    CapabilitiesEventBody,
    ContinuedEventBody,
    ExitedEventBody,
    InitializedEventBody,
    InvalidatedEventBody,
    LoadedSourceEventBody,
    MemoryEventBody,
    ModuleEventBody,
    OutputEventBody,
    ProcessEventBody,
    ProgressEndEventBody,
    ProgressStartEventBody,
    ProgressUpdateEventBody,
    StoppedEventBody,
    TerminatedEventBody,
    ThreadEventBody,
)
from ..dap.protocol import Commands, Events
from ..enc.detect import detect_enc_support
from ..posix_process_owner import PosixCleanupResult, PosixOwnedProcess
from ..process_registry import CleanupOutcome, ProcessEntry, ProcessRegistry
from ..resource_updates import BREAKPOINTS_URI, OUTPUT_URI, STATE_URI, THREADS_URI
from ..ui import provider_text
from ..ui.foreground import (
    get_foreground_window,
    get_window_process_id,
    restore_foreground_window,
)
from ..ui.temp_manager import SessionTempManager
from ..utils.version import check_version_compatibility
from ..windows_process_owner import (
    DrainStatus,
    OwnedProcessRef,
    OwnerDrainReceipt,
    WindowsOwnedProcess,
)
from .hygiene import RuntimeHygieneService
from .instrumentation import InstrumentationGroupService
from .output_assertions import OutputAssertionService
from .runtime_smoke import RuntimeSmokeSession
from .state import (
    Breakpoint,
    BreakpointRegistry,
    DebuggeeActivitySnapshot,
    DebugState,
    FunctionBreakpoint,
    LoadedSource,
    ModuleInfo,
    OutputEntry,
    ProgressEntry,
    SessionState,
    StackFrame,
    StoppedSnapshot,
    ThreadInfo,
    TransportTerminalSummary,
    Variable,
    derive_exec_state,
)

if TYPE_CHECKING:
    from .snapshots import SnapshotManager
    from .tracepoints import TracepointManager

logger = logging.getLogger(__name__)

# Output buffer limits (security: prevent DoS). Configurable via env vars.
MAX_OUTPUT_BYTES = int(os.environ.get("NETCOREDBG_MAX_OUTPUT_BYTES", "10000000"))  # 10MB default
MAX_OUTPUT_ENTRY = int(os.environ.get("NETCOREDBG_MAX_OUTPUT_ENTRY", "100000"))  # 100KB default


BreakpointResourceSnapshot = tuple[tuple[str, int, int | None, str | None, bool], ...]


@dataclass(eq=False)
class _ProviderLaunch:
    owner: WindowsOwnedProcess
    generation: object
    epoch: object
    pid: int | None = None
    ready: bool = False


@dataclass(eq=False)
class _ProviderTextOperation:
    binding: Any
    task: asyncio.Task[dict[str, Any]] | None = None
    dispatched: bool = False
    released: bool = False
    binding_closed: bool = False
    outcome: dict[str, Any] | None = None

    def target_exited(self) -> bool:
        try:
            return self.binding.is_signaled() is True
        except Exception:
            return False


class _ResourceOutputBuffer(deque[OutputEntry]):
    """Output deque that reports externally visible clears through its owner."""

    def __init__(self, on_clear: Callable[[], None]) -> None:
        super().__init__()
        self._on_clear = on_clear

    def clear(self) -> None:
        if not self:
            return
        super().clear()
        self._on_clear()


class SessionManager:
    """Manages debug session lifecycle and state."""

    def __init__(
        self, netcoredbg_path: str | None = None, project_path: str | None = None
    ):
        self._client = DAPClient(netcoredbg_path)
        self._state = self._create_session_state()
        self._breakpoints = BreakpointRegistry()
        self._state_listeners: list[Callable[[DebugState], None]] = []
        self._initialized_event = asyncio.Event()
        self._execution_event = asyncio.Event()  # Signaled on stopped/terminated/exited
        self._event_handlers_registered = False
        self._project_path = os.path.abspath(project_path) if project_path else None
        self._output_bytes = 0  # Track output buffer size
        self._process_registry = ProcessRegistry()
        self._temp_manager = SessionTempManager()
        self._build_manager = BuildManager()
        self._last_build_result: BuildResult | None = None
        self._last_launch_config: dict[str, Any] | None = None  # For restart
        self._last_version_warning: str | None = (
            None  # dbgshim version mismatch warning
        )
        self._session_id: str | None = None
        self._stealth_mode = False
        self._lifecycle_lock = asyncio.Lock()
        self._breakpoint_lock = asyncio.Lock()
        self._breakpoint_revision = 0
        self._pending_breakpoint_mutations = 0
        self._breakpoint_sync_unknown: set[str] = set()
        self._breakpoint_sync_pending: dict[str, int] = {}
        self._execution_revision = 0
        self._quick_eval_lock = asyncio.Lock()
        self._runtime_smoke = RuntimeSmokeSession()
        self._hygiene = RuntimeHygieneService(self)
        self._instrumentation = InstrumentationGroupService(self)
        self._output_assertions = OutputAssertionService(self)
        self._tracepoint_manager: TracepointManager | None = None
        self._snapshot_manager: SnapshotManager | None = None
        self._stealth_foreground_restore_task: asyncio.Task[None] | None = None
        self._stealth_foreground_restore_worker: asyncio.Task[bool] | None = None
        self._stealth_foreground_restore_join_task: asyncio.Task[None] | None = None
        self._resource_update_callback: (
            Callable[[tuple[str, ...]], Awaitable[None]] | None
        ) = None
        # At most one live delivery task per URI; further revisions coalesce.
        self._resource_update_tasks: dict[str, asyncio.Task[None]] = {}
        self._resource_update_coalesce: set[str] = set()
        self._resource_update_revisions = {
            STATE_URI: 0,
            BREAKPOINTS_URI: 0,
            OUTPUT_URI: 0,
            THREADS_URI: 0,
        }
        self._dap_generation_counter = 0
        self._active_dap_run: object | None = None
        self._stopping_dap_run: object | None = None
        self._windows_adapter_admission_generation: object | None = None
        self._debuggee_mode: tuple[object | None, str] | None = None
        self._attach_disconnect: tuple[object | None, asyncio.Task[Any] | None] | None = None
        self._retained_posix_attach: set[object] = set()
        self._registry_observations: dict[object | None, list[ProcessEntry]] = {}
        self._registry_owner_tokens: dict[object, object] = {}
        self._provider_text_operations: dict[tuple[int, str], _ProviderTextOperation] = {}
        self._provider_text_receivers: set[asyncio.Task[dict[str, Any]]] = set()
        self._provider_text_close_pending: set[_ProviderTextOperation] = set()
        self._provider_launch: _ProviderLaunch | None = None
        self._provider_target: tuple[object, Any] | None = None
        self._provider_target_close_pending: list[Any] = []

    def _close_provider_target(self, binding: Any) -> None:
        try:
            binding.close()
        except Exception:
            self._provider_target_close_pending.append(binding)

    def _clear_provider_target(self) -> None:
        self._provider_launch = None
        pending, self._provider_target_close_pending = self._provider_target_close_pending, []
        for binding in pending:
            self._close_provider_target(binding)
        target, self._provider_target = self._provider_target, None
        if target is not None:
            self._close_provider_target(target[1])

    def _capture_provider_target(self, pid: int) -> Any | None:
        binding = None
        try:
            binding = provider_text.capture_process(pid)
            identity = binding.identity
            if (
                not isinstance(identity, tuple)
                or len(identity) != 2
                or identity[0] != pid
                or binding.is_signaled() is not False
            ):
                self._close_provider_target(binding)
                return None
            return binding
        except Exception:
            if binding is not None:
                self._close_provider_target(binding)
            return None

    def _start_provider_launch(self, generation: object | None) -> _ProviderLaunch | None:
        owner = getattr(self._client, "adapter_cleanup_owner", None)
        if generation is None or not isinstance(owner, WindowsOwnedProcess):
            return None
        if self._client._active_run_for_generation(generation) is None:
            return None
        if owner.has_provider_launch_baseline() is not True:
            return None
        self._provider_launch = _ProviderLaunch(owner, generation, self._state.activity_epoch)
        return self._provider_launch

    def _admit_provider_launch(self, launch: _ProviderLaunch, pid: int) -> None:
        if (
            launch.generation is not self._active_dap_run
            or launch.epoch is not self._state.activity_epoch
            or launch.owner is not self._client.adapter_cleanup_owner
            or self._debuggee_mode != (launch.generation, "launch")
        ):
            self._clear_provider_target()
            return
        if not launch.ready or launch.pid != pid or self._provider_target is not None:
            return
        binding = self._capture_provider_target(pid)
        if binding is not None:
            try:
                matches = binding.matches_launch_owner(launch.owner)
            except (OSError, RuntimeError, ValueError):
                matches = False
            if matches is True:
                self._provider_target = (launch.epoch, binding)
                return
            self._close_provider_target(binding)
        self._clear_provider_target()

    def _reap_provider_operations(self) -> None:
        for retired in tuple(self._provider_text_close_pending):
            self._release_provider_text(retired)
        for previous in tuple(self._provider_text_operations.values()):
            if previous.target_exited():
                self._release_provider_text(previous)

    def _release_provider_text(self, operation: _ProviderTextOperation) -> None:
        identity = operation.binding.identity
        if self._provider_text_operations.get(identity) is operation:
            self._provider_text_operations.pop(identity)
        operation.released = True
        if operation.task is not None and not operation.task.done():
            return
        if not operation.binding_closed:
            try:
                operation.binding.close()
            except Exception:
                self._provider_text_close_pending.add(operation)
                return
            operation.binding_closed = True
            self._provider_text_close_pending.discard(operation)

    def _finish_provider_text(self, operation: _ProviderTextOperation) -> None:
        task = operation.task
        if task is None or not task.done():
            return
        self._provider_text_receivers.discard(task)
        try:
            operation.outcome = provider_text.sanitize_result(task.result())
        except (Exception, asyncio.CancelledError):
            operation.outcome = (
                provider_text.unknown()
                if operation.dispatched
                else provider_text.blocked("provider_unavailable")
            )
        if (operation.released or not operation.dispatched
                or operation.outcome["effect_state"] != "unknown" or operation.target_exited()):
            self._release_provider_text(operation)

    async def replace_text_provider(self, selector: dict[str, Any], text: str) -> dict[str, Any]:
        """Reserve one process instance and retain uncertainty across session resets."""
        refused = provider_text.validate_request(selector, text)
        if refused is not None:
            return refused
        pid = self._state.process_id
        dap_generation = self._active_dap_run
        source_client = self._client
        dap_run = source_client._active_run_for_generation(dap_generation)
        if (
            not self.is_active
            or dap_run is None
            or self._state.transport_terminal is not None
            or (
                self._active_dap_run is not None
                and self._stopping_dap_run == self._active_dap_run
            )
        ):
            return provider_text.blocked("no_active_session")
        if type(pid) is not int or pid <= 0:
            return provider_text.blocked("process_unavailable")
        if self._provider_launch is not None:
            self._admit_provider_launch(self._provider_launch, pid)
        target = self._provider_target
        try:
            if (
                target is None
                or target[0] is not self._state.activity_epoch
                or target[1].identity[0] != pid
                or target[1].is_signaled() is not False
            ):
                return provider_text.blocked("process_identity_unavailable")
        except Exception:
            return provider_text.blocked("process_identity_unavailable")
        self._reap_provider_operations()
        if any(identity[0] == pid for identity in self._provider_text_operations):
            return provider_text.blocked("provider_operation_unresolved")
        binding = None
        try:
            binding = provider_text.capture_process(pid)
            identity = binding.identity
            if (
                not isinstance(identity, tuple)
                or len(identity) != 2
                or identity[0] != pid
                or identity != target[1].identity
                or binding.is_signaled() is not False
            ):
                self._release_provider_text(_ProviderTextOperation(binding))
                return provider_text.blocked("process_identity_unavailable")
        except Exception:
            if binding is not None:
                self._release_provider_text(_ProviderTextOperation(binding))
            return provider_text.blocked(
                "unsupported_platform" if os.name != "nt" else "process_identity_unavailable"
            )

        operation = _ProviderTextOperation(binding)
        activity_epoch = self._state.activity_epoch
        if source_client._active_run_for_generation(dap_generation) is not dap_run:
            self._release_provider_text(operation)
            return provider_text.blocked("no_active_session")
        adapter_owner = source_client.adapter_cleanup_owner

        def owns_session() -> bool:
            try:
                return (
                    self.is_active
                    and self._state.transport_terminal is None
                    and (dap_generation is None or self._stopping_dap_run != dap_generation)
                    and self._state.process_id == pid
                    and self._state.activity_epoch is activity_epoch
                    and self._active_dap_run is dap_generation
                    and self._client is source_client
                    and self._provider_target is target
                    and target[1].is_signaled() is False
                    and source_client._active_run_for_generation(dap_generation) is dap_run
                    and source_client.adapter_cleanup_owner is adapter_owner
                )
            except Exception:
                return False

        self._provider_text_operations[identity] = operation

        def on_dispatch() -> None:
            if (
                operation.released
                or self._provider_text_operations.get(identity) is not operation
                or not owns_session()
                or binding.is_signaled() is not False
            ):
                raise RuntimeError("provider_dispatch_refused")
            operation.dispatched = True

        async def receive() -> dict[str, Any]:
            try:
                result = await provider_text.run_provider_text(
                    binding=binding,
                    selector=dict(selector),
                    text=text,
                    on_dispatch=on_dispatch,
                )
                return provider_text.sanitize_result(result)
            except asyncio.CancelledError:
                raise
            except Exception:
                return (
                    provider_text.unknown()
                    if operation.dispatched
                    else provider_text.blocked("provider_unavailable")
                )

        task = asyncio.create_task(receive())
        operation.task = task
        self._provider_text_receivers.add(task)
        task.add_done_callback(lambda _task: self._finish_provider_text(operation))
        try:
            result = await asyncio.shield(task)
            if result["effect_state"] == "completed" and not owns_session():
                return {
                    "status": "FAIL",
                    "effect_state": "completed",
                    "verified": False,
                    "reason": "provider_session_changed",
                }
            return result
        except asyncio.CancelledError:
            if operation.dispatched:
                operation.outcome = provider_text.unknown()
            else:
                self._release_provider_text(operation)
                task.cancel()
            raise

    def _create_session_state(self, state: DebugState = DebugState.IDLE) -> SessionState:
        session_state = SessionState(state=state)
        previous_state = getattr(self, "_state", None)
        if previous_state is not None:
            session_state.unconfirmed_attach_pids = list(previous_state.unconfirmed_attach_pids)
            session_state.unconfirmed_attach_omitted = previous_state.unconfirmed_attach_omitted
        session_state.output_buffer = _ResourceOutputBuffer(self._on_output_buffer_cleared)
        return session_state

    def _record_unconfirmed_attach(self, requested_pid: int) -> None:
        observations = self._state.unconfirmed_attach_pids
        if len(observations) == 8:
            del observations[0]
            self._state.unconfirmed_attach_omitted += 1
        observations.append(requested_pid)
        self._publish_resource_updates(STATE_URI)

    def _on_output_buffer_cleared(self) -> None:
        self._output_bytes = 0
        self._publish_resource_updates(OUTPUT_URI)

    def _restore_foreground_if_safe(self, saved_hwnd: int | None) -> bool:
        """Restore foreground if the debuggee owns it; return whether retries may continue."""
        if not saved_hwnd:
            return False

        debuggee_pid = self._state.process_id
        if debuggee_pid is None:
            logger.info("[launch] stealth foreground restore waiting for process id")
            return True

        current_hwnd = get_foreground_window()
        if current_hwnd == saved_hwnd:
            return True

        current_pid = get_window_process_id(current_hwnd)
        if current_pid is None:
            logger.info("[launch] stealth foreground restore waiting for foreground owner")
            return True

        if current_pid != debuggee_pid:
            logger.info(
                "[launch] stealth foreground restore skipped; foreground moved to pid=%s",
                current_pid,
            )
            return False

        restored = restore_foreground_window(saved_hwnd)
        logger.info(
            "[launch] stealth foreground restore hwnd=%s restored=%s",
            saved_hwnd,
            restored,
        )
        return True

    async def _restore_foreground_after_stealth_launch(self, saved_hwnd: int | None) -> None:
        for delay_seconds in (0.0, 0.05, 0.2, 0.5, 1.0, 1.5, 2.0):
            if delay_seconds:
                await asyncio.sleep(delay_seconds)

            worker = asyncio.create_task(
                asyncio.to_thread(self._restore_foreground_if_safe, saved_hwnd)
            )
            self._stealth_foreground_restore_worker = worker
            try:
                keep_restoring = await asyncio.shield(worker)
            except asyncio.CancelledError:
                await asyncio.shield(worker)
                raise
            finally:
                if self._stealth_foreground_restore_worker is worker:
                    self._stealth_foreground_restore_worker = None

            if not keep_restoring:
                return

    def _finish_stealth_foreground_restore_task(self, task: asyncio.Task[None]) -> None:
        if self._stealth_foreground_restore_task is task:
            self._stealth_foreground_restore_task = None

    def _finish_stealth_foreground_restore_join_task(self, task: asyncio.Task[None]) -> None:
        if self._stealth_foreground_restore_join_task is task:
            self._stealth_foreground_restore_join_task = None

    async def _cancel_and_join_stealth_foreground_restore(
        self,
        outer: asyncio.Task[None] | None,
        worker: asyncio.Task[bool] | None,
    ) -> None:
        if outer is not None and not outer.done():
            outer.cancel()

        try:
            if worker is not None:
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    if not worker.cancelled():
                        raise
                except Exception as exc:
                    logger.debug("[launch] stealth foreground worker ended during join: %s", exc)

            if outer is not None:
                try:
                    await asyncio.shield(outer)
                except asyncio.CancelledError:
                    if not outer.cancelled():
                        raise
                except Exception as exc:
                    logger.debug("[launch] stealth foreground task ended during join: %s", exc)
        finally:
            if self._stealth_foreground_restore_worker is worker and (
                worker is None or worker.done()
            ):
                self._stealth_foreground_restore_worker = None
            if self._stealth_foreground_restore_task is outer and (outer is None or outer.done()):
                self._stealth_foreground_restore_task = None

    async def wait_for_pending_stealth_foreground_restore(self) -> bool:
        """Wait for active foreground restore work without canceling future retries."""
        join_task = getattr(self, "_stealth_foreground_restore_join_task", None)
        if join_task is not None and not join_task.done():
            await asyncio.shield(join_task)
            return True

        worker = self._stealth_foreground_restore_worker
        outer = self._stealth_foreground_restore_task
        if outer is not None and not outer.done():
            try:
                await asyncio.shield(outer)
            except asyncio.CancelledError:
                if not outer.cancelled():
                    raise
            except Exception as exc:
                logger.debug("[launch] stealth foreground task ended during observation: %s", exc)
            finally:
                if self._stealth_foreground_restore_task is outer and outer.done():
                    self._stealth_foreground_restore_task = None
                if (
                    worker is not None
                    and self._stealth_foreground_restore_worker is worker
                    and worker.done()
                ):
                    self._stealth_foreground_restore_worker = None
            return True

        if worker is None:
            return False

        worker_was_pending = not worker.done()
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            if not worker.cancelled():
                raise
        except Exception as exc:
            logger.debug("[launch] stealth foreground worker ended during observation: %s", exc)
        finally:
            if self._stealth_foreground_restore_worker is worker and worker.done():
                self._stealth_foreground_restore_worker = None
        return worker_was_pending

    async def cancel_pending_stealth_foreground_restore(self) -> bool:
        """Join launch-owned foreground work before another foreground mutation."""
        join_task = getattr(self, "_stealth_foreground_restore_join_task", None)
        restore_was_pending = join_task is not None and not join_task.done()
        if not restore_was_pending:
            outer = self._stealth_foreground_restore_task
            worker = self._stealth_foreground_restore_worker
            if outer is None and worker is None:
                return False
            restore_was_pending = (outer is not None and not outer.done()) or (
                worker is not None and not worker.done()
            )
            join_task = asyncio.create_task(
                self._cancel_and_join_stealth_foreground_restore(outer, worker)
            )
            self._stealth_foreground_restore_join_task = join_task
            join_task.add_done_callback(self._finish_stealth_foreground_restore_join_task)

        if join_task is None:
            return False
        await asyncio.shield(join_task)
        return restore_was_pending

    async def _cancel_stealth_foreground_restore_task(self) -> None:
        await self.cancel_pending_stealth_foreground_restore()

    @property
    def state(self) -> SessionState:
        """Get current session state."""
        return self._state

    def activity_snapshot(self) -> DebuggeeActivitySnapshot:
        """Capture bounded activity counters without retained payload traversal."""
        state = self._state
        tracepoints = self._tracepoint_manager
        return DebuggeeActivitySnapshot(
            epoch=state.activity_epoch,
            captured_at=time.monotonic(),
            state=state.state,
            exec_state=(
                "unknown" if state.execution_outcome_unknown
                else derive_exec_state(state.state, state.stop_reason)
            ),
            stop_reason=state.stop_reason,
            debuggee_pid=state.process_id,
            continued_events=state.continued_events,
            stopped_events=state.stopped_events,
            step_stops=state.step_stops,
            output_events=state.output_sequence,
            module_new_events=state.module_new_events,
            module_changed_events=state.module_changed_events,
            module_removed_events=state.module_removed_events,
            trace_entries=tracepoints.append_generation if tracepoints is not None else 0,
        )

    def _begin_debuggee_epoch(
        self,
        *,
        lifecycle_state: DebugState | None = None,
    ) -> None:
        """Replace per-debuggee state before a new adapter or debuggee generation."""
        self._clear_provider_target()
        next_lifecycle_state = self._state.state if lifecycle_state is None else lifecycle_state
        self._state = self._create_session_state(next_lifecycle_state)
        self._output_bytes = 0
        self._execution_event.clear()
        self._publish_resource_updates(STATE_URI, THREADS_URI, OUTPUT_URI)

    @property
    def client(self) -> DAPClient:
        """Access the underlying DAP client."""
        return self._client

    @property
    def breakpoints(self) -> BreakpointRegistry:
        """Get breakpoint registry."""
        return self._breakpoints

    @property
    def process_registry(self) -> ProcessRegistry:
        """Get process registry for tracking spawned processes."""
        return self._process_registry

    @property
    def runtime_smoke(self) -> RuntimeSmokeSession:
        """Get runtime smoke state owned by this session."""
        return self._runtime_smoke

    @property
    def hygiene(self) -> RuntimeHygieneService:
        """Get runtime smoke hygiene service."""
        return self._hygiene

    @property
    def instrumentation(self) -> InstrumentationGroupService:
        """Get runtime smoke instrumentation group service."""
        return self._instrumentation

    @property
    def output_assertions(self) -> OutputAssertionService:
        """Get runtime smoke output assertion service."""
        return self._output_assertions

    @property
    def temp_manager(self) -> SessionTempManager:
        """Get session temp file manager."""
        return self._temp_manager

    @property
    def session_id(self) -> str | None:
        """Get current session identifier for temp dir isolation."""
        return self._session_id

    @property
    def stealth_mode(self) -> bool:
        """Whether the current launch avoids foreground-stealing UI actions."""
        return self._stealth_mode

    @stealth_mode.setter
    def stealth_mode(self, value: bool) -> None:
        """Set whether UI operations should avoid foreground-stealing actions."""
        self._stealth_mode = value

    @property
    def is_active(self) -> bool:
        """Check if session is active."""
        return self._state.state not in (DebugState.IDLE, DebugState.TERMINATED)

    @property
    def project_path(self) -> str | None:
        """Get project path scope."""
        return self._project_path

    def set_project_path(self, project_path: str | None) -> None:
        """Set project path scope dynamically.

        This allows updating the project path after initialization,
        e.g., when MCP client provides roots.

        Args:
            project_path: New project path, or None to disable scope checking
        """
        self._project_path = os.path.abspath(project_path) if project_path else None
        logger.debug(f"Project path updated to: {self._project_path}")

    @property
    def last_build_result(self) -> BuildResult | None:
        """Get last build result."""
        return self._last_build_result

    async def clear_build_result(self) -> None:
        """Clear prior diagnostics before validating an authorized pre-build request."""
        async with self._lifecycle_lock:
            self._last_build_result = None

    @property
    def netcoredbg_path(self) -> str:
        """Get netcoredbg executable path."""
        return self._client.netcoredbg_path

    @property
    def last_version_warning(self) -> str | None:
        """Get last dbgshim version mismatch warning."""
        return self._last_version_warning

    def check_dbgshim_compatibility(self, program: str) -> str | None:
        """Check if dbgshim.dll version is compatible with target runtime.

        Args:
            program: Path to the program being debugged

        Returns:
            Warning message if versions don't match, None if compatible
        """
        try:
            result = check_version_compatibility(program, self.netcoredbg_path)
            if not result.compatible and result.warning:
                logger.warning(f"[VERSION MISMATCH] {result.warning}")
                self._last_version_warning = result.warning
                return result.warning
            elif result.target_version and result.dbgshim_version:
                logger.info(
                    f"Version check: target .NET {result.target_version.major}, "
                    f"dbgshim v{result.dbgshim_version}"
                )
            self._last_version_warning = None
            return None
        except Exception as e:
            logger.debug(f"Version compatibility check failed: {e}")
            return None

    def validate_path(self, path: str, must_exist: bool = False) -> str:
        """Canonicalize a path relative to process CWD and optionally require existence."""
        logger.debug(f"[validate_path] resolving: {path}")
        abs_path = os.path.realpath(path)
        logger.debug(f"[validate_path] resolved to: {abs_path}")

        # Check existence if required
        if must_exist and not os.path.exists(abs_path):
            raise ValueError(f"Path does not exist: {path}")

        return abs_path

    def validate_program(self, program: str, must_exist: bool = True) -> str:
        """Validate program is a .NET assembly.

        For .NET 6+ apps (WPF/WinForms), automatically resolves .exe to .dll
        to avoid assembly name conflicts. .NET 6+ creates both:
        - App.exe (native host/launcher)
        - App.dll (managed assembly with actual code)

        Debugging the .exe causes "deps.json conflict" errors because the runtime
        finds both assemblies with the same name. The .dll is the correct target.

        Args:
            program: Path to program (.dll or .exe)
            must_exist: If True (default), raises if file doesn't exist.
                        Set to False when pre_build will create the file.

        Returns:
            Absolute path to program (resolved to .dll if applicable)

        Raises:
            ValueError: If program is invalid or does not exist when required
        """
        path = self.validate_path(program, must_exist=must_exist)
        ext = os.path.splitext(path)[1].lower()
        if ext not in (".dll", ".exe"):
            raise ValueError(f"Program must be .NET assembly (.dll/.exe): {program}")

        # Smart resolution: .exe → .dll for .NET 6+ apps
        # Only resolve if files exist (skip for pre_build case where must_exist=False)
        if ext == ".exe" and must_exist:
            dll_path = os.path.splitext(path)[0] + ".dll"
            if os.path.isfile(dll_path):
                # Check for .NET 6+ markers (runtimeconfig.json indicates SDK-style project)
                runtimeconfig = os.path.splitext(path)[0] + ".runtimeconfig.json"
                if os.path.isfile(runtimeconfig):
                    logger.info(
                        f"Resolved .exe to .dll for .NET 6+ debugging: "
                        f"{os.path.basename(path)} → {os.path.basename(dll_path)}"
                    )
                    return os.path.realpath(dll_path)

        return path

    def validate_program_for_project_root(
        self,
        program: str,
        project_root: str,
    ) -> str:
        """Validate an existing launch target using project_root as the relative-path base."""
        if not project_root:
            raise ValueError("Resolved project root is required for launch inspection")

        root_real = os.path.realpath(project_root)
        if not os.path.isdir(root_real):
            raise ValueError(f"Resolved project root does not exist: {project_root}")

        candidate = program if os.path.isabs(program) else os.path.join(root_real, program)
        program_real = os.path.realpath(candidate)
        if not os.path.isfile(program_real):
            raise ValueError(f"Program path does not exist: {program}")

        extension = os.path.splitext(program_real)[1].lower()
        if extension not in (".dll", ".exe"):
            raise ValueError(f"Program must be .NET assembly (.dll/.exe): {program}")

        effective_program = program_real
        if extension == ".exe":
            base_path = os.path.splitext(program_real)[0]
            dll_path = f"{base_path}.dll"
            runtimeconfig_path = f"{base_path}.runtimeconfig.json"
            if os.path.isfile(dll_path) and os.path.isfile(runtimeconfig_path):
                effective_program = os.path.realpath(dll_path)
        return effective_program

    def set_resource_update_callback(
        self,
        callback: Callable[[tuple[str, ...]], Awaitable[None]],
    ) -> None:
        """Set the one MCP-session callback used by asynchronous DAP mutations."""
        self._resource_update_callback = callback

    def resource_update_revision(self, uri: str) -> int:
        """Return the monotonic mutation revision for one public resource."""
        return self._resource_update_revisions.get(uri, 0)

    def _breakpoint_resource_snapshot(self) -> BreakpointResourceSnapshot:
        """Capture exactly the fields serialized by debug://breakpoints."""
        return tuple(
            (file_path, bp.line, bp.dap_line, bp.condition, bp.verified)
            for file_path, breakpoints in sorted(self._breakpoints.get_all().items())
            for bp in breakpoints
        )

    def _publish_breakpoints_if_changed(self, before: BreakpointResourceSnapshot) -> None:
        if before != self._breakpoint_resource_snapshot():
            self._publish_resource_updates(BREAKPOINTS_URI)

    def resource_update_live_task_count(self) -> int:
        """Return the number of in-flight per-URI resource update delivery tasks."""
        return sum(1 for task in self._resource_update_tasks.values() if not task.done())

    def _publish_resource_updates(self, *uris: str) -> None:
        ordered_uris = tuple(dict.fromkeys(uris))
        if not ordered_uris:
            return

        for uri in ordered_uris:
            self._resource_update_revisions[uri] = self._resource_update_revisions.get(uri, 0) + 1

        callback = self._resource_update_callback
        if callback is None:
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        for uri in ordered_uris:
            existing = self._resource_update_tasks.get(uri)
            if existing is not None and not existing.done():
                # Coalesce: one live task per URI; deliver latest revision when free.
                self._resource_update_coalesce.add(uri)
                continue

            self._resource_update_coalesce.discard(uri)
            task = loop.create_task(self._deliver_resource_update(uri, callback))
            self._resource_update_tasks[uri] = task
            task.add_done_callback(self._finish_resource_update_task)

    async def _deliver_resource_update(
        self,
        uri: str,
        callback: Callable[[tuple[str, ...]], Awaitable[None]],
    ) -> None:
        """Deliver one URI, re-running while coalesce marks arrive during a blocked send."""
        while True:
            await callback((uri,))
            if uri not in self._resource_update_coalesce:
                return
            self._resource_update_coalesce.discard(uri)
            if self._resource_update_callback is None:
                return

    def _finish_resource_update_task(self, task: asyncio.Task[None]) -> None:
        for uri, tracked in list(self._resource_update_tasks.items()):
            if tracked is task:
                if self._resource_update_tasks.get(uri) is task:
                    del self._resource_update_tasks[uri]
                break
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.warning("Resource update callback failed: %s", error)

    async def close_resource_update_notifications(self) -> None:
        """Stop manager-owned update tasks before the MCP transport becomes terminal."""
        self._resource_update_callback = None
        self._resource_update_coalesce.clear()
        tasks = tuple(self._resource_update_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._resource_update_tasks.clear()

    def on_state_change(self, listener: Callable[[DebugState], None]) -> None:
        """Register state change listener."""
        self._state_listeners.append(listener)

    def _set_state(self, new_state: DebugState) -> None:
        """Update state and notify listeners."""
        if new_state in (DebugState.IDLE, DebugState.TERMINATED):
            self._reap_provider_operations()
            self._clear_provider_target()
        old_state = self._state.state
        self._state.state = new_state
        if old_state != new_state:
            logger.info(f"State changed: {old_state.value} -> {new_state.value}")
            for listener in self._state_listeners:
                try:
                    listener(new_state)
                except Exception:
                    logger.exception("State listener error")
            self._publish_resource_updates(STATE_URI, THREADS_URI)

    def begin_applying_changes(self) -> DebugState:
        """Enter EnC apply state and return the previous state."""
        previous_state = self._state.state
        self._set_state(DebugState.APPLYING_CHANGES)
        return previous_state

    def finish_applying_changes(self, previous_state: DebugState) -> None:
        """Restore state after EnC apply if the session is still applying changes."""
        if self._state.state == DebugState.APPLYING_CHANGES:
            self._set_state(previous_state)

    async def start(self) -> None:
        """Start one manager-issued adapter generation and initialize DAP."""

        async with self._lifecycle_lock:
            await self._start_locked()

    async def _start_locked(self, *, env: dict[str, str | None] | None = None) -> None:
        """Start one adapter generation while the lifecycle gate excludes pre-build work.

        The manager binds the generation and terminal sink before awaiting
        process startup. That ordering closes the early-EOF window: even an
        eagerly scheduled observer can only publish facts for the already
        active manager generation.
        """

        if self._client.is_running:
            return
        await self._reconcile_retained_owner_before_admission_locked()
        self._initialized_event.clear()
        if self._state.state == DebugState.TERMINATED:
            self._begin_debuggee_epoch(lifecycle_state=DebugState.IDLE)

        self._register_event_handlers()
        self._dap_generation_counter += 1
        generation = self._dap_generation_counter
        self._active_dap_run = generation
        self._stopping_dap_run = None
        self._debuggee_mode = None
        self._state.transport_terminal = None

        if os.name == "nt":
            self._windows_adapter_admission_generation = generation
        try:
            if env is None:
                returned_generation = await self._client.start(generation=generation)
            else:
                returned_generation = await self._client.start(generation=generation, env=env)
        except Exception:
            if self._active_dap_run == generation:
                self._active_dap_run = None
            raise
        finally:
            if self._windows_adapter_admission_generation == generation:
                self._windows_adapter_admission_generation = None

        self._register_adapter_cleanup(self._client, generation)
        if returned_generation != generation:
            owner = self._client.adapter_owner
            expected_owner = owner if isinstance(owner, OwnedProcessRef) else None
            if expected_owner is not None:
                receipt = await self._client.stop(expected_owner=expected_owner)
            else:
                receipt = await self._client.stop()
            if self._owner_receipt_releases_generation(receipt, expected_owner=expected_owner):
                self._active_dap_run = None
                self._release_generation_owner(generation)
                self._forget_generation_observations(generation)
            raise RuntimeError("DAP client returned a mismatched adapter generation")
        if self._state.state == DebugState.TERMINATED:
            owner = self._client.adapter_owner
            expected_owner = owner if isinstance(owner, OwnedProcessRef) else None
            if expected_owner is not None:
                receipt = await self._client.stop(expected_owner=expected_owner)
            else:
                receipt = await self._client.stop()
            if self._owner_receipt_releases_generation(receipt, expected_owner=expected_owner):
                if self._active_dap_run == generation:
                    self._active_dap_run = None
                    self._release_generation_owner(generation)
                    self._forget_generation_observations(generation)
            raise RuntimeError("netcoredbg terminated during startup")

        adapter_pid = self._client.adapter_pid
        if adapter_pid is not None:
            self._observe_process(adapter_pid, "netcoredbg", generation=generation)

        self._set_state(DebugState.INITIALIZING)
        await self._client.initialize()
        logger.info("DAP initialized, waiting for initialized event...")

    def _observe_process(
        self, pid: int, role: str, *, generation: object | None, program: str | None = None
    ) -> None:
        observation = self._process_registry.observe(
            pid, role, generation=generation, program=program, session_id=self._session_id
        )
        self._registry_observations.setdefault(generation, []).append(observation)

    def _forget_generation_observations(self, generation: object | None) -> None:
        for observation in self._registry_observations.pop(generation, ()):
            self._process_registry.forget(observation)

    def _release_drained_attach_owner(self, generation: object | None, receipt: object) -> None:
        owner = self._client.adapter_owner
        if not isinstance(owner, OwnedProcessRef) or not isinstance(receipt, OwnerDrainReceipt):
            return
        if not self._owner_receipt_releases_generation(receipt, expected_owner=owner):
            return
        self._release_generation_owner(generation)
        observations = self._registry_observations.get(generation, [])
        retained = []
        for observation in observations:
            if observation.role == "netcoredbg":
                self._process_registry.forget(observation)
            else:
                retained.append(observation)
        self._registry_observations[generation] = retained

    def _release_generation_owner(self, generation: object | None) -> None:
        token = self._registry_owner_tokens.pop(generation, None)
        if token is not None:
            self._process_registry.release_owner(token)

    def _terminate_on_disconnect(self, generation: object | None) -> bool:
        return self._debuggee_mode != (generation, "attach")

    def _bind_debuggee_mode(self, generation: object | None, mode: str) -> None:
        if self._debuggee_mode is not None and self._debuggee_mode[0] == generation:
            raise RuntimeError("Stop the previous launch or attach before selecting another target")
        self._debuggee_mode = (generation, mode)

    def _register_adapter_cleanup(self, source_client: DAPClient, generation: object) -> None:
        owner = source_client.adapter_cleanup_owner
        if owner is None:
            return

        async def cleanup() -> CleanupOutcome:
            async with self._lifecycle_lock:
                if self._registry_owner_tokens.get(generation) is not token:
                    return CleanupOutcome(complete=True)
                if generation in self._retained_posix_attach:
                    result = await owner.observe_passive()
                    return CleanupOutcome(
                        False,
                        error=("POSIX attached adapter exited, but guardian group cleanup "
                               f"is unconfirmed (adapter exit={result.root_returncode})"),
                    )
                if (
                    self._client is not source_client
                    or self._active_dap_run != generation
                    or source_client.adapter_cleanup_owner is not owner
                ):
                    return CleanupOutcome(False, error="Stale adapter cleanup generation")
                root_was_running = owner.returncode is None
                await self._stop_locked()
                result = source_client.adapter_cleanup_result
                # POSIX group cleanup reports exit status, not the root's exit cause.
                root_terminated = (
                    isinstance(result, OwnerDrainReceipt)
                    and result.root_was_forced is True
                    and result.root_returncode is not None
                )
                return CleanupOutcome(
                    complete=True,
                    terminated=int(root_was_running and root_terminated),
                )

        token = self._process_registry.register_owner(
            generation=generation, owner=owner, cleanup=cleanup
        )
        self._registry_owner_tokens[generation] = token

    def _register_event_handlers(self) -> None:
        """Register DAP events and bind one terminal sink to this client."""

        bound_client = self._client
        set_terminal_handler = getattr(bound_client, "set_transport_terminal_handler", None)
        if callable(set_terminal_handler):
            set_terminal_handler(
                lambda terminal, client=bound_client: self._on_transport_terminal(client, terminal)
            )
        if self._event_handlers_registered:
            return

        self._client.on_event(Events.INITIALIZED, self._on_initialized)
        self._client.on_event(Events.STOPPED, self._on_stopped)
        self._client.on_event(Events.CONTINUED, self._on_continued)
        self._client.on_event(Events.TERMINATED, self._on_terminated)
        self._client.on_event(Events.EXITED, self._on_exited)
        self._client.on_event(Events.OUTPUT, self._on_output)
        self._client.on_event(Events.THREAD, self._on_thread)
        self._client.on_event(
            Events.PROCESS,
            lambda event: self._on_process(event) if self._client is bound_client else None,
        )
        self._client.on_event(Events.BREAKPOINT, self._on_breakpoint)
        self._client.on_event(Events.MODULE, self._on_module)
        self._client.on_event(Events.CAPABILITIES, self._on_capabilities)
        self._client.on_event(Events.INVALIDATED, self._on_invalidated)
        self._client.on_event(Events.LOADED_SOURCE, self._on_loaded_source)
        self._client.on_event(Events.PROGRESS_START, self._on_progress_start)
        self._client.on_event(Events.PROGRESS_UPDATE, self._on_progress_update)
        self._client.on_event(Events.PROGRESS_END, self._on_progress_end)
        self._client.on_event(Events.MEMORY, self._on_memory)
        self._event_handlers_registered = True

    def _on_transport_terminal(
        self,
        source_client: DAPClient,
        terminal: DapTransportTerminal,
    ) -> None:
        """Apply one current-generation terminal fact to public session state.

        Four dispositions are possible: apply an unrequested terminal outcome,
        record facts during an explicit stop, ignore a stale client/generation,
        or ignore a duplicate publication. Process and stream cleanup stay in
        `DAPClient`; this method owns only session policy and resource state.
        """

        if source_client is not self._client:
            return
        active_generation = self._active_dap_run
        if active_generation is not None and terminal.generation != active_generation:
            return
        if self._state.transport_terminal is not None:
            return
        if active_generation is None:
            self._active_dap_run = terminal.generation

        if self._debuggee_mode == (terminal.generation, "attach"):
            self._release_drained_attach_owner(
                terminal.generation, source_client.adapter_cleanup_result
            )
        else:
            self._forget_generation_observations(terminal.generation)
        last_event_seq: int | None = None
        last_event_name: str | None = None
        if terminal.last_dap_event is not None:
            last_event_seq, last_event_name = terminal.last_dap_event

        stderr_tail, stderr_tail_truncated = sanitize_terminal_tail(terminal.stderr_tail)

        self._state.transport_terminal = TransportTerminalSummary(
            first_observed_signal=terminal.first_trigger.value,
            adapter_pid=terminal.adapter_pid,
            process_exited=terminal.process_exited,
            adapter_return_code=terminal.returncode,
            protocol_terminated=terminal.protocol_terminated,
            debuggee_exit_code=terminal.debuggee_exit_code,
            stdout_eof=terminal.stdout_eof,
            last_dap_event_seq=last_event_seq,
            last_dap_event_name=last_event_name,
            last_dap_event_body_preview=terminal.last_dap_event_body_preview,
            stderr_tail=stderr_tail,
            stderr_truncated=terminal.stderr_truncated or stderr_tail_truncated,
            stderr_drained=terminal.stderr_drained,
            reader_error=terminal.reader_error,
            cleanup_outcome=terminal.cleanup_outcome.value,
        )
        if terminal.debuggee_exit_code is not None and self._state.exit_code is None:
            self._state.exit_code = terminal.debuggee_exit_code

        self._state.execution_outcome_unknown = (
            self._debuggee_mode == (terminal.generation, "attach")
            and terminal.debuggee_exit_code is None
        )
        if self._stopping_dap_run == terminal.generation:
            if self._debuggee_mode == (terminal.generation, "attach"):
                self._publish_resource_updates(STATE_URI, THREADS_URI)
            return
        self._set_state(DebugState.TERMINATED)
        self._execution_event.set()

    def _require_live_dap_generation(self, generation: object | None, operation: str) -> None:
        """Reject a lifecycle handoff after its adapter generation terminalizes."""
        # DAP request completion is not state authority: finalization can publish
        # a manager-owned terminal fact while launch or attach awaits a response.
        # Fence both the terminal record and generation identity immediately
        # before RUNNING so an old or terminal transport cannot revive the session.
        if self._state.transport_terminal is not None or (
            generation is not None and self._active_dap_run != generation
        ):
            raise RuntimeError(f"netcoredbg terminated during {operation}")

    def _on_initialized(self, event: DAPEvent) -> None:
        """Handle initialized event."""
        InitializedEventBody.from_dict(event.body)
        logger.info("DAP adapter initialized")
        self._initialized_event.set()

    def _on_stopped(self, event: DAPEvent) -> None:
        """Handle stopped event."""
        body = StoppedEventBody.from_dict(event.body)
        self._state.stopped_events += 1
        # A stop preceding an execution reply cannot resolve that request.
        for token, acknowledged in list(self._state._enc_execution_pending.items()):
            if acknowledged:
                del self._state._enc_execution_pending[token]
        if body.reason.value == "step":
            self._state.step_stops += 1
        self._state.last_stop_at = time.monotonic()
        self._state.current_thread_id = body.thread_id
        self._state.stop_reason = body.reason.value
        self._state.stop_description = body.description
        self._state.stop_text = body.text
        logger.info(f"Stopped: reason={body.reason.value}, thread={body.thread_id}")

        # For breakpoint stops with an active tracepoint manager, defer the STOPPED
        # state notification until after we confirm it is not a tracepoint hit.
        # Tracepoint hits are transparent to callers — they resume automatically and
        # must NOT surface as STOPPED events.
        if (
            body.reason.value == "breakpoint"
            and body.thread_id is not None
            and getattr(self, "_tracepoint_manager", None) is not None
        ):
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._update_hit_count(body.thread_id))
                loop.create_task(
                    self._check_tracepoint(body.thread_id, self._trace_stop_token())
                )
            except RuntimeError:
                # No running event loop (test environment) — fall through to normal stop.
                self._set_state(DebugState.STOPPED)
                self._execution_event.set()
        else:
            self._set_state(DebugState.STOPPED)
            self._execution_event.set()
            # Still schedule hit counting for non-tracepoint breakpoint stops
            if body.reason.value == "breakpoint" and body.thread_id is not None:
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self._update_hit_count(body.thread_id))
                except RuntimeError:
                    pass

    def _trace_stop_token(self) -> tuple[SessionState, int, int, int, object | None]:
        return (
            self._state,
            self._state.stopped_events,
            self._state.continued_events,
            self._execution_revision,
            self._active_dap_run,
        )

    def _trace_stop_is_current(
        self, token: tuple[SessionState, int, int, int, object | None]
    ) -> bool:
        state, stopped, continued, execution, generation = token
        return (
            self._state is state
            and state.stopped_events == stopped
            and state.continued_events == continued
            and self._execution_revision == execution
            and self._active_dap_run == generation
            and self._stopping_dap_run is None
            and state.transport_terminal is None
            and state.exit_code is None
            and not state.execution_outcome_unknown
            and state.state != DebugState.TERMINATED
        )

    def _publish_trace_stop(
        self, token: tuple[SessionState, int, int, int, object | None]
    ) -> None:
        if self._trace_stop_is_current(token):
            self._set_state(DebugState.STOPPED)
            self._execution_event.set()

    def _publish_trace_outcome_unknown(
        self, token: tuple[SessionState, int, int, int, object | None]
    ) -> None:
        if self._trace_stop_is_current(token):
            self._state.execution_outcome_unknown = True
            self._state.current_frame_id = None
            self._execution_event.set()
            self._publish_resource_updates(STATE_URI)

    async def _check_tracepoint(
        self,
        thread_id: int,
        token: tuple[SessionState, int, int, int, object | None] | None = None,
    ) -> None:
        """Resolve a stopped event without resuming a newer or ambiguous stop."""
        token = token or self._trace_stop_token()
        try:
            await asyncio.wait_for(
                self._check_tracepoint_inner(thread_id, token), timeout=5.0
            )
        except asyncio.CancelledError:
            self._publish_trace_stop(token)
            raise
        except asyncio.TimeoutError:
            logger.warning("Tracepoint check timed out")
            self._publish_trace_stop(token)
        except Exception as e:
            logger.warning("Tracepoint check failed: %s", e)
            self._publish_trace_stop(token)

    async def _check_tracepoint_inner(
        self,
        thread_id: int,
        token: tuple[SessionState, int, int, int, object | None] | None = None,
    ) -> None:
        token = token or self._trace_stop_token()
        manager = self._tracepoint_manager
        revision = self._breakpoint_revision
        if (manager is None or self._pending_breakpoint_mutations
                or self._breakpoint_sync_unknown or not self._trace_stop_is_current(token)):
            self._publish_trace_stop(token)
            return

        frames = await self.get_stack_trace(thread_id=thread_id, levels=1)
        if not self._trace_stop_is_current(token):
            return
        if not frames or not frames[0].source or not frames[0].line:
            self._publish_trace_stop(token)
            return
        top = frames[0]
        source = top.source
        assert source is not None
        tp = manager.find_tracepoint_for_location(source, top.line)
        if tp is None or revision != self._breakpoint_revision:
            self._publish_trace_stop(token)
            return

        normalize = self._breakpoints._normalize_path
        trace_file = normalize(tp.file)
        frame_file = normalize(source)
        matches = [
            item
            for item in manager.tracepoints.values()
            if item.active
            and normalize(item.file) == trace_file
            and top.line in (item.line, item.dap_line)
        ]
        physical = self._breakpoints.get_for_file(tp.file)
        if not matches or any(
            not any(item.id in bp.tracepoint_owners for bp in physical)
            for item in matches
        ):
            self._publish_trace_stop(token)
            return

        def trace_is_current() -> bool:
            return (
                self._trace_stop_is_current(token)
                and revision == self._breakpoint_revision
                and not self._pending_breakpoint_mutations
                and not self._breakpoint_sync_unknown
                and self._tracepoint_manager is manager
                and all(item.active and item.id in manager.tracepoints for item in matches)
            )

        candidates = [
            (path, bp)
            for path, breakpoints in self._breakpoints.get_all().items()
            if normalize(path) in (trace_file, frame_file)
            or os.path.normcase(os.path.basename(path))
            == os.path.normcase(os.path.basename(source))
            for bp in breakpoints
            if (bp.user_owned or bp.group_owners) and top.line in (bp.line, bp.dap_line)
        ]
        has_user_breakpoint = bool(self._breakpoints.get_function_breakpoints())
        for path, bp in candidates:
            if has_user_breakpoint:
                break
            if bp.group_owners:
                has_user_breakpoint = True
                break
            if (
                normalize(path) != trace_file
                or frame_file != trace_file
                or not bp.tracepoint_owners
                or bp.line != tp.line
                or not bp.condition
                or bp.hit_condition
                or bp.log_message
            ):
                has_user_breakpoint = True
                break
            condition_admitted = False

            def admit_condition() -> bool:
                nonlocal condition_admitted
                condition_admitted = trace_is_current()
                return condition_admitted

            try:
                response = await self._client.evaluate(
                    bp.condition, top.id, admission=admit_condition
                )
            except BaseException:
                if condition_admitted:
                    self._publish_trace_outcome_unknown(token)
                raise
            if not self._trace_stop_is_current(token):
                return
            if (
                not response.success
                or response.body.get("type") != "bool"
                or response.body.get("result") != "false"
            ):
                has_user_breakpoint = True
                break

        if revision != self._breakpoint_revision or not matches:
            self._publish_trace_stop(token)
            return
        for item in matches:
            completed = await manager.on_tracepoint_hit(
                item,
                self,
                thread_id,
                has_user_breakpoint=True,
                top_frame=top,
                is_current=trace_is_current,
                on_uncertain=lambda: self._publish_trace_outcome_unknown(token),
            )
            if not self._trace_stop_is_current(token):
                return
            if not completed:
                self._publish_trace_stop(token)
                return
            if not trace_is_current():
                self._publish_trace_stop(token)
                return

        if has_user_breakpoint:
            self._publish_trace_stop(token)
            return

        admitted_revision: int | None = None

        def admit_continue() -> bool:
            nonlocal admitted_revision
            if not trace_is_current():
                return False
            self._execution_revision += 1
            admitted_revision = self._execution_revision
            return True

        try:
            response = await self._request_execution(
                lambda: self._client.continue_execution(thread_id, admission=admit_continue)
            )
        except BaseException:
            if admitted_revision is not None:
                state, stopped, continued, _, generation = token
                self._publish_trace_outcome_unknown(
                    (state, stopped, continued, admitted_revision, generation)
                )
            raise
        if not response.success and admitted_revision is not None:
            state, stopped, continued, _, generation = token
            self._publish_trace_stop((state, stopped, continued, admitted_revision, generation))

    def _resolve_hit_count_key(self, source: str, runtime_line: int) -> tuple[str, int]:
        """Map a runtime stop line back to the user-requested breakpoint line.

        DAP may report a stop at a compiler-adjusted line (e.g., inside async
        state-machine MoveNext frames). Hit counts are keyed by the
        user-requested line for stable list_breakpoints / get_stop_context
        lookups. Falls back to the runtime line when no matching breakpoint
        is found.
        """
        norm = self.breakpoints._normalize_path(source)
        for bp in self.breakpoints.get_for_file(source):
            if bp.line == runtime_line or bp.dap_line == runtime_line:
                return (norm, bp.line)
        return (norm, runtime_line)

    async def _update_hit_count(self, thread_id: int) -> None:
        """Fetch top frame and increment hit count for matching breakpoint."""
        try:
            frames = await asyncio.wait_for(
                self.get_stack_trace(thread_id=thread_id, levels=1),
                timeout=3.0,
            )
            if not frames:
                return
            top = frames[0]
            if top.source and top.line:
                # Use user-requested line as key for stable hit_count lookups.
                key = self._resolve_hit_count_key(top.source, top.line)
                self._state.hit_counts[key] = self._state.hit_counts.get(key, 0) + 1
                logger.debug("Hit count for %s: %d", key, self._state.hit_counts[key])
        except asyncio.TimeoutError:
            logger.debug("_update_hit_count timed out after 3s")
        except Exception:
            logger.debug("Could not update hit count", exc_info=True)

    def _on_continued(self, event: DAPEvent) -> None:
        """Handle continued event."""
        body = ContinuedEventBody.from_dict(event.body)
        self._state.continued_events += 1
        self._state.last_resume_at = time.monotonic()
        state_was_running = self._state.state == DebugState.RUNNING
        self._set_state(DebugState.RUNNING)
        if body.all_threads_continued:
            # All threads resumed — clear all stop-state
            self._state.current_thread_id = None
            self._state.current_frame_id = None
            self._state.stop_reason = None
            self._state.stop_description = None
            self._state.stop_text = None
        if state_was_running:
            self._publish_resource_updates(STATE_URI, THREADS_URI)

    def _on_terminated(self, event: DAPEvent) -> None:
        """Record DAP termination without bypassing transport finalization.

        `DAPClient` stores the protocol fact and requests the sole finalizer.
        The resulting immutable callback owns the one unrequested state change,
        so this handler cannot race EOF or process exit into a second outcome.
        """

        if self._provider_launch is not None:
            self._clear_provider_target()
        body = TerminatedEventBody.from_dict(event.body)
        if body.restart is not None:
            logger.info("Debug session reported termination with restart data")
        else:
            logger.info("Debug session reported protocol termination")

    def _on_exited(self, event: DAPEvent) -> None:
        """Retain the DAP debuggee exit code as a distinct protocol fact."""

        if self._provider_launch is not None:
            self._clear_provider_target()
        body = ExitedEventBody.from_dict(event.body)
        self._state.exit_code = body.exit_code
        self._publish_resource_updates(STATE_URI)
        self._execution_event.set()
        logger.info("Debuggee exited with code %s", self._state.exit_code)

    def _on_output(self, event: DAPEvent) -> None:
        """Handle output event."""

        body = OutputEventBody.from_dict(event.body)
        output = body.output

        # Truncate individual entries (security: prevent single large entry)
        if len(output) > MAX_OUTPUT_ENTRY:
            output = output[:MAX_OUTPUT_ENTRY] + "... [truncated]"

        self._state.output_sequence += 1
        entry = OutputEntry(
            text=output,
            category=body.category.value,
            sequence=self._state.output_sequence,
        )

        # Capture variablesReference if the adapter attached structured output
        var_ref = body.variables_reference
        if var_ref and var_ref > 0:
            entry.variables_reference = var_ref

        self._state.output_buffer.append(entry)
        self._output_bytes += len(output)

        # Trim buffer by byte size (security: prevent DoS)
        while self._output_bytes > MAX_OUTPUT_BYTES and self._state.output_buffer:
            removed = self._state.output_buffer.popleft()
            self._state.output_trimmed_before = max(
                self._state.output_trimmed_before,
                removed.sequence,
            )
            self._output_bytes -= len(removed.text)

        self._publish_resource_updates(OUTPUT_URI)

    def _on_thread(self, event: DAPEvent) -> None:
        """Handle thread event."""
        body = ThreadEventBody.from_dict(event.body)

        if body.reason.value == "exited":
            self._state.threads = [t for t in self._state.threads if t.id != body.thread_id]
            if self._state.current_thread_id == body.thread_id:
                self._state.current_thread_id = None
                self._state.current_frame_id = None
        # Note: "started" events are handled lazily via get_threads().
        if body.reason.value == "exited":
            self._publish_resource_updates(STATE_URI, THREADS_URI)
        else:
            self._publish_resource_updates(THREADS_URI)

    def _on_process(self, event: DAPEvent) -> None:
        """Handle process event."""
        launch = self._provider_launch
        if launch is not None:
            raw = event.body if isinstance(event.body, dict) else {}
            pid = raw.get("systemProcessId")
            if (
                launch.pid is not None or type(pid) is not int or pid <= 0
                or not isinstance(raw.get("name"), str) or not raw["name"]
                or raw.get("startMethod") != "launch"
                or raw.get("isLocalProcess") is not True
            ):
                self._clear_provider_target()
            else:
                launch.pid = pid
        body = ProcessEventBody.from_dict(event.body)
        pid = body.system_process_id
        name = body.name

        self._state.process_id = pid
        self._state.process_name = name
        self._publish_resource_updates(STATE_URI)

        if pid is not None:
            logger.info(f"Process started: PID={pid}, name={name or 'unknown'}")
            self._observe_process(pid, "debuggee", generation=self._active_dap_run, program=name)

    def _on_capabilities(self, event: DAPEvent) -> None:
        """Handle dynamic capabilities event."""
        body = CapabilitiesEventBody.from_dict(event.body)
        added, changed, total_before, total_after = self._client.update_capabilities(
            body.capabilities,
        )
        logger.info(
            "Capabilities updated: added=%s changed=%s total_before=%d total_after=%d",
            added,
            changed,
            total_before,
            total_after,
        )

    def _on_invalidated(self, event: DAPEvent) -> None:
        """Handle invalidated event."""
        body = InvalidatedEventBody.from_dict(event.body)
        previous = self._state.last_invalidation
        self._state.last_invalidation = body
        if previous is None or previous.to_dict() != body.to_dict():
            self._publish_resource_updates(STATE_URI)
        logger.info(
            "Invalidated: areas=%s threadId=%s stackFrameId=%s",
            body.areas,
            body.thread_id,
            body.stack_frame_id,
        )

    def _on_loaded_source(self, event: DAPEvent) -> None:
        """Handle loadedSource event."""
        body = LoadedSourceEventBody.from_dict(event.body)
        source = LoadedSource.from_source(body.source)
        key = self._loaded_source_key(source)

        if body.reason == "removed":
            if key in self._state.loaded_sources:
                del self._state.loaded_sources[key]
                self._publish_resource_updates(STATE_URI)
                logger.info("Loaded source removed: %s", key)
            else:
                logger.warning("Loaded source remove for unknown source: %s", key)
            return

        previous = self._state.loaded_sources.get(key)
        self._state.loaded_sources[key] = source
        if previous is None or previous.to_dict() != source.to_dict():
            self._publish_resource_updates(STATE_URI)
        logger.info("Loaded source %s: %s", body.reason, key)

    def _on_progress_start(self, event: DAPEvent) -> None:
        """Handle progressStart event."""
        body = ProgressStartEventBody.from_dict(event.body)
        self._state.active_progress[body.progress_id] = ProgressEntry(
            progress_id=body.progress_id,
            title=body.title,
            message=body.message,
            percentage=body.percentage,
            cancellable=body.cancellable,
        )
        self._publish_resource_updates(STATE_URI)
        logger.info("Progress started: %s %s", body.progress_id, body.title)

    def _on_progress_update(self, event: DAPEvent) -> None:
        """Handle progressUpdate event."""
        body = ProgressUpdateEventBody.from_dict(event.body)
        entry = self._state.active_progress.get(body.progress_id)
        if entry is None:
            logger.warning("Progress update for unknown progressId: %s", body.progress_id)
            return
        changed = False
        if body.message is not None and entry.message != body.message:
            entry.message = body.message
            changed = True
        if body.percentage is not None and entry.percentage != body.percentage:
            entry.percentage = body.percentage
            changed = True
        if changed:
            self._publish_resource_updates(STATE_URI)
        logger.debug("Progress updated: %s %s", body.progress_id, body.percentage)

    def _on_progress_end(self, event: DAPEvent) -> None:
        """Handle progressEnd event."""
        body = ProgressEndEventBody.from_dict(event.body)
        if body.progress_id not in self._state.active_progress:
            logger.warning("Progress end for unknown progressId: %s", body.progress_id)
            return
        del self._state.active_progress[body.progress_id]
        self._publish_resource_updates(STATE_URI)
        logger.info("Progress ended: %s", body.progress_id)

    def _on_memory(self, event: DAPEvent) -> None:
        """Handle memory event."""
        body = MemoryEventBody.from_dict(event.body)
        previous = self._state.last_memory_event
        self._state.last_memory_event = body
        if previous is None or previous.to_dict() != body.to_dict():
            self._publish_resource_updates(STATE_URI)
        logger.info(
            "Memory event: memoryReference=%s offset=%d count=%d",
            body.memory_reference,
            body.offset,
            body.count,
        )

    def _on_breakpoint(self, event: DAPEvent) -> None:
        """Handle breakpoint changed/added/removed events from adapter."""

        body = BreakpointEventBody.from_dict(event.body)
        logger.debug(f"Breakpoint event: reason={body.reason}, id={body.breakpoint_id}")

        if body.reason == "removed" and body.breakpoint_id is not None:
            # Remove breakpoint by ID from registry
            for file_path, bps in self.breakpoints.get_all().items():
                for bp in bps:
                    if bp.id == body.breakpoint_id:
                        if (bp.tracepoint_owners or bp.group_owners
                                or file_path in self._breakpoint_sync_pending
                                or file_path in self._breakpoint_sync_unknown):
                            manager = self._tracepoint_manager
                            if manager is not None:
                                for tp in manager.tracepoints.values():
                                    if tp.breakpoint_id == body.breakpoint_id:
                                        tp.breakpoint_id = None
                                        tp.dap_line = None
                            bp.verified = False
                            bp.id = None
                            bp.dap_line = None
                        else:
                            self.breakpoints.remove(file_path, bp.line)
                        self._breakpoint_revision += 1
                        self._publish_resource_updates(BREAKPOINTS_URI)
                        logger.info(
                            f"Breakpoint {body.breakpoint_id} removed by adapter"
                        )
                        return
        elif body.reason in ("changed", "new") and body.breakpoint_id is not None:
            # Update existing breakpoint's verified status; record DAP-adjusted line if changed.
            for file_path, bps in self.breakpoints.get_all().items():
                for bp in bps:
                    if bp.id == body.breakpoint_id:
                        old_value = (bp.verified, bp.dap_line)
                        bp.verified = body.verified
                        # Mirror BreakpointRegistry.update_from_dap: clear any
                        # stale adjustment when the adapter now reports the
                        # requested line, otherwise record the new adjustment.
                        if body.line is not None:
                            bp.dap_line = body.line if body.line != bp.line else None
                        # Propagate to any tracepoint whose underlying bp matches
                        mgr = getattr(self, "_tracepoint_manager", None)
                        if mgr is not None:
                            mgr.set_dap_line_for_breakpoint(
                                body.breakpoint_id, bp.dap_line
                            )
                        if old_value != (bp.verified, bp.dap_line):
                            self._breakpoint_revision += 1
                            self._publish_resource_updates(BREAKPOINTS_URI)
                        logger.debug(
                            f"Breakpoint {body.breakpoint_id} updated: "
                            f"verified={body.verified}, requested_line={bp.line}, "
                            f"dap_line={bp.dap_line}"
                        )
                        return
            # New breakpoint from adapter — log but don't create (we don't know the file)
            if body.reason == "new":
                logger.info(
                    f"Adapter reported new breakpoint {body.breakpoint_id} (not in our registry)"
                )

    def _on_module(self, event: DAPEvent) -> None:
        """Handle module load/change/unload events."""

        body = ModuleEventBody.from_dict(event.body)
        if body.reason == "new":
            self._state.module_new_events += 1
        elif body.reason == "changed":
            self._state.module_changed_events += 1
        elif body.reason == "removed":
            self._state.module_removed_events += 1
        logger.debug(f"Module event: reason={body.reason}, name={body.name}")

        changed = False
        if body.reason == "new":
            if all(module.id != body.module_id for module in self._state.modules):
                self._state.modules.append(
                    ModuleInfo(
                        id=body.module_id,
                        name=body.name,
                        path=body.path,
                        version=body.version,
                        is_optimized=body.is_optimized,
                        symbol_status=body.symbol_status,
                    )
                )
                changed = True
                logger.info(f"Module loaded: {body.name}")
        elif body.reason == "changed":
            for module in self._state.modules:
                if module.id == body.module_id:
                    previous = (
                        module.name,
                        module.path,
                        module.version,
                        module.is_optimized,
                        module.symbol_status,
                    )
                    module.name = body.name
                    module.path = body.path
                    module.version = body.version
                    module.is_optimized = body.is_optimized
                    module.symbol_status = body.symbol_status
                    changed = previous != (
                        module.name,
                        module.path,
                        module.version,
                        module.is_optimized,
                        module.symbol_status,
                    )
                    logger.debug(f"Module updated: {body.name}")
                    break
        elif body.reason == "removed":
            remaining = [module for module in self._state.modules if module.id != body.module_id]
            changed = len(remaining) != len(self._state.modules)
            self._state.modules = remaining
            if changed:
                logger.info(f"Module unloaded: {body.name}")

        if changed:
            self._publish_resource_updates(STATE_URI)

    @staticmethod
    def _loaded_source_key(source: LoadedSource) -> str:
        if source.path:
            key = os.path.normpath(source.path)
            key = key.lower() if os.name == "nt" else key
            return f"path:{key}"
        if source.source_reference is not None:
            return f"sourceReference:{source.source_reference}"
        if source.name:
            key = os.path.normpath(source.name)
            key = key.lower() if os.name == "nt" else key
            return f"name:{key}"
        return "<unknown-source>"

    async def _request_execution(
        self, send: Callable[[], Awaitable[DAPResponse]]
    ) -> DAPResponse:
        """Keep EnC out of unresolved execution requests for this debuggee."""
        state = self._state
        if state._enc_apply_lock.locked():
            raise RuntimeError("An Edit-and-Continue operation is in progress")
        token = object()
        state._enc_execution_pending[token] = False
        try:
            response = await send()
        except BaseException:
            state._enc_execution_pending.pop(token, None)
            state._enc_execution_unknown = True
            raise
        state._enc_execution_pending[token] = True
        return response

    def prepare_for_execution(self) -> None:
        """Prepare for an execution command by creating a fresh event.

        MUST be called immediately before sending the DAP command (continue,
        step_over, etc.) to avoid race conditions with _execution_event.

        Creates a new Event object so any previously-set state is discarded.
        The DAP event handlers (_on_stopped, _on_terminated, _on_exited)
        will set this new event when the program stops.
        """
        if self._state._enc_apply_lock.locked():
            raise RuntimeError("An Edit-and-Continue operation is in progress")
        self._execution_revision += 1
        self._execution_event = asyncio.Event()

    async def wait_for_stopped(
        self,
        timeout: float = 30.0,
        heartbeat_callback: Callable[[float], Awaitable[None]] | None = None,
    ) -> StoppedSnapshot:
        """Wait for execution to stop (breakpoint, step, exception, or termination).

        Blocks until a DAP stopped/terminated/exited event fires, or timeout expires.
        Call prepare_for_execution() before the DAP command, then this after.

        Args:
            timeout: Maximum seconds to wait. On timeout, returns snapshot with
                     timed_out=True and the current state (likely still RUNNING).
            heartbeat_callback: Optional async callable invoked every ~5s while waiting,
                                 receiving elapsed seconds. Exceptions are suppressed.

        Returns:
            StoppedSnapshot with the state at the moment execution stopped.
        """
        start_time = time.monotonic()
        heartbeat_interval = 5.0

        while True:
            remaining = timeout - (time.monotonic() - start_time)
            if remaining <= 0:
                process_alive = (
                    self._client.is_running and self._state.process_id is not None
                )
                logger.warning(
                    f"wait_for_stopped timed out after {timeout}s "
                    f"(state={self._state.state.value}, process_alive={process_alive})"
                )
                return StoppedSnapshot(
                    state=self._state.state,
                    stop_reason=self._state.stop_reason,
                    thread_id=self._state.current_thread_id,
                    timed_out=True,
                    exit_code=self._state.exit_code,
                    process_alive=process_alive,
                    description=self._state.stop_description,
                    text=self._state.stop_text,
                )

            wait_time = min(heartbeat_interval, remaining)
            try:
                await asyncio.wait_for(self._execution_event.wait(), timeout=wait_time)
                break  # Event fired — stopped
            except asyncio.TimeoutError:
                if self._execution_event.is_set():
                    break
                # Not stopped yet — fire heartbeat
                elapsed = time.monotonic() - start_time
                if heartbeat_callback:
                    try:
                        await heartbeat_callback(elapsed)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(
                            "heartbeat_callback raised %s: %s", type(exc).__name__, exc
                        )
                # Continue waiting

        return StoppedSnapshot(
            state=DebugState.TERMINATED
            if self._state.exit_code is not None
            else self._state.state,
            stop_reason=self._state.stop_reason,
            thread_id=self._state.current_thread_id,
            timed_out=False,
            exit_code=self._state.exit_code,
            exception_info=self._state.exception_info,
            process_alive=None if self._state.execution_outcome_unknown else (
                self._state.exit_code is None and self._state.state != DebugState.TERMINATED
            ),
            description=self._state.stop_description,
            text=self._state.stop_text,
            outcome_unknown=self._state.execution_outcome_unknown,
        )

    async def _pause_target_thread(self, thread_id: int | None = None) -> int:
        """Return a thread id the adapter can actually pause.

        An explicit id must still appear in the adapter's current thread list.

        Without an explicit id, prefers the observed current thread. When the
        session has not selected a thread (normal for a running GUI app), asks
        the debugger for real threads exactly like ``pause`` does. Raises instead
        of inventing an id.
        """
        if thread_id is not None:
            if type(thread_id) is not int or thread_id <= 0:
                raise ValueError("thread_id must be a positive integer")
            threads = await self.get_threads()
            if any(thread.id == thread_id for thread in threads):
                return thread_id
            raise RuntimeError(
                f"Thread {thread_id} was not observed by the adapter "
                f"(live threads: {[thread.id for thread in threads]}). "
                "Read get_threads and pass a thread id the adapter reported."
            )
        tid = self._state.current_thread_id
        if tid is not None:
            return tid
        threads = await self.get_threads()
        if threads:
            return threads[0].id
        raise RuntimeError("No threads available to pause. The program may not be running.")

    async def resolve_evaluation_frame(self, thread_id: int, frame_name: str) -> int:
        frames = await self.get_stack_trace(thread_id=thread_id, levels=32)
        matches = [frame.id for frame in frames if frame.name == frame_name]
        if len(matches) != 1:
            raise RuntimeError(
                f"Expected one frame named {frame_name!r} on thread {thread_id}; "
                f"found {len(matches)} in the first 32 frames"
            )
        return matches[0]

    async def quick_evaluate(
        self,
        expression: str,
        frame_id: int | None = None,
        thread_id: int | None = None,
        *,
        frame_name: str | None = None,
    ) -> dict[str, Any]:
        """Pause → evaluate → resume atomically. For use while program is running.

        ``thread_id`` asks for a specific live thread. It is honoured only when
        the adapter has observed that thread; otherwise the call fails before the
        pause instead of pausing something else. Omitting it keeps the previous
        selection behaviour.
        """
        self._require_confirmed_execution()
        if self._state.state != DebugState.RUNNING:
            raise RuntimeError(
                f"Program is not running (state: {self._state.state.value}). "
                "Use evaluate_expression instead."
            )

        async with self._quick_eval_lock:
            # Pause — prepare_for_execution MUST be before pause to avoid race.
            # Never invent a thread id: netcoredbg only reports Stopped for a
            # real existing thread (or all threads), so a fabricated id silently
            # never pauses and burns the whole wait window.
            epoch = self._state.activity_epoch
            tid = await self._pause_target_thread(thread_id)
            if self._state.activity_epoch is not epoch or self._state.state != DebugState.RUNNING:
                raise RuntimeError("The running debuggee changed while selecting its thread")
            self.prepare_for_execution()
            response = await self._client.pause(tid)
            if not response.success:
                raise RuntimeError(
                    f"Pause request failed for thread {tid}: "
                    f"{response.message or 'adapter rejected pause'}"
                )
            # Wait for stopped
            try:
                await asyncio.wait_for(self._execution_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                raise RuntimeError(
                    f"Thread {tid} did not pause within 5 seconds; the adapter "
                    "accepted the pause request but no stop was observed. "
                    "Nothing was evaluated."
                )

            if (
                self._state.activity_epoch is not epoch
                or self._state.state != DebugState.STOPPED
                or self._state.stop_reason != "pause"
                or self._state.current_thread_id != tid
            ):
                raise RuntimeError(f"No confirmed pause on thread {tid}; nothing was evaluated.")
            stop_sequence = self._state.stopped_events

            try:
                # Evaluate
                fid = frame_id
                if frame_name is not None:
                    fid = await self.resolve_evaluation_frame(tid, frame_name)
                elif fid is None:
                    frames = await self.get_stack_trace(thread_id=tid, levels=1)
                    if frames:
                        fid = frames[0].id
                response = await self._client.evaluate(expression, fid)
                if response.success:
                    result = {
                        "result": response.body.get("result", ""),
                        "type": response.body.get("type", ""),
                        "variablesReference": response.body.get("variablesReference", 0),
                    }
                    if thread_id is not None:
                        # Only an explicit request changes the response shape, so
                        # callers that do not ask for a thread see the old result.
                        result["thread_id"] = tid
                        result["frame_id"] = fid
                else:
                    result = {"error": response.message or "Evaluation failed"}
            except Exception as e:
                result = {"error": str(e)}

            if (
                self._state.activity_epoch is not epoch
                or self._state.state != DebugState.STOPPED
                or self._state.stopped_events != stop_sequence
            ):
                return {"error": "The evaluation pause no longer belongs to this call"}

            # Resume even when evaluate failed, but only from this call's own pause.
            try:
                self.prepare_for_execution()
                await self._request_execution(lambda: self._client.continue_execution(tid))
            except Exception:
                # If resume fails, leave paused (safe state) — agent can inspect
                pass

            return result

    def capture_prebuild_owner(self) -> PreBuildOwner:
        """Capture one generation-bound adapter capability for a pre-build call."""
        source_client = self._client
        generation = self._active_dap_run
        if generation is None:
            return NoOwnedAdapter()
        if self._debuggee_mode == (generation, "attach"):
            raise RuntimeError("CLR detach is unconfirmed; retained adapter cannot be replaced")

        owner = source_client.adapter_owner
        if owner is None or owner.generation != generation:
            if self._windows_adapter_admission_generation == generation:
                raise RuntimeError("adapter admission is in progress")
            return NoOwnedAdapter()

        # Capture all three fencing facts in this synchronous turn. They are not
        # authority by themselves. The callback rechecks them before asking the
        # DAP client to join its retained-owner finalizer.
        async def drain(expected: OwnedProcessRef) -> OwnerDrainReceipt:
            return await self._stop_owned_adapter(source_client, generation, expected)

        return OwnedAdapterCleanup(owner=owner, _drain=drain)

    @staticmethod
    def _owner_receipt_releases_generation(
        receipt: OwnerDrainReceipt | PosixCleanupResult | None,
        *,
        expected_owner: OwnedProcessRef | None = None,
    ) -> bool:
        """Whether finalization proved that no retained owner remains."""

        if isinstance(receipt, PosixCleanupResult):
            return expected_owner is None and receipt.complete
        if expected_owner is None:
            return receipt is None or (
                receipt.status is DrainStatus.DRAINED and receipt.active_processes == 0
            )
        return (
            receipt is not None
            and receipt.owner == expected_owner
            and receipt.status is DrainStatus.DRAINED
            and receipt.active_processes == 0
        )

    async def _reconcile_retained_owner_before_admission_locked(self) -> None:
        """Join a retained terminal owner before a new generation can replace it."""
        retained_generation = self._active_dap_run
        if retained_generation is None:
            return
        if self._debuggee_mode == (retained_generation, "attach"):
            try:
                receipt = await self._client.observe_attach_cleanup()
            except Exception as error:
                raise RuntimeError("Attached adapter cleanup remains unconfirmed") from error
            self._release_drained_attach_owner(retained_generation, receipt)
            retained = self._client.adapter_cleanup_owner
            if (isinstance(retained, PosixOwnedProcess)
                    and isinstance(receipt, PosixCleanupResult)
                    and receipt.root_returncode is not None
                    and retained.returncode == receipt.root_returncode
                    and retained_generation in self._registry_owner_tokens):
                self._retained_posix_attach.add(retained_generation)
                self._active_dap_run = None
                self._debuggee_mode = None
                return
            owner = self._client.adapter_owner
            if (not isinstance(owner, OwnedProcessRef)
                    or not isinstance(receipt, OwnerDrainReceipt)
                    or not self._owner_receipt_releases_generation(receipt, expected_owner=owner)
                    or retained_generation in self._registry_owner_tokens):
                raise RuntimeError("Attached adapter cleanup remains unconfirmed")
            self._active_dap_run = None
            self._debuggee_mode = None
            return
        owner = self._client.adapter_owner
        if not isinstance(owner, OwnedProcessRef):
            retained = self._client.adapter_cleanup_owner
            if isinstance(retained, PosixOwnedProcess):
                result = await self._client.stop()
                if not isinstance(result, PosixCleanupResult) or not result.complete:
                    raise RuntimeError("Retained POSIX adapter cleanup incomplete before admission")
                self._release_generation_owner(retained_generation)
                self._forget_generation_observations(retained_generation)
                self._active_dap_run = None
            return
        if owner.generation != retained_generation:
            raise RuntimeError("Retained adapter owner generation does not match session state")

        try:
            receipt = await self._client.stop(expected_owner=owner)
        except Exception as error:
            logger.warning("Retained adapter owner finalization failed before admission: %s", error)
            raise RuntimeError(
                "Retained adapter owner finalization failed before admission"
            ) from error

        if not self._owner_receipt_releases_generation(receipt, expected_owner=owner):
            status = "missing" if receipt is None else receipt.status.value
            active_processes = None if receipt is None else receipt.active_processes
            raise RuntimeError(
                "Retained adapter owner did not drain before admission "
                f"(status={status}, active={active_processes})"
            )
        if self._active_dap_run == owner.generation:
            self._release_generation_owner(retained_generation)
            self._forget_generation_observations(retained_generation)
            self._active_dap_run = None

    async def _join_owned_adapter_finalizer(
        self,
        source_client: DAPClient,
        generation: object,
        expected: OwnedProcessRef,
        *,
        request_disconnect: bool,
        propagate_disconnect_cancellation: bool,
    ) -> tuple[OwnerDrainReceipt, bool]:
        """Fence one owner, finish its elected finalizer, and preserve caller cancellation."""
        if (
            self._client is not source_client
            or self._active_dap_run != generation
            or source_client.adapter_owner != expected
        ):
            return (
                OwnerDrainReceipt(
                    owner=expected,
                    status=DrainStatus.STALE,
                    forced=False,
                    root_returncode=None,
                    active_processes=None,
                ),
                False,
            )
        if self._debuggee_mode == (generation, "attach"):
            raise RuntimeError("CLR detach is unconfirmed; retained adapter cannot be finalized")

        cancelled = False
        if request_disconnect:
            disconnect_task = asyncio.create_task(
                source_client.disconnect(terminate=self._terminate_on_disconnect(generation))
            )
            while True:
                try:
                    await asyncio.shield(disconnect_task)
                    break
                except asyncio.CancelledError:
                    if disconnect_task.cancelled():
                        if propagate_disconnect_cancellation:
                            raise
                        logger.warning(
                            "Expected adapter disconnect was cancelled before finalization"
                        )
                        break
                    cancelled = True
                except Exception as error:
                    logger.warning("Expected adapter disconnect failed: %s", error)
                    break

        stop_task = asyncio.create_task(source_client.stop(expected_owner=expected))
        while True:
            try:
                receipt = await asyncio.shield(stop_task)
                break
            except asyncio.CancelledError:
                if stop_task.cancelled():
                    raise
                cancelled = True
            except Exception as error:
                logger.warning("Expected adapter owner drain failed: %s", error)
                return (
                    OwnerDrainReceipt(
                        owner=expected,
                        status=DrainStatus.FAILED,
                        forced=False,
                        root_returncode=None,
                        active_processes=None,
                    ),
                    cancelled,
                )

        if receipt is None:
            receipt = OwnerDrainReceipt(
                owner=expected,
                status=DrainStatus.FAILED,
                forced=False,
                root_returncode=None,
                active_processes=None,
            )
        return receipt, cancelled

    async def _stop_owned_adapter(
        self,
        source_client: DAPClient,
        generation: object,
        expected: OwnedProcessRef,
    ) -> OwnerDrainReceipt:
        """Request graceful DAP shutdown, then join the matching owner finalizer."""
        receipt, cancelled = await self._join_owned_adapter_finalizer(
            source_client,
            generation,
            expected,
            request_disconnect=True,
            propagate_disconnect_cancellation=False,
        )
        if self._owner_receipt_releases_generation(receipt, expected_owner=expected):
            if self._active_dap_run == generation:
                self._active_dap_run = None
                self._release_generation_owner(generation)
                self._forget_generation_observations(generation)
        if cancelled:
            raise asyncio.CancelledError
        return receipt

    async def pre_launch_build(
        self,
        project_file: str,
        configuration: str = "Debug",
        restore_first: bool = True,
        timeout: float = 300.0,
        output_callback: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> BuildResult:
        """Execute pre-launch build sequence (restore + build).

        This is the equivalent of VSCode's preLaunchTask for debugging.

        Args:
            project_file: Path to .csproj or .sln file
            configuration: Build configuration (Debug/Release)
            restore_first: Whether to run restore before build
            timeout: Total timeout for all operations

        Returns:
            Build result

        Raises:
            BuildError: If build fails
            ValueError: If project path is invalid or outside scope
        """

        async with self._lifecycle_lock:
            self._last_build_result = None
            owner = self.capture_prebuild_owner()
            return await self._pre_launch_build_with_owner_locked(
                project_file=project_file,
                owner=owner,
                configuration=configuration,
                restore_first=restore_first,
                timeout=timeout,
                output_callback=output_callback,
            )

    async def _pre_launch_build_with_owner_locked(
        self,
        *,
        project_file: str,
        owner: PreBuildOwner,
        configuration: str,
        restore_first: bool,
        timeout: float,
        output_callback: Callable[[str, str], Awaitable[None]] | None,
    ) -> BuildResult:
        """Run pre-build with the owner captured by the guarded entry point."""

        if not self._project_path:
            raise ValueError("Project path not set for pre-launch build")

        validated_project = self.validate_path(project_file, must_exist=True)
        previous_result = self._build_manager.get_last_result(self._project_path)
        try:
            result = await self._build_manager.pre_launch_build(
                workspace_root=self._project_path,
                project_path=validated_project,
                owner=owner,
                configuration=configuration,
                restore_first=restore_first,
                timeout=timeout,
                output_callback=output_callback,
            )
        except BuildError:
            failed_result = self._build_manager.get_last_result(self._project_path)
            if (
                failed_result is not None
                and failed_result is not previous_result
                and not failed_result.success
            ):
                self._last_build_result = failed_result
            raise
        self._last_build_result = result
        return result

    async def _prebuild_for_launch_locked(
        self,
        *,
        program: str,
        build_project: str,
        build_configuration: str,
        output_callback: Callable[[str, str], Awaitable[None]] | None,
        stop_current_session: bool,
    ) -> str:
        """Drain the captured owner and finish restore/build before another admission."""

        prebuild_owner = self.capture_prebuild_owner()
        was_active = self.is_active
        validated_owner_receipt: OwnerDrainReceipt | None = None
        if was_active:
            logger.info("[launch] stopping existing session before build")
        # A terminalized DAP run can still retain its owner and final receipt.
        # Drain/rebind every captured capability before generic stop clears the
        # generation, not only sessions whose public state is currently active.
        if isinstance(prebuild_owner, OwnedAdapterCleanup):
            receipt = await prebuild_owner.drain()
            prebuild_owner = prebuild_owner.with_receipt(receipt)
            validated_owner_receipt = receipt
            if receipt.status is not DrainStatus.DRAINED or receipt.active_processes != 0:
                # Preserve the captured failed receipt as the build-gate error.
                # Generic stop must not replace it with a missing/stale result.
                raise PreBuildOwnerError(
                    PreBuildOwnerOutcome(owner=prebuild_owner, receipt=receipt)
                )

        if was_active or stop_current_session:
            await self._stop_locked(validated_owner_receipt=validated_owner_receipt)

        logger.info("[launch] phase 2/9: dotnet build")
        await self._pre_launch_build_with_owner_locked(
            project_file=build_project,
            owner=prebuild_owner,
            configuration=build_configuration,
            restore_first=True,
            timeout=300.0,
            output_callback=output_callback,
        )

        # Re-validate program path after build (now file should exist)
        # Also apply smart .exe → .dll resolution for .NET 6+
        program = self.validate_program(program, must_exist=True)
        logger.info(f"[launch] post-build program path: {program}")
        return program

    async def launch(
        self,
        program: str,
        cwd: str | None = None,
        args: list[str] | None = None,
        env: dict[str, str | None] | None = None,
        stop_at_entry: bool = False,
        pre_build: bool = False,
        build_project: str | None = None,
        build_configuration: str = "Debug",
        stealth_mode: bool = False,
        progress_callback: Callable[[float, float, str], Awaitable[None]] | None = None,
        output_callback: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Launch program for debugging."""

        async with self._lifecycle_lock:
            return await self._launch_locked(
                program=program,
                cwd=cwd,
                args=args,
                env=env,
                stop_at_entry=stop_at_entry,
                pre_build=pre_build,
                build_project=build_project,
                build_configuration=build_configuration,
                stealth_mode=stealth_mode,
                progress_callback=progress_callback,
                output_callback=output_callback,
            )

    async def _launch_locked(
        self,
        program: str,
        cwd: str | None = None,
        args: list[str] | None = None,
        env: dict[str, str | None] | None = None,
        stop_at_entry: bool = False,
        pre_build: bool = False,
        build_project: str | None = None,
        build_configuration: str = "Debug",
        stealth_mode: bool = False,
        progress_callback: Callable[[float, float, str], Awaitable[None]] | None = None,
        output_callback: Callable[[str, str], Awaitable[None]] | None = None,
        _prebuilt_program: str | None = None,
    ) -> dict[str, Any]:
        """Launch program for debugging.

        Args:
            program: Path to .dll or .exe to debug
            cwd: Working directory
            args: Command-line arguments
            env: Environment variables
            stop_at_entry: Stop at program entry point
            pre_build: Run pre-launch build before launching
            build_project: Project file for pre-build (required if pre_build=True)
            build_configuration: Build configuration for pre-build
            stealth_mode: Avoid foreground-stealing UI actions for this launch
            progress_callback: Async callback(progress, total, message) for progress

        Returns:
            Launch result

        Raises:
            RuntimeError: If launch fails
            BuildError: If pre-build fails
        """
        has_removals = env is not None and any(value is None for value in env.values())
        if has_removals and not pre_build:
            selected_debuggee = (
                self._debuggee_mode is not None and self._debuggee_mode[0] == self._active_dap_run
            )
            if self._state.state in (
                DebugState.RUNNING,
                DebugState.STOPPED,
                DebugState.APPLYING_CHANGES,
            ) or (
                self._state.state != DebugState.TERMINATED
                and (self._state.process_id is not None or selected_debuggee)
            ):
                raise RuntimeError(
                    "Stop the active debuggee before launching with environment removals "
                    "and pre_build=False"
                )

        if pre_build and _prebuilt_program is None:
            self._last_build_result = None

        # Helper to report progress (safely handles None callback)
        async def report(progress: float, total: float, message: str) -> None:
            if progress_callback:
                await progress_callback(progress, total, message)

        self._stealth_mode = stealth_mode
        saved_foreground_hwnd = get_foreground_window() if stealth_mode else None

        # Run pre-launch build if requested
        if pre_build:
            if not build_project:
                raise ValueError("build_project required when pre_build=True")

            if _prebuilt_program is None:
                logger.info("[launch] phase 1/9: pre-build")
                await report(0, 100, "Building project...")
                program = await self._prebuild_for_launch_locked(
                    program=program,
                    build_project=build_project,
                    build_configuration=build_configuration,
                    output_callback=output_callback,
                    stop_current_session=False,
                )
                logger.info("[launch] phase 3/9: build complete")
                await report(50, 100, "Build complete, starting debugger...")
            else:
                program = _prebuilt_program
        else:
            await report(0, 100, "Starting debugger...")

        if has_removals and self._client.is_running:
            await self._stop_locked()

        # Try dynamic dbgshim swap before version check (eliminates mismatch)
        logger.info("[launch] phase 4/9: dbgshim version management")
        try:
            from ..setup.dbgshim import select_and_swap_dbgshim

            swapped = select_and_swap_dbgshim(program, self.netcoredbg_path)
            if swapped:
                logger.info("[launch] dbgshim swapped to match target runtime")
        except Exception as e:
            logger.debug("[launch] dbgshim swap skipped: %s", e)

        # Check dbgshim version compatibility (warns if still mismatched)
        version_warning = self.check_dbgshim_compatibility(program)

        if not self._client.is_running:
            logger.info("[launch] phase 5/9: starting netcoredbg process")
            await self._start_locked(env=env if has_removals else None)

        dap_generation = self._active_dap_run
        self._bind_debuggee_mode(dap_generation, "launch")

        logger.info("[launch] phase 6/9: waiting for DAP initialization")
        await report(60, 100, "Initializing debug adapter...")

        # Wait for initialized event
        try:
            await asyncio.wait_for(self._initialized_event.wait(), timeout=10.0)
        except asyncio.TimeoutError as e:
            raise RuntimeError("Timeout waiting for DAP initialization") from e

        await self._enable_hot_reload_if_supported()

        logger.info("[launch] phase 7/9: syncing breakpoints")
        await report(70, 100, "Setting breakpoints...")

        # Set all breakpoints before launch
        await self._sync_all_breakpoints()

        # Set exception breakpoints (stop on all exceptions by default)
        await self._client.set_exception_breakpoints([])

        logger.info("[launch] phase 8/9: DAP launch command")
        await report(80, 100, "Launching program...")

        # Launch program with justMyCode=False to show all stack frames
        self._begin_debuggee_epoch()
        provider_launch = self._start_provider_launch(dap_generation)
        response = await self._client.launch(
            program=program,
            cwd=cwd,
            args=args,
            env=env,
            stop_at_entry=stop_at_entry,
            just_my_code=False,
        )

        if provider_launch is not None and (
            response.success is not True or response.command != Commands.LAUNCH
        ):
            self._clear_provider_target()
        if not response.success:
            raise RuntimeError(f"Launch failed: {response.message}")
        self._require_live_dap_generation(dap_generation, "launch")

        # Configuration done
        logger.info("[launch] phase 9/9: configuration done")
        response = await self._client.configuration_done()
        self._require_live_dap_generation(dap_generation, "launch")
        if not response.success:
            raise RuntimeError(f"Configuration failed: {response.message}")
        self._set_state(DebugState.RUNNING)

        if stealth_mode:
            restore_task = asyncio.create_task(
                self._restore_foreground_after_stealth_launch(saved_foreground_hwnd)
            )
            self._stealth_foreground_restore_task = restore_task
            restore_task.add_done_callback(self._finish_stealth_foreground_restore_task)

        await report(100, 100, "Debug session started")

        # Generate session ID for temp dir isolation
        import uuid

        self._session_id = uuid.uuid4().hex[:12]

        # Save launch config for restart
        self._last_launch_config = {
            "program": program,
            "cwd": cwd,
            "args": args,
            "env": env,
            "stop_at_entry": stop_at_entry,
            "pre_build": pre_build,
            "build_project": build_project,
            "build_configuration": build_configuration,
            "stealth_mode": stealth_mode,
        }

        if provider_launch is not None and self._provider_launch is provider_launch:
            if response.success is True and response.command == Commands.CONFIGURATION_DONE:
                provider_launch.ready = True
            else:
                self._clear_provider_target()
        result: dict[str, Any] = {"success": True, "program": program}
        if version_warning:
            result["warning"] = version_warning
        return result

    async def attach(self, process_id: int) -> dict[str, Any]:
        """Attach to a running process under the lifecycle serialization gate."""
        binding = self._capture_provider_target(process_id)
        try:
            async with self._lifecycle_lock:
                result = await self._attach_locked(process_id)
                if binding is not None:
                    self._clear_provider_target()
                    self._provider_target = (self._state.activity_epoch, binding)
                    binding = None
                return result
        finally:
            if binding is not None:
                self._close_provider_target(binding)

    async def _attach_locked(self, process_id: int) -> dict[str, Any]:
        """Complete attach while the caller holds the lifecycle serialization gate."""
        if not self._client.is_running:
            await self._start_locked()

        dap_generation = self._active_dap_run
        self._bind_debuggee_mode(dap_generation, "attach")

        try:
            try:
                await asyncio.wait_for(self._initialized_event.wait(), timeout=10.0)
            except asyncio.TimeoutError as e:
                raise RuntimeError("Timeout waiting for session initialization") from e

            await self._sync_all_breakpoints()
            await self._client.set_exception_breakpoints([])
            await self._client.prepare_attach_safe(dap_generation)

            # justMyCode is ignored by netcoredbg in attach mode.
            self._begin_debuggee_epoch()
            response = await self._client.attach(process_id, just_my_code=False)
        except BaseException:
            if not self._client.attach_may_have_dispatched(dap_generation):
                restoration = asyncio.create_task(self._client.restore_pre_attach(dap_generation))
                try:
                    while True:
                        try:
                            await asyncio.shield(restoration)
                            break
                        except asyncio.CancelledError:
                            if restoration.cancelled():
                                raise RuntimeError("adapter policy restoration was cancelled")
                except Exception as error:
                    raise RuntimeError(
                        "adapter policy restoration failed; reuse blocked"
                    ) from error
                self._debuggee_mode = None
            else:
                self._record_unconfirmed_attach(process_id)
            raise
        self._record_unconfirmed_attach(process_id)
        if not response.success:
            raise RuntimeError(f"Attach failed: {response.message}")
        self._require_live_dap_generation(dap_generation, "attach")

        response = await self._client.configuration_done()
        self._require_live_dap_generation(dap_generation, "attach")
        if not response.success:
            raise RuntimeError(f"Configuration failed: {response.message}")
        self._state.process_id = process_id
        self._set_state(DebugState.RUNNING)

        # Generate session ID for temp dir isolation
        import uuid

        self._session_id = uuid.uuid4().hex[:12]

        return {"success": True, "processId": process_id}

    async def stop(self) -> dict[str, Any]:
        """Stop the current session through one generation-scoped reset path."""

        async with self._lifecycle_lock:
            return await self._stop_locked()

    async def _stop_locked(
        self, validated_owner_receipt: OwnerDrainReceipt | None = None
    ) -> dict[str, Any]:
        """Stop one session without erasing an owner that did not drain."""
        stopping_generation = self._active_dap_run
        owner = self._client.adapter_owner
        joined_and_drained = False
        cancelled = False
        self._stopping_dap_run = stopping_generation
        try:
            # The explicit-stop marker suppresses only this generation's terminal
            # publication. Join foreground work inside the `try` so cancellation
            # cannot strand that marker and misclassify a delayed finalizer result.
            await self._cancel_stealth_foreground_restore_task()
            self._clear_provider_target()
            if (self._debuggee_mode == (stopping_generation, "attach")
                    and not self._client.attach_may_have_dispatched(stopping_generation)):
                await self._client.restore_pre_attach(stopping_generation)
                self._debuggee_mode = None
            if self._debuggee_mode == (stopping_generation, "attach"):
                if (self._attach_disconnect is None
                        or self._attach_disconnect[0] != stopping_generation):
                    task = (
                        asyncio.create_task(self._client.disconnect(terminate=False))
                        if self._client.is_running else None
                    )
                    self._attach_disconnect = (stopping_generation, task)
                disconnect_task = self._attach_disconnect[1]
                detail = "adapter transport was unavailable"
                if disconnect_task is not None:
                    while True:
                        try:
                            response = await asyncio.shield(disconnect_task)
                            detail = (
                                "disconnect acknowledged; CLR detach is not confirmed"
                                if response.success else
                                f"disconnect rejected: {response.message or 'no detail'}"
                            )
                            break
                        except asyncio.CancelledError:
                            if disconnect_task.cancelled():
                                detail = "disconnect operation was cancelled"
                                break
                            cancelled = True
                        except Exception as error:
                            detail = f"disconnect failed: {error}"
                            break
                if isinstance(self._client, DAPClient):
                    try:
                        receipt = await self._client.observe_attach_cleanup()
                        self._release_drained_attach_owner(stopping_generation, receipt)
                    except Exception as error:
                        logger.warning("Passive attached-adapter observation failed: %s", error)
                self._state.execution_outcome_unknown = True
                self._publish_resource_updates(STATE_URI)
                if cancelled:
                    raise asyncio.CancelledError
                raise RuntimeError(
                    f"CLR detach unconfirmed ({detail}); adapter cleanup is separate"
                )
            if isinstance(owner, OwnedProcessRef):
                if validated_owner_receipt is None:
                    effective_receipt, cancelled = await self._join_owned_adapter_finalizer(
                        self._client,
                        stopping_generation,
                        owner,
                        request_disconnect=self._client.is_running,
                        propagate_disconnect_cancellation=True,
                    )
                else:
                    effective_receipt = validated_owner_receipt
                if not self._owner_receipt_releases_generation(
                    effective_receipt,
                    expected_owner=owner,
                ):
                    status = (
                        "missing" if effective_receipt is None else effective_receipt.status.value
                    )
                    active_processes = (
                        None if effective_receipt is None else effective_receipt.active_processes
                    )
                    raise RuntimeError(
                        f"Adapter owner did not drain (status={status}, active={active_processes})"
                    )
            else:
                if self._client.is_running:
                    disconnect_task = asyncio.create_task(
                        self._client.disconnect(
                            terminate=self._terminate_on_disconnect(stopping_generation)
                        )
                    )
                    while True:
                        try:
                            await asyncio.shield(disconnect_task)
                            break
                        except asyncio.CancelledError:
                            cancelled = True
                            if disconnect_task.cancelled():
                                break
                        except Exception as error:
                            logger.warning("Error during disconnect: %s", error)
                            break
                stop_task = asyncio.create_task(self._client.stop())
                while True:
                    try:
                        result = await asyncio.shield(stop_task)
                        break
                    except asyncio.CancelledError:
                        if stop_task.cancelled():
                            raise
                        cancelled = True
                if isinstance(result, PosixCleanupResult) and not result.complete:
                    raise RuntimeError("POSIX adapter owner cleanup incomplete")
                if isinstance(self._client.adapter_cleanup_owner, PosixOwnedProcess) and (
                    not isinstance(result, PosixCleanupResult)
                ):
                    raise RuntimeError("POSIX adapter cleanup result missing")

            joined_and_drained = True
            self._forget_generation_observations(stopping_generation)
            self._release_generation_owner(stopping_generation)
            if self._debuggee_mode is not None and self._debuggee_mode[0] == stopping_generation:
                self._debuggee_mode = None

            if self._session_id:
                self._temp_manager.cleanup_session(self._session_id)
                self._session_id = None

            self._set_state(DebugState.IDLE)
            self._initialized_event.clear()
            self._execution_event.clear()
            lifecycle_runs = getattr(self._runtime_smoke, "lifecycle_runs", None)
            stop_lifecycle_runs = getattr(lifecycle_runs, "stop_all", None)
            if stop_lifecycle_runs is not None:
                lifecycle_stop_result = stop_lifecycle_runs(reason="debug session stopped")
                if isinstance(lifecycle_stop_result, Awaitable):
                    await lifecycle_stop_result
            self._breakpoint_sync_unknown.clear()
            for group_name in list(self._runtime_smoke.instrumentation_groups):
                result = await self.instrumentation.clear_group(group_name)
                if result.to_dict()["status"] != "PASS":
                    raise RuntimeError("Instrumentation group cleanup failed after adapter stop")
            self._runtime_smoke.reset()
            self._state = self._create_session_state()
            self._output_bytes = 0
            self._publish_resource_updates(STATE_URI, THREADS_URI, OUTPUT_URI)
            if cancelled:
                raise asyncio.CancelledError
            return {"success": True}
        finally:
            # Cancellation before joining the finalizer, and a nonzero receipt,
            # both retain this generation's capability for a later retry or
            # pre-build gate. Only a joined successful drain releases it.
            if joined_and_drained and self._active_dap_run == stopping_generation:
                self._active_dap_run = None
                self._breakpoint_sync_unknown.clear()
            if self._stopping_dap_run == stopping_generation:
                self._stopping_dap_run = None
            self._reap_provider_operations()

    async def restart(self, rebuild: bool = True) -> dict[str, Any]:
        """Restart debug session with same configuration.

        Stops current session, optionally rebuilds, and relaunches.

        Args:
            rebuild: Whether to rebuild before restarting (default True)

        Returns:
            Launch result

        Raises:
            RuntimeError: If no previous launch configuration exists,
                         or if rebuild requested but no build_project configured
            BuildError: If rebuild fails
        """
        async with self._lifecycle_lock:
            if rebuild or (self._last_launch_config and self._last_launch_config.get("pre_build")):
                self._last_build_result = None
            if not self._last_launch_config:
                raise RuntimeError("No previous launch configuration for restart")

            config = self._last_launch_config.copy()
            build_project = config.get("build_project")
            if rebuild and not build_project:
                raise RuntimeError(
                    "Cannot rebuild on restart: no build_project in saved configuration"
                )

            if rebuild:
                config["pre_build"] = True
                prebuilt_program = await self._prebuild_for_launch_locked(
                    program=config["program"],
                    build_project=str(build_project),
                    build_configuration=config["build_configuration"],
                    output_callback=None,
                    stop_current_session=True,
                )
                return await self._launch_locked(**config, _prebuilt_program=prebuilt_program)

            # Preserve the existing no-rebuild restart route, including an
            # originally configured pre-build, while using the same lock.
            await self._stop_locked()
            return await self._launch_locked(**config)

    async def _enable_hot_reload_if_supported(self) -> None:
        enc_support = detect_enc_support(self.netcoredbg_path)
        if not enc_support["supported"]:
            return

        response = await self._client.set_hot_reload(True)
        if not response.success:
            raise RuntimeError(
                "Failed to enable netcoredbg Hot Reload before launch: "
                f"{response.message or 'setHotReload request failed'}"
            )

    async def _sync_all_breakpoints(self) -> None:
        """Sync all breakpoints to DAP and publish one visible line-breakpoint change."""
        before = self._breakpoint_resource_snapshot()
        try:
            for file_path in self._breakpoints.get_files():
                await self._sync_file_breakpoints(file_path)
            await self._sync_function_breakpoints()
        finally:
            self._publish_breakpoints_if_changed(before)

    async def _sync_function_breakpoints(self) -> DAPResponse | None:
        """Sync function breakpoints to DAP.

        Sends the current function breakpoint list (may be empty — needed
        for remove to propagate). Checks capability first to prevent crashes
        on adapters that don't support function breakpoints.

        Returns the adapter response when the request is sent so callers can
        react to `success=False` without depending on transport exceptions.
        """
        bps = self._breakpoints.get_function_breakpoints()
        dap_bps = [bp.to_dap() for bp in bps]

        # Check capability — some netcoredbg versions crash on this request
        caps = self._client.capabilities
        if not caps.get("supportsFunctionBreakpoints", False):
            if dap_bps:
                logger.warning(
                    "DAP adapter does not advertise supportsFunctionBreakpoints — "
                    "skipping function breakpoint sync to prevent crash"
                )
            return None

        response = await self._client.set_function_breakpoints(dap_bps)
        if not response.success:
            logger.warning(
                "setFunctionBreakpoints failed: %s",
                response.message or "unknown error",
            )
            return response

        for i, dap_bp in enumerate(response.body.get("breakpoints", [])):
            if i < len(bps):
                bps[i].verified = dap_bp.get("verified", False)
                bps[i].id = dap_bp.get("id")
        return response

    def _require_confirmed_breakpoint_sync(self, file_path: str) -> None:
        if self._breakpoints._normalize_path(file_path) in self._breakpoint_sync_unknown:
            raise RuntimeError(
                "Breakpoint sync is unconfirmed; stop the debug session before retrying"
            )

    async def _sync_file_breakpoints(self, file_path: str) -> None:
        """Sync one complete file set; retain uncertainty until the adapter drains."""
        normalized = self._breakpoints._normalize_path(file_path)
        self._require_confirmed_breakpoint_sync(file_path)
        breakpoints = self._breakpoints.get_for_file(file_path)
        state = self._state
        generation = self._active_dap_run
        client = self._client
        self._breakpoint_sync_pending[normalized] = (
            self._breakpoint_sync_pending.get(normalized, 0) + 1
        )
        try:
            response = await client.set_breakpoints(
                file_path, [bp.to_dap() for bp in breakpoints]
            )
            if (self._state is not state or self._active_dap_run != generation
                    or self._client is not client):
                raise RuntimeError("Breakpoint sync session changed")
            if not response.success:
                raise RuntimeError(response.message or "setBreakpoints failed")
        except BaseException:
            if (self._state is state and self._active_dap_run == generation
                    and self._client is client):
                self._breakpoint_sync_unknown.add(normalized)
                self._breakpoint_revision += 1
            raise
        finally:
            remaining = self._breakpoint_sync_pending[normalized] - 1
            if remaining:
                self._breakpoint_sync_pending[normalized] = remaining
            else:
                del self._breakpoint_sync_pending[normalized]
        self._breakpoints.update_from_dap(file_path, response.body.get("breakpoints", []))
        self._breakpoint_revision += 1
        manager = self._tracepoint_manager
        if manager is not None:
            for tp in manager.tracepoints.values():
                if self._breakpoints._normalize_path(tp.file) != normalized:
                    continue
                bp = next((item for item in breakpoints if tp.id in item.tracepoint_owners), None)
                if bp is not None:
                    tp.breakpoint_id = bp.id
                    tp.dap_line = bp.dap_line

    # Breakpoint operations

    async def add_breakpoint(
        self,
        file: str,
        line: int,
        condition: str | None = None,
        hit_condition: str | None = None,
        *,
        tracepoint_id: str | None = None,
        group_id: str | None = None,
    ) -> Breakpoint:
        """Add a user or tracepoint owner of a source breakpoint."""
        self._pending_breakpoint_mutations += 1
        self._breakpoint_revision += 1
        try:
            async with self._breakpoint_lock:
                self._require_confirmed_breakpoint_sync(file)
                before = self._breakpoint_resource_snapshot()
                try:
                    bp = self._breakpoints.add(
                        Breakpoint(
                            file=file, line=line, condition=condition, hit_condition=hit_condition
                        ),
                        tracepoint_id=tracepoint_id,
                        group_id=group_id,
                    )
                    if self.is_active:
                        await self._sync_file_breakpoints(file)
                    return bp
                finally:
                    self._publish_breakpoints_if_changed(before)
        finally:
            self._pending_breakpoint_mutations -= 1

    async def remove_breakpoint(
        self, file: str, line: int, *, tracepoint_id: str | None = None,
        group_id: str | None = None,
    ) -> bool:
        """Remove one exact owner only after its physical sync is confirmed."""
        self._pending_breakpoint_mutations += 1
        self._breakpoint_revision += 1
        try:
            async with self._breakpoint_lock:
                self._require_confirmed_breakpoint_sync(file)
                before = self._breakpoint_resource_snapshot()
                snapshot = self._breakpoints.snapshot_for_file(file)
                state, generation, client = self._state, self._active_dap_run, self._client
                try:
                    removed = self._breakpoints.remove(
                        file, line, tracepoint_id=tracepoint_id, group_id=group_id
                    )
                    if removed and self.is_active:
                        try:
                            await self._sync_file_breakpoints(file)
                        except BaseException:
                            if (self._state is state and self._active_dap_run == generation
                                    and self._client is client):
                                self._breakpoints.restore_for_file(file, snapshot)
                                self._breakpoint_revision += 1
                            raise
                    return removed
                finally:
                    self._publish_breakpoints_if_changed(before)
        finally:
            self._pending_breakpoint_mutations -= 1

    async def clear_breakpoints(self, file: str | None = None) -> int:
        """Clear user owners while preserving tracepoints and unconfirmed intent."""
        self._pending_breakpoint_mutations += 1
        self._breakpoint_revision += 1
        try:
            async with self._breakpoint_lock:
                before = self._breakpoint_resource_snapshot()
                try:
                    files = [file] if file else self._breakpoints.get_files()
                    count = 0
                    for path in files:
                        self._require_confirmed_breakpoint_sync(path)
                        snapshot = self._breakpoints.snapshot_for_file(path)
                        state, generation, client = self._state, self._active_dap_run, self._client
                        removed = self._breakpoints.clear(path)
                        if removed and self.is_active:
                            try:
                                await self._sync_file_breakpoints(path)
                            except BaseException:
                                if (self._state is state and self._active_dap_run == generation
                                        and self._client is client):
                                    self._breakpoints.restore_for_file(path, snapshot)
                                    self._breakpoint_revision += 1
                                raise
                        count += removed

                    if not file:
                        existing = self._breakpoints.get_function_breakpoints()
                        fbp_count = len(existing)
                        if fbp_count:
                            self._breakpoints.clear_function_breakpoints()
                            self._breakpoint_revision += 1
                            if self.is_active:
                                try:
                                    response = await self._sync_function_breakpoints()
                                    if response is not None and not response.success:
                                        raise RuntimeError(
                                            response.message or "setFunctionBreakpoints failed"
                                        )
                                except Exception:
                                    for bp in existing:
                                        self._breakpoints.add_function_breakpoint(bp)
                                    raise
                            count += fbp_count
                    return count
                finally:
                    self._publish_breakpoints_if_changed(before)
        finally:
            self._pending_breakpoint_mutations -= 1

    async def add_function_breakpoint(
        self, name: str, condition: str | None = None, hit_condition: str | None = None
    ) -> FunctionBreakpoint:
        """Add a function breakpoint.

        Raises RuntimeError if the DAP adapter doesn't support function
        breakpoints or if the sync fails — the breakpoint is rolled back
        from the local registry so state stays consistent.
        """
        # Check capability before modifying registry
        if self.is_active:
            caps = self._client.capabilities
            if not caps.get("supportsFunctionBreakpoints", False):
                raise RuntimeError("DAP adapter does not support function breakpoints")

        bp = FunctionBreakpoint(
            name=name, condition=condition, hit_condition=hit_condition
        )
        self._breakpoints.add_function_breakpoint(bp)
        self._breakpoint_revision += 1
        if self.is_active:
            try:
                response = await self._sync_function_breakpoints()
                if response is not None and not response.success:
                    raise RuntimeError(
                        response.message or "setFunctionBreakpoints failed"
                    )
            except Exception:
                # Rollback: remove from registry if DAP sync failed
                self._breakpoints.remove_function_breakpoint(name)
                self._breakpoint_revision += 1
                raise
        return bp

    async def remove_function_breakpoint(self, name: str) -> bool:
        """Remove a function breakpoint."""
        removed = self._breakpoints.remove_function_breakpoint(name)
        if removed:
            self._breakpoint_revision += 1
            if self.is_active:
                await self._sync_function_breakpoints()
        return removed

    async def set_variable(self, variables_reference: int, name: str, value: str) -> dict[str, Any]:
        """Set a variable's value."""
        self._require_confirmed_execution()
        response = await self._client.set_variable(variables_reference, name, value)
        if response.success:
            return {
                "value": response.body.get("value", ""),
                "type": response.body.get("type"),
                "variablesReference": response.body.get("variablesReference", 0),
            }
        else:
            raise RuntimeError(response.message or "Failed to set variable")

    # Execution control

    def _require_confirmed_execution(self) -> None:
        if self._state.execution_outcome_unknown:
            raise RuntimeError(
                "Tracepoint operation is unconfirmed; "
                "wait for adapter termination or stop the session"
            )

    async def continue_execution(self, thread_id: int | None = None) -> dict[str, Any]:
        """Continue execution."""
        self._require_confirmed_execution()
        tid = thread_id or self._state.current_thread_id
        if tid is None:
            raise RuntimeError("No thread to continue")

        response = await self._request_execution(lambda: self._client.continue_execution(tid))
        if response.success:
            self._set_state(DebugState.RUNNING)
        return {"success": response.success, "threadId": tid}

    async def step_over(self, thread_id: int | None = None) -> dict[str, Any]:
        """Step over."""
        self._require_confirmed_execution()
        tid = thread_id or self._state.current_thread_id
        if tid is None:
            raise RuntimeError("No thread for stepping")

        response = await self._request_execution(lambda: self._client.step_over(tid))
        return {"success": response.success, "threadId": tid}

    async def step_in(
        self, thread_id: int | None = None, target_id: int | None = None
    ) -> dict[str, Any]:
        """Step into, optionally targeting a specific call on the line."""
        self._require_confirmed_execution()
        tid = thread_id or self._state.current_thread_id
        if tid is None:
            raise RuntimeError("No thread for stepping")

        response = await self._request_execution(
            lambda: self._client.step_in(tid, target_id=target_id)
        )
        return {"success": response.success, "threadId": tid}

    async def get_step_in_targets(self, frame_id: int | None = None) -> list[dict[str, Any]]:
        """Get available step-in targets for a frame."""
        fid = frame_id or self._state.current_frame_id
        if fid is None:
            raise RuntimeError(
                "No frame for step-in targets. Call get_call_stack first or provide frame_id."
            )
        response = await self._client.step_in_targets(fid)
        if response.success:
            targets = response.body.get("targets", [])
            return [{"id": t["id"], "label": t["label"]} for t in targets]
        return []

    async def step_out(self, thread_id: int | None = None) -> dict[str, Any]:
        """Step out."""
        self._require_confirmed_execution()
        tid = thread_id or self._state.current_thread_id
        if tid is None:
            raise RuntimeError("No thread for stepping")

        response = await self._request_execution(lambda: self._client.step_out(tid))
        return {"success": response.success, "threadId": tid}

    async def pause(self, thread_id: int | None = None) -> dict[str, Any]:
        """Pause execution.

        If no thread_id is provided, uses current_thread_id or queries
        available threads and pauses the first one.
        """
        tid = thread_id or self._state.current_thread_id
        if tid is None:
            # Query threads and use the first one
            threads = await self.get_threads()
            if threads:
                tid = threads[0].id
                logger.debug(f"pause: no thread_id provided, using first thread {tid}")
            else:
                raise RuntimeError("No threads available to pause. The program may not be running.")

        response = await self._client.pause(tid)
        return {"success": response.success, "threadId": tid}

    # Inspection

    async def get_threads(self) -> list[ThreadInfo]:
        """Get all threads."""
        response = await self._client.threads()
        if response.success:
            threads = [
                ThreadInfo(id=t["id"], name=t.get("name", f"Thread {t['id']}"))
                for t in response.body.get("threads", [])
            ]
            if self._state.threads != threads:
                self._state.threads = threads
                self._publish_resource_updates(STATE_URI, THREADS_URI)
            return threads
        return []

    async def get_stack_trace(
        self, thread_id: int | None = None, start_frame: int = 0, levels: int = 20
    ) -> list[StackFrame]:
        """Get stack trace for thread."""
        self._require_confirmed_execution()
        tid = thread_id or self._state.current_thread_id
        if tid is None:
            raise RuntimeError("No thread for stack trace")

        # Retry on CORDBG_E_PROCESS_NOT_SYNCHRONIZED (0x80131302) — race
        # between stopped event and ICorDebug internal synchronization.
        # Occurs after step_in/step_over/step_out when stackTrace is called
        # before netcoredbg finishes syncing the debuggee process.
        max_retries = 3
        retry_delay = 0.1  # 100ms between retries
        response = None
        for attempt in range(max_retries + 1):
            response = await self._client.stack_trace(tid, start_frame, levels)
            if response.success:
                break
            if "0x80131302" in (response.message or "") and attempt < max_retries:
                logger.debug(
                    "stack_trace: PROCESS_NOT_SYNCHRONIZED, retry %d/%d after %.0fms",
                    attempt + 1,
                    max_retries,
                    retry_delay * 1000,
                )
                await asyncio.sleep(retry_delay)
                continue
            break

        assert response is not None
        logger.debug(
            f"stack_trace response for thread {tid}: success={response.success}, "
            f"body={response.body}, message={response.message}"
        )
        if response.success:
            frames = []
            raw_frames = response.body.get("stackFrames", [])
            logger.debug(f"Parsing {len(raw_frames)} stack frames")
            for f in raw_frames:
                source = f.get("source", {})
                frames.append(
                    StackFrame(
                        id=f["id"],
                        name=f.get("name", "<unknown>"),
                        source=source.get("path") if source else None,
                        line=f.get("line", 0),
                        column=f.get("column", 0),
                    )
                )
            if frames and self._state.current_frame_id != frames[0].id:
                self._state.current_frame_id = frames[0].id
                self._publish_resource_updates(STATE_URI)
            return frames
        else:
            logger.warning(f"stack_trace failed for thread {tid}: {response.message}")
            return []

    async def get_scopes(self, frame_id: int | None = None) -> list[dict[str, Any]]:
        """Get scopes for frame."""
        self._require_confirmed_execution()
        fid = frame_id or self._state.current_frame_id
        logger.debug(
            f"get_scopes: frame_id={frame_id}, current_frame_id={self._state.current_frame_id}, "
            f"resolved_fid={fid}"
        )
        if fid is None:
            raise RuntimeError(
                "No frame for scopes. Call get_call_stack first to select a frame, "
                "or provide frame_id explicitly."
            )

        response = await self._client.scopes(fid)
        if response.success:
            scopes = response.body.get("scopes", [])
            logger.debug(f"get_scopes: found {len(scopes)} scopes for frame {fid}")
            return scopes
        logger.warning(f"get_scopes failed for frame {fid}: {response.message}")
        return []

    async def get_variables(
        self,
        variables_reference: int,
        filter: str | None = None,
        start: int | None = None,
        count: int | None = None,
    ) -> list[Variable]:
        """Get variables for scope/variable, with optional paging and filtering."""
        self._require_confirmed_execution()
        response = await self._client.variables(
            variables_reference, filter=filter, start=start, count=count
        )
        if response.success:
            return [
                Variable(
                    name=v["name"],
                    value=v.get("value", ""),
                    type=v.get("type"),
                    variables_reference=v.get("variablesReference", 0),
                    named_variables=v.get("namedVariables", 0),
                    indexed_variables=v.get("indexedVariables", 0),
                )
                for v in response.body.get("variables", [])
            ]
        return []

    def get_progress(self) -> list[dict[str, Any]]:
        """Get active adapter progress entries."""
        return [entry.to_dict() for entry in self._state.active_progress.values()]

    async def get_loaded_sources(self) -> list[dict[str, Any]]:
        """Get loaded sources from the adapter and refresh the live source view."""
        client = self._client
        generation = self._active_dap_run
        state = self._state

        def parse_sources(response: DAPResponse) -> dict[str, LoadedSource]:
            loaded_by_key: dict[str, LoadedSource] = {}
            for raw_source in response.body.get("sources", []):
                source = LoadedSource.from_source(raw_source)
                loaded_by_key[self._loaded_source_key(source)] = source
            return loaded_by_key

        def apply_snapshot(response: DAPResponse) -> None:
            if (not response.success or self._client is not client
                    or self._active_dap_run != generation or self._state is not state
                    or (generation is not None and client.active_generation != generation)):
                return
            loaded_by_key = parse_sources(response)
            if state.loaded_sources != loaded_by_key:
                state.loaded_sources = loaded_by_key
                self._publish_resource_updates(STATE_URI)

        response = await client.loaded_sources(on_response=apply_snapshot)
        if response.success:
            return [source.to_dict() for source in parse_sources(response).values()]
        raise RuntimeError(response.message or "Failed to get loaded sources")

    async def disassemble(
        self,
        memory_reference: str,
        offset: int = 0,
        instruction_offset: int = 0,
        instruction_count: int = 64,
        resolve_symbols: bool = True,
    ) -> list[dict[str, Any]]:
        """Disassemble machine instructions from a DAP memory reference."""
        self._require_confirmed_execution()
        if not memory_reference:
            raise ValueError("memory_reference is required")
        if instruction_count <= 0:
            raise ValueError("instruction_count must be greater than 0")

        response = await self._client.disassemble(
            memory_reference,
            offset=offset,
            instruction_offset=instruction_offset,
            instruction_count=instruction_count,
            resolve_symbols=resolve_symbols,
        )
        if response.success:
            return list(response.body.get("instructions", []))
        raise RuntimeError(response.message or "Failed to disassemble memory")

    async def get_locations(self, location_reference: int) -> dict[str, Any]:
        """Resolve a DAP locationReference into source coordinates."""
        self._require_confirmed_execution()
        if location_reference <= 0:
            raise ValueError("location_reference must be greater than 0")

        response = await self._client.locations(location_reference)
        if response.success:
            body = response.body
            result = {
                "source": body.get("source", {}),
                "line": body.get("line"),
                "column": body.get("column"),
                "end_line": body.get("endLine"),
                "end_column": body.get("endColumn"),
            }
            result["endLine"] = result["end_line"]
            result["endColumn"] = result["end_column"]
            return result
        raise RuntimeError(response.message or "Failed to resolve location")

    async def read_memory(
        self,
        memory_reference: str,
        offset: int = 0,
        count: int = 0,
    ) -> dict[str, Any]:
        """Read bytes from a DAP memory reference."""
        self._require_confirmed_execution()
        if not memory_reference:
            raise ValueError("memory_reference is required")
        if count < 0:
            raise ValueError("count must be greater than or equal to 0")
        if count == 0:
            return {"address": "", "unreadable_bytes": 0, "data": ""}

        response = await self._client.read_memory(memory_reference, offset=offset, count=count)
        if response.success:
            return {
                "address": response.body.get("address", ""),
                "unreadable_bytes": response.body.get("unreadableBytes", 0),
                "data": response.body.get("data", ""),
            }
        raise RuntimeError(response.message or "Failed to read memory")

    async def write_memory(
        self,
        memory_reference: str,
        data: str,
        offset: int = 0,
        allow_partial: bool = False,
    ) -> dict[str, Any]:
        """Write base64-encoded bytes to a DAP memory reference."""
        self._require_confirmed_execution()
        if not memory_reference:
            raise ValueError("memory_reference is required")
        try:
            base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError) as e:
            raise ValueError("data must be valid base64") from e

        response = await self._client.write_memory(
            memory_reference,
            data,
            offset=offset,
            allow_partial=allow_partial,
        )
        if response.success:
            return {
                "bytes_written": response.body.get("bytesWritten", 0),
                "offset": response.body.get("offset", offset),
            }
        raise RuntimeError(response.message or "Failed to write memory")

    async def evaluate(
        self, expression: str, frame_id: int | None = None, context: str = "watch"
    ) -> dict[str, Any]:
        """Evaluate expression."""
        self._require_confirmed_execution()
        fid = frame_id or self._state.current_frame_id
        response = await self._client.evaluate(expression, fid, context)
        if response.success:
            return {
                "result": response.body.get("result", ""),
                "type": response.body.get("type"),
                "variablesReference": response.body.get("variablesReference", 0),
            }
        else:
            return {"error": response.message or "Evaluation failed"}

    async def configure_exception_breakpoints(self, filters: list[str]) -> bool:
        """Configure which exceptions should pause the debugger.

        Args:
            filters: List of exception filter names

        Returns:
            True if successful
        """
        response = await self._client.set_exception_breakpoints(filters)
        return response.success

    async def get_exception_info(self, thread_id: int | None = None) -> dict[str, Any] | None:
        """Get exception info for thread."""
        tid = thread_id or self._state.current_thread_id
        if tid is None:
            return None

        response = await self._client.exception_info(tid)
        if response.success:
            if self._state.exception_info != response.body:
                self._state.exception_info = response.body
                self._publish_resource_updates(STATE_URI)
            return response.body
        return None

    async def get_exception_context(
        self,
        max_frames: int = 10,
        include_variables_for_frames: int = 1,
        max_inner_exceptions: int = 5,
    ) -> dict[str, Any]:
        """Get full exception context in a single call (exception autopsy).

        Returns exception type, message, inner exception chain, stack frames
        with source locations, and local variables for top N frames.
        Replaces the manual sequence:
        get_exception_info + get_call_stack + get_scopes + get_variables.
        """
        if self._state.state != DebugState.STOPPED:
            raise RuntimeError("Program is not stopped")
        if self._state.stop_reason != "exception":
            raise RuntimeError(
                f"Not stopped at an exception (reason: {self._state.stop_reason}). "
                "Use get_call_stack + get_variables instead."
            )

        tid = self._state.current_thread_id
        if tid is None:
            raise RuntimeError("No active thread")

        result: dict[str, Any] = {"threadId": tid}

        # 1. Exception info from DAP
        exc_info = await self.get_exception_info(tid)
        result["exception"] = exc_info or {}

        # 2. Stack frames
        frames = await self.get_stack_trace(thread_id=tid, levels=max_frames)
        frame_data = []
        for i, frame in enumerate(frames):
            fd: dict[str, Any] = {
                "index": i,
                "name": frame.name,
                "source": frame.source,
                "line": frame.line,
                "column": frame.column,
                "id": frame.id,
            }

            # Include variables for top N frames
            if i < include_variables_for_frames:
                try:
                    scopes = await self.get_scopes(frame.id)
                    scope_vars = {}
                    for scope in scopes:
                        ref = scope.get("variablesReference", 0)
                        if ref:
                            variables = await self.get_variables(ref)
                            scope_vars[scope.get("name", "Locals")] = [
                                {"name": v.name, "value": v.value, "type": v.type}
                                for v in variables[:20]  # Cap at 20 vars per scope
                            ]
                    fd["variables"] = scope_vars
                except Exception as e:
                    fd["variables"] = {"error": str(e)}

            frame_data.append(fd)

        result["frames"] = frame_data
        result["totalFrames"] = len(frames)

        # 3. Inner exceptions via $exception evaluation
        inner_exceptions = []
        prefix = "$exception.InnerException"
        for depth in range(1, max_inner_exceptions + 1):
            try:
                type_result = await self.evaluate(f"{prefix}.GetType().FullName")
                if "error" in type_result:
                    break
                msg_result = await self.evaluate(f"{prefix}.Message")
                inner_exceptions.append(
                    {
                        "type": type_result.get("result", "Unknown"),
                        "message": msg_result.get("result", ""),
                        "depth": depth,
                    }
                )
                prefix = f"{prefix}.InnerException"
            except Exception:
                break

        result["innerExceptions"] = inner_exceptions

        return result

    async def get_stop_context(
        self,
        include_variables: bool = True,
        include_output_tail: int = 10,
    ) -> dict[str, Any]:
        """Get rich context when stopped at any breakpoint — one call instead of many.

        Returns: stop reason, stack trace with source, locals in top frame,
        hit count for current location, recent output lines.
        """
        if self._state.state != DebugState.STOPPED:
            raise RuntimeError("Program is not stopped")

        tid = self._state.current_thread_id
        result: dict[str, Any] = {
            "state": self._state.state.value,
            "reason": self._state.stop_reason,
            "threadId": tid,
            "description": self._state.stop_description,
            "text": self._state.stop_text,
        }

        # Stack trace (top 5 frames)
        if tid is not None:
            frames = await self.get_stack_trace(thread_id=tid, levels=5)
            frame_data = []
            for frame in frames:
                fd: dict[str, Any] = {
                    "name": frame.name,
                    "source": frame.source,
                    "line": frame.line,
                    "id": frame.id,
                }
                frame_data.append(fd)
            result["frames"] = frame_data

            # Variables for top frame
            if include_variables and frames:
                try:
                    scopes = await self.get_scopes(frames[0].id)
                    local_vars = []
                    for scope in scopes:
                        ref = scope.get("variablesReference", 0)
                        if ref:
                            variables = await self.get_variables(ref)
                            for v in variables[:15]:
                                local_vars.append(
                                    {
                                        "name": v.name,
                                        "value": v.value,
                                        "type": v.type,
                                    }
                                )
                            break  # Only first scope (Locals)
                    result["locals"] = local_vars
                except Exception as e:
                    result["locals"] = [{"error": str(e)}]

            # Hit count for current location.
            # Resolve runtime -> requested line so the count matches the
            # key used by _update_hit_count (stable for DAP-adjusted bps).
            if frames and frames[0].source and frames[0].line:
                key = self._resolve_hit_count_key(frames[0].source, frames[0].line)
                result["hitCount"] = self._state.hit_counts.get(key, 0)

        # Recent output
        if include_output_tail > 0:
            tail_entries = list(self._state.output_buffer)[-include_output_tail:]
            result["recentOutput"] = [
                {"text": e.text.rstrip(), "category": e.category}
                for e in tail_entries
                if e.text.strip()  # Skip empty lines
            ]

        # Exception info if stopped at exception
        if self._state.stop_reason == "exception" and tid is not None:
            try:
                result["exception"] = await self.get_exception_info(tid)
            except Exception:
                pass

        return result
