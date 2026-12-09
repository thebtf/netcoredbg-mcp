"""Replay scoped instrumentation evidence without launching an installed peer."""

import json
from pathlib import PurePosixPath, PureWindowsPath

import pytest

from . import native_debugger_qualification_instrumentation as instrumentation
from .native_instrumentation_oracle import expected_rows
from .native_replacement_verify import save
from .test_native_inspection_wire_replay import opening, request, result

NONCE = "de95dd4110bf4ea19e8cdee757ba39db"


class Trial:
    def __init__(self, output, scope, side, origin, work, mutation):
        path = output / scope / side
        path.mkdir(parents=True)
        self.path, self.scope, self.side, self.mutation = path, scope, side, mutation
        self.origin = origin
        self.project = work / "fixture/NativeInstrumentApp.csproj"
        self.source, self.other = (self.project.with_name(name) for name in instrumentation.SOURCES)
        self.program = self.project.parent / "bin/Debug/net8.0/NativeInstrumentApp.dll"
        self.frames, self.labels, self.stops = opening(), {}, []
        self.targets = [[521, 1700000000.0]]
        self.launch = {
            "program": str(self.program),
            "cwd": str(self.project.parent),
            "pre_build": False,
            "stop_at_entry": False,
            "build_project": str(self.project),
            "env": {
                "NCD039_ORACLE_DIR": str(work / scope / side),
                "NCD039_ORACLE_NONCE": NONCE,
            },
        }

    def call(self, tool, arguments=None, *, label=None, data=None, **body):
        ordinal = len(self.labels) + 1
        ident = ordinal + 1
        self.labels[f"{ordinal}:{label or tool}"] = ident
        if data is not None:
            body["data"] = data
        self.frames.extend([request(ident, tool, **(arguments or {})), result(ident, **body)])

    def stack(self, phase, site, file, line, function, *, continued=False):
        where = {"path": str(file)} if self.mutation == "source-object" else str(file)
        frame = {"id": len(self.stops), "line": line, "source": where, "name": function}
        if continued:
            timed_out = (self.mutation, phase, site) == ("first-continue-timeout", "first", "before-checkpoint")
            self.call(
                "continue_execution",
                label=f"continue-{site}",
                state="running" if timed_out else "stopped",
                timed_out=timed_out,
                location={"file": str(file), "line": line},
            )
        self.stops.append(
            {"phase": phase, "site": site, "target": self.targets[-1], "frame": frame}
        )
        pid = 999 if self.mutation == "stop-owner" else self.targets[-1][0]
        self.call(
            "get_debug_state",
            label=f"{site}-state",
            data={
                "state": "stopped",
                "stopReason": "breakpoint",
                "debuggeePid": pid,
            },
        )
        self.call(
            "get_call_stack",
            {"levels": 1},
            label=f"{site}-stack",
            state="stopped",
            data={"frames": [frame]},
        )

    def start(self):
        self.call("start_debug", self.launch, data={"success": True, "program": str(self.program)})

    def stock(self, shifted):
        def point(file, line, **options):
            return {"file": str(file), "line": line, **options}

        secondary, checkpoint = point(self.other, 10), point(self.source, 58)
        self.call("add_breakpoint", secondary, data=secondary)
        self.call("add_breakpoint", checkpoint, data=checkpoint)
        self.start()
        direct = point(self.source, 47, expression="counter")
        grouped = point(self.source, 48, expression="traced")
        group_point = point(self.source, 56)
        direct_id, group_id = f"{self.side}-direct", f"{self.side}-grouped"
        self.call("add_tracepoint", direct, data={**direct, "id": direct_id})
        group = {"group": "stock-pass", "status": "PASS"}
        group_arg = {"name": "stock-pass"}
        self.call(
            "instrumentation_group_create",
            {
                **group_arg,
                "breakpoints": [group_point],
                "tracepoints": [grouped],
            },
            data={**group, "tracepoints": [{**grouped, "id": group_id}]},
        )
        cursor = {"buffer_size": 0, "tracepoint_id": None, "after_ordinal": 0}
        filtered = {**cursor, "tracepoint_id": direct_id}
        self.call("mark_trace_cursor", data={"cursor": cursor})
        self.call(
            "mark_trace_cursor",
            {"tracepoint_id": direct_id},
            label="mark-filtered-cursor",
            data={"cursor": filtered},
        )
        self.stack("first", "after-function", self.other, 10, "ControlSites.OtherFile()")
        file_filter = {"file": str(self.other)}
        self.call("clear_breakpoints", file_filter, state="stopped", data={"removed": 1})
        self.call(
            "list_breakpoints",
            file_filter,
            label="readback-after-file-clear",
            data={str(self.other): []},
        )
        self.stack(
            "first", "before-group-point", self.source, 56, "Program.RunPass()", continued=True
        )
        traces = []
        for spec, ident, values in (
            (direct, direct_id, [24, 26, 28]),
            (grouped, group_id, [23, 25, 27]),
        ):
            traces.append(
                [
                    {
                        **spec,
                        "tracepoint_id": ident,
                        "value": str(value),
                        "thread_id": 12,
                        "timestamp": index + 10,
                    }
                    for index, value in enumerate(values)
                ]
            )
        logs = [
            {key: row[key] for key in ("line", "expression", "value", "tracepoint_id")}
            for row in traces[1]
        ]
        self.call(
            "instrumentation_group_inspect",
            group_arg,
            data={
                **group,
                "summary": {"hit_count": 1, "trace_log_count": 3},
                "breakpoints": [{**group_point, "hit_count": 1}],
                "tracepoints": [{"id": group_id, "hit_count": 3, "logs": logs}],
            },
        )
        for ident, entries in zip((direct_id, group_id), traces, strict=True):
            wrong_cursor = self.mutation == "cursor" and ident == group_id
            if self.mutation == "trace-owner" and ident == group_id:
                entries[1]["tracepoint_id"] = direct_id
            self.call(
                "get_trace_delta",
                {"tracepoint_id": ident, "cursor": filtered if wrong_cursor else cursor},
                data={
                    "entries": entries,
                    "cursor": cursor,
                    "stale": False,
                    "truncated": False,
                    "next_cursor": {"tracepoint_id": ident},
                },
            )
            self.call(
                "get_trace_log",
                {"tracepoint_id": ident, "since": None},
                data={"entries": entries, "truncated": False},
            )
        after_first = {**filtered, "after_timestamp": traces[0][0]["timestamp"]}
        if self.mutation == "stalled-page":
            after_first = filtered
        self.call(
            "get_trace_delta",
            {"cursor": filtered, "limit": 1},
            label="filtered-limit-one",
            data={"entries": traces[0][:1], "stale": False, "limited": True,
                  "cursor": filtered, "next_cursor": after_first},
        )
        self.call(
            "get_trace_delta",
            {"cursor": after_first, "limit": 1},
            label="filtered-next-page",
            data={"entries": traces[0][:1] if self.mutation == "repeat-page" else traces[0][1:2],
                  "stale": False, "limited": True, "cursor": after_first},
        )
        self.call(
            "instrumentation_group_clear",
            group_arg,
            data={
                **group,
                "removed": {"breakpoints": 1, "tracepoints": 1},
            },
        )
        self.stack(
            "first", "before-checkpoint", self.source, 58, "Program.RunPass()", continued=True
        )
        self.call("remove_tracepoint", {"tracepoint_id": direct_id}, data={"removed": direct_id})
        self.call("clear_trace_log", data={"cleared": 6})
        expired = {"entries": [], "stale": True}
        cursor_args = {"cursor": cursor}
        self.call("get_trace_delta", cursor_args, label="cleared-cursor", data=expired)
        if shifted:
            self.call(
                "continue_execution",
                label="continue-before-checkpoint",
                state="stopped",
                location={"file": str(self.other), "line": 10},
            )
            self.stack("second", "after-function", self.other, 10, "ControlSites.OtherFile()")
            return {"kind": "stopped-after-acknowledged-file-clear", "location": self.stops[-1]}
        self.stack(
            "second", "before-checkpoint", self.source, 58, "Program.RunPass()", continued=True
        )
        leaked = traces[1][:1] if self.mutation == "leaked-trace" else []
        self.call("get_trace_log", label="removed-traces-before-restart", data={"entries": leaked})
        self.call("restart_debug", {"rebuild": False}, data={"success": True})
        self.targets.append([793, 1700000006.0])
        self.stack("first", "before-checkpoint", self.source, 58, "Program.RunPass()")
        self.call("get_trace_delta", cursor_args, label="retired-cursor", data=expired)
        self.call("clear_breakpoints", data={"removed": 1})
        self.call("continue_execution", label="continue-through-natural-exit", state="terminated")
        return None

    def programmable(self):
        function = "NativeInstrumentApp.Program.FunctionSite"
        args = {"function_name": function}
        options = {"hit_condition": None} if self.mutation != "omitted-hit-default" else {}
        self.call(
            "add_function_breakpoint",
            {**args, "condition": None, **options},
            data={"function": function},
        )
        condition = 'phase == "second"'
        self.call(
            "add_breakpoint",
            {"file": str(self.source), "line": 58, "condition": condition, "hit_condition": None},
            data={"condition": condition},
        )
        self.start()
        self.stack("first", "before-function", self.source, 64, function + "()")
        self.call("remove_function_breakpoint", args, data={"removed": True})
        if self.side == "candidate":
            other = {"file": str(self.other), "line": 10}
            self.call(
                "add_breakpoint",
                {**other, "hit_condition": "2"},
                label="hit-count-not-advertised",
                state="stopped",
                error="the debugger does not advertise support",
            )
            self.call(
                "remove_breakpoint",
                other,
                label="remove-unsupported-intent",
                data={"removed": True},
            )
        self.stack(
            "second", "before-checkpoint", self.source, 58, "Program.RunPass()", continued=True
        )
        self.call(
            "remove_breakpoint", {"file": str(self.source), "line": 58}, data={"removed": True}
        )
        state = "terminated" if self.side == "candidate" else "running"
        self.call(
            "continue_execution", label="continue-through-natural-exit", state=state, exit_code=0
        )

    def retain(self, shifted):
        difference = self.stock(shifted) if self.scope == "stock" else self.programmable()
        stock = self.origin["stockAdapter"]
        entry = self.origin[f"{self.side}Entry"]
        image = (
            str(type(self.project)(stock["path"]).with_name("other.exe"))
            if self.mutation == "adapter"
            else stock["path"]
        )
        observed = [
            {"pid": 8001, "image": entry, "target": False},
            {"pid": 8002, "image": image, "target": False},
        ]
        for pid, birth in self.targets:
            observed.append({"pid": pid, "birth": birth, "image": "dotnet", "target": True})
            rows = []
            for index, (phase, site, iteration, value) in enumerate(expected_rows(), 1):
                rows.append(
                    json.dumps(
                        {
                            "nonce": NONCE,
                            "pid": pid,
                            "birthUnixTicks": int(birth * 1e7),
                            "ordinal": index,
                            "phase": phase,
                            "site": site,
                            "iteration": iteration,
                            "value": value,
                        }
                    )
                )
                if shifted and (phase, site) == ("second", "after-function"):
                    break
                if (
                    len(self.targets) == 2
                    and pid == self.targets[0][0]
                    and (phase, site) == ("second", "before-checkpoint")
                ):
                    break
            (self.path / f"{NONCE}-{pid}-journal.jsonl").write_text(
                "\n".join(rows) + "\n", encoding="utf-8"
            )
        flags = ["--legacy-compat"] if self.side == "candidate" else []
        save(self.path / "frames.json", self.frames)
        save(
            self.path / "observation.json",
            {
                "side": self.side,
                "entry": entry,
                "adapter": stock,
                "connection": {"pid": 8001},
                "arguments": [*flags, "--project", str(self.project.parent)],
                "eof": True,
                "forced": False,
                "peerExit": 0,
                "error": None,
                "calls": self.labels,
                "nonce": NONCE,
                "stops": self.stops,
                "generations": self.targets,
                "confirmedReferenceDifference": difference,
                "cleanup": {
                    "complete": True,
                    "windowComplete": True,
                    "unidentifiedPids": [],
                    "remaining": [8002] if self.mutation == "survivor" else [],
                    "observed": observed,
                },
            },
        )


