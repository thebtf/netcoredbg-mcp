namespace NetCoreDbg.Mcp.Host;

/// <summary>
/// Native guide text follows the Python prompts, with corrections for the shipped tools.
/// Keep raw strings flush left so their closing delimiters preserve the source indentation.
/// </summary>
internal static partial class NativePrompts
{
    // ── Main debugging guide ────────────────────────────────────────────

    internal static readonly string DebugGuideText = NormalizeSourceOwnedText("""
# .NET Debugger Guide

You control the debugger. The user cannot see debug output, cannot interact
with a paused app, cannot read variable values. Everything flows through you.

## The State Machine

Every tool response includes `state` and `next_actions`. Respect them.

```
IDLE ──start_debug──> RUNNING ──breakpoint──> STOPPED ──continue──> RUNNING
  ^                      |          |             |
  |                      v          v             v
  +---stop_debug---  TERMINATED  TERMINATED   TERMINATED
                    (exit/crash) (terminate)  (terminate)
```

If you call start_debug while already debugging, it will return an error. Call stop_debug first.

**IDLE** — Start a session with `start_debug` or attach where supported with `attach_debug`.
**RUNNING** — App executing. Old variable refs are INVALID. Do NOT call get_variables.
**STOPPED** — A thread stopped. The UI may be frozen. Inspect the stop before resuming.
**TERMINATED** — App exited. Read output. Call stop_debug.

## Find Code Before Debugging

BEFORE setting breakpoints, locate the right code:
- If you have codebase search tools (SocratiCode, Serena, LSP), USE THEM:
  - Semantic search: "authentication handler" → finds the exact file and method
  - find_symbol("ProcessPayment") → exact location
  - find_references("SaveChanges") → all callers
- These tools work ALONGSIDE the debugger — use them to narrow down, THEN set targeted breakpoints
- Don't guess file names and line numbers — search first, debug second

## CRITICAL: Check State Before Asking User to Act

BEFORE asking the user to interact with the app (click a button, enter data, use the UI),
ALWAYS call `get_debug_state()` first. If state is STOPPED:
1. Inspect the stop. Do not send GUI input or ask the user to interact.
2. Call `continue_execution()` to resume the app FIRST
3. Check `get_debug_state()` again. Only ask for input if the state is RUNNING.

WRONG: "Please click the Save button" (while app is paused at breakpoint — user sees frozen window)
CORRECT: get_debug_state() → state=STOPPED → continue_execution() → state=RUNNING → "Please click Save"

This applies to ALL user-facing requests: clicking, typing, navigating menus, dragging, etc.
If you're not sure of the state, check it. The cost of checking is one tool call.
The cost of NOT checking is a confused user staring at a frozen app.

## Execution Tools Block Automatically

`continue_execution` and the step tools wait for a result. The app may stop
again, exit or time out. Inspect frames only after a confirmed stop.
Location and source context may be unavailable.

If execution times out (timed_out=True in response):
- Check `get_debug_state()` before acting. A timeout does not rule out a breakpoint hit.
- Check: get_output_tail() — did the app crash or exit before the breakpoint?
- Check: list_breakpoints() — is the breakpoint verified (confirmed by debugger)?
- Try: add_function_breakpoint(function_name="MethodName") — catches all entry paths
- Try: configure_exceptions(filters=["all"]) — catch exceptions that bypass breakpoints

## The Inspect-Resume Cycle

**Quick path: use `get_stop_context()` — one call replaces steps 1-3.**
Returns call stack + variables + recent output in a single response.
For a specific scope, evaluation, variable edit or step target, select a fresh
frame with `get_call_stack()` at the current stop. Repeat after execution.

When stopped at a breakpoint:
1. get_call_stack() — inspect the frames and any available source context.
2. get_scopes(frame_id) — get variable scope references
3. get_variables(reference) — read actual values
3b. (Optional) Deep inspection:
   - analyze_collection(ref) — count, nulls, min/max for collections
   - summarize_object(ref, max_depth=2) — flatten nested objects
   - create_snapshot("name") — save variable state for later comparison
4. Decide: step deeper? continue? set more breakpoints?
5. RESUME — always resume. A frozen app = broken user experience.

## Evaluating While Running

If you own the RUNNING session and a brief pause is acceptable:
```
quick_evaluate(expression="myVariable.Count")
```
This requests a pause and evaluates once. It resumes only its own pause.
Check the resulting state before sending input. Do not retry an uncertain evaluation.
Use for: checking counters, verifying state, monitoring values during execution.

## Output Is Your Responsibility

The user CANNOT see stdout/stderr. After significant execution:
- get_output_tail(lines=30) — check for errors, warnings, log messages
- NEVER say "check the console" or "look at output"
- Summarize what the program printed

## Build Warnings

Hidden by default. If debugging leads nowhere:
- get_build_diagnostics() — see ALL warnings
- CS8602 nullable → NullReferenceException
- NU1701 compatibility → assembly load failures
- CS4014 unawaited async → swallowed exceptions

## Clean Slate: Always Clear Before Starting Fresh

Before a new investigation, clear old breakpoints and traces. Run step 2 only
in a live session. If idle, configure filters after launch.
1. clear_breakpoints() for ALL files that had breakpoints in previous runs
2. configure_exceptions(filters=[]) — remove exception filters
3. clear_trace_log() — remove old tracepoint data

Leftover breakpoints cause UNEXPECTED STOPS. The user will report "app freezes"
or "app went into breakpoint" — and it's YOUR old breakpoints from a previous scenario.
This is the #1 cause of confusion during multi-scenario debugging sessions.

WRONG: start new investigation with old breakpoints still active
CORRECT: clear_breakpoints → set ONLY the breakpoints you need NOW → proceed

## Process Management

cleanup_processes() — view/kill tracked processes. Never use taskkill.
restart_debug(rebuild=True) — rebuild + relaunch after code changes.

## Tracepoints & Snapshots

When step-by-step inspection is too slow, use tracepoints:
1. add_tracepoint(file, line, expression) — logs expression value each time line is hit
2. continue_execution() — let the app run through the tracepoints
3. get_trace_log() — read all logged values in order
This replaces manual step-over loops for execution flow analysis.

Snapshots compare state between stops:
1. create_snapshot("before") — capture all locals
2. step_over() or continue_execution()
3. create_snapshot("after") — capture again
4. diff_snapshots("before", "after") — see exactly what changed

step_into with target selection:
1. get_step_in_targets() — see available functions on current line
2. step_into(target_id=N) — step into the specific function

## Edit-Rebuild-Retest Cycle

After finding and fixing a bug:
1. continue_execution() or stop_debug() — unfreeze the app
2. Edit the source code (your normal editing tools)
3. restart_debug(rebuild=True) — rebuilds and relaunches
4. Breakpoints PERSIST — no need to re-set them
5. Reproduce the scenario to verify the fix

If you need a clean slate:
1. stop_debug()
2. Edit code
3. start_debug(..., pre_build=True) — fresh session with rebuild

## Apply Code Changes at Runtime

On Windows, use `apply_code_change` for supported method-body fixes that preserve
the line count. The session must be STOPPED and the debugger must support EnC.

1. Find the source with `find_code_symbol`, `find_code_references`,
   `get_source_context`, or `search_source`.
2. Confirm the app is in STOPPED state with `get_debug_state()`.
3. Call `apply_code_change(file="Relative/Path.cs", edits=[...])` with
   1-based inclusive line ranges.
4. Read the result. On success, the source file and runtime method body are
   updated; the session remains STOPPED so you decide when to continue.
5. Call `continue_execution()` or step through the changed path to verify the
   runtime behavior.

`apply_code_change` requires `ncdbhook.dll` next to `netcoredbg.exe`.
If EnC support is missing on Windows x64, stop debugging and run
`.\NetCoreDbg.Mcp.Stateless.exe --legacy-compat setup --enc` in PowerShell
from the installed host directory. Restart the host and launch with the EnC debugger.
On other platforms or for unsupported edits, save the source and use
`restart_debug(rebuild=True)` for a launch with `build_project` set.

## Multi-Threaded Debugging

When the app has multiple threads (WPF UI + background workers, ASP.NET request threads):

1. get_threads() — see all threads with names
2. get_call_stack(thread_id=N) — inspect a specific thread's stack
3. Use the numeric `data.currentThreadId` from `get_debug_state()` for `current` below.
4. Pass `thread_id` to select a stopped thread for a stack or step. It does not limit which threads continue.

Common patterns:
- UI unresponsive while RUNNING: request `pause_execution()`. Confirm STOPPED with `get_debug_state()` before inspecting thread stacks. A pause acknowledgement alone is not a stop.
- Wrong thread stopped → continue_execution(thread_id=current) requests that the adapter resumes all threads; thread_id selects the active thread.
- Background crash → get_exception_context shows which thread threw

## Build Failures

If start_debug or restart_debug fails due to build error:
1. The response includes the error message — READ IT
2. get_build_diagnostics() — see all compiler errors and warnings
3. Fix the code
4. Retry: start_debug(...) or restart_debug(rebuild=True)
Common: CS1002 (missing semicolon), CS0103 (undefined name), CS0246 (missing using)

## Valid Actions by State

| State | You CAN do |
|-------|-----------|
| IDLE | start_debug, attach_debug |
| RUNNING | pause_execution, get_output*, get_debug_state, debuggee_activity, add_breakpoint, stop_debug, quick_evaluate |
| STOPPED | get_call_stack, get_variables, get_scopes, evaluate_expression, step_*, continue_execution, set_variable, apply_code_change (Windows with EnC), stop_debug, add_tracepoint, create_snapshot, analyze_collection, summarize_object, get_step_in_targets |
| TERMINATED | get_output*, stop_debug before starting a new session |

For Windows GUI input, confirm RUNNING before clicks, keyboard input, dragging or scrolling.
If STOPPED, inspect and resume first. A continue request can end at another stop.

*get_output, get_output_tail, search_output work in all non-IDLE states.

## Which Prompt to Use

| Situation | Prompt |
|-----------|--------|
| First time debugging | debug (this guide) |
| GUI app (WPF/Avalonia/WinForms) | debug-gui |
| Exception or crash | debug-exception |
| Need to see the UI visually | debug-visual |
| Known exception type or symptom | investigate("NullReferenceException") |
| Specific problem description | debug-scenario("button click doesn't save") |
| Quick anti-pattern check | debug-mistakes |

## MCP Resources

Subscribe to these for real-time updates (no polling needed):
- debug://state — current session state (JSON, updates on every state change)
- debug://breakpoints — all active breakpoints (JSON)
- debug://output — program stdout/stderr (text)
- debug://threads — active threads (JSON, updates when stopped)

""");

