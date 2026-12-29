"""Data-only controls for the clean Linux guest observer; no Docker or installed process."""

import asyncio
import json
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from . import native_linux_guest_plans as plans
from .native_clean_linux_transport import verify_exec
from .native_protocol_subscriptions import NotificationWire


class Replay:
    """Feed the real wire reader protocol replies and expose a separate file readback."""

    def __init__(self, root, inputs, fault=None):
        self.root, self.inputs, self.fault = root, inputs, fault
        self.files = dict(inputs)
        self.stdout = asyncio.StreamReader()
        self.stdin = self
        self.pending = {}
        self.cancelled = None
        self.active = None

    def reply(self, request, **fields):
        self.stdout.feed_data((json.dumps({"jsonrpc": "2.0", "id": request, **fields}) + "\n").encode())

    def write(self, data):
        frame = json.loads(data)
        request = frame.get("id")
        method = frame.get("method")
        if method == "initialize":
            self.reply(request, result={"protocolVersion": plans.PROTOCOL})
        elif method == "tools/list":
            names = (plans.SOURCE, plans.VALIDATE, plans.RUN, plans.RESULT, plans.EVIDENCE,
                     plans.STOP, plans.TAIL, plans.WAIT, plans.STATE)
            self.reply(request, result={"tools": [{"name": name} for name in names]})
        elif method == "notifications/cancelled":
            self.cancelled = frame["params"]["requestId"]
            if self.fault == "cancel-success":
                self.reply(self.cancelled, result={})
            else:
                self.reply(self.cancelled, error={"code": 0, "message": "Request cancelled"})
        elif method == "tools/call":
            params = frame["params"]
            if params["name"] in (plans.SOURCE, plans.VALIDATE, plans.RUN):
                callback = f"roots-{request}"
                self.pending[callback] = (request, params)
                self.reply(callback, method="roots/list", params={})
            else:
                self.tool_reply(request, params)
        elif method is None:
            parent, params = self.pending.pop(request)
            if parent == self.cancelled or frame["result"]["roots"] != [{"uri": self.root.as_uri()}]:
                raise AssertionError("The client granted a wrong or abandoned grant")
            self.tool_reply(parent, params)
        elif method != "notifications/initialized":
            raise AssertionError(f"Unexpected MCP method: {method}")

    async def drain(self):
        pass

    def tool_reply(self, request, params):
        name, args = params["name"], params["arguments"]
        path = args.get("plan_path")
        run = args.get("run_id")
        if path:
            invalid = PurePosixPath(path).name == plans.INVALID
            validation = {"status": "INVALID_SETUP" if invalid else "PASS", "can_run": not invalid,
                          "case_count": 0 if invalid else 1,
                          "plan_source": {"kind": "file", "path": path, "format": "json"},
                          "validation_errors": ["plan_path JSON parse failed: invalid JSON document"] if invalid else []}
        if name == plans.SOURCE:
            data = {"project_root": "/tmp" if self.fault == "wrong-root" else str(self.root),
                    "lines": [{"text": self.inputs[plans.MARKER].decode().rstrip()}]}
        elif name == plans.VALIDATE:
            data = validation
            if not invalid and self.fault == "validation-write":
                self.files[plans.DESTINATION] = self.inputs[plans.BASELINE]
        elif name == plans.RUN:
            self.active = PurePosixPath(path).stem
            data = {"run_id": self.active, "final": False, "validation": validation}
            if self.active == "effect" and self.fault != "fake-effect":
                self.files[plans.DESTINATION] = self.inputs[plans.BASELINE]
        elif name == plans.EVIDENCE:
            data = {"run_id": self.active, "final": False,
                    "event_cursor": {"sources": {"app_diagnostics": {"entry_count": 1}}}}
        elif name == plans.TAIL:
            kinds = ["started", "stop_requested", "stopped"]
            owner = "foreign" if self.fault == "foreign-events" else "held"
            data = {"run_id": "held", "final": True, "dropped_count": 0,
                    "events": [{"run_id": owner, "kind": kind} for kind in kinds]}
        elif name == plans.STOP or (name == plans.RESULT and run == "held"):
            data = {"run_id": "held", "final": True, "stopped": True, "lifecycle_status": "STOPPED",
                    "cleanup": {"status": "PASS", "failures": []}}
        elif name == plans.WAIT:
            data = {"run_id": "effect", "final": True, "status": "PASS"}
        elif name == plans.RESULT and run == "effect":
            expected = self.inputs[plans.BASELINE]
            path = str(self.root / plans.DESTINATION)
            observed = {"kind": "file.json", "status": "PASS", "jsonpath": "$.run_id", "resolved_path": path,
                        "value": json.loads(expected)["run_id"]}
            written = {"status": "PASS", "path": path, "source": "baseline_file", "char_count": len(expected.decode()),
                       "byte_count": len(expected)}
            data = {"run_id": "effect", "final": True, "status": "PASS", "action_count": 0,
                    "baseline": {"status": "PASS", "steps": [{"id": "effect", "kind": "fixture.restore",
                                                             "status": "PASS", "result": written}]},
                    "cases": [{"transitions": [{"probes": {"before": [], "after": [observed]}}]}],
                    "cleanup": {"status": "PASS", "failures": []}}
        elif name == plans.STATE:
            data = {"state": "idle", "debuggeePid": None, "debuggeeAlive": False}
        else:
            raise AssertionError(f"Unexpected tool: {params}")
        self.reply(request, result={"content": [{"type": "text", "text": json.dumps({"data": data})}]})


