"""Synthetic clipboard comparisons on an admitted disposable hosted console."""
from __future__ import annotations

import os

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


def observation(fallback):
    async def exercise(call, sample, directory, pid, first, record, facts):
        key = f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        seed, expected = f"provider-seed-{key}", f"測試 😀 e\u0301 {key}"
        index = 0
        previous = first

        async def ask(state, command=None):
            nonlocal index, previous
            if command is not None:
                (directory / f"clipboard.{command}").touch(exist_ok=False)
            index += 1
            tmp = directory / "clipboard.tmp"
            tmp.write_text(str(index), encoding="ascii")
            tmp.replace(directory / "clipboard.observe")
            row = await sample(directory, pid, previous["sequence"])
            while row.get("clipboard", {}).get("sequence", 0) < index:
                row = await sample(directory, pid, row["sequence"])
            provider_transition(previous, row, first["target"])
            witness = row["clipboard"]
            record({"clipboard_witness": witness, "pid": row["pid"], "birth": row["processStartTicks"], "sequence": row["sequence"]})
            require(witness == {"sequence": index, "state": state},
                    f"clipboard witness reported {witness['state']!r} instead of {state!r}")
            previous = row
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
        return await ask("cleared", "cleanup")
    return exercise


if __name__ == "__main__":
    run_installed(clipboard=True)