    // -- DAP escape hatch -------------------------------------------------

    internal static readonly string DapEscapeHatchText = NormalizeSourceOwnedText("""
# DAP Escape Hatch

Use the typed MCP tools for the native session. `send_request(command, args)`
is pseudocode for a separate DAP client, not an MCP tool. The examples below
require that client's own adapter connection and support for the command.

## Unwrapped Commands

- `cancel` — ask the adapter to cancel a long-running request.
  Example: `send_request("cancel", {"requestId": 12})`
- `restart` — restart the current debuggee when the adapter supports restart.
  Example: `send_request("restart", {"arguments": {}})`
- `restartFrame` — restart execution at a stack frame.
  Example: `send_request("restartFrame", {"frameId": 42})`
- `goto` — continue execution at a target returned by `gotoTargets`.
  Example: `send_request("goto", {"threadId": 1, "targetId": 7})`
- `gotoTargets` — list possible goto targets for a source location.
  Example: `send_request("gotoTargets", {"source": {"path": "Program.cs"}, "line": 25})`
- `stepBack` — step backwards when the adapter supports reverse execution.
  Example: `send_request("stepBack", {"threadId": 1})`
- `reverseContinue` — continue backwards until the adapter stops again.
  Example: `send_request("reverseContinue", {"threadId": 1})`
- `terminateThreads` — terminate selected threads.
  Example: `send_request("terminateThreads", {"threadIds": [1, 2]})`
- `setInstructionBreakpoints` — set breakpoints at instruction addresses.
  Example: `send_request("setInstructionBreakpoints", {"breakpoints": []})`
- `source` — fetch source contents by `sourceReference`.
  Example: `send_request("source", {"sourceReference": 7})`
- `completions` — request expression completions at a frame and cursor position.
  Example: `send_request("completions", {"frameId": 42, "text": "obj.", "column": 5})`
- `setExpression` — assign a new value to an expression.
  Example: `send_request("setExpression", {"expression": "counter", "value": "10"})`

Prefer adding a typed MCP wrapper when a command becomes common in agent
workflows. The escape hatch is for rare or adapter-version-specific operations.

""");

