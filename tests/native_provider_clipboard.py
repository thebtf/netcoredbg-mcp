"""Synthetic clipboard comparisons on an admitted disposable hosted console."""
from __future__ import annotations

import asyncio
import os

from .native_provider_fields import UnsafeToContinue
from .native_provider_reads import main as run_installed
from .native_replacement_verify import require
from .provider_attach_consumer import provider_transition


def require_host_admission(admission, env):
    session = int(env["PROVIDER_CLIPBOARD_SESSION"])
    require(
        session > 0
        and admission["job"] == env["GITHUB_JOB"] == "parity"
        and admission["sourceSha"] == env["GITHUB_SHA"]
        and admission["runId"] == int(env["GITHUB_RUN_ID"])
        and admission["runAttempt"] == int(env["GITHUB_RUN_ATTEMPT"])
        and admission["sessionId"] == admission["consoleSessionId"] == session
        and admission["station"] == env["PROVIDER_CLIPBOARD_STATION"] == "WinSta0"
        and admission["desktop"] == "Default" and admission["clientProtocol"] == 0
        and admission["topologyEligible"] is True and admission["interactiveToken"] is True
        and admission["userInteractive"] is True and admission["batchToken"] is False
        and admission["clipboardOpened"] is False and admission["accessorIdentitiesProven"] is False,
        "same-job disposable clipboard admission required",
    )


async def publish_observation(directory, index):
    tmp = directory / "clipboard.tmp"
    tmp.write_text(str(index), encoding="ascii")
    for attempt in range(4):
        try:
            tmp.replace(directory / "clipboard.observe")
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32) or attempt == 3:
                raise
            await asyncio.sleep(.025)


def observation(fallback, *, stamp=None):
    async def exercise(call, sample, directory, pid, first, record, facts):
        key = f"{stamp['runId']}-{stamp['attempt']}" if stamp else f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        seed, expected = f"provider-seed-{key}", f"測試 😀 e\u0301 {key}"
        index = 0
        previous = first

        async def acknowledged():
            nonlocal previous
            if previous.get("clipboard", {}).get("sequence", 0) == index:
                return previous
            row = previous
            async with asyncio.timeout(20):
                while row.get("clipboard", {}).get("sequence", 0) < index:
                    row = await sample(directory, pid, row["sequence"])
            provider_transition(previous, row, first["target"])
            witness = row["clipboard"]
            require(witness["sequence"] == index, "clipboard witness skipped an observation")
            observed = {"clipboard_witness": witness, "pid": row["pid"], "birth": row["processStartTicks"], "sequence": row["sequence"]}
            if stamp is not None:
                observed["receiver"] = row
            record(observed)
            previous = row
            return row

        async def ask(state, command=None):
            nonlocal index
            if command is not None:
                (directory / f"clipboard.{command}").touch(exist_ok=False)
            await publish_observation(directory, index + 1)
            index += 1
            row = await acknowledged()
            require(row["clipboard"]["state"] == state,
                    f"clipboard witness reported {row['clipboard']['state']!r} instead of {state!r}")
            return row

        async def run(label, name, args, data, next_state):
            before = previous
            body = await call(name, args)
            if fallback:
                reason = "FlaUI bridge required for Clipboard (STA threading)"
                require(body.get("error") == reason and "data" not in body, "unexpected fallback clipboard success or refusal")
                outcome = {"error": reason}
            else:
                require("error" not in body and body.get("data") == data, f"{label} result differs from expected synthetic value")
                outcome = body["data"]
            record({"name": name, "reply": outcome})
            after = await ask(next_state)
            facts[label] = {"data": outcome, "before": before["clipboard"], "after": after["clipboard"]}

        try:
            await ask("initial-empty")
            await run("empty-read", "ui_clipboard_read", {}, {"text": "", "has_text": False}, "initial-empty")
            await ask("seed", "seed")
            await run("seed-read", "ui_clipboard_read", {}, {"text": seed, "has_text": True}, "seed")
            await run("unicode-write", "ui_clipboard_write", {"text": expected}, {"written": True, "length": len(expected.encode('utf-16-le')) // 2}, "seed" if fallback else "written")
            await run("unicode-read", "ui_clipboard_read", {}, {"text": expected, "has_text": True}, "seed" if fallback else "written")
            if not fallback:
                await ask("locked", "lock")
                await run("busy-read", "ui_clipboard_read", {}, {"success": False, "reason": "clipboard busy"}, "locked")
                await run("busy-write", "ui_clipboard_write", {"text": "must not be written"}, {"written": False, "reason": "clipboard busy"}, "locked")
                await ask("written", "release")
                await run("empty-write", "ui_clipboard_write", {"text": ""}, {"written": True, "length": 0}, "empty-text")
                await run("empty-text", "ui_clipboard_read", {}, {"text": "", "has_text": True}, "empty-text")
        finally:
            if (directory / "clipboard.seed").exists():
                try:
                    (directory / "clipboard.release").touch()
                    await acknowledged()
                    await ask("cleared", "cleanup")
                except Exception as error:
                    record({"clipboard_cleanup_failed": type(error).__name__})
                    raise UnsafeToContinue("synthetic clipboard cleanup could not be confirmed") from error
        return previous
    return exercise


if __name__ == "__main__":
    run_installed(clipboard=True)
