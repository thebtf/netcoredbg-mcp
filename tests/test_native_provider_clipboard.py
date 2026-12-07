"""Offline checks for the two rendered debug-gui clipboard examples."""

import pytest

from .native_provider_clipboard import observation, prompt_bindings
from .native_provider_fields import UnsafeToContinue


READ = '| Read clipboard | ui_clipboard_read() — returns {text: "...", has_text: bool} via STA thread |'
WRITE = '| Write clipboard | ui_clipboard_write(text="hello") — writes Unicode text; use before Ctrl+V |'
SENTINEL = "測試 😀 e\u0301 50-1"


def render(*rows):
    text = "\n".join(("# Debugging WPF / Avalonia / WinForms Apps", "", "## UI Interaction While Debugging", *rows))
    return {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


@pytest.mark.parametrize("rows", [(READ, WRITE.replace('"hello"', '"hi"')), (READ, READ, WRITE), (READ, "## Other", WRITE)])
def test_changed_or_misplaced_clipboard_example_is_refused(rows):
    with pytest.raises(ValueError, match="missing, altered or duplicated"):
        prompt_bindings(render(*rows), SENTINEL)


@pytest.mark.asyncio
@pytest.mark.parametrize("obstruction", [None, "seed", "write", "cleanup"])
async def test_prompt_clipboard_requires_each_owned_effect(tmp_path, monkeypatch, obstruction):
    monkeypatch.setenv("GITHUB_RUN_ID", "50")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    receiver = dict(pid=41, processStartTicks="6821", hwnd="400", sequence=7, target="original",
                    sibling="unchanged", keyEvents=0, textInputEvents=0, siblingChanges=0)
    calls, facts, samples = [], {}, []
    clipboard = ""

    async def call(name, arguments):
        nonlocal clipboard
        calls.append((name, arguments, clipboard))
        if name == "ui_clipboard_read":
            return {"data": {"text": clipboard, "has_text": True}}
        if obstruction != "write":
            clipboard = arguments["text"]
        return {"data": {"written": True, "length": 13}}

    async def sample(directory, _pid, after):
        nonlocal clipboard
        index = int((directory / "clipboard.observe").read_text(encoding="ascii"))
        if (directory / "clipboard.cleanup").is_file() and obstruction != "cleanup":
            clipboard = ""
            state = "cleared"
        elif not (directory / "clipboard.seed").is_file():
            state = "initial-empty"
        elif obstruction == "seed":
            state = "busy"
        else:
            if not clipboard:
                clipboard = "provider-seed-50-1"
            state = "written" if clipboard == SENTINEL else "seed"
        samples.append(state)
        return {**receiver, "sequence": after + 1, "clipboard": {"sequence": index, "state": state}}

    exercise = observation(False)(call, sample, tmp_path, 41, receiver, lambda _: None, facts, prompt=render(READ, WRITE))
    if obstruction:
        with pytest.raises(UnsafeToContinue):
            await exercise
        assert ("clipboardRestoration" in facts) is (obstruction != "cleanup")
        if obstruction == "seed":
            assert not calls
        return

    restored = await exercise
    assert calls == [("ui_clipboard_read", {}, "provider-seed-50-1"),
                     ("ui_clipboard_write", {"text": SENTINEL}, "provider-seed-50-1")]
    assert samples == ["initial-empty", "seed", "seed", "written", "cleared"]
    assert facts["unicode-write"]["anchor"]["originalArguments"] == {"text": "hello"}
    assert restored["clipboard"] == {"sequence": 5, "state": "cleared"} and clipboard == ""