    // ── GUI app debugging ───────────────────────────────────────────────

    internal static readonly string DebugGuiText = NormalizeSourceOwnedText("""
# Debugging WPF / Avalonia / WinForms Apps

The UI automation examples require a Windows desktop. A debugger stop may
freeze the UI thread. Send input only while the app is RUNNING.

## The Golden Rules

**1. NEVER set breakpoints before the window is visible.**

**2. ALWAYS check debug state before asking user to interact with the app.**
Call `get_debug_state()`. If STOPPED, inspect and call `continue_execution()`.
Check `get_debug_state()` again. Wait for RUNNING before clicking, typing or scrolling.

Setting breakpoints in initialization code (constructors, OnLoaded, App.xaml.cs)
before starting the app will freeze the app DURING initialization. The window
will never appear. The user will think the app crashed.

## Correct Workflow

```
# 1. Launch (no breakpoints yet!)
start_debug(program="bin/Debug/net8.0/App.dll", build_project="App.csproj")
# Response has app_type="gui"

# 2. Confirm window loaded
ui_get_window_tree()

# 3. (Optional) See the actual UI
ui_take_annotated_screenshot()

# 4. NOW set breakpoints
add_breakpoint(file="MainViewModel.cs", line=42)

# 5. Trigger the code path via UI interaction
ui_click(automation_id="btnSave")

# 6. A click does not confirm a breakpoint hit. Inspect only if STOPPED.
get_debug_state()
get_call_stack()
get_scopes(frame_id=...)
get_variables(variables_reference=...)

# 7. Resume from this stop. Check the result before further input.
continue_execution()

# 8. Done
stop_debug()
```

## Stealth Mode

Use stealth mode when the user needs to keep working in another foreground app
while you inspect or drive a GUI debuggee in the background:

```
start_debug(
    program="bin/Debug/net8.0/App.dll",
    build_project="App.csproj",
    stealth_mode=True,
)
ui_get_window_tree()
ui_invoke(automation_id="btnSave")
```

In stealth mode, use `ui_invoke` for buttons that support InvokePattern.
A provider can still change focus. Use an isolated desktop if the user needs uninterrupted input.
`ui_send_keys` and `ui_send_keys_batch` use flash-focus: the bridge
briefly activates the debuggee, sends input, then restores the previous
foreground window. Screenshots use `PrintWindow`; if WPF renders a blank frame,
the bridge may fall back to flash-focus capture and report that fallback.

Call `ui_bring_to_front()` when you explicitly want to exit stealth behavior and
activate the debuggee window. After that, normal foreground-oriented UI driving
is appropriate.

## Exception — Startup Debugging

If the bug IS in startup code, use stop_at_entry:
```
start_debug(program="App.dll", ..., stop_at_entry=True)
# App pauses at Main() — before any UI
step_over()  # step through init one line at a time
```

## UI Interaction While Debugging

When the app is RUNNING (not stopped at breakpoint), you can interact with it.
Windows controls use FlaUI (UIA3) through the packaged bridge. If the bridge
is unavailable, check the installation. There is no Python fallback.

| Action | Tool |
|--------|------|
| Activate button (preferred) | ui_invoke(automation_id="btnSave") uses the provider's InvokePattern only. It never clicks the mouse. |
| Bring debuggee to foreground | ui_bring_to_front() — exits stealth by explicitly activating the window |
| Click by exact AutomationId | ui_click(automation_id="btnSave") uses InvokePattern when available and may fall back to a guarded physical click. |
| Click a screen point | ui_click_at(x, y) sends a physical click at absolute screen coordinates. The point must be uncovered in the owned window, which must be in the foreground at dispatch. |
| Toggle checkbox | ui_toggle(automation_id="chkEnabled") — returns new state On/Off |
| Complete file dialog | ui_file_dialog(path="C:/data/test.txt") — enters path and clicks Open |
| Type text | ui_send_keys(keys="hello", automation_id="txtInput") |
| Right-click | ui_right_click(automation_id="dataGrid") |
| Double-click | ui_double_click(automation_id="listItem") |
| Select rows | ui_select_items(automation_id="grid", indices=[0,1,2]) |
| Scroll | ui_scroll(automation_id="list", direction="down", amount=5) |
| Drag (threshold-safe) | ui_drag(from_automation_id="src", to_automation_id="dst", speed_ms=200) — crosses WPF drag threshold, triggers DoDragDrop |
| Drag with modifier | ui_drag(from_x=..., from_y=..., to_x=..., to_y=..., speed_ms=300, hold_modifiers=["ctrl"]) |
| Complex keys | ui_set_focus(automation_id="grid") then ui_send_keys_focused(keys="^{END}") |
| Scoped search | ui_click(automation_id="btn", root_id="panel1") — search within subtree |
| XPath search | ui_click(xpath="//Button[@Name='Save']") — FlaUI backend only |
| OS theme toggle | ui_send_system_event(event="theme_change", mode="toggle") — fires SystemEvents.UserPreferenceChanged in debuggee |
| Hold Ctrl across clicks | ui_hold_modifiers(modifiers=["ctrl"]) → multiple ui_click → ui_release_modifiers(modifiers="all") |
| Inspect held modifiers | ui_get_held_modifiers() — returns the list of currently-held modifier names |
| Close window | ui_close_window(window_title="Dialog") — match a unique partial title. Without a title, window actions target the selected window or the initial window if none was selected. |
| Maximize window | ui_maximize_window() — maximize the target via WindowPattern |
| Minimize window | ui_minimize_window() — minimize the target via WindowPattern |
| Restore window | ui_restore_window() — restore from maximized/minimized to normal |
| Move window | ui_move_window(x=100, y=100) — move window; returns {moved: false} if CanMove=false |
| Resize window | ui_resize_window(width=800, height=600) — resize; returns {resized: false} if CanResize=false |
| Expand tree node | ui_expand(automation_id="CharactersTreeRoot") — ExpandCollapsePattern; safe on already-expanded |
| Collapse tree node | ui_collapse(automation_id="CharactersTreeRoot") — ExpandCollapsePattern |
| Set slider value | ui_set_value(automation_id="DurationSlider", value=75.0) — RangeValuePattern; returns {set: false, reason} on out-of-range |
| Read clipboard | ui_clipboard_read() — returns {text: "...", has_text: bool} via STA thread |
| Write clipboard | ui_clipboard_write(text="hello") — writes Unicode text; use before Ctrl+V |
| Realize virtualized item | ui_realize_virtualized_item(container_automation_id="VirtList", prop_name="AutomationId", value="VirtList_Row_150") — idempotent; safe to re-realize |

Use `ui_click_at` outside stealth mode when you need mouse events.
PREFER ui_toggle over ui_click for checkboxes — it returns the actual state after toggling.

### Worked example A: Realize a virtualized row and click it

```
# A DataGrid virtualizes rows beyond the visible viewport.
# Row 150 does not have an AutomationElement until realized.
result = ui_realize_virtualized_item(
    container_automation_id="CueDataGrid",
    prop_name="AutomationId",
    value="CueDataGrid_Row_150"
)
# result: {realized: true, element_id: "CueDataGrid_Row_150", bounding_rect: {...}}
# Now the item is in the visual tree — click it normally:
ui_click(automation_id="CueDataGrid_Row_150")
# ui_realize_virtualized_item is idempotent: calling it again on the same row is safe.
```

### Worked example B: Set slider value with out-of-range handling

```
# Set a WPF Slider (Min=0, Max=100) to 75:
result = ui_set_value(automation_id="DurationSlider", value=75.0)
# result: {set: true, automation_id: "DurationSlider", value: 75.0, minimum: 0.0, maximum: 100.0}

# Attempt with out-of-range value:
result = ui_set_value(automation_id="DurationSlider", value=200.0)
# result: {set: false, reason: "value 200.0 out of range [0.0..100.0]", minimum: 0.0, maximum: 100.0}
# No exception is raised — check result["set"] to determine success.
```

### Ctrl+click multi-select workflow

Discontiguous multi-selection (Ctrl+click) requires the Ctrl modifier to stay
held across multiple discrete click calls. `ui_send_keys_batch` releases
modifiers at the end of each batch, so use the persistent-modifier primitives:

```
ui_hold_modifiers(modifiers=["ctrl"])
ui_click(automation_id="Row_3")
ui_click(automation_id="Row_5")
ui_click(automation_id="Row_7")
ui_release_modifiers(modifiers="all")
# Rows 3, 5, 7 are now selected on a SelectionMode=Extended/MultiExtended control.
```

The bridge auto-releases any held modifiers on graceful shutdown (stdin EOF,
disconnect, or normal process exit) so the session does not leave
Ctrl/Shift/Alt stuck across the Windows desktop. Force-kill paths are not
supported and may still require manual recovery.

## WinForms Differences

WinForms controls expose UIA properties differently from WPF:
- `AccessibleName` → UIA `Name` property (NOT `AutomationId`)
- `Control.Name` → UIA `AutomationId` (but often blank)
- Many controls lack AutomationId entirely → use `name=` parameter instead of `automation_id=`

When element search fails by automationId, try:
1. ui_find_element(name="Save") — by visible text/AccessibleName
2. ui_get_window_tree(max_depth=3) — inspect what's actually in the tree
3. ui_take_annotated_screenshot() — see elements visually with IDs

## Debugging Intelligence Tools

| Action | Tool |
|--------|------|
| Trace execution flow | add_tracepoint(file, line, expression) → get_trace_log() |
| Compare state between stops | create_snapshot("before") → step_over() → create_snapshot("after") → diff_snapshots("before", "after") |
| Analyze collection | analyze_collection(variables_reference=ref) — count, nulls, min/max, duplicates |
| Summarize nested object | summarize_object(variables_reference=ref, max_depth=2) — flat property list |

TRACEPOINT WORKFLOW: Set 5-10 tracepoints on key lines → continue → read trace log.
This replaces manual step-by-step inspection for execution flow analysis.
SNAPSHOT WORKFLOW: Snapshot before action → step_over()/step_into()/continue_execution() → snapshot after → diff to see exact changes.

## Key Syntax Quick Reference

Modifier prefixes apply to the NEXT character or {KEY}:
- `^` = Ctrl, `%` = Alt, `+` = Shift
- Alt+Z → `"%z"`, Ctrl+C → `"^c"`, Shift+Tab → `"+{TAB}"`
- Alt+F4 → `"%{F4}"`, Ctrl+Shift+S → `"^+s"`
- Special keys in braces: `{ENTER}`, `{TAB}`, `{ESC}`, `{LEFT}`, `{RIGHT}`, `{UP}`, `{DOWN}`

WRONG: `"{ALT}z"`, `"Alt+Z"`, `"{ALT}{Z}"`
RIGHT: `"%z"`

## "App Doesn't Respond" Checklist

1. get_debug_state() — if STOPPED, inspect the stop reason before resuming.
2. If RUNNING but unresponsive, request pause_execution(). Confirm STOPPED with get_debug_state().
   Use get_threads(), then get_call_stack(thread_id=N) for each stopped thread to check for deadlock.
3. After continue_execution(), confirm RUNNING before using ui_take_screenshot() to check the window.

""");