class GuestFileWorkerTraceControls(TestCase):
    def test_worker_must_be_owned_by_the_original_host_and_exit_naturally(self):
        host = plans.GUEST_HOST
        worker = plans.WORKER_ARGUMENT
        start = (f'41 execve("{host}", ["{host}", "--legacy-compat"], 0x10) = 0\n'
                 '41 clone(flags=CLONE_THREAD|CLONE_VM) = 42\n')
        first = ('42 vfork( <unfinished ...>\n'
                 f'47 execve("{host}", ["{host}", "{worker}"], 0x11) = 0\n'
                 '42 <... vfork resumed>) = 47\n')
        command = f'43 execve("{host}", ["{host}", "{worker}"], 0x12) = 0\n'
        second = '41 vfork() = 43\n' + command + '43 +++ exited with 0 +++\n'
        retired = '47 +++ exited with 0 +++\n'
        end = '42 +++ exited with 0 +++\n41 +++ exited with 0 +++\n'

        def verify(raw):
            trace = verify_exec(raw, host, family=True, argv=(host, "--legacy-compat"))
            return plans.verify_worker_family(trace)

        self.assertEqual(verify(start + first + retired + end), [47])
        self.assertEqual(verify(start + first + second + retired + end), [47, 43])
        with self.assertRaises(ValueError):
            verify(start + end)
        with self.assertRaises(ValueError):
            verify(start.replace("CLONE_THREAD|CLONE_VM", "SIGCHLD") + first + retired + end)
        for fault, changed in {
            "substituted argument": second.replace(worker, "--legacy-compat"),
            "substituted image": second.replace(host, "/bin/true", 1),
            "worker-spawned child": second.replace("41 vfork", "47 vfork"),
            "missing exec": second.replace(command, ""),
            "repeated exec": second.replace(command, command * 2),
            "failed exec": second.replace("0x12) = 0", "0x12) = -1 ENOENT"),
            "nonzero exit": second.replace("exited with 0", "exited with 1"),
            "signal death": second.replace("exited with 0", "killed by SIGKILL"),
        }.items():
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                verify(start + first + changed + retired + end)


class GuestFilePlanControls(IsolatedAsyncioTestCase):
    async def exercise(self, fault=None):
        root = PurePosixPath("/tmp/owned-work")
        inputs = plans._inputs(root, "control")
        guest = Replay(root, inputs, fault=fault)
        wire = NotificationWire(SimpleNamespace(stdin=guest.stdin, stdout=guest.stdout))
        record = {}
        await plans._exercise(wire, root, inputs, lambda _, name: guest.files.get(name), record)
        plans._cancel_reply(wire, record["cancelledRequest"])
        return record

    async def test_complete_replay_correlates_two_runs_and_abandoned_lookup(self):
        record = await self.exercise()
        self.assertEqual((record["heldRunId"], record["effectRunId"]), ("held", "effect"))
        self.assertEqual(record["heldRootsCallback"], f"roots-{record['cancelledRequest']}")

    async def test_stalled_eof_retires_connector_and_keeps_original_wire(self):
        root = PurePosixPath('/tmp/owned-work')
        inputs = plans._inputs(root, 'control')
        guest = Replay(root, inputs)
        guest.close = lambda: None
        guest.returncode = None

        def kill():
            guest.returncode = -1
            guest.stdout.feed_eof()

        async def wait():
            return guest.returncode

        guest.kill, guest.wait = kill, wait
        record = {}
        deadline = plans._timeout
        with TemporaryDirectory() as folder:
            output = Path(folder)
            with patch.object(asyncio, 'create_subprocess_exec', new=AsyncMock(return_value=guest)), patch.object(
                    plans, '_timeout', side_effect=lambda seconds: deadline(0 if seconds == 12 else seconds)):
                with self.assertRaises(TimeoutError):
                    await plans._session([], output, root, inputs, lambda _, name: guest.files.get(name), record)
            self.assertIn('notifications/cancelled', (output / 'stdio.jsonl').read_text(encoding='utf-8'))
        self.assertTrue(record['eofTimedOut'])
        self.assertNotIn('peerExit', record)
        self.assertEqual(guest.returncode, -1)

    async def test_pass_reply_cannot_replace_the_real_file_effect(self):
        with self.assertRaisesRegex(ValueError, "restore the real file bytes"):
            await self.exercise("fake-effect")

    async def test_refuses_write_during_validate_only(self):
        with self.assertRaisesRegex(ValueError, "Validation mutated the destination"):
            await self.exercise("validation-write")

    async def test_refuses_another_runs_cancellation_events(self):
        with self.assertRaisesRegex(ValueError, "retain its cancellation events"):
            await self.exercise("foreign-events")

    async def test_refuses_a_successful_reply_to_the_abandoned_call(self):
        with self.assertRaisesRegex(ValueError, "abandoned source lookup"):
            await self.exercise("cancel-success")

    async def test_refuses_marker_at_the_wrong_callback_root(self):
        with self.assertRaisesRegex(ValueError, "granted by the roots callback"):
            await self.exercise("wrong-root")
