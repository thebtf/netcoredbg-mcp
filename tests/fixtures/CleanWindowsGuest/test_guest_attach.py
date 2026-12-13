"""Offline controls for the clean guest's independent attach evidence."""

import json
from copy import deepcopy
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests import native_clean_windows_product as product

WORKSPACE = PureWindowsPath(r"C:\Users\guest\AppData\Local\NCD051Probe\client")
FIXTURE = WORKSPACE / "fixture/CleanWindowsReceiver.exe"
STOCK = WORKSPACE / "stock/netcoredbg.exe"
ADAPTER = WORKSPACE.parent.parent / (".native-passive-stage-" + "a" * 32) / STOCK.name
HOST = WORKSPACE / "installed/NetCoreDbg.Mcp.Stateless.exe"
CLIENT = PureWindowsPath(r"E:\payload\client\CleanWindowsMcpProbe.exe")


def recorded_time(second):
    return f"2026-12-13T02:24:{second:02d}.0000000Z"


def ticks(second):
    return str(product.windows_ticks(recorded_time(second)))


def identity(pid, image, second):
    return {"pid": pid, "imagePath": str(image), "startTicks": ticks(second), "sessionId": 1}


def attach_evidence():
    target = identity(600, FIXTURE, 9)
    stock = identity(610, ADAPTER, 12)
    files = {f"stock/{name}": {"sha256": f"{i:064x}"}
             for i, name in enumerate(sorted(product.SAMSUNG_STAGE_MEMBERS), 1)}
    terminal = {"target": target, "adapter": stock, "receiverHwnd": 640, "stageRemoved": True,
                "stageMembers": {PureWindowsPath(name).name: item["sha256"] for name, item in files.items()},
                "forcedCleanup": False, "targetExitCode": 0, "attachIssuedTicks": ticks(11), "attachReturnedTicks": ticks(13),
                "stopIssuedTicks": ticks(15), "stopReturnedTicks": ticks(16), "idleObservedTicks": ticks(18),
                "exitRequestedTicks": ticks(19)}
    paths = {"workspace": WORKSPACE, "fixture": FIXTURE, "stock": STOCK, "attach-stock": ADAPTER,
             "client": CLIENT, "host": HOST, "bridge": WORKSPACE / "installed/bridge/FlaUIBridge.exe"}
    processes = {"client": identity(200, CLIENT, 1), "peer": identity(400, HOST, 3), "fixture": identity(500, FIXTURE, 5),
                 "attach-target": target, "attach-stock": stock}
    documents = {"target-process.json": target, "terminal.json": terminal}
    for seq, (phase, second, attached) in enumerate((("ready", 10, False), ("attached", 14, True),
                                                     ("detached", 17, False), ("exit", 20, False))):
        exited = phase == "exit"
        documents[f"receiver-{phase}.json"] = {
            "pid": target["pid"], "processStartTicks": target["startTicks"], "observedUtcTicks": ticks(second),
            "debuggerAttached": attached, "phase": "exited" if exited else "main", "exitRequested": exited,
            "cleanup": "closed-all" if exited else None, "schemaVersion": 1, "seq": seq, "rejections": [],
            "windows": [] if exited else [{"handle": "640", "root": {"automationId": "ScopedRoot"},
                "role": "main", "title": "Discovery Main", "visible": True, "identityKind": "hwnd"}],
            "patternControls": {"invokeCount": 0, "buttonPointerCount": 0, "replacementInvokeCount": 0},
            "smokeControls": {"arm": None, "publication": "unarmed", "invokeCount": 0, "pointerCount": 0,
                               "path": str(WORKSPACE / "attach-oracle/smoke-effect.json")},
        }
        if seq:
            documents[f"receiver-command-{seq}.json"] = {"seq": seq, "action": "exit" if exited else "pattern-sample"}
    return paths, processes, files, documents


def save(root, documents):
    for name, data in documents.items():
        (root / name).write_text(json.dumps(data), encoding="utf-8")