def evidence(output, platform, mutation=None):
    windows = platform == "windows-x64"
    root = PureWindowsPath("D:/owned") if windows else PurePosixPath("/owned")
    work = root / "instrumentation"
    origin = {
        "card": "NCD-007",
        "scope": "qualification",
        "platform": platform,
        "attempt": 3,
        "candidateEntry": str(root / "installed/candidate"),
        "referenceEntry": str(root / "installed/reference"),
        "stockAdapter": {
            "path": str(root / ("netcoredbg.exe" if windows else "netcoredbg")),
            "sha256": "a" * 64,
        },
    }
    for scope in ("stock", "programmable"):
        folder = output / scope
        folder.mkdir()
        for name, lines in {
            "Program.cs": {
                47: "TRACE",
                48: "GROUP_TRACE",
                56: "GROUP_POINT",
                58: "CHECKPOINT",
                65: "FUNCTION",
            },
            "ControlSites.cs": {10: "OTHER_FILE"},
        }.items():
            (folder / name).write_text(
                "\n".join(
                    f"// NCD039_{lines[i]}" if i in lines else "" for i in range(1, max(lines) + 1)
                ),
                encoding="utf-8",
            )
        for side in ("candidate", "reference"):
            changed = (
                mutation
                if (scope, side) in (("stock", "candidate"), ("programmable", "reference"))
                else None
            )
            shifted = windows and scope == "stock" and side == "reference"
            Trial(output, scope, side, origin, work, changed).retain(shifted)
    save(
        output / "identity.json",
        {
            "origin": origin,
            "project": str(work / "fixture/NativeInstrumentApp.csproj"),
            "sources": {
                name: instrumentation.pair.sha256(output / "stock" / name)
                for name in instrumentation.SOURCES
            },
        },
    )
    save(
        output / "programmable/stock-initialize.json",
        {
            "adapter": origin["stockAdapter"]["path"],
            "request": {"command": "initialize", "seq": 1},
            "exit": 0,
            "responses": [
                {
                    "type": "response",
                    "success": True,
                    "request_seq": 1,
                    "body": {
                        "supportsFunctionBreakpoints": True,
                        "supportsConditionalBreakpoints": True,
                    },
                }
            ],
        },
    )
    return origin


