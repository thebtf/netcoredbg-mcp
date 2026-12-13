"""Offline checks using a pipe peer, without an apphost, debugger or debuggee."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from .native_assembled_profiles import CATALOG
from .native_installed_stdio import capture_installed, compare_installed

PIPE_PEER = r"""
import json
import os
import sys
from pathlib import Path

legacy, project_flag, project, fixture, case = sys.argv[1:]
assert (legacy, project_flag) == ("--legacy-compat", "--project")
assert os.path.isdir(project), "missing peer project"
assert os.path.samefile(project, os.getcwd()), "peer cwd is not the project"
assert os.environ["CAPTURE_TEST_VALUE"] == "restricted environment"
assert "GITHUB_ACTIONS" not in os.environ
catalog = json.loads(Path(fixture).read_text(encoding="utf-8"))["catalog"]
if case == "drift":
    del catalog["tools"]["get_threads"]
    schema = catalog["tools"]["get_exception_context"]["inputSchema"]
    schema["properties"]["max_frames"]["default"] = 99
families = {"prompts/list": "prompts", "resources/list": "resources",
            "resources/templates/list": "resourceTemplates", "tools/list": "tools"}
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method, params = request["method"], request["params"]
    reply = {"jsonrpc": "2.0", "id": request["id"]}
    if method == "initialize":
        if case == "startup-error":
            print("fixture rejected initialize", file=sys.stderr, flush=True)
            reply["error"] = {"code": -32603, "message": "startup rejected"}
        else:
            reply["result"] = {"protocolVersion": "2025-11-25"}
    elif method in families:
        family = families[method]
        rows = list(catalog[family].values())
        if family == "tools" and not params:
            reply["result"] = {family: rows[:10], "nextCursor": "remaining"}
        elif family == "tools":
            assert params == {"cursor": "remaining"}
            reply["result"] = {family: rows[10:]}
        else:
            reply["result"] = {family: rows}
    elif method == "tools/call":
        assert params == {"name": "get_debug_state", "arguments": {}}
        body = json.dumps({"state": "idle"})
        reply["result"] = {"content": [{"type": "text", "text": body}],
                           "isError": case == "drift"}
    elif method == "prompts/get" and params["name"] == "debug":
        reply["result"] = {"messages": [{"role": "user", "content": {
            "type": "text", "text": "Read get_threads()."}}]}
    elif method == "resources/read" and params["uri"] != "debug://threads":
        uri = params["uri"]
        bodies = {"debug://state": '{"state":"idle"}', "debug://output": "",
                  "debug://breakpoints": "{}"}
        reply["result"] = {"contents": [{"uri": uri, "text": bodies[uri]}]}
    elif method == "resources/read":
        reply["error"] = {
            "code": 0, "message": "Error reading resource debug://threads: DAP client not running"
        }
    elif method == "prompts/get":
        reply["error"] = {"code": 0, "message": "fixture prompt refusal"}
    else:
        raise ValueError(method)
    print(json.dumps(reply, separators=(",", ":")), flush=True)
"""


class InstalledStdioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.cwd = self.root / "console fixture"
        self.cwd.mkdir()
        self.env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
        self.env["CAPTURE_TEST_VALUE"] = "restricted environment"

    async def capture(self, case):
        command = [
            sys.executable,
            "-I",
            "-B",
            "-u",
            "-c",
            PIPE_PEER,
            "--legacy-compat",
            "--project",
            str(self.cwd),
            str(CATALOG),
            case,
        ]
        return await capture_installed(command, self.cwd, self.env, self.root / case)

    def trace(self, case):
        return json.loads((self.root / case / "trace.json").read_text(encoding="utf-8"))

    async def test_same_wire_exposes_removed_tool_changed_default_and_refusals(self):
        baseline = await self.capture("baseline")
        summary = await self.capture("drift")
        trace = self.trace("drift")
        self.assertEqual(baseline["catalog"]["differences"], [])
        self.assertTrue(baseline["safeRead"]["observedIdle"])
        self.assertEqual(
            summary["catalog"]["differences"],
            [
                "/tools/get_exception_context/inputSchema/properties/max_frames/default",
                "/tools/get_threads",
            ],
        )
        self.assertEqual(trace["capture"]["lists"]["tools"]["pages"], [10, 124])
        self.assertFalse(summary["safeRead"]["observedIdle"])
        self.assertEqual(summary["renderedPrompts"], ["debug"])
        self.assertEqual(summary["resourceReads"]["debug://threads"]["contents"], 0)
        self.assertEqual(summary["resourceReads"]["debug://threads"]["error"]["code"], 0)
        self.assertTrue(summary["eof"]["natural"])
        report = compare_installed(self.trace("baseline"), trace)
        self.assertFalse(report["complete"])
        self.assertIn("tool:get_threads()", report["references"]["candidate_regressions"])
        self.assertTrue(
            next(row for row in report["resources"] if row["uri"] == "debug://threads")[
                "matchedIdleRefusal"
            ]
        )

    async def test_startup_refusal_keeps_the_original_reply_and_stderr(self):
        with self.assertRaisesRegex(ValueError, "startup rejected"):
            await self.capture("startup-error")
        trace = self.trace("startup-error")
        self.assertEqual(
            trace["frames"][-1],
            {
                "direction": "received",
                "text": (
                    '{"jsonrpc":"2.0","id":1,'
                    '"error":{"code":-32603,"message":"startup rejected"}}' + os.linesep
                ),
            },
        )
        self.assertIsNotNone(trace["eof"]["exitCode"])
        self.assertEqual(trace["eof"]["remainingObservedPids"], [])
        self.assertEqual(
            (self.root / "startup-error" / "stderr.log").read_text().strip(),
            "fixture rejected initialize",
        )