    // ── Exception investigation ─────────────────────────────────────────

    internal static readonly string DebugExceptionText = NormalizeSourceOwnedText("""
## Exception Investigation Protocol

### Quick Path: One Call (preferred)
```
get_exception_context()
```
Returns exception info + call stack + local variables in one call. Use `get_output_tail(lines=30)` for recent output.
Use this FIRST. Only use the manual steps below if you need more detail.

Execute in order. Do NOT skip steps.

### Step 1: Get Exception Details
```
get_exception_info()
```
Read: exception type, message, inner exception if any.

### Step 2: Get Stack Trace
```
get_call_stack()
```
Find: which method threw, which file/line, the call chain.
Check the source context if available. A frame may lack source information.

### Step 3: Inspect Local State
```
get_scopes(frame_id=<from step 2>)
get_variables(variables_reference=<from scopes>)
```
Look for: null values, unexpected types, out-of-range indices.

### Step 4: Check Recent Output
```
get_output_tail(lines=30)
```
Look for: error messages logged before the exception, failed operations.

### Step 5: Report to User

Summarize clearly:
- **What:** Exception type and message
- **Where:** File, line, method name
- **Why (likely):** Based on local variable state
- **Fix (suggested):** Concrete code change

### Step 6: Decision
- continue_execution() — resume exception handling. The app may stop again or exit.
- stop_debug() — end session, go fix the code
- set_variable(...) — modify a value and continue (test hypothesis)

### If No Exception Was Caught
Choose the call for your session. Configure filters on a live session. To relaunch
a terminated app, use the second call with a saved launch that has `build_project`.
```
configure_exceptions(filters=["all"])
restart_debug()
```
After a restart, configure the filters again in the new session. To catch startup
exceptions, launch with `stop_at_entry=True`, confirm STOPPED, configure filters
and resume. Check the stop reason when reproducing the crash.

### Common .NET Exceptions

| Exception | Usual Cause | What to Check |
|-----------|------------|---------------|
| NullReferenceException | Uninitialized or missing data | get_variables — find the null |
| InvalidOperationException | Wrong state (collection modified, disposed object) | Call stack — what operation was attempted |
| ArgumentOutOfRangeException | Bad index or parameter | get_variables — check index vs collection.Count |
| ObjectDisposedException | Using disposed resource | Call stack — trace the object's lifetime |
| TaskCanceledException | Timeout or cancellation | Check CancellationToken state, timeout values |

""");