class TestGuestAttachEvidence(TestCase):
    def test_wire_requires_one_public_attach_live_pid_passive_stop_and_idle(self):
        calls = [{"id": i, "params": {"name": name}} for i, name in enumerate(
            ("attach_debug", "get_debug_state", "stop_debug", "get_debug_state"), 1)]
        calls[0]["params"]["arguments"] = {"process_id": 600}
        payloads = [
            {"data": {"success": True, "processId": 600}},
            {"data": {"debuggeeAlive": True, "debuggeePid": 600}},
            {"state": "idle", "data": {"success": True}, "message": "Debugger adapter stopped; CLR detach is unconfirmed."},
            {"data": {"state": "idle", "debuggeePid": None, "debuggeeAlive": False}},
        ]

        def verify(requests, bodies):
            replies = {i: {"result": {"content": [{"type": "text", "text": json.dumps(body)}]}}
                       for i, body in enumerate(bodies, 1)}
            product.require_attach_wire(requests, replies, {"pid": 600})

        verify(calls, payloads)
        for control in ([], calls[1:], [*calls, calls[2]], [{**calls[0], "params": {**calls[0]["params"],
                        "arguments": {"process_id": 500}}}, *calls[1:]]):
            with self.subTest(calls=control), self.assertRaises(RuntimeError):
                verify(control, payloads)
        for index, replacement in (
            (0, {"data": {"success": True, "processId": 500}}),
            (1, {"data": {"debuggeeAlive": False, "debuggeePid": 600}}),
            (2, {"state": "idle", "data": {"success": True}, "message": "Stopped"}),
            (3, {"data": {"state": "idle", "debuggeePid": 600, "debuggeeAlive": True}}),
        ):
            with self.subTest(reply=index), self.assertRaises(RuntimeError):
                verify(calls, [*payloads[:index], replacement, *payloads[index + 1:]])

    def test_managed_and_natural_exit_proof_rejects_reuse_kill_and_wrong_bytes(self):
        paths, processes, files, documents = attach_evidence()
        with TemporaryDirectory() as work:
            directory = Path(work)

            def verify(rows):
                save(directory, rows)
                return product.require_attach_receiver(directory, rows["terminal.json"], paths, processes, files)

            self.assertEqual((processes["attach-target"], processes["attach-stock"]), verify(documents))
            for name, change in (
                ("receiver-attached.json", {"debuggerAttached": False}),
                ("receiver-detached.json", {"debuggerAttached": True}),
                ("receiver-detached.json", {"processStartTicks": ticks(8)}),
                ("receiver-detached.json", {"observedUtcTicks": ticks(15)}),
                ("receiver-exit.json", {"phase": "main"}),
                ("receiver-command-3.json", {"action": "kill"}),
                ("terminal.json", {"forcedCleanup": True}),
                ("terminal.json", {"targetExitCode": 1}),
                ("terminal.json", {"stageRemoved": False}),
                ("terminal.json", {"stageMembers": {**documents["terminal.json"]["stageMembers"], "dbgshim.dll": "0" * 64}}),
            ):
                rows = deepcopy(documents)
                rows[name].update(change)
                with self.subTest(file=name, change=change), self.assertRaises(RuntimeError):
                    verify(rows)

    def test_audit_rejects_adapter_parented_target_and_early_target_exit(self):
        paths, processes, _, documents = attach_evidence()
        client, peer, fixture, target, adapter = (processes[role]["pid"] for role in (
            "client", "peer", "fixture", "attach-target", "attach-stock"))
        principal = {"creatorSid": "S-1-5-21-1", "targetSid": "S-1-0-0", "integritySid": "S-1-16-8192"}

        def birth(record, pid, image, parent, parent_image, second):
            return {"recordId": record, "createdUtc": recorded_time(second), "pid": pid, "image": str(image),
                    "parentPid": parent, "parentImage": str(parent_image), **principal}

        starts = [birth(10, client, CLIENT, 100, "powershell", 1), birth(11, 300, HOST, client, CLIENT, 2),
                  birth(13, peer, HOST, client, CLIENT, 3), birth(14, 450, STOCK, peer, HOST, 4),
                  birth(15, fixture, FIXTURE, 450, STOCK, 5), birth(18, target, FIXTURE, client, CLIENT, 9),
                  birth(19, adapter, ADAPTER, peer, HOST, 12)]
        exits = [{"recordId": record, "createdUtc": recorded_time(second), "pid": starts[i]["pid"],
                  "image": starts[i]["image"], "status": "0x0"} for i, (record, second) in enumerate(
                      ((24, 23), (12, 2), (23, 22), (17, 8), (16, 7), (22, 21), (21, 16)))]
        with TemporaryDirectory() as work:
            directory = Path(work)
            (directory / "client/attach").mkdir(parents=True)
            save(directory / "client/attach", documents)
            save(directory / "client", {"setup-process.json": {"pid": 300, "imagePath": str(HOST)}})

            def verify(births, deaths):
                save(directory, {"process-starts.json": births, "process-exits.json": deaths,
                                 "process-audit.json": {"firstRecordId": 9, "endRecordId": 24,
                                                        "inputDevice": {"device": r"\Device\CdRom0"}}})
                return product.require_retirement(directory, paths, processes, attach=documents["terminal.json"])

            self.assertEqual(verify(starts, exits)[1]["attach-stock"], 19)
            copied = deepcopy(starts)
            copied[5].update(parentPid=peer, parentImage=str(HOST))
            with self.assertRaises(RuntimeError):
                verify(copied, exits)
            copied = deepcopy(exits)
            copied[5].update(recordId=20, createdUtc=recorded_time(15))
            with self.assertRaises(RuntimeError):
                verify(starts, copied)

    def test_launch_only_cannot_supply_current_attach_credit(self):
        with TemporaryDirectory() as work:
            receipts = Path(work)
            (receipts / "client").mkdir()
            evidence = {}
            with self.assertRaises(FileNotFoundError):
                product.require_product_journey(receipts, {}, {"fixture": {}}, evidence)
            self.assertNotIn("windows_product_journey", evidence)