@pytest.mark.parametrize("platform", ["windows-x64", "linux-x64"])
def test_original_calls_keep_scope_cursor_and_stock_refusal(tmp_path, platform):
    origin = evidence(tmp_path, platform)
    result = instrumentation.replay(tmp_path, origin)
    assert sum(map(len, result["profiles"].values())) == 42
    row = next(
        row
        for row in result["profiles"]["add_breakpoint"]
        if row["id"] == "tool:add_breakpoint/hit_condition"
    )
    actual, released = (row[side]["programmable"]["exchanges"] for side in ("actual", "reference"))
    assert [item["request"]["params"]["arguments"]["hit_condition"] for item in actual] == [
        None,
        "2",
    ]
    assert [item["request"]["params"]["arguments"]["hit_condition"] for item in released] == [None]
    assert "does not advertise support" in actual[1]["response"]["result"]["content"][0]["text"]
    stock = result["witness"]["reference"]["stock"]
    assert stock["cleanup"]["remaining"] == []
    assert (stock["confirmedReferenceDifference"] is not None) == (platform == "windows-x64")
    assert len(stock["generations"]) == (1 if platform == "windows-x64" else 2)


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("cursor", "Unexpected instrumentation exchange: get_trace_delta"),
        ("trace-owner", "Trace value, target source, owner or order"),
        ("leaked-trace", "A removed tracepoint could have fired"),
        ("omitted-hit-default", "Unexpected instrumentation exchange: add_function_breakpoint"),
        ("adapter", "did not observe the prepared adapter"),
        ("stop-owner", "did not come from the original stopped owner"),
        ("survivor", "did not drain the prepared installed peer"),
        ("stalled-page", "first direct trace entry"),
        ("repeat-page", "second direct trace entry"),
        ("first-continue-timeout", "did not establish the witnessed stop"),
    ],
)
def test_replay_rejects_substituted_effect_or_cleanup(tmp_path, mutation, reason):
    origin = evidence(tmp_path, "windows-x64", mutation)
    with pytest.raises(ValueError, match=reason):
        instrumentation.replay(tmp_path, origin)


def test_actual_stack_frame_sources_can_be_objects(tmp_path):
    origin = evidence(tmp_path, "windows-x64", "source-object")
    result = instrumentation.replay(tmp_path, origin)
    assert sum(map(len, result["profiles"].values())) == 42


def test_earlier_attempt_cannot_supply_current_instrumentation_evidence(tmp_path):
    origin = evidence(tmp_path, "linux-x64")
    with pytest.raises(ValueError, match="different installed pair"):
        instrumentation.replay(tmp_path, {**origin, "attempt": 4})