    // ── Visual UI inspection ────────────────────────────────────────────

    internal static readonly string DebugVisualText = NormalizeSourceOwnedText("""
# Visual UI Inspection

These examples require a Windows desktop. Confirm RUNNING with `get_debug_state()`
before GUI input. If STOPPED, inspect, resume and confirm RUNNING before acting.

## Basic Screenshot

```
ui_take_screenshot()
```
The first content block contains an inline WebP preview (`image/webp`) of the window.
The second is a text block with JSON metadata, including `width` and `height`.

Use when:
- Verifying layout after a debug step
- Checking if an element is visually present but not in automation tree
- Debugging rendering issues (wrong colors, clipped text, overlapping elements)

## Annotated Screenshot (Set-of-Mark)

```
ui_take_annotated_screenshot(max_depth=3, interactive_only=True)
```
The inline WebP preview shows numbered boxes. The separate JSON metadata
contains an `elements` index. By default, each entry is a string such as
`"1: Save"`. Pass `compact=False` for objects with `id`, `name`, `type` and `automationId`.

Check the latest index before clicking. If mark 1 is Save, use:
```
ui_click_annotated(element_id=1)
```

Use when:
- Element has no AutomationId (use annotation ID instead)
- You need to understand spatial layout before acting
- Multiple similar elements and you need to pick the right one

## Workflow: Debug a Visual Bug

```
# 1. Screenshot to see current state
ui_take_screenshot()

# 2. Set breakpoint in the rendering/data-binding code
add_breakpoint(file="ItemTemplate.xaml.cs", line=30)

# 3. Trigger re-render
ui_click(automation_id="btnRefresh")

# 4. Confirm STOPPED at the breakpoint before inspecting or stepping
get_debug_state()
get_call_stack()
get_scopes(frame_id=...)
get_variables(variables_reference=...)

# 5. Step through rendering logic only while STOPPED
step_over()
step_over()

# 6. Resume. Check for another stop before taking the next screenshot.
continue_execution()
get_debug_state()  # proceed only if RUNNING
ui_take_screenshot()

# 7. Compare before/after visually
```

## Multi-Row Selection in DataGrid

For selecting multiple rows, do NOT use click coordinates. Use UIA pattern:
```
ui_select_items(automation_id="dataGrid", indices=[4,5,6,7,8], mode="replace")
```
This uses SelectionItemPattern — works even for off-screen rows, no scrolling needed.

""");

    // ── Anti-patterns reference ─────────────────────────────────────────

    internal static readonly string DebugMistakesText = NormalizeSourceOwnedText("""
# Debugging Anti-Patterns

## 1. Setting breakpoints before GUI window loads

WRONG:
```
start_debug(program="App.dll", ...)
add_breakpoint(file="MainWindow.xaml.cs", line=10)
# Window never appears. App frozen during init.
```

CORRECT:
```
start_debug(program="App.dll", ...)
ui_get_window_tree()   # wait for window
add_breakpoint(file="MainWindow.xaml.cs", line=10)
```

## 2. Polling for state

The example assumes the next breakpoint is hit before timeout. A continue can also
return on exit or timeout. Confirm STOPPED before inspecting a fresh stack.

WRONG:
```
continue_execution()   # before v0.2: returned immediately, needed polling
get_debug_state()      # running...
get_debug_state()      # running...
get_debug_state()      # stopped!
```

CORRECT:
```
continue_execution()   # BLOCKS until stopped. One call. Done.
```

## 3. Using stale variable references

After continuing, wait for a new stop. Get a fresh frame ID from `get_call_stack()`
before requesting `new_scopes` in the example below.

WRONG:
```
scopes = get_scopes(frame_id=1)
vars = get_variables(variables_reference=42)
continue_execution()         # refs invalidated!
get_variables(variables_reference=42)        # GARBAGE or error
```

CORRECT:
```
continue_execution()
new_scopes = get_scopes(frame_id=...)   # fresh refs
get_variables(variables_reference=new_scopes["data"][0]["variablesReference"])    # valid
```

## 4. Telling user to "check the console"

WRONG:
```
"Check the debug output for errors"
"Look at the console for the exception message"
```

CORRECT:
```
output = get_output_tail(lines=30)
"The app logged: 'Connection timeout after 30s to database server'"
```

## 5. Leaving the app frozen at breakpoint

WRONG:
```
get_call_stack()
get_variables(variables_reference=...)
# ... thinking for 30 seconds while app is frozen ...
```

CORRECT:
```
get_call_stack()
get_variables(variables_reference=...)
continue_execution()  # resume THEN think about findings
```

## 6. Guessing instead of inspecting

WRONG:
```
"The variable is probably null because the constructor didn't initialize it"
```

CORRECT:
```
get_variables(variables_reference=...)
"The variable `customer` IS null. The `LoadCustomer()` returned null
because the query found 0 results for ID=42."
```

## 7. Using taskkill instead of the process manager

WRONG:
```
taskkill /F /IM dotnet.exe   # kills ALL dotnet processes
```

CORRECT:
```
cleanup_processes(force=True)  # kills only our processes
```

## 8. Ignoring build warnings

WRONG:
```
# Build succeeded, moving on...
# App crashes with NullReferenceException
# "I don't know why"
```

CORRECT:
```
get_build_diagnostics()
# CS8602: Possible null reference. Line 42 in Service.cs
# THAT'S why — nullable dereference the compiler warned about!
```

## 9. Not reading source context from execution response

WRONG:
```
continue_execution()
# Response has location + source_context but agent ignores it
# Reads the entire file separately
```

CORRECT:
```
continue_execution()
# Response: stopped at Service.cs:42, source_context shows 5 lines around it
# Already have the context — no need to read the file
```

## 10. Asking user to interact with paused app

WRONG:
```
# App is stopped at breakpoint (agent doesn't check)
"Please click the Save button in the app"
# User sees frozen, unresponsive window
```

CORRECT:
```
get_debug_state()        # state=STOPPED
continue_execution()     # request resume
get_debug_state()        # ask only if RUNNING
"Please click the Save button"
```

Always check state before ANY request for user interaction with the app.

""");
}
