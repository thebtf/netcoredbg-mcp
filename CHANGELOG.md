# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- The native server now lists the same descriptions as Python 0.23.17 for debug output, threads, breakpoints and session state.
- The source-built opt-in legacy host adds the released polling event tools: `ui_events` start/read/stop, and `ui_monitor_start` / `ui_monitor_poll` / `ui_monitor_wait` / `ui_monitor_events`. Each buffer stores one selector and its named fields, and every read repeats that selector through the existing owned `ui_query` route, folding the result through the snapshot diff; there is no OS hook and no window other than the owned one is observed. The first observation is the baseline, cursor-filtered history keeps the released `next_cursor`/`oldest_cursor`/`stale_cursor` and drop counters, a wait returns retained events at once or a bounded `BLOCKED` timeout, and buffers live only in the current session's owner scope, so stopping or retiring the session discards them. Python remains the installed default; the hosted two-buffer scenario remains open.
- The source-built opt-in legacy host adds `ui_snapshot` and `ui_diff` over its owned `ui_query` route. A capture is one existing window observation stored under a session- and owner-scoped name, never a second traversal; unknown fields and an existing name are refused before the window is read, and a non-passing observation is returned without being stored. Stored captures are copies, so a later read cannot rewrite retained evidence, and each session scope keeps every distinct name it captured until the scope retires; a capture past the scope's retained ceiling is refused without removing an earlier name. `ui_diff` reads only the current session's stored captures, so it answers identically with no launch, before start and after stop; it reports only sorted added, removed and changed named fields, matched by the element ids the stored payloads reported. Python remains the installed default; the real Windows fixture comparison remains open.
- The source-built opt-in legacy host provides `setup` / `--setup` client JSON for an existing debugger or a verified matching Samsung release. It preserves explicit-path authority and refuses to overwrite an existing managed destination. The 120-second acquisition deadline includes response-body reads; blocked local filesystem operations can take longer. Setup does not build a bridge or edit client configuration. File checks and release digests do not prove compatibility. Installed delivery and full Python replacement remain open.
- On Windows, native setup caches discovered runtime `dbgshim.dll` files without overwriting conflicts. A file is limited to 32 MiB and one setup run adds at most 256 MiB. Linux and macOS caching remain unavailable.
- For an eligible Windows managed debugger, the source-built legacy host can launch a private per-session copy with a compatible same-major cached shim. It leaves the shared debugger and cache unchanged and retains cleanup ownership until the debugger Job drains. Missing or unsafe receipts and unsupported layouts fall back to the configured debugger.
- Native setup can verify a standard Python-managed Windows installation against its recorded official GitHub release and add a receipt without replacing debugger, shim, configuration, or an existing receipt. Verification is bounded and falls back when the release digest, network, or matching files are unavailable.
- The opt-in Windows x64 source bundle targets .NET 10 for its self-contained native host, compiler and FlaUI bridge; ordinary source builds and the separately published preview retain their existing targets. Without an explicit `FLAUI_BRIDGE_PATH`, Windows setup now prefers the bundled bridge over an older managed copy left by Python 0.23.17. It uses the managed copy only when the bundle lacks a bridge. This is not installed delivery or UI verification and does not change the Python default.
- The source-built opt-in legacy host runs the packaged PowerShell installer for `setup --enc` on Windows. The installer stages and validates the pinned debugger and retains previous installation and configuration backups; interrupted replacement is not crash-atomic and failures report recovery paths.
- The opt-in native legacy host handles `--help` and its own build `--version` without starting MCP and rejects invalid or conflicting arguments.
- The source-built opt-in legacy host discovers an existing managed debugger or a `PATH` executable when `NETCOREDBG_PATH` is empty. If managed discovery fails, it tries `PATH`, which can select a different installed version. A nonempty explicit path remains authoritative. A valid legacy `start_debug` may download a verified release when no debugger is found; inspection and attach do not download. Python remains the installed default.
- The source-built opt-in legacy host exposes the eight existing MCP prompts using the shared native prompt implementation. Each rendering warns that some referenced tools and arguments remain unavailable; Python and native sessions do not share debug state. The modern host and installed Python default are unchanged.
- The source-built opt-in legacy runtime-smoke path supports up to 16 ordered after-phase file, output, and `debug.evaluate` probes in one transition. Evaluation requires a current owner-selected stopped frame and can execute code. An unknown evaluation outcome stops later probes and leaves cleanup unconfirmed; do not retry automatically. Python remains the installed default.
- The source-built opt-in legacy runtime-smoke path also supports an after-phase `output.field` probe, extracting the first matching field from checkpointed output with exact or `contains:` expectations. Session, output-retention, and native size/time limits remain in force; Python remains the installed default.
- The source-built opt-in legacy runtime-smoke path supports after-phase `output.since` probes over existing owner-bound checkpoints with literal patterns (`regex=false`). Missing or trimmed evidence and session changes cannot pass; native output and evidence limits apply. Regex probes and other unsupported plans remain blocked, and Python remains the installed default.
- The source-built opt-in legacy host adds read-only `inspect_debug_launch_compatibility`. It reports runtime, adjacent shim and cached-candidate evidence without launching or changing files. An eligible managed Windows launch may use a private copy with a cached shim; inspection does not prove which shim is loaded. A version mismatch is `unknown`, not a predicted successful swap. Matching major versions are a heuristic, not proof of compatibility. Relative diagnostic paths use the selected project root, while legacy launch uses the server working directory. Python remains the installed default.
- The source-built opt-in Windows legacy host supports successive same-line `apply_code_change` edits using a retained Roslyn generation per module. A target source mismatch or observed module inventory change requires a new debugging session; other source changes are not incorporated automatically. It requires an exclusively opened UTF-8 source on a local fixed drive, with no reparse points or hard-link aliases. An unconfirmed outcome retains the adjacent original-byte backup and is not retried; returned delta files remain in the host's temporary directory without automatic retention cleanup. Module and stop fencing covers only host-observed events. Attached sessions remain unavailable; Python remains the installed default.
- The opt-in legacy host adds `cleanup_processes` for bounded process observations and owner-guarded cleanup. Attached detach remains unconfirmed; incomplete observations are reported without blocking owner cleanup. On Windows, successful cleanup confirms the owned Job is empty and retains its owner if drain is unconfirmed. PID liveness is not process identity, Unix reports its owned guardian, and root-forced counts exclude descendants. Native session-slot counts and observation limits are not full Python parity; the installed Python default is unchanged.
- The opt-in legacy host adds standalone `verify_debug_freshness` over recorded DAP metadata, observed inventories, the project root and artifact existence. It does not claim or hold session ownership and rechecks a named owner before publishing; trailing directory separators are normalized. A module with an empty name is matched by its filename when a path is available; an empty path is not treated as the current directory. A recorded PID, including with `require_active_process`, proves neither liveness nor process-instance identity. Observations are not atomic; incomplete inventories and oversized responses are refused. Process and module names use Unicode 15.1 casefolding, matching the observed Python 3.13 profile; other Python versions may differ. Native path normalization follows .NET; #552 and #550 remain open. Python remains the default and runtime-smoke evidence storage is not populated.
- The source-built opt-in legacy host adds owner-guarded `write_memory` with reader-ordered DAP capability admission, strict base64 validation and Python-style result fields. Dispatched uncertain or stale mutations may have executed and are not retried. Native size and signed 32-bit offset limits apply; Python remains the installed default and consumer verification remains open.
- The source-built opt-in legacy host adds Windows-only `attach_debug` with a retained target handle and one non-terminating disconnect. Stop reports CLR detach as unconfirmed; cleanup or shutdown can remain pending until protocol work settles and the target exits. Unexpected host or adapter failure is not proven safe. Python remains the installed default.
- The source-built opt-in legacy host adds `debug_hygiene_preflight` for bounded direct breakpoint and tracepoint cleanup. Group-owned points remain and cause `FAIL` while in scope; global results include remaining function breakpoints. Refused or unconfirmed updates are reported without automatic retry. Python remains the installed default.
- The source-built opt-in legacy host adds `quick_evaluate` for an owned running session. It waits for a matching pause stop, evaluates once and resumes only while that stopped context remains current; explicit pause, stop and restart veto an unadmitted resume. A definite evaluation error still resumes the matching stop. Cancellation or an uncertain write is not retried and may close the session. DAP does not correlate a stop to a particular pause request, so an indistinguishable external pause cannot be excluded. Python remains the installed default.
- The source-built opt-in legacy host adds `instrumentation_group_create`, `instrumentation_group_inspect`, and `instrumentation_group_clear` with independent breakpoint and tracepoint ownership. Shared locations retain each owner’s conditions. The debugger stops unconditionally when conditions or hit counts differ or a tracepoint shares the line. An unconfirmed group file replacement retains the group and blocks source mutations for that normalized file until confirmed stop; trace observation remains conservative for matching filenames. Confirmed stop or restart clears groups while preserving independent requests. Python remains the installed default; full parity is not claimed.
- The source-built opt-in legacy host adds `search_source` with project-scoped traversal, a 1,000-result cap, and case-sensitive .NET regex. Python `re` parity remains open (#549). Its timeout is cooperative and bounds individual regex matches; blocked file I/O or glob matching may exceed it. Python remains the installed default.
- The opt-in legacy host adds `mark_trace_cursor` and `get_trace_delta` for filtered, paginated trace reads. Cursor boundaries carry equal-timestamp ordinals and report stale retention after eviction or clear. Cursor objects over 16 KiB or malformed native cursor fields are rejected; Python remains the installed default.
- The source-built opt-in legacy host adds `add_tracepoint`, `remove_tracepoint`, `get_trace_log`, and `clear_trace_log`. Coincident user breakpoints retain independent ownership; ambiguous hits and explicit pauses remain stopped, and stale or uncertain evaluations are not retried. A refused or unconfirmed source-breakpoint update suppresses tracing for that file and matching filenames until a successful update or restart; more than 256 unconfirmed files suppresses tracing until restart. Trace logs retain up to 1,000 entries, expressions are limited to 4 KiB, and oversized results are marked. Python remains the installed default; complete compatibility remains open.
- The source-built opt-in legacy host adds `debuggee_activity` for bounded observation of received DAP events and trace entries in an initially running session. Following Python, a successful launch projects running until the first lifecycle event; this is not an observed DAP `continued` event. Session replacement and unavailable end states are refused. Executed-instruction counts are unavailable. Stops without an observed thread ID remain an unavailable native state. Python remains the installed default; consumer verification remains open.
- The source-built opt-in legacy host adds `get_build_diagnostics` for its latest pre-build, retained across stop. Completed failures include retained output and command metadata; output at the 5,000,000 UTF-16-character per-stream limit and interrupted attempts report incomplete counts. Results over 256 KiB, lines over 256 Ki UTF-16 code units, and parsing timeouts return errors without partial data. Native reports the final restore/build stage and retry, and may have no result after launch or cleanup failure. Python remains the installed default; consumer verification remains open.
- The source-built opt-in legacy route adds shared `search_output` and owner-guarded `output_checkpoint` / `output_assert_since`. Idle checkpoints survive the first successful start, natural termination retains evidence, and successful stop clears checkpoints, including an idle stop with confirmed cleanup. Assertions fail if post-checkpoint output was discarded and compute forbidden-pattern truth independently of the evidence limit, including `max_matches=0`. Search uses case-insensitive .NET regex; assertions use case-sensitive .NET regex or literals. Native time, size and retention limits apply; Python regex/Unicode parity remains open (#549), and Python remains the installed default.
- Checkpoints predating an unpublished adapter start fail conservatively because its output may have been discarded, even when no output was observed. Pre-adapter validation failures preserve them; unconfirmed cleanup rejects idle checkpoint operations.
- The source-built opt-in legacy route adds owner-guarded `restart_debug` and `terminate_debug`. Restart retains the last successful launch configuration and refuses a default rebuild without a saved project before stopping. Terminate uses the advertised DAP capability and waits for a terminal event, or disconnects when unsupported; uncertain dispatches are not retried automatically. Python remains the installed default; consumer verification remains open.
- The opt-in legacy host supports process-local function breakpoint add/remove, global listing and clearing, and full-set DAP synchronization when the adapter advertises support. Function verification reflects the last acknowledged response; conditions may be ignored by the adapter. Uncertain writes are not retried. Python remains the installed default.
- The source-built opt-in legacy route adds capability-gated `read_memory`, `disassemble`, and `get_locations` with Python-style fields. Zero-byte reads are local only after capability admission; replies are session/epoch fenced and bounded. Numeric arguments use signed 32-bit limits and stack/variable projections do not expose additional references. Python remains the installed default; consumer verification remains open.
- The opt-in native legacy route adds process-local FIFO snapshots, snapshot diffs, collection statistics and bounded recursive object summaries. Snapshot capture and live inspection require mux ownership and current stopped-epoch fencing; output and traversal limits return errors instead of silent native truncation. Python remains the installed default.
- The opt-in legacy route adds `debug://state` and connection-scoped update subscriptions, using reader-observed sources, modules and progress. Unknown thread data and active debuggee liveness remain null; incomplete or oversized state returns an error. Inventories are not an atomic debuggee snapshot, and full Python resource parity and consumer proof remain open.
- The opt-in legacy breakpoint hit counter uses the debugger-adjusted line when present, preventing a requested-line collision from crediting the wrong breakpoint. Shared effective lines make attribution unavailable rather than arbitrary; both behaviors differ from Python's first-match behavior.
- The opt-in native `--legacy-compat` route adds Python-envelope stop and exception contexts, fenced to one stopped epoch. Exception-chain evaluation defaults to depth 5 and requires mux ownership; uncertain evaluations are not retried. Exception locals include each available scope within native size bounds, and pending hit observations are refused. Python remains the installed default.
- The opt-in legacy route adds `list_breakpoints`, owner-guarded `clear_breakpoints`, and a connection-scoped `debug://breakpoints` resource for unconditional source locations. Reader-ordered DAP verification/events and asynchronous stopped-context hit attribution are session fenced; unavailable hit counts or incomplete breakpoint observations return an error rather than stale data. Multi-file clear retains admitted intent and stops on refusal or an uncertain write without automatic retry.
- The source-built `--legacy-compat` route retains up to 256 requested source and function breakpoints across stop/start. Source changes retain admitted intent on debugger refusal or cancellation; function refusal handling follows its separate registry rules. Stop remains available during an update, while starts and idle mutations are refused until it settles. Path normalization remains a compatibility limit.
- The source-built `--legacy-compat` host exposes native project search tools with Python-style envelopes and the currently observed session state. Operator pins and request-local client roots remain in force; full Python parity remains open.
- The opt-in legacy route retains observed terminal state and exit code through native retirement until explicit stop, without treating unobserved termination or failed cleanup as success. Resource invalidations survive failed replacement starts, and session retirement no longer cancels an already-started notification frame.
- The opt-in legacy host adds `debug://output` and `debug://threads` resources and connection-scoped change subscriptions. Native event generations are buffered before start publication and retired across sessions; thread reads use the debugger and can fail when unavailable. Full resource parity remains open.
- The opt-in legacy console route adds bounded module/progress inventories, live loaded-source queries and owner-guarded step-target queries and targeted step-in. Target queries and steps use the selecting mux client's stopped context; target IDs are not tracked as issued. Native capability absence and DAP refusal return errors rather than Python's empty target list. Full resource and subscription parity and real consumer verification remain open.
- The opt-in `--legacy-compat` route adds owner-guarded `set_variable` and `configure_exceptions`, plus stopped-context-fenced `get_exception_info`. Variable mutation invalidates the implicit inspection selection; uncertain writes may have executed and must not be retried automatically. Native capability/refusal errors and size bounds remain distinct from Python behavior. Python remains the default; consumer verification remains necessary.
- The opt-in `--legacy-compat` console route adds `step_into`, `step_out`, `pause_execution`, `get_output`, and `get_output_tail`. Pause acknowledgement is not proof of a stop. Reads are shared, but whole-buffer clear requires mux ownership; filtered clear does not consume. Output is empty before start and after `stop_debug`, while output after natural termination is retained until stop within native buffer limits. Full Python parity and installed delivery remain open.
- The source-built `--legacy-compat` route fences stack, scope, variable and evaluation publication against both the captured native stopped context and session. Stack selection is bound to the selecting mux client; another client must select its own stack. An evaluation invalidated after dispatch reports that it may have executed and must not be retried automatically.
- The source-built `--legacy-compat` console route adds unconditional source breakpoint add/remove and stopped-context scopes, variables and evaluation. A successful stack selects the implicit frame and native epoch; execution invalidates it and uncertain mutation writes are not retried. Numeric IDs are not tracked as issued, and reused IDs cannot be distinguished after reselection. Conditional/hit-count breakpoints and variable filters are rejected; evaluation is mux-owner guarded, unlike Python. Full Python parity and installed-default cutover remain open.
- The source-built stateful host adds an experimental `--legacy-compat` console route with implicit-session tools, `x-mux` isolated capability, and mux-owner mutation admission. Direct and identified owners cannot take each other's active sessions; only identified owners expire, not during startup or stop. Untagged mutation restrictions differ from Python. Reads and owner stop remain available during execution waits, but stop waits for an in-flight start or pre-build; cancel the start request instead. Python remains the default; resources, complete state and notifications, source context, app-type detection, and timeout/terminal response parity remain open. Stealth is rejected; pre-build defaults on and requires an explicit project.
- The source-built native host adds capability-gated `get_step_in_targets` and targeted `step_into` with explicit stopped inspection contexts. Targets are bounded, but numeric IDs are not tracked as previously issued. Python does not gate the query on capability and returns an empty list for a negative DAP response. Real targeted-step proof and full Python parity remain open.
- Source-built native `get_call_stack`, `continue_execution`, `step_over`, `step_into`, `step_out`, and `get_exception_info` accept an omitted or null thread ID and the `thread_id` alias, selecting only a currently observed stopped thread under session admission. Explicit session IDs and the native response contract remain required; Python remains the installed default.
- The source-built native host adds explicit-session `get_stop_context` and `get_exception_context` with bounded stack and first-scope locals, retained output, exception information, and stopped-epoch fencing. Optional inner-exception evaluation can mutate the debuggee and is never retried. Native results omit Python hit counts and full scope parity; Python remains the installed default.
- The source-built native `start_debug` supports opt-in pre-build with explicit project and configuration, bounded build diagnostics, and admission that never stops an existing session. Windows uses a private Job with zero-process accounting; Unix cleanup is limited to the owned process group and cannot guarantee escaped descendants. Full Python launch parity remains open.
- The source-built native host resolves project roots for launch profiles and the existing three project-scoped code-search tools. Modern client roots use request-local `input_required` responses; operator pins remain authoritative unless an explicit `projectRoot` is supplied. Python pre-build and full client parity remain open.
- The source-built native stateful host can negotiate initialize-era MCP clients as well as modern per-request clients. Its native tool schemas and explicit session IDs are unchanged; this is not yet Python-client or resource parity (Engram #552). The separately published read-only preview remains modern-only.
- The source-built native `start_debug` accepts optional `justMyCode` to control adapter code filtering; omission retains the adapter default, while Python uses `false`.
- The source-built native `start_debug` accepts session-local string or null environment overrides. Null removes an inherited name from the owned adapter and debuggee; internal probe names are reserved. DLL launches with `PATH` removed resolve the host first or return `START_DEBUG_DOTNET_UNAVAILABLE`. Local netcoredbg 3.1.3-1 on Windows code page 1251 corrupted non-ASCII environment data in both native and installed Python paths (Engram #551); Unicode parity is not claimed. The installed Python default is unchanged.
- The source-built native `start_debug` forwards optional arguments, working directory and stop-at-entry to DAP, rejecting an unavailable explicit working directory before adapter launch. A negative launch response no longer returns a successful session; confirmed failed-start cleanup yields `DAP_LAUNCH_REFUSED`. Python launch defaults, pre-build and profiles are not yet fully migrated.
- The source-built native stateful host adds capability-gated `get_loaded_sources` snapshots and a reader-ordered live source map in `get_debug_state`, with an explicit incomplete state, snapshot recovery and a bound on the complete state response. MCP resource notifications and full Windows Unicode identity parity remain open; Python remains the installed default.
- The source-built native stateful host adds read-only `search_output` over retained, category-filtered output, with a full match count, up to 50 matches and bounded context. It uses .NET regular expressions, not Python `re` parity; invalid patterns, timeouts and application content over 256 KiB return fixed errors without clearing the buffer. Python remains the installed default.
- Source-built native `get_variables` accepts optional paging fields and advertises DAP variable paging. A real `netcoredbg` run returned the requested unfiltered array page. Filtering remains unsupported after that debugger misclassified the same array for `indexed`/`named` filters (Engram #547). Python remains the installed default.
- The source-built native stateful host adds `set_variable(debugSessionId, inspectionContextId, variablesReference, name, value)` for a current stopped inspection context. Reader-ordered capability checks precede one DAP mutation; successful replies rotate the context, while uncertain post-write outcomes drain without retry. A real debugger source-run changed a local from `42` to `99`; Python remains the installed default and rollback, and installed-delivery proof remains separate.
- The source-built native stateful host adds `configure_exceptions(debugSessionId, filters?)` for serialized DAP exception-filter replacement in running or stopped sessions. Reader-ordered capability admission, optional per-filter verification, redacted errors and uncertain-write drain preserve the session lifecycle without automatic retries. Python remains the installed default; real-debugger and installed-delivery proof remain separate.
- The source-built native stateful host adds session-local `get_output` for retained DAP output, with ordered concatenation, category filtering, atomic whole-buffer clearing, and configurable Unicode-code-point retention limits. Invalid limits stop the host at startup with a value-free diagnostic. The installed Python default is unchanged.
- The source-built native stateful host adds read-only `get_output_tail` over the same retained output, with category-first filtering and Python-compatible line splitting and signed slicing. It reports total and returned line counts without clearing the buffer.
- The source-built Windows stateful host adds `ui_invoke` for a unique AutomationId in the bound debuggee's main window. The isolated one-shot helper uses UIA InvokePattern without physical-input fallback; uncertain dispatched outcomes are reported without retry. This action requires Windows 10 / Server 2016 or newer, and Python remains the default.
- The source-built Windows stateful host adds read-only, main-window-only `ui_get_window_tree` with bounded preorder traversal, explicit partial/unreadable fields, process/window identity, and unproven atomicity. Optional closed `expectedTarget` constraints on `ui_invoke` refuse observable process, window, root or element drift while retaining full selector uniqueness and prepare-to-commit rechecks. Discovery and invoke share one deadline-bound helper owner; unconfirmed cleanup keeps new helpers blocked. Existing two-argument invoke and Python's broader UI route are unchanged; this is not full parity or default cutover.
- The source-built Windows stateful host adds explicit `ui_invoke_observed(debugSessionId, target, expectedAutomationId)`: complete bounded runtime-ID selection checks the observed element's exact ID without asserting global AutomationId uniqueness. Both invoke modes recheck at commit and share the existing helper owner, with no automatic fallback or retry. Observed results identify their tool and preserve known action outcomes on unconfirmed cleanup. Runtime IDs may be reused and atomicity remains unproven; two-argument `ui_invoke`, the Python default and the published read-only preview remain unchanged.
- The unreleased opt-in stateless preview successor adds native `find_code_references` and `get_source_context` beside `find_code_symbol`, using the same explicit project root, strict read budgets and bounded complete responses. A2 artifact identities bind the three-tool consumer contract; historical A1 evidence keeps its one-tool meaning. Python remains the default; source/process checks are not successor publication proof.
- The opt-in modern native host adds `step_over(debugSessionId, threadId)` after `get_call_stack`: one explicit Int32 target, correlated DAP `next`, and a bounded wait for a later exact step stop, terminal event, or timeout. Concurrent steps are refused; uncertain post-write outcomes use the existing session close-and-drain owner.
- The source-built native stateful host adds `step_into(debugSessionId, threadId)` and `step_out` beside `step_over`: one explicit stopped Int32 thread, one DAP `stepIn` or `stepOut`, a correlated positive acknowledgement and a later exact step stop. The shared 30-second post-write deadline, terminal/timeout cleanup, uncertain-write drain and competing-execution admission follow step-over. A debugger may step over rather than enter; the actual stack is the oracle. Root observed passing source-candidate checks and a real entry into `Middle` followed by return to `Outer`, with public stop and retained Job drain; absence of transient focus is not proven. Integration, target selection, full Python compatibility and installed delivery remain open. Python remains the default and rollback; no Python tool is added.
- The source-built native stateful host accepts request-local source breakpoints in `start_debug` before launch and returns the debugger's initial verification results. An initially unverified breakpoint may bind later; the published read-only preview and Python default are unchanged.
- The source-built native stateful host adds `get_scopes` and `get_variables` with an opt-in stopped-epoch context from `get_call_stack`. A stale context is refused after a step even if DAP reuses a numeric reference; callers must keep IDs paired with their context. Paging and filtering remain open. Python remains the default.
- The source-built native stateful host adds `evaluate_expression(debugSessionId, inspectionContextId, frameId, expression)`: one exact DAP watch request with an explicit stopped-epoch context and frame. Expressions may mutate the debuggee; the tool is neither read-only nor idempotent. Current results include nullable type and an expandable variables reference under the existing 256 KiB serialized bound. Pre-write context refusal, negative adapter response and unknown post-write outcomes are distinct and redacted; uncertain cancellation, stale replies and protocol failures drain without retry. Python remains the installed default; real-debugger and installed-delivery proof are separate.
- The source-built native stateful host adds `get_exception_info(debugSessionId, threadId)` with explicit stopped-thread selection and reader-ordered capability admission. Successful replies preserve the complete adapter body, nested details and extension fields within the existing 256 KiB serialized bound. Capability revocation fences new writes without invalidating an already admitted current-epoch reply. Unsupported, stale/refused and protocol-error results are distinct and redacted; partial-write cancellation and failed exchanges use the existing lease/drain owner without retries. Python remains the installed default; implicit thread selection, Python exception-cache updates, combined autopsy and real-debugger/installed-delivery proof remain separate.
- The source-built native stateful host adds `get_modules(debugSessionId)` and `get_progress(debugSessionId)` as read-only, session-local snapshots of reader-ordered DAP events, including startup events. Module IDs preserve numeric/string distinction and insertion order; progress starts replace, non-null updates preserve omitted fields, and ends remove active entries. Initialization advertises progress reporting. Each inventory independently retains at most 16 MiB of normalized UTF-8 JSON; malformed events or overflow produce a fixed redacted incomplete result, while complete serialized snapshots over 256 KiB fail explicitly without truncation. Inventory errors do not close the debug session or consume output. Python remains the installed default and rollback; source changes do not establish real-debugger completeness, installed delivery or full parity.
- The source-built native stateful host adds `continue_execution` with an explicit stopped thread ID. DAP resumes all threads; the result reports the next observed stop, terminal event, or timeout. An acknowledged timeout does not itself close the session, while an unacknowledged possible write is drained without retry.
- The source-built native stateful host adds `pause_execution` with optional Int32 thread selection, bounded fallback discovery, and one absolute discovery/acknowledgement deadline. A separate pause reservation permits an already committed continue while refusing competing execution; only reader-observed events establish stopped/inspection state. Fixed redacted outcomes, write-commit-aware cancellation and owner-managed drain preserve monotonic closing without retries. Pending-sequence ownership prevents a malformed pause response from being attributed to a concurrent continue. Pause acknowledgements ignore the optional DAP response body while retaining sequence, command and boolean-success validation. Python remains the installed default and rollback.
- The source-built legacy-compatible host retains source breakpoint conditions and hit conditions and checks the adapter's advertised capabilities before applying them, including at launch.
- The source-built native stateful host adds unconditional `add_breakpoint` for running or stopped sessions. Same-source updates retain requested initial and runtime lines, serialize per session, and report the adapter's current verification; conditions, hit counts, and runtime listing remain open.
- The source-built native stateful host adds `remove_breakpoint` by normalized file and requested line, including initial duplicates. It replaces the DAP source set only when an entry exists and preserves the confirmed set on adapter refusal.
- Added controlled-loopback downloaded-artifact tests that verify received manifest/archive identities, exercise the extracted preview through MCP discovery/list/call and clean EOF, and reject tampered bytes before launch. This supporting source proof is not a public GitHub release receipt and does not change the Python default.
- Added internal preview-library validators for exact-candidate seven-lens S2/S3 review, distinct independent PR review, and ordered stage evidence. These source-only validators reject inconsistent evidence claims; they do not perform reviews, publish artifacts, constitute a consumer release, or change the Python default.
- Added `seal_promotion_decision`: immutable exact-candidate Decision 1.0 `APPROVE`/`DECLINE` records revalidate raw pre-decision Stage and nested evidence, closed author/dispatcher identities, and time order. Decisions alone grant no live promotion authority; the Python default is unchanged.
- Added the internal `decode_evidence_bundle` byte-ingress helper: a bounded base64 ZIP with exactly three fixed JSON records, strict finite JSON and original raw-byte hash checks, an immutable result, and stored/deflated compression only. It validates complete compressed streams through actual EOF, size and CRC rather than trusting a declared prefix, and checks signed or unsigned 32-bit data descriptors against the real member metadata and physical boundaries. Its closed flag allowlist permits UTF-8, data descriptors and DEFLATE-only compression options; encryption, masked headers and reserved flags are refused. This byte-only decoder transports records without approving their contents or completing the evidence lifecycle. The Python default is unchanged.
- Added the source-only T024/T025 pure remote-record boundary: `seal_remote_observation` preserves candidate-bound positive/negative facts and `classify_remote_observation` derives immutable state/action/refusal from exact raw records and independent current context. The earlier boundary passed Root's 468-test owner, SIMULATED API smoke and independent review; those historical receipts do not prove the authorization amendment or actual publication. The Python default is unchanged.
- Added the nonpublishing `evidence` workflow: closed dispatch, exact successful build and authenticated actor/rerun binding, original-record retention, ordered Stage/explicit Decision sealing and independent readback. Its three immutable uploads keep raw-file, container and payload hash domains distinct; review timestamps follow the completed build. No automatic APPROVE or Python-default change is introduced.
- Added Attempt 3.0 execution admission and Observation 2.0 operation outcomes to the existing canonical publisher. Admission binds the exact tracked workflow blob/current job/source and fixed `github.token` provenance with unobserved/null App/installation IDs, not observed effective grants or token introspection. Immutable Stage/O0 → C0 → Attempt readback precedes at most three guarded advancements; explicit safe intent/diagnostic retention never unblocks a failed operation. Definite denial remains DENIED despite matching foreign state; unresolved UNKNOWN cannot be resent across runs. No new publisher, credential or service is added.
- The final publisher locator references execution policy through its immutable Attempt and preserves genuine pre-publication fragments; published recovery cannot invent them. Source/SIMULATED proof is not actual publication or fresh public consumer/Python-rollback completion. The Python default and Program B/C boundaries are unchanged.
- Added source-only public-remote A1 consumer validation and pure `seal_remote_verification` / `seal_program_b_handoff` APIs: fresh anonymous GitHub assets bind the exact candidate and full consumer/denial/EOF/unchanged-Python journey; sealers revalidate supplied lineage and refuse missing pre-publication fragments. Controlled tests are not live public proof; no release, Program B/C authority or Python-default change is claimed.
- Added the nonpublishing `evidence_operation=closeout` workflow path: an original external remote-consumer/Python-rollback receipt and fresh anonymous CI public-byte verification pass through four real immutable Actions uploads and independent readback to the existing Remote Verification, post-publication Stage and non-authorizing Program B Handoff sealers. Historical publisher P and current closeout Q remain independently bound. Source changes are not actual publication/closeout evidence or new S4 authority; schemas, Python default and Program B/C boundaries remain unchanged.

### Changed
- Normal manual/critical GUI verification now runs only two short public installed-consumer journeys: public `start_debug` once for WPF and once for Avalonia, sequentially, with discovery/read, one UIA invoke/state assertion, one decoded screenshot, and existing stop/cleanup proving app/debugger/bridge exit. It does not run console/WinForms loops, build the capture testhost, enter calibration, or retry an app. Compact output retains image digests/paths/dimensions rather than base64/UI payloads. The historical nine installed captures and all manual GUI/startup/WinForms cases remain explicitly selectable with their original launch semantics and guards; short smoke PASS does not clear full-regression FAIL/UNKNOWN. No persistent shared-fixture controller or reset infrastructure is added.
- The unpublished, source-only B3 cancellation contract now retains a session only when cancellation finishes before writer handoff with no initiated or late write. Cancellation after opaque writer entry drains conservatively, even for fixture-proven zero delivery; the original stronger promise and valid RED remain preserved, not passed. The unsafe-drain marker is sticky, so concurrent cancellation cannot propagate ahead of shared stop/dispose cleanup. Admission-invalidated stopped/B2 authority is not restored. The shared 30-second deadline starts only after complete header/payload/flush commit, with no ordinary request timeout before that commit. Active `next` acknowledgements, success-eligible step-stop events, and active terminal events require a positive Int32 `seq`; active `exited` events also require an Int32 `exitCode`, including zero or negative values. The five outcomes, B1/B2 timeouts, and Python default are unchanged.
- Python critical fixture producers now build and launch matching .NET artifacts under the primary Git owner's `.agent`, with SDK PATH registration disabled and Sonar inputs removed from child environments; installed-wheel isolation and existing debugger/UI assertions remain unchanged.
- Moved the shared A1 retained-artifact `ArtifactDownloader` and `ArtifactFileReference` into `scripts/stateless_preview_artifact.py`; the candidate consumer and existing transport tests use that owner without a second implementation or driver import. The repository's `scripts` package marker preserves standalone consumer startup when an unrelated `scripts` package is installed. GitHub CLI requests, metadata/retention checks, ZIP and hash validation, exclusive local writes, refusal behavior, and the consumer CLI remain unchanged. This ownership extraction does not complete the evidence workflow, add compact-reference admission, or change the Python default.
- Retired the former runner-log grant collector, permission-probe job/selector and P0 permission-report dependency after migrating the surviving current-job selector. Removed requests and Attempt 1.0/2.0 fields refuse without aliases or synthetic upgrades. Historical run `38937481596/1` observed the same in-progress job at offsets 0/60 seconds, both UNAVAILABLE; original reports/history remain unchanged and are not relabeled PASS or server denial. The amendment requires a new canonical Candidate/Catalog, complete downloaded proof/reviews and explicit Root S4 before a new noncolliding preview tag; original `5f96014` approval remains original-only. No version bump or live release is claimed.

### Fixed
- Native collection analysis and object summaries now accept a requested sample or property limit above 256 when the actual data fits the inspection budget.
- Native inspection and smoke replies keep the available debugger actions alongside the next steps for the current plan.
- Native app diagnostics retain the session's loaded modules. When the inventory is too large to display, the host reports that limit separately and still checks the process and requested modules. A terminated session suggests cleanup before starting another target.
- The native host reads project plans and explicit `app_diagnostics.wait_json` files on Linux OverlayFS under a deadline. The `file.json` probe still requires a supported local filesystem.
- Native `--legacy-compat --setup` now keeps an explicit `--project` directory when the client restarts elsewhere. A missing directory fails setup instead of silently enabling automatic discovery.
- The Windows Python `ui_text(action="set_text")` and runtime-smoke `ui.text.set_text` routes no longer silently focus and type. They require explicit `replacement_mode="provider_value"` and use an isolated, single-assignment UIA helper with bounded unique target checks, same-target readback, redacted results, and process-instance fencing for uncertain effects. Provider dispatch requires a live DAP owner and the original live process captured at attach or bound by the qualified stock Windows x64 launch. A launch PID alone never authorizes replacement. UIA or the provider may still change focus; helper or server restart does not prove an uncertain assignment was cancelled (#537).
- Source-built opt-in legacy responses now give state-specific debugging guidance. Running responses warn that old variable references are invalid; stopped responses note that UI may be unresponsive and suggest available inspection tools. Native capabilities and the installed Python default are unchanged.
- The source-built opt-in legacy `get_debug_state` now includes observed active-session details and inventories, using the same bounded projection as `debug://state`. Inventories are not atomic; unobserved threads and active debuggee liveness remain null. If details are incomplete, oversized or transitioning, the response retains execution state and warns that details are unavailable. Python remains the installed default.
- The source-built opt-in legacy host returns the full idle `get_debug_state` projection and empty `get_modules` / `get_progress` inventories before a session and after confirmed stop. It refuses to invent idle inventory during session transitions or unconfirmed startup cleanup. Idle suggestions include `get_progress` and Windows-only `attach_debug`; active-state parity and the installed Python default are unchanged.
- Windows DAP write-barrier tests now start their controlled adapter inside its retained Job before execution, allowing partial-write cancellation to verify and drain the owned process.
- Windows native loaded-source keys now normalize a rooted `/:` path like the observed Python 3.13 baseline, so equivalent event and snapshot paths update one entry. This does not establish parity with every Python version or path form.
- Python runtime-smoke `ui.click` and `ui.invoke` with `no_global_input` use an app-dispatch-only bridge route and refuse older bridges or unsupported backends instead of falling back to physical input. Provider failures are not retried; application-controlled focus changes remain possible. Installed packages are unchanged until delivery.
- The debug prompt no longer claims that `continue_execution(thread_id=...)` resumes only one thread; it describes the all-thread DAP request in both Python and native prompt sources.
- The Python wheel includes the full source needed to build its default Edit-and-Continue compiler; a wheel-based regression exercises real delta emission without a compiler override.
- The source-built legacy host validates no-build launch targets before starting the adapter and resolves relative paths and matching `.exe`/`.dll` pairs like the existing Python entry point. POSIX links are resolved before `..`; the returned program is the resolved target. The modern host is unchanged.
- The shared EnC emitter no longer adds an extra blank line when the original source already ends in a newline.
- The unreleased Python `apply_code_change` refuses a second delta attempt for the same module in one debuggee session, avoiding an observed invalid repeated delta. An unconfirmed attempt retains the edited source and requires a debugging restart; failed compilation does not consume the attempt. Source changes observed during compilation and stale debug sessions are refused before dispatch. Source-file comparison is not an atomic lock against external writers.
- The source-built native scene host retains an observer process when its exit is unconfirmed. Capture returns `OBSERVER_UNAVAILABLE` without publishing an artifact, and later captures retry cleanup before proceeding. Stop retains the owner on failure. Root-process exit confirmation does not prove descendant cleanup or host-crash safety; the installed Python default is unchanged.
- The source-built native host retains an unconfirmed UI-helper cleanup owner. A launched-session `stop_debug` reports `DEBUG_SESSION_CLEANUP_UNCONFIRMED`; attached-session stop continues to report unconfirmed detach. A later stop or host-shutdown retry rejoins cleanup without repeating a completed debugger stop or attach drain. This does not establish safety after a host crash.
- Native legacy attach sends `configurationDone` only when advertised. If `terminate_debug` falls back to disconnect, it retains the attach owner and reports the unconfirmed detach rather than entering generic stop cleanup.
- Python applies loaded-source snapshots in DAP reader order, so a later `loadedSource` event is not overwritten when the awaiting tool resumes. The returned list remains the adapter snapshot; installed releases are unchanged.
- The unreleased Python attach path requests a non-terminating disconnect once and reports CLR detach as unconfirmed even when the adapter acknowledges it. Cleanup ownership is retained while its outcome is unconfirmed; requested PIDs are observations, not process identities. Target survival and safety after unexpected host or adapter exit remain unproven. Installed releases are unchanged.
- Python instrumentation groups retain separate breakpoint owners and conditions when sharing a source line with users or other groups. Different stopping conditions or a coincident tracepoint use a conservative unconditional adapter breakpoint, so execution may stop earlier than an individual condition requests. Unconfirmed breakpoint updates retain group state until cleanup is confirmed or the adapter stops; synchronous runtime-smoke reset reports and retains groups instead of discarding them.
- Python group inspection resolves current breakpoint and tracepoint ownership and observations instead of reporting creation-time verification after an adapter event. A removed event during an in-flight or unconfirmed file replacement no longer erases surviving logical breakpoint intent.
- Python `list_breakpoints` reports the user's condition when present, or the shared group-only condition when unambiguous. Differing group-only conditions produce null and `condition_ambiguous: true`; the listed condition describes owner intent, not necessarily the physical DAP breakpoint.
- Native project search treats a leading `^` inside a glob character class as a literal, matching Python `fnmatchcase`; `!` remains the negation marker. This also corrects the shared native `.gitignore` matcher.
- Python trace deltas now report a cursor as stale when FIFO eviction may shift the ordinal at an equal-timestamp boundary. This is conservative when a different entry was dropped; the installed Python package is unchanged until delivery.
- Python tracepoints and user source breakpoints retain independent ownership at the same location, including adjusted lines. Removing either owner preserves the other; stale stopped contexts and changed breakpoint intent cannot authorize evaluation or automatic continuation. Same-location conditions are evaluated in the stopped frame. Ambiguous hits, hit conditions, and active function breakpoints conservatively remain stopped because the adapter does not identify the triggering breakpoint. If an evaluation or continue may have been written but its outcome is unconfirmed, the client reports `unknown`, refuses stale-context operations, and does not retry automatically; confirmed adapter termination or a successful `stop_debug` resolves that state.
- Execution wait responses now report a debuggee exit as terminated when DAP has reported an exit code, without claiming the adapter transport has finished cleanup.
- Legacy output assertions report the actual forbidden match count even when the returned evidence list is capped or empty, so a failed assertion does not misleadingly report zero forbidden matches.
- The function-breakpoint cancellation witness test now runs only on Windows, matching its process-ownership evidence. This test does not establish Unix cancellation behavior.
- The opt-in legacy route reports function-breakpoint startup protocol failures accurately after confirmed cleanup and preserves an existing function breakpoint when its replacement is refused. The latter intentionally differs from the current Python registry behavior. Historical function IDs remain bounded per debug session; exceeding the limit makes source breakpoint observations unavailable until a new session.
- The opt-in legacy route rejects malformed exception-filter and pause arguments instead of treating them as defaults and issuing unintended debugger mutations. Omitted or null exception filters still explicitly select an empty list.
- The source-built native host now falls back to its startup project selection when an initialize-era client's `roots/list` fails, including behind mcp-mux. Modern request-local `input_required` handling and operator-pin precedence remain unchanged; Python is still the default.
- Native Windows loaded-source keys use Unicode 15.1 default lowercase, including contextual sigma and expanding mappings, instead of .NET invariant simple casing. The observed Python 3.13 installation uses the same Unicode version; other Python-version parity and resource notifications remain open (Engram #550).
- `ui_bring_to_front` reports the requested activation, Windows API return, and final target/foreground HWND and PID separately. Success requires a still-current session and a matching point-in-time observation; identifier reuse and later foreground changes remain possible. The route no longer attaches input threads and does not retry activation (#538).
- Strict `ui_take_screenshot` requests now capture the caller's expected HWND. The bridge rejects a different resolved HWND before raster capture or activation, and Python independently rejects a different returned HWND with `PHYSICAL_CAPTURE_MISMATCH` and no image, pixel payload, or persisted screenshot (#467). Same-HWND size-only mismatches retain their preview-only response; non-strict capture is unchanged. Matching HWND metadata does not prove compositor pixel identity.
- The source-built Windows native host refuses native-scene candidates outside the debugger session's job before capturing identity. Job membership does not prove the original DAP process incarnation after PID reuse within that job; non-Windows behavior and the installed Python default are unchanged.
- Native contract fixtures no longer terminate processes by reopening transcript PIDs. They use the existing session or registry owner, distinguish owner-cleaned breakpoint-start failures from ambiguous errors, and retain scratch when cleanup is unconfirmed. The Windows missing-basename test binds its no-launch evidence to the request; the first-wire driver refuses overlapping requests. The forced-client-close test observes the controlled adapter and its child, not every operating-system descendant.
- The source-built Windows native host retains the debugger process instance before releasing its creation handle, so later lifecycle checks cannot reopen a different process after PID reuse. The installed Python default is unchanged.
- `ui_click_annotated` rejects a supplied stale screenshot generation, or a screenshot refresh observed while preparing the click, before sending input (#540). Concurrent screenshot responses retain their own generation and HD path. Omitting the generation remains supported but cannot detect a stale caller view; a matching generation does not verify current window or element geometry.
- The native stateful host's application schema now covers `ui_invoke`, `get_output`, and `get_output_tail` results and their argument definitions, including the distinction between refused and unknown UI invocation outcomes. Runtime behavior and the Python default are unchanged.
- The native-scene WPF test fixture no longer activates itself when shown, so ordinary keyboard input is not inadvertently delivered to its action buttons during automated checks. It can still be activated manually and UI Automation invoke behavior is unchanged.
- Native-scene frozen contract files now retain their approved bytes through Git checkout and archive regardless of line-ending settings, preventing resource-hash failures in source-built hosts. The contract meanings and approved hashes are unchanged.
- The source-built native-scene capability query now distinguishes unavailable candidate identity without emitting an invalid frozen `/1` result: `/1` uses an explicit MCP-level error, while the separate `/2` schema supports a typed `UNSUPPORTED_CAPABILITY`. Successful `/1` behavior and committed artifact provenance remain unchanged; the original `/1` approval does not apply to `/2`.
- The source-built Windows native-scene host captures local process identity from one query-limited process handle instead of relying on the initial module list. Executable path, creation time, and pre-publication liveness remain bound to that same process object; denied or incomplete queries and unreadable executables fail closed. Unix capture, immutable identity pinning, `/1` and `/2` no-candidate errors, and the Python default are unchanged.
- Stopping a native session during an acknowledged pending continue now waits for owned process cleanup and returns `DEBUG_SESSION_NOT_FOUND` to the interrupted continue instead of reporting a DAP protocol error. Caller cancellation and real cleanup failures remain distinct.
- Native debug state exposes `currentThreadId` only when a stopped event identifies the thread; continued, terminal and admitted step transitions clear it, and stop results omit it. Clients can inspect or step the observed thread without guessing. The Python default is unchanged.
- Native `get_call_stack` now supports debuggers that omit delayed-paging capability by requesting one unpaged stack and slicing it locally after full validation. The existing 256-frame input limit, response-size bounds, stopped-thread authority and cleanup behavior remain; an oversized unpaged stack still fails closed. Python remains the default.
- Native `get_output` and `get_output_tail` retain accepted output after automatic debugger cleanup until explicit `stop_debug` or host exit. Retired sessions cannot regain debugger control, and shutdown joins owned cleanup while preserving cancellation and cleanup failures. The installed Python default is unchanged.
- The normal solution now includes the existing stateful native host and its tests under `host`, with matching Debug/Release platform mappings; code, packages, runtime behavior, and the Python default are unchanged.
- Exact-head Sonar audits accept the configured HTTP-only local Sonar origin through the existing validated HTTP/HTTPS URL contract instead of requiring HTTPS after credential loading. Credential-source checks, redaction, API redirect/origin checks and HTTPS certificate verification remain unchanged; HTTP-only setup no longer creates an audit or release wait for HTTPS.
- Classified the installed native-input WPF submenu regression as explicit `gui_regression`, preserving normal verification's two short WPF/Avalonia journeys. Its body and assertions are unchanged; the observed popup-discovery timeout and incomplete cleanup remain open under #363, not repaired or relabeled PASS.
- Manual smoke imports and scenario listings defer missing-fixture diagnostics until execution without changing fixture gating or the short default inventory. The process-identity test fixture verifies that its own token has no enabled debug privilege before exercising its strict DACL checks and retains individual native access/wait/exit diagnostics; product access policy and Python defaults are unchanged.
- Process-identity bridge probes keep generated executables in a short, scoped temporary output directory so deep coverage paths do not prevent Windows child-process launch; diagnostics, source hashes, both process/DACL cases and identity guards remain intact. The smoke inventory test now requires the accepted short default and checks focused UI evidence only in the extended list. Product behavior and Python defaults are unchanged.
- The A2 artifact consumer checks source-context success at the largest nonoverflowing radius for line 1 and explicitly requires `INVALID_TOOL_ARGUMENTS` for the overflowing radius. Runtime validation, exact values, text/structured parity, and schema checks remain unchanged.
- Strict preview source-context reads now reject direct relative and absolute paths beneath `bin`, `obj`, and VCS metadata directories before opening file content, matching traversal exclusions. Legacy code-search policy and Python defaults remain unchanged.
- Strict Windows preview context reads use the physical filename for ignore-policy matching, preventing case aliases from reading ignored files. The existing path inspector uses metadata-only handles; legacy and non-Windows matching remain unchanged.
- Strict Windows preview context reads compare the resolved source location with the resolved project directory before opening content, refusing distinct case-sensitive sibling roots while preserving ordinary case aliases. Legacy policy, typed failures, read limits and the Python default remain unchanged.
- Preview closeout orders predecessor discovery from the unique source- and repository-validated publisher row in the complete workflow-run listing, rather than requiring its timestamp to equal the exact-attempt API timestamp. Exact historical attempt/job binding and execution chronology remain independently enforced; schemas, Python default, and publication authority are unchanged.
- Preview functional artifact fixtures use a shorter unique extraction-directory name to keep executable paths within the Windows launch path budget under deep CI temporary roots; archive/hash validation, consumer assertions, and cleanup remain unchanged.
- Functional Python coverage uses an explicit pytest temporary root inside the claimed coverage run, avoiding default Windows temporary-directory nesting while retaining the existing host-proxy consumer checks and cleanup owner.
- Functional coverage runs no longer discover or require SonarScanner; the existing producer imports only an explicitly supplied, validated integration target. Post-release Sonar analysis keeps its verified target and fail-closed guards; functional suites, preview runtime checks, output ownership, and release scope are unchanged.
- Preview functional builds prepare their locked Python environment and shared producer output layout under the primary Git owner's `.agent` run directory before toolchain preflight, reusing one exact-head coverage plan through validation and cleanup. Existing functional gates and Python defaults remain unchanged; this source correction does not claim a successful replacement CI build or transfer preview approval.
- Native contract fixtures retain the complete B1/B3 catalog expectation, observe actual adapter cleanup before checking cancellation eviction, and establish correlated initialize-response ordering through the existing continuation gate before testing the missing-initialized timeout. Production timeouts and the negative initialization assertions remain unchanged.
- Shared .NET code search now enumerates line slices over fully read and decoded files instead of allocating per-line strings and a line table; preview catalog schema documents are disposed after cloning. Unicode separators, source BOMs, strict first-line `.gitignore` BOM handling, byte budgets, public schemas, and the Python default remain unchanged (#343, #344).
- Preview tag construction and create-only push use a private temporary bare Git object store with a validated read-only alternate to canonical source objects, empty templates and the existing explicit job-token/URL/lease controls. Checkout authentication, includes, hooks, proxies and rewrites are neither trusted nor edited; exact original tag bytes, durable intent and no-uncertain-resend behavior remain unchanged.
- Preview promotion recognizes completed exact-source skipped predecessor jobs with empty step lists and no retained Attempt as unstarted before requiring advancement steps. Retained-Attempt contradictions and uncertain or possibly sent histories still refuse; the Python default is unchanged.
- Retained-preview downloads allow up to 600 seconds for immutable artifact ZIP bodies while metadata/API requests keep their 60-second deadline. Publisher transport, integrity checks, and exclusive destinations remain unchanged; no retries are added.
- Strict opt-in preview source filtering preserves matching ancestor exclusions when negations keep traversal open, without blocking explicitly re-included descendants. Only the first root `.gitignore` line has an optional UTF-8 BOM removed; source decoding, legacy ignore behavior, and the Python default remain unchanged.
- Preview promotion no longer retains a pre-send observation after recording a new intent. Recovery restores missing possible-send outcomes from partial failed advancement history as UNKNOWN, preserving original targets and blocking resend on absence; a definite denial still stops its sender and permits a fresh attempt without inventing later sends.
- Corrected the blocked-downstream saturation test's scheduling: hold the producer after its first step until the downstream write is blocked, then release the remaining flood; always release both test gates during cleanup. This test-only change does not alter runtime behavior or establish the cause of historical failures.
- Updated the five fixed coverage producers and exact-match preflight/marker contract from `coverlet.msbuild` 10.0.1 to 10.1.0 for the upstream ProcessExit hit-file publication race fix (#1987/#1988). MSBuild/VSTest, private assets, and Test SDK 17.12.0 remain unchanged; historical EOF evidence is retained without claiming its root cause or a new producer PASS.
- Self-contained Windows x64 preview publishing selects .NET runtime 8.0.32 and probes the actual published apphost with COREHOST_TRACE before either CI artifact creation or coverage-fixture use. The guard rejects missing, wrong, or mixed apphost/hostfxr/hostpolicy/runtime-pack versions and non-bundled or framework-dependent output, retaining bounded, secret-redacted diagnostics. Earlier artifacts are unchanged; replacement runtime and consumer proof remain required. The Python default remains unchanged.
- Preview review admission derives coverage from explicit, unique, completed checks rather than findings: an independent PR review or S2/S3 lens can pass with 11 checks and zero findings. Shared closed check schemas and semantic validation reject false counts, duplicate IDs, incomplete or mismatched results, and unresolved HIGH/CRITICAL findings, including through nested stage and decision records. This source-only correction neither performs reviews nor authorizes publication.
- Preview artifact publishing preserves distinct preview/core assembly names during restore and publish, then renames only the published apphost to `netcoredbg-mcp-stateless-preview.exe`. The self-contained, single-file Windows x64 artifact contract and Python default remain unchanged.
- The retained-preview validator resolves the selected rollback executable and prepends its directory only to the child PATH, preserving inherited entries and the parent environment. Its separate total-journey budget is 120 seconds to admit an observed 74.9-second retained-Python replay; per-call deadlines, the driver, package, and Python default remain unchanged. This controller correction is not a startup-performance fix or evidence that T014 passed.

### Compatibility
- The installed Python entry point remains the default and rollback route. The additive native slices do not add pause, step-in or step-out, change the published Python catalog, or authorize publication.

## [stateless-preview-v0.23.17-preview.3] - 2026-10-27

### Fixed
- Initial legacy `initialize` is refused with correlated `-32601` that names `2026-07-28` and directs the client to `server/discover` and per-request metadata. Corrected modern calls recover in the same process; the SDK-owned later diagnostic is unchanged.
- The shared allocation-bounded error preflight counts the selected initial message while preserving generic excluded-method errors. Separate initial and generic exact-cap/cap+1 process cases prove complete JSON-frame bounds and closure without oversized output.

### Changed
- The existing schema-2 producer binds fixed `a3-preview-legacy-diagnostic-v1` with 18 ordered scenarios. Canonical retained and freshly downloaded public consumers passed all 18 plus unchanged installed-Python rollback. Exact-candidate review, explicit Root S4, same-byte publication and retained R0-R3 closeout completed; historical required17 and older meanings remain immutable.
- English and Russian consumer documentation describe the same modern-only compatibility, supported-version guidance and unchanged launch-root/capability boundaries.

### Known limitations
- No legacy handshake, broader A3 parser/full-capability policy, Program B/C, Python retirement or default switch is enabled. Codex quota and actual CodeRabbit findings remain recorded; no all-provider CLEAN is claimed.
- Bundled .NET 8.0.32 remains affected by reviewed Brotli/socket advisories; their required trigger was not found on the inspected supported stdio route. `runtime8-security-servicing` remains open; this diagnostic release is not a runtime security fix.

## [stateless-preview-v0.23.17-preview.2] - 2026-10-27

### Fixed
- Missing or malformed required request metadata returns correlated `-32602`; unsupported string versions return exact `-32022`, including after a valid request. Corrected in-budget calls recover in the same process. Oversized `-32602` errors retain code and ID while reducing optional details/message; an unrepresentable minimal response closes without oversized output.

### Changed
- The opt-in preview and its tests select MCP 2.3.0 and the fixed 17-scenario required-metadata/version-recovery contract within existing schema `2.0`. Canonical retained and freshly downloaded public consumers each passed all 17 scenarios plus unchanged installed-Python rollback. Candidate-bound review, explicit Root S4, same-byte publication and retained closeout completed. Historical A1/A2/optional-A3 meanings, other host pins and the Python default remain unchanged.

### Known limitations
- This closes the required-metadata/version slice, not broader A3 legacy/capability/roots or malformed-envelope/parse-error policy. Program B/C, Python retirement and a default switch remain unauthorized.
- Bundled .NET 8.0.32 remains affected by the reviewed Brotli/socket advisories; no required trigger was found on the inspected supported stdio route. `runtime8-security-servicing` remains open. Codex review was quota-unavailable; no all-provider CLEAN or runtime-security fix is claimed.

## [stateless-preview-v0.23.17-preview.1] - 2026-10-27

### Fixed
- The opt-in stateless preview accepts omitted optional `clientInfo` while retaining present-value validation and request-local required protocol/capability checks. The three read-only tools and Python default are unchanged.

### Changed
- The existing schema-2 producer binds the fixed 16-scenario A3 contract. Historical A1/A2 meanings remain immutable and cannot substitute for A3 evidence. Canonical retained and fresh public consumers passed all 16 scenarios, including the unchanged installed Python rollback; candidate-bound review, explicit S4, same-byte publication and retained closeout completed.

### Known limitations
- Required-metadata error policy, the SDK's supported-then-unsupported version guard and broader legacy-client policy remain open A3 work. This release does not complete A3 or authorize Program B/C or a default switch.
- The self-contained executable retains .NET 8.0.32. Reviewed Brotli/socket advisories are version-applicable but their required trigger paths are absent from the inspected stdio-only route; runtime servicing remains the named `runtime8-security-servicing` follow-on, not a claim that the runtime is fixed. Post-publication Sonar analysis remains unavailable because `SONAR_HOST_URL` fails the required HTTPS input policy; no scan pass is inferred.

## [0.23.17] - 2026-10-27

### Fixed
- Nullable launch environments no longer make Samsung netcoredbg discard neighboring string overrides (#362). Requested removals are applied to a private adapter child environment before creation, including Windows case variants; DAP launch receives only strings. An idle adapter uses the existing guarded drain/restart path, and failed drain retains its owner. With `pre_build=False`, removal requests refuse an active debuggee without changing its state or generation. Parent/session isolation and existing pre-build environment behavior are preserved.
- Bare adapter names and DLL runtime hosts are resolved from the original server environment before `PATH` removal, preserving the original target, cwd, caller arguments, and actual target PATH absence. A negative native `configurationDone` is reported for both launch and attach instead of false `RUNNING` success; live cleanup ownership is retained (#362).

### Compatibility
- The Python entry point remains the default. Locked dependencies, bridge-source packaging, and the public catalog remain unchanged: 135 tools, 8 prompts, and 4 resources. The existing pre-build stop/build sequence is unchanged.
- This PATCH is limited to #362. Upgrade and restart the MCP server; preparation does not hot-reload shared receivers or establish installed-consumer acceptance or publication. Other Unreleased rows and A2 identities/history remain separate.

## [0.23.16] - 2026-10-25

### Fixed
- Runtime-smoke v1 graceful cleanup delegates launched-versus-attached target disposal to the existing session owner instead of unconditionally issuing DAP `terminate` (#354).
- A registered UI backend is disconnected before a later stop-only plan drains the adapter, including when the earlier plan made the UI connection. Cleanup never constructs or reconnects a backend. A disconnect failure remains reported while adapter drain still runs; unused UI adds no cleanup action (#354).

### Compatibility
- The Python entry point remains the default; locked dependency versions and the public catalog remain unchanged: 135 tools, 8 prompts, and 4 resources. The normal short smoke is unchanged.
- This PATCH is limited to #354. Other Unreleased work, the separate F09 and NCD4 incidents, the opt-in modern .NET preview, and physical-input behavior are not claimed as fixed or released here. Preparation notes do not establish installed-consumer or publication proof.

## [0.23.15] - 2026-10-24

### Fixed
- FlaUI element searches preserve a live selected window, recover from its closure only when exactly one live same-process top-level window remains, and fail explicitly instead of choosing among multiple windows or reusing a closed reference. Explicit roots preserve selection and ambiguity/process guards. `ui_query` window metadata now comes from each resolved element's actual owning live top-level window; unprovable ownership returns empty metadata fields.
- Fresh FlaUI window discovery is bound to the original process instance opened during `connect`, not a later lookup of its numeric PID. An exited or mismatched instance refuses enumeration and default-root recovery; reconnect and bridge shutdown release the retained process handle.
- UI automation and UI evidence tools registered by one Python server share one lazy backend and selected-window state. `ui_switch_window`, `ui_find_element`, and `ui_query` no longer diverge into separate bridge connections; concurrent initial connection admission is serialized without changing per-tool access or foreground-restore guards.
- Live unrooted selection validates the retained original process and selected HWND/PID before desktop discovery, avoiding an unnecessary global UIA enumeration while preserving explicit-root and closed-window checks.
- The non-shipped capture contract host retains bounded native foreground-transition diagnostics without changing native calls, safety guards, capture assertions, or case selection.

### Compatibility
- The Python entry point remains the default; locked dependencies and the public catalog are unchanged. The stable wheel carries FlaUI bridge source, not the opt-in modern .NET preview executable; no preview cutover is included.
- This PATCH covers the controlled closed-selected-window read/search path. It does not establish the cause or resolution of the separate original F09 incident or qualify a previously running MCP bridge.

## [0.23.14] - 2026-10-19

### Fixed
- Completed failed pre-launch restore/build results are included in the first `start_debug` failure response's `data` and remain available through `get_build_diagnostics`, including the failed stage, actual executed argv and working directory, nonzero exit code, and captured stdout/stderr when no MSBuild diagnostics were parsed. Cancelled or timed-out attempts omit first-response `data`, including explicit cancellation followed by stream EOF. Validation failures do not attach an older build result, unrelated exceptions do not attach retained build diagnostics, and a failed pre-build does not launch the debugger. Successful-result serialization remains compact, and no environment dump is added.
- Ordinary subprocess cancellation and timeout settle cancelled output readers, drain remaining stdout/stderr pipes, and reap the exact launched build root within the existing cleanup budget before returning. Repeated cancellation does not abandon cleanup; a failed drain remains a build failure.
- Removed the obsolete pre-publication Sonar gate regression to match the accepted postrelease audit policy and mandatory runtime-smoke release command.
- Maintainer Sonar source supports paired published stable tag/commit identity without substituting a later `origin/main`. Scanner metadata, producer outputs, and child caches use a Git-owner-derived primary `.agent` run directory separate from immutable source; import hooks and SDK PATH registration stay disabled. Incompatible immutable sources refuse before scanning, and new per-run receipts preserve old receipts. This is a post-publication audit capability, not a claimed Sonar pass or a release gate.
- Maintainer preview-closeout source uses no-follow destination metadata instead of `Path.is_junction`, preserving ancestor, symlink, reparse-point, and escape refusals when that API is unavailable. Its retained-record resolver is a typed local function with unchanged behavior (#341, #342). These source-distribution changes add no Python tools or preview executable to the stable wheel; fresh archive membership requires package verification.

### Compatibility
- The Python entry point, default selector, locked dependency versions, and public catalog remain unchanged: 135 tools, 8 prompts, and 4 resources. Process-ownership safeguards and explicit external-path behavior are preserved.
- The .NET search/schema corrections (#343, #344) have separate corrected preview delivery pending; the stable wheel does not ship that preview executable. B3 native `step_over` remains additive modern-host source-only work, not a Python tool. Other historical Unreleased preview claims are not promoted into this PATCH.
- This PATCH does not change the screenshot backend, fix the separate NCD4 Novascript desktop-capture defect, or establish a working Windows Sandbox journey. This dated section describes release preparation, not publication or transfer of earlier installed-payload proof.

## [0.23.13] - 2026-10-10

### Fixed
- Numeric PID records, DAP process observations, and persisted metadata no longer authorize process termination. Cleanup uses process-local callbacks bound to the actual live owners of server-created debugger adapters and FlaUI bridges.
- Public cleanup and server shutdown join producer cleanup rather than reopening processes by PID. Failed or cancelled cleanup retains unfinished owners instead of reporting successful registry removal.
- Stopping or cleaning up an attached debug session detaches rather than terminating the attached target. Explicit `terminate_debug` remains a separate requested action; bridge cleanup does not acquire ownership of the connected UI app.
- After a successful attach acknowledgement and configuration completion, the current debug generation publishes the target process ID before entering the running state, so lazy UI connection no longer depends on an optional or delayed DAP process event. Failed attach acknowledgements do not publish the target ID.

### Changed
- Removed PID persistence and the startup orphan sweep. Existing PID files remain untouched and inert; they cannot restore cleanup authority.
- Windows cleanup retains process/Job ownership. POSIX cleanup uses a private guardian for its own live process group; daemonized or group-escaped descendants are outside that group guarantee. Owned-root counts are not whole-tree process counts.

### Compatibility
- The v0.23.12 explicit external-path hotfix remains unchanged, including existing file/target validity and independent evidence, restore, source-search, and plan-containment guards.
- The Python entry point, dependency versions, and tool catalog remain unchanged.

## [0.23.12] - 2026-10-09

### Fixed
- Explicit build-project and output paths, DLL/EXE debug targets, and source-file paths no longer require directory admission under the default project, a Git worktree, or a configured allowlist.
- Removed obsolete directory-allowlist configuration and troubleshooting guidance. This was MCP-wrapper policy, not a native Samsung `netcoredbg` operating-system sandbox.

### Compatibility
- File and .NET target validity checks, plus independent evidence, restore, and source-search guards, remain unchanged. Dependency versions remain locked.
- Relative debug-target, source-file, and runtime-smoke plan paths retain their existing process-CWD resolution; plan-file containment within the resolved project root remains enforced.

## [0.23.11] - 2026-08-30

### Fixed
- `ui_take_screenshot` reuses its live FlaUI connection after a foreground transition. A black PrintWindow capture is discarded for exactly one verified BitBlt alternate. Accepted evidence carries HWND, PID, physical geometry, DPI, stability, and foreground provenance. A final black capture persists no artifact and returns diagnostics.

### Compatibility
- No breaking changes to the published Python API or CLI.

## [0.23.10] - 2026-08-25

### Fixed
- `ui_take_screenshot` now uses the explicit validated crop and strict-capture values throughout its public execution path, so malformed input returns the documented validation error rather than relying on an internal assertion.
- Stealth foreground restoration now runs native foreground work off the MCP event loop and joins it before later bridge/capture foreground mutations, preventing a launch restore from racing UI evidence.

## [0.23.9] - 2026-08-23

### Fixed
- A strict screenshot whose valid PrintWindow raster is all black now makes exactly one explicitly typed BitBlt alternate attempt. The alternate is accepted only after foreground, PID, HWND, physical geometry, and DPI provenance checks; incomplete, black, malformed, or mismatched capture evidence fails closed without persistence.

## [0.23.8] - 2026-08-22

### Fixed
- `ui_take_screenshot` now labels raw-raster geometry and capture provenance
  with physical-pixel units and DPI context, and reports honest target
  comparability for an explicitly expected HWND and physical dimensions.

## [0.23.7] - 2026-08-20

### Fixed
- `search_source` now runs regex matching in a bounded dedicated Python
  subprocess. Source-file enumeration and waiting for that worker remain in
  the MCP server process; the other code-search tools remain in-process.

### Added
- The source-only .NET host gains the reviewed Native Scene Probe M0/M1
  capability: six additive primitives (`get_ui_probe_capabilities`,
  `capture_visual_evidence`, `read_capture_artifact`, `wait_for_ui_stable`,
  `capture_element_snapshot`, `capture_native_scene`) with hash-pinned Draft-7
  contracts, a 24-case parity corpus, atomic server-owned artifact storage
  with session-bound integrity-checked reads, honest guarded-UIA partial
  results, and an opt-in WPF in-process atomicity probe. The host remains
  source-only: it is not included in the wheel and is not a published
  entrypoint.
- The wheel's FlaUI bridge sources add `NativeSceneEvidenceCommands.cs`,
  exercised only by the source-only host.
- Earlier in this range the host also gained the stateless MCP 2026-07-28
  walking-skeleton route and native code-search tools.

### Compatibility
- The public catalog remains 135 tools, 8 prompts, and 4 resources. No
  breaking changes to the published Python API or CLI.

## [0.23.6] - 2026-08-18

### Added
- `ui_take_screenshot` retains its default navigation preview and adds an
  optional session-scoped lossless evidence mode with the original PNG,
  SHA-256, capture/DPI/geometry metadata, and an optional raw-derived crop.
  Inline preview is navigation-only and is not acceptance evidence.

### Compatibility
- The public catalog remains 135 tools, 8 prompts, and 4 resources. No DOM/WPF
  metrics, pixel diff, model calibration, or operator sign-off are added.

## [0.23.5] - 2026-08-17

### Fixed
- `ui_key_sequence` now fails closed unless the native FlaUI bridge verifies
  both foreground ownership and focus for the selector-scoped target before
  sending keys, preventing a false successful delivery claim.
## [0.23.4] - 2026-08-17

### Fixed
- The `ui_key_sequence` and `ui_invoke` tool descriptions now document the
  required WPF submenu flow: send scoped `ENTER` to the parent, rediscover the
  popup child, then invoke that exact child separately.


## [0.23.3] - 2026-08-13

### Fixed
- Near-black screenshots now fail closed as `PROBABLE_BLACK_FRAME`, returning
  luminance metrics, foreground-mutation provenance, and explicit recovery;
  annotated screenshots invalidate cached annotation data before that result.
- `ui_bring_to_front` now supports a pywinauto HWND foreground-restoration
  fallback and clears stealth mode only after successful activation.
- Startup stale-temp GC now rejects unrelated names before calling `is_dir` or
  `stat`, preventing filesystem probes outside its managed session prefix.

## [0.23.2] - 2026-07-17

### Added
- The published Python MCP server now advertises resource subscription support,
  accepts idempotent subscribe/unsubscribe requests for the four `debug://`
  resources, and sends ordered, coalesced update notifications when their
  backing state changes (Engram #393, PR #235).
- The source/developer .NET 8 compatibility host preview now covers native
  prompts, downstream roots, tools, resources and subscriptions, progress/log
  notifications, and allowlisted `x-mux` metadata through one bidirectional
  relay session. Python remains the execution authority, and the host remains
  excluded from the published wheel and console entrypoint (PRs #233–#235).

### Changed
- Project-root selection now preserves operator-pinned environment or
  `--project` scope, accepts only valid local client roots, rejects network/UNC
  authorities, and retains startup-CWD fallback when no usable client root is
  available (PR #235).

### Fixed
- Provider-to-client `roots/list` waits are bounded at two seconds, so a client
  that accepts but never answers the request can no longer hang read-only launch
  compatibility inspection or subsequent cleanup; startup-CWD fallback remains
  available after the deadline (Engram #380, PR #236).
- Managed FlaUI bridge discovery now retains the last successful managed build
  when a source rebuild cannot replace an in-use executable, instead of falling
  through to an uncontrolled and potentially protocol-incompatible PATH binary.

## [0.23.1] - 2026-07-15

### Added
- A source/developer preview .NET 8 compatibility host
  (`host/NetCoreDbg.Mcp.Host`) that creates its own upstream Python MCP
  client session, handles the downstream `initialize` handshake locally, and
  then proxies real `tools/list` and `tools/call` exchanges to that same
  upstream session. It builds from the git checkout only, ships in neither
  the published wheel nor as a published entrypoint, and does not yet relay
  client roots, progress/log notifications, resources, prompts, or other
  callbacks (Engram #384, PR #227).

### Changed
- Source-checkout MCP guidance now performs an explicit `uv sync --locked` and
  uses `uv run --no-sync --project ...` for supervised server launches, while
  keeping the installed `netcoredbg-mcp --project-from-cwd` command as the
  consumer default (Engram #387, PR #230).
- Formalized planned PATCH/MINOR release autonomy behind the primary
  installed-consumer UXDD release gate in `docs/RELEASE-PROTOCOL.md`, keeping
  unit, integration, critical, and review gates as mandatory supporting
  evidence; documentation and process only, no runtime behavior change
  (PR #228).
- Converted the Python-to-.NET migration notes in `TECHNICAL_DEBT.md` into an
  executable roadmap with explicit parity, ownership, rollback, and cutover
  gates; planning artifact only, no source changes (PR #229).

## [0.23.0] - 2026-07-14

### Added
- Selector-scoped pointer hover through the direct `ui_hover` tool and the
  runtime-smoke v2 `ui.hover` action. The Windows FlaUI route requires one
  uniquely resolved foreground target and returns exact-window, unchanged-focus,
  pointer, hit-test, timeout, and mutation-state evidence without activating the
  window or sending button input. `no_global_input` blocks before pointer
  movement, and unsupported pywinauto use returns bounded evidence.
- Read-only `inspect_debug_launch_compatibility(program)` diagnostics for the
  target runtime, active `dbgshim`, cached same-major candidate, and predicted
  launch-time replacement without building, launching, claiming ownership, or
  mutating the shared debugger directory (Engram #380, CR-113).
- Read-only `debuggee_activity(window_ms)` telemetry over adapter-owned
  continued/stopped/step, output, module, and trace deltas with same-epoch and
  cancellation safety. Executed-instruction counts are reported explicitly as
  unavailable rather than estimated or fabricated (Engram #356, CR-111).

### Fixed
- Runtime-smoke v2 now anchors the implicit `default` output checkpoint at
  `isolated_profile.launch`, resolves `diagnostic-latest.json` to the newest
  snapshot, retries target realization, and lets `key_sequence` recover from a
  pre-find miss through its focus path.
- FlaUI focus now foregrounds the target before element search and uses bounded
  realization retries instead of failing immediately on a slow UIA tree.

## [0.22.0] - 2026-07-03

### Added
- Adapter-native debuggee liveness telemetry on `get_debug_state` (Engram FR
  #356, Tier 1 of 3). New additive fields let an agent tell running vs
  stopped-at-breakpoint vs stopped-at-exception vs terminated through adapter
  calls only, without falling back to Win32 `Get-Process`/`Process.Responding`
  (which reports a live debuggee as "not responding" when it is under the
  debugger, running automated input replay, windowless, or in a nested modal
  loop):
  - `execState` — a single fused field derived from the debug state plus stop
    reason (`running`, `stopped-at-breakpoint`, `stopped-at-exception`,
    `stepping`, `stopped-at-pause`, `stopped-other`, `terminated`, and the
    lifecycle states passed through).
  - `lastResumeAt` / `lastStopAt` — monotonic transition timestamps stamped in
    the existing continued/stopped event handlers.
  - `threadCount`, `debuggeeAlive` (the adapter's own view, not `Get-Process`),
    and `debuggeePid` (from the tracked DAP process event).
  All fields are additive; no new DAP requests or netcoredbg capabilities are
  required. `execState: running` holds even when Win32 `Responding` is `False`,
  and a debuggee parked at a breakpoint reports `stopped-at-breakpoint` with the
  reason and location instead of looking hung.

## [0.21.0] - 2026-07-01

### Added
- Runtime-smoke v2 no-operator input monitoring now separates emulated runner
  input from real external keyboard/mouse input at the source. A dedicated
  low-level input event recorder captures each event's provenance, and runner
  injection paths are stamped with a shared `RunnerInputSignature`
  (`bridge/Commands/InputSignature.cs`) so runner-signed events classify
  `CLEAN_PROVEN` while foreign-injected and physical events classify
  `DIRTY_UNPROVEN`.

### Changed
- `run_confidence` replaces the previous `windows_last_input_info` window
  heuristic and the `RUNNER_GLOBAL_INPUT_AMBIGUOUS` verdict with 3-way
  event-stream attribution (runner-injected / foreign-injected / physical). An
  empty-but-present event stream is proven `CLEAN`; a malformed or absent stream
  fails closed as `DIRTY_UNPROVEN` / unproven.
- Documented runner-controlled global-input ambiguity for no-operator
  runtime-smoke plans that intentionally allow covered `ui.drag` input.

### Fixed
- Function breakpoint clearing now rolls back on a failed
  `_sync_function_breakpoints` response instead of silently reporting success,
  restoring the intended clear/add error propagation (#220, #80).

## [0.20.5] - 2026-06-22

### Changed
- Republished README, Russian README, production playbook, runtime-smoke
  example, and release notes for the shipped `v0.20.4` no-operator
  input-monitor documentation surface.

## [0.20.4] - 2026-06-22

### Added
- Runtime-smoke v2 now ships a default `runtime.input_monitor.check` adapter on
  Windows, backed by current desktop-session `GetLastInputInfo` evidence for
  `run_confidence.no_operator` runs.

### Changed
- Missing input-monitor adapter evidence no longer blocks ordinary
  `runtime_smoke_run_plan` no-operator plans on supported Windows desktop
  sessions; clean windows report `CLEAN_PROVEN`, while detected input or
  unsupported environments still fail closed as dirty or unproven.

## [0.20.3] - 2026-06-22

### Changed
- Recorded the post-`v0.20.2` downstream-wait boundary so provider-code work is
  not reopened without fresh downstream provider `FAIL` evidence.
- Updated README release copy and release notes to distinguish shipped provider
  readiness from external NovaScript acceptance and broader full-isolation
  roadmap scope.

## [0.20.2] - 2026-06-22

### Added
- Runtime-smoke v2 plans can request `run_confidence.no_operator` evidence for
  no-operator runs, backed by the testable `runtime.input_monitor.check`
  adapter contract.

### Changed
- No-operator runtime-smoke runs now distinguish clean product verdicts from
  dirty or unproven operator-contaminated windows with bounded
  `run_confidence` evidence.

### Fixed
- Dirty or unproven no-operator scenario evidence now returns terminal
  `BLOCKED` with restart guidance instead of being recorded as product `FAIL`.
- Unknown non-`PASS` confidence statuses fail closed as `BLOCKED` instead of
  falling through to `PASS`.

## [0.20.1] - 2026-06-22

### Added
- Runtime-smoke v2 plans can declare `input_policy.no_global_input` to request
  operator-isolated action execution.
- Runtime-smoke v2 action and result evidence now records input policy, action
  input classification, physical fallback attempt state, and operator-isolated
  status.

### Changed
- Runtime-smoke v2 dispatch now classifies action routes as `BACKGROUND_SAFE`,
  `APP_DISPATCH_SAFE`, `REQUIRES_GLOBAL_INPUT`, or `UNSUPPORTED_BY_PROVIDER`.
- Built-in `ui.click` remains available under `no_global_input` through the
  existing app-dispatch/UIA invoke route instead of being treated as physical
  pointer input.

### Fixed
- Physical/global-input runtime-smoke actions now return `BLOCKED` before
  focus, keyboard, mouse, drag, cursor, or physical fallback adapter calls when
  `input_policy.no_global_input` is active.
- Malformed action-level `input_policy` payloads fail validation before action
  dispatch instead of reaching adapters.

## [0.20.0] - 2026-06-22

### Added
- Named `oracle_pack` and `app_diagnostics` runs now expose bounded
  `pack_manifest` descriptors through `runtime_smoke_run_plan`,
  `runtime_smoke_run_probe`, `runtime_smoke_evidence_bundle`, and
  `runtime_smoke_get_event_delta`.
- Runtime-smoke evidence directories can materialize `pack-manifest.json` for
  named packs when final evidence is available, with per-source classifications
  and cleanup, freshness, redaction, and limits rollups.
- Provider docs now track the NovaScript action-oracle app-diagnostics replay
  as downstream `PASS`, including the adapted `ui.grid.select` action and
  bounded broad-issue keep-open decisions.

### Changed
- Release and reproduction docs now preserve explicit no-repeat boundaries for
  CR-100 through CR-104 so broad `#268..#272` work is not re-opened from stale
  roadmap text.
- Agent workflow docs now include worktree trace and reproduction-first
  debugging protocols used by release/readiness sessions.

### Fixed
- Pack manifest refs now reject unsafe absolute or Windows drive-qualified
  source refs portably and keep app diagnostics artifact refs relative or
  omitted when no safe artifact is available.
- Final evidence bundles and event deltas refresh pack manifest status from the
  retained final result so a before-phase `PASS` cannot mask a later
  `FAIL` or `BLOCKED`.
- Multi-pack selection now preserves the selected failing or blocking pack id
  instead of assigning another pack's status to the first pack.
- Source distributions now exclude local agent scratch directories, virtual
  environments, build outputs, and fixture `bin` / `obj` residue so release
  artifacts cannot ship workstation-only evidence or dependencies.

## [0.19.0] - 2026-06-21

### Added
- Runtime-smoke v2 now records WPF DataGrid positive row-target drag/drop flows
  with offscreen target realization, viewport preflight evidence, before/after
  `ui.grid.viewport` proof, and bounded negative no-op backend limitations.
- Runtime-smoke app-diagnostics event deltas, live diagnostic history, and
  intra-case progress reporting expose richer evidence for customer-mode UI
  replay.
- NovaScript action-oracle templates can generate bounded `app_diagnostics`
  probes for action success oracles without forcing every oracle through
  `file.json`.
- UI grid helpers now cover visible-row viewport evidence, assert-range,
  ensure-visible, right-click row, and double-click row proof paths.

### Changed
- Runtime-smoke wait, run-probe, event-delta, and cleanup flows now preserve
  source-aware cursors and return explicit next-action guidance for empty,
  stale, or mixed diagnostic states.
- Production testing guidance and runtime-smoke examples now document the WPF
  DataGrid drag/drop customer-mode release gate.
- Reproduction/backlog documentation now keeps broad issues `#268` through
  `#272` open while recording the bounded slices and Engram follow-up evidence
  that were completed in this release window.

### Fixed
- Offscreen drag/drop replay now fails closed when source or target evidence is
  hidden, stale, or too close to the visible edge instead of reporting a false
  `PASS`; negative no-op drag still reports actionable bounded `BLOCKED` when
  the backend lacks no-op evidence.
- App-diagnostics and event-delta flows no longer consume stale or cleared
  output as successful evidence.
- Runtime-smoke agent-mode and validation flows keep cleanup and source cursor
  routing explicit so contaminated sessions do not silently retarget shared
  state.

## [0.18.8] - 2026-06-19

### Added
- `app_diagnostics.poll` now accepts an optional `since` cursor
  `{mtime_ns, name}` for directory polling, ignores stale/equal diagnostic
  snapshots, and returns the matched file cursor for the next incremental poll.

## [0.18.7] - 2026-06-19

### Added
- Runtime-smoke v2 now supports verified right-click and double-click actions
  through `ui.right_click_verified` and `ui.double_click_verified`.
- Runtime-smoke operation adapters now expose `ui.right_click` and
  `ui.double_click` through the same verified-click target proof and
  postcondition behavior as `ui.click_verified`.

### Fixed
- Pywinauto fallback click-center resolution now accepts `rectangle` element
  geometry payloads as an alias for `rect`, preserving coordinate-click
  behavior on fallback backends.

## [0.18.6] - 2026-06-19

### Added
- DataGrid row select and click actions now support explicit
  `ensure_visible=True` composition across the public `ui_grid` helper, legacy
  runtime-smoke route, and runtime-smoke v2 action runner.

### Fixed
- Runtime-smoke v2 row actions now normalize unsupported or invalid
  ensure-visible preflight results to terminal failure statuses, preventing
  skipped row actions from silently reporting `PASS`.

## [0.18.5] - 2026-06-19

### Added
- Public `ui_grid(action="viewport")` now exposes bounded visible-row DataGrid
  viewport identity snapshots through the existing runtime-smoke
  `ui.grid.viewport` adapter.

### Fixed
- Direct viewport helper calls now reject comparison-only expectations such as
  `viewport_moved` or `direction`, preventing a single-snapshot helper call from
  silently reporting `PASS` for checks that require runtime-smoke v2 before/after
  probe state.

## [0.18.4] - 2026-06-19

### Added
- `app_diagnostics.poll` now consumes an explicit evidence directory with a
  file-name glob pattern such as `diagnostic-*.json`, preserving matched path,
  observation, poll count, and timeout metadata.
- `app_diagnostics.wait_json` now supports a bounded
  `{jsonpath, expected}` condition contract and keeps polling until the
  app-written diagnostic JSON reaches the requested oracle state.

### Fixed
- Directory poll candidates are revalidated through the session path policy
  before read, preventing out-of-scope or symlinked matches from being consumed.
- `wait_json.condition` compares JSON values type-safely, so booleans no
  longer match numeric `0` / `1` expectations through Python equality.

## [0.18.3] - 2026-06-19

### Fixed
- Runtime-smoke v2 runner-exception finalization now records raised case
  cleanup adapter exceptions as cleanup failure evidence and continues to
  plan-level cleanup.
- Plan-level cleanup declared in v2 failure plans, including `debug.stop` and
  `process.registry.assert_empty`, remains attempted after case cleanup
  failures so failure evidence cannot silently skip process hygiene.
- Cleanup adapter exception evidence now includes traceback diagnostics
  alongside exception type and message.

## [0.18.2] - 2026-06-19

### Added
- Runtime-smoke `plan_path` inputs now accept YAML `.yaml` / `.yml` files for
  the existing validate and run-plan facades while preserving JSON behavior.
- Added read-only `runtime_smoke_validate_probe` for single-probe v2 authoring
  and validation without durable run creation, target launch, session ownership,
  or evidence-directory side effects.
- App diagnostics freshness contracts now include top-level `loaded_sources`
  and schema validation for source expectations.

### Fixed
- Durable v2 runtime-smoke runner exceptions now return v2-shaped exception
  evidence, run declared cleanup, preserve cleanup contamination guidance, and
  expose exception type/message instead of falling back to opaque legacy
  teardown.
- App-written diagnostic `PASS` results are checked against live debug freshness
  expectations for process, module, source, workspace, and artifact evidence.
- `wait_json` / `poll` app-diagnostic payload merging preserves caller-declared
  nested freshness expectations when an artifact reports only a partial `app`
  object.

## [0.18.1] - 2026-06-19

### Fixed
- Runtime-smoke `plan_path` validation no longer auto-claims mux ownership
  when the caller only wants a read-only validation result.
- Read-only runtime-smoke plan validation keeps `session.project_path`
  unchanged, so observer-style checks cannot silently retarget the shared
  debug session.
- Project path validation now scopes worktree lookup caching by the supplied
  project root, preventing cross-project stale-cache decisions during release
  and multi-worktree validation.

## [0.18.0] - 2026-06-19

### Added
- Semantic UI automation helpers for monitor events, text and grid evidence,
  focus assertions, read-only property checks, annotated screenshots, verified
  click evidence, DataGrid ensure-visible actions, selected-row evidence, and
  FlaUI focused-element queries.
- Runtime-smoke facades for v2 plan validation, one-call plan execution,
  diagnostic probes, event cursors, wait results, debug preflight, tracepoint
  policy guardrails, diagnostic orchestration, app diagnostics, agent-mode
  defaults, trace cursor deltas, and plan-file inputs.
- Reproduction and lifecycle ledgers for the issue-backlog hardening roadmap,
  including portable NovaScript replay packets and release-readiness evidence.

### Fixed
- Runtime-smoke cleanup, selector safety, text replacement, textbox state
  oracles, single-flight cleanup, and plan-file validation now fail closed with
  bounded evidence instead of leaking stale or ambiguous state.
- FlaUI bridge and UI helpers now handle stale bridge sessions, pointer routing,
  selection compatibility, screenshot orientation, transient focus exceptions,
  and target-process focus boundaries.
- Tracepoint cursor and policy handling now preserves cursor boundaries,
  disambiguates same-timestamp events, reports stale dropped counts, and avoids
  unsafe tracepoint reuse.

### Changed
- Release preparation now has a project-specific release protocol covering
  PyPI/TestPyPI, GitHub Release, version parity, release notes, critical-suite,
  production playbook, local deploy smoke, and post-tag publication evidence.

## [0.17.2] - 2026-05-17

### Fixed
- Runtime-smoke v2 `ui.drag` now resolves WPF DataGrid viewport endpoints via
  `grid_snapshot` only after selector miss/bounds miss, while preserving
  blocked ambiguous/backend selector failures.
- Runtime-smoke v2 cleanup now stops debug sessions before process-registry
  assertions and preserves cleanup evidence across elapsed-time budget
  exhaustion.
- Runtime-smoke v2 budget validation now rejects malformed action and elapsed
  budgets instead of coercing invalid values or raising uncaught parser errors.

## [0.17.1] - 2026-05-15

### Fixed
- `setup --enc` now installs the portable `3.1.3-1062-enc.2` netcoredbg
  release, so managed installs load `ncdbhook.dll` from
  `~/.netcoredbg-mcp/netcoredbg` without requiring `NETCOREDBG_PATH`.

## [0.17.0] - 2026-05-15

### Added
- Live Edit-and-Continue apply path that enables Hot Reload, resolves the loaded
  target module, builds Roslyn deltas from the active module baseline, and
  applies IL/metadata/PDB deltas without restarting the debuggee.
- Release regression coverage for loaded-module baselines, multi-target module
  TFM reference resolution, netstandard reference-pack selection, and line
  update compatibility validation.

### Fixed
- `apply_code_change` now rejects line-changing edits until real `lineUpdates`
  payloads are emitted, while preserving same-line blank replacements.
- Framework reference resolution now derives the TFM from the loaded module path
  before falling back to the project file and probes POSIX dotnet install roots.

## [0.16.0] - 2026-05-15

### Added
- Runtime smoke v2 drag/drop scenarios for visible-row reorder, edge-scroll,
  multi-row selected payload preservation, and negative no-op classification.
- Backend route evidence for bridge `Drag`, including path points and final
  pointer coordinates for customer-mode smoke diagnostics.

### Fixed
- Visible-row drag smoke now uses threshold-aware bridge dragging for
  two-point row reorders while preserving route evidence.
- Coordinate drag primitives now settle after moving to the source point before
  pressing the left button, avoiding WPF input races where fresh fixtures stayed
  at `Ready` and never entered `DoDragDrop`.

## [0.15.1] - 2026-05-14

### Added
- Runtime smoke v2 state-only transitions for setup, observation, and cleanup
  plans that do not need a selector-driven UI action.
- A state-only file JSON matrix example covering stable write/read/delete
  routes with fresh run-id oracles.

### Fixed
- `ui_get_window_tree` now returns a bounded structured `BLOCKED` result when
  UI tree enumeration exceeds the discovery timeout.
- Runtime smoke v2 now rejects invalid setup/action shapes and non-integer
  `wait.idle_ms` durations before executing the affected transition.

## [0.15.0] - 2026-05-13

### Added
- Stealth-mode GUI debugging for background-safe launch, click, send-keys,
  screenshot, and explicit bring-to-front workflows.
- Edit-and-Continue support with a Roslyn delta compiler wrapper, DAP
  `applyDeltas` integration, `apply_code_change`, and `setup --enc` packaging.
- Project-scoped code search tools for symbol lookup, references, source
  context, and regex search with `.gitignore` support.

### Fixed
- Code search now rejects external symlink targets and prevents direct source
  context reads from bypassing source-extension and ignore-rule eligibility.

## [0.14.0] - 2026-05-10

### Added
- Runtime smoke v2 state-oracle plans via `netcoredbg.runtime_smoke.v2`,
  including baseline setup, case transitions, before/after probes, diffs,
  cleanup aggregation, compact result envelopes, and schema dispatch through
  the existing `run_runtime_smoke` tool.
- V2 probes, actions, and templates for UI property/text/grid checks, debug
  evaluation, tracepoints, output assertions, JSONPath file assertions, process
  metrics, key-sequence actions, and matrix-generated A/B cases.
- Release-gate coverage for the v2 state oracle, including critical tests,
  WPF/Avalonia fixture scenarios, manual smoke inventory entries, and runnable
  JSON examples under `docs/examples/`.

### Changed
- Runtime smoke adapters now preserve actionable `BLOCKED` evidence for
  selector misses, bridge availability failures, process-registry failures, and
  unavailable metric fields instead of reporting false PASS results.
- Full-project static analysis and type checking are now ratcheted clean for
  the release branch.

### Fixed
- UI adapter bridge exceptions from `ui.get_property`, `ui.find_element`, and
  `ui.set_focus` are converted into structured runtime-smoke `BLOCKED` results
  instead of crashing the smoke runner.

## [0.13.1] - 2026-05-07

### Fixed
- Hardened the WPF one-call runtime smoke workflow: UI automation connects
  eagerly after launch, primary-window selection uses a stable deterministic
  tie-breaker, DataGrid cell evidence merges structured `GridPattern` cells with
  descendant fallback text without scanning expensive fallback trees when row
  coverage is already complete, short grid retry timeouts no longer sleep longer
  than requested, and the FlaUI bridge client restarts after timed-out or
  mismatched JSON-RPC responses so stale bridge output cannot poison the next UI
  operation.
- Windows runtime-smoke cleanup and tests now fail fast on WinAPI attribute
  failures instead of silently ignoring `SetFileAttributesW` errors.

### Changed
- Release documentation now treats the WPF one-call workflow and Avalonia UI
  fixture compatibility as explicit customer-mode playbook gates before release.

## [0.13.0] - 2026-05-07

### Added
- Runtime smoke orchestration tools for release and manual verification:
  `debug_hygiene_preflight`, instrumentation groups, output checkpoints,
  freshness verification, and `run_runtime_smoke` provide a bounded scenario
  runner with cleanup and compact evidence.
- WPF and Avalonia smoke fixtures under `tests/fixtures/` so GUI evidence is
  covered beyond the baseline WinForms fixture. The manual smoke scenario list
  now includes WPF Shift/DataGrid evidence and Avalonia UI fixture compatibility
  when those fixture binaries are built.

### Changed
- Manual smoke guidance now treats `SmokeTestApp`, `WpfSmokeApp`, and
  `AvaloniaSmokeApp` as the expected fixture set for full GUI coverage.
- Publish workflow artifact downloads use `skip-decompress: true` with an
  explicit single-archive unzip step, avoiding the deprecated `Buffer()`
  dependency path inside the download action while keeping PyPI uploads strict.
- TestPyPI release rehearsal uses `skip-existing: true` so repeated rehearsals
  can verify trusted publishing without hiding real PyPI duplicate upload
  errors.

## [0.12.0] - 2026-05-06

### Added
- Launch environment profiles for v0.12.0: `start_debug` can load a
  project-local `.netcoredbg-mcp.launch.json`, merge inherited process
  variables, preserve explicit `null` environment values for DAP, and return
  only redacted launch-environment metadata.
- CR-002 DAP coverage expansion for v0.12.0: event coverage now includes the
  7 previously unhandled DAP events, 11 typed event body dataclasses, WARN
  logging for unhandled future events, `DebuggerBackend` capability scaffolding,
  progress tracking via `get_progress`, memory inspection via `read_memory` and
  `write_memory`, inspection surfaces for `get_loaded_sources`, `disassemble`,
  and `get_locations`, advertised `supportsProgressReporting` and
  `supportsMemoryReferences`, and a `dap-escape-hatch` prompt documenting 12
  unwrapped DAP commands reachable through lower-level `send_request` usage.

### Fixed
- Tracepoints in C# `async` methods (compiler-generated `MoveNext()` state
  machine frames) silently behaved as stopping breakpoints. Root cause: DAP
  adjusts the breakpoint line to the first executable IL line after the
  `await`; the tracepoint kept the original user-requested line and stopped
  matching. Now both lines are tracked (`line` + `dap_line`) and matching
  works for either. `add_tracepoint` and `list_breakpoints` responses now
  expose `dap_line` when the DAP adapter adjusted the line. Fixes engram
  cross-project issue #96 (blocker for sampleapp Phase 2).
- `remove_breakpoint(line=requested)` previously returned `{removed: false}`
  after DAP adjusted the breakpoint line. `Breakpoint.line` now keeps the
  user-requested identity and removal works as expected. When called with
  the DAP-adjusted line, the response includes a `hint` explaining the
  adjustment.
- DAP launch requests now inherit the MCP server process environment by
  default, preserving Windows GUI variables such as `WINDIR`, `SystemRoot`,
  `PATH`, `TEMP`, and `TMP` while keeping explicit caller env values as the
  override layer. Launch env debug logs report only the variable count and do
  not expose variable names or values.

## [0.6.1] - 2026-04-07

### Changed
- **Comprehensive prompt/docs audit** — 20 findings fixed from redoc audit
  - Prompts: `get_exception_context` quick path (saves 3 tool calls per exception)
  - Prompts: `get_stop_context` quick path (saves 2 tool calls per stop)
  - Prompts: multi-threaded debugging section, `quick_evaluate`, `configure_exceptions`
  - Prompts: WinForms AccessibleName vs AutomationId guidance
  - Prompts: all `investigate` playbooks updated with `get_exception_context`
  - Tool docstrings: STOPPED warnings on 4 UI tools, pause_execution state hint
  - README: v0.6.0 What's New, 546 tests, 12 new env vars, phantom var removed
  - README.ru.md: synced with EN changes

### Fixed
- Tracepoint auto-resume — excluded tracepoint-owned breakpoints from user bp check
- XPath WinForms — use AccessibleName for UIA Name matching
- DataGrid smoke test added (multi_select, extract_text)
- 100/100 smoke tests (was 85/87)

## [0.6.0] - 2026-04-07

### Added
- **MCP Progress Notifications** — all long-running tools now report real-time progress
  - Build output streaming: each `dotnet build` line → `ctx.info()` (stdout) / `ctx.warning()` (stderr)
  - Phase-level progress for `start_debug`: 9 phases from 0% to 100%
  - Execution tool heartbeat: `continue_execution`, `step_*` report "Still waiting... (5s, 10s...)"
  - `restart_debug` progress: rebuild/no-rebuild phases
  - 500-line build output cap with summary
  - Circuit breaker: suppress notifications on client disconnect
  - Distinct messages for stopped/terminated/timed-out states

### Fixed
- Git worktree path validation (#31) + `NETCOREDBG_ALLOWED_PATHS` env var
- mcp-mux isolation: `session-aware` → `isolated` (cross-project scope fix)
- Tracepoint filename-only fallback matching + `os.path.normcase`
- Tracepoint timeout guards (5s check, 3s hit count)
- All hardcoded limits now configurable via 10 env vars

## [0.5.6] - 2026-04-07

### Fixed
- **Tracepoint path matching** — filename-only fallback when full path doesn't match PDB
- **Case-aware filesystems** — `os.path.normcase` instead of `.lower()` for cross-platform correctness
- **Screenshot default** — 1568px (Claude vision maximum), configurable via `NETCOREDBG_SCREENSHOT_MAX_WIDTH`
- **10 env vars** for all hardcoded limits (tracepoints, snapshots, output, session timeout)

## [0.5.5] - 2026-04-07

### Fixed
- **mcp-mux isolation** — changed `x-mux` capability from `session-aware` to `isolated` so each CC session gets its own daemon with correct cwd (fixes cross-project path rejection)
- `validate_path` in SessionManager now supports worktrees + `NETCOREDBG_ALLOWED_PATHS` (mirrors BuildPolicy logic)

## [0.5.4] - 2026-04-07

### Fixed
- **Git worktree support** — `validate_project_path` and `validate_output_path` now accept paths in git worktrees (#31)
- Auto-detect worktrees via `git worktree list --porcelain` (cached, 5s timeout)
- `NETCOREDBG_ALLOWED_PATHS` env var for additional allowed path prefixes
- Filter prunable worktrees and verify directory exists before allowing
- Tracepoint timeout guards (5s on `_check_tracepoint`, 3s on `_update_hit_count`)
- Debug logging for tracepoint path matching diagnostics

## [0.5.3] - 2026-04-05

### Added
- **stepInTargets** — choose which function to step into on multi-call lines
- **Variable paging** — `filter`, `start`, `count` params on `get_variables` for large collections
- **Output variablesReference** — structured data refs stored with output entries
- **Codebase search guidance** in debug prompts — agents now directed to use SocratiCode/Serena/LSP before setting breakpoints
- **Edit-Rebuild-Retest workflow** — explicit cycle for fix-and-verify debugging
- **Breakpoint timeout guidance** — `timed_out=True` recovery steps
- **Decision tree** — "Which Prompt to Use" table for 7 debugging prompts
- 19 new symptom mappings (JsonException, HttpRequestException, SqlException, etc.)
- State preconditions on 21 tool docstrings (STOPPED/RUNNING required)
- Sequencing hints in tool docstrings (call_stack → scopes → variables chain)
- MCP Resources section in debug guide (debug://state, debug://breakpoints, etc.)

### Changed
- `_on_continued` handler now respects `allThreadsContinued` field and clears thread state
- State machine diagram now shows all TERMINATED transitions
- Frozen-UI warning added to `ui_click`, `ui_invoke`, `ui_send_keys`

## [0.5.1] - 2026-04-04

### Added
- **ElementResolver** — ranked element search with scoring (depth penalty, ComboBox child penalty, dialog button bonus, enabled/visible)
- **ExtractText** — 5-strategy text extraction: ValuePattern → TextPattern → Name → LegacyIAccessible → TextDescendants
- **Client-side tracepoints** — pause → evaluate → resume with asyncio.Lock, 500ms timeout, 10 hits/sec rate limiting
- **State snapshots + diff** — FIFO eviction (max 20), diff shows added/removed/changed variables
- **Collection analyzer** — count, nulls, duplicates, numeric stats via DAP variables
- **Object summarizer** — recursive get_variables with depth tracking + circular ref detection via ancestors
- 9 new MCP tools: `add_tracepoint`, `remove_tracepoint`, `get_trace_log`, `clear_trace_log`, `create_snapshot`, `diff_snapshots`, `list_snapshots`, `analyze_collection`, `summarize_object`

### Fixed
- stackTrace retry on PROCESS_NOT_SYNCHRONIZED (0x80131302) — 3 retries with 100ms delay
- Tracepoint events no longer leak as STOPPED events to clients
- Path traversal validation in `add_tracepoint`
- Cross-platform path normalization via `os.path.normcase`

## [0.5.0] - 2026-04-04

### Added
- **ui_invoke** — InvokePattern with Click fallback for buttons
- **ui_toggle** — TogglePattern for CheckBox/ToggleButton with state cycle
- **ui_file_dialog** — multi-strategy Windows Open/Save dialog automation (4 fallback strategies)
- **root_id** parameter on 11 tools — scope element search to subtree via AutomationId
- **xpath** parameter on 11 tools — XPath element search (FlaUI backend only)
- `find_by_xpath` with matchCount warning on multiple matches
- `FindElementCascade` — priority cascade: automationId > xpath > name+controlType
- `ResolveSearchRoot` — self-match check before descendant search
- `_escape_sendkeys_path` — SendKeys special character escaping for file paths

### Fixed
- `[STAThread]` moved from CountToTen to Main in WinForms smoke app
- XPath delegation from FindElement when xpath is the only criterion
- `ui_get_selected_item` now uses root_id for scoped search
- `_find_ui_element` propagates root_id via `_find_element_scoped` on pywinauto

## [0.4.0] - 2026-04-04

### Added
- **DAP Coverage Expansion** — 19 new capabilities
- Client-side breakpoint hit counting (location-based)
- Breakpoint changed event handling
- `get_modules` tool (event-based)
- `get_exception_context` — combined exception info + call stack + variable dump
- `get_build_diagnostics` — compiler errors/warnings from build output
- `get_stop_context` — one-shot stopped state summary
- `configure_exceptions` — configure exception breakpoint filtering
- `get_exception_info` — detailed exception data when stopped on exception
- Quick evaluate with atomic pause/eval/resume pattern

### Changed
- Stepping tools return stopped context automatically after step completes

## [0.3.1] - 2026-04-03

### Fixed
- `send_keys` Alt key combination handling
- 4 new UI tools added to server registration

## [0.3.0] - 2026-04-03

### Added
- **UIBackend abstraction** — FlaUI primary, pywinauto fallback
- **FlaUI C# subprocess bridge** — JSON-RPC over stdin/stdout for UIA3 automation
- Backend auto-detection based on FlaUIBridge.exe availability
- `ui_click_annotated` — click by annotation index from SoM screenshot
- `ui_double_click`, `ui_right_click`, `ui_drag`, `ui_scroll`
- `ui_select_items` — multi-select via Ctrl+click
- `ui_wait_for` — wait for element state changes
- `ui_get_focused_element` — current keyboard focus
- `ui_send_keys_focused` — send keys to focused element

### Changed
- All UI tools use backend abstraction layer instead of direct pywinauto calls

## [0.2.0] - 2026-02-15

### Added
- **MCP ImageContent screenshots** + session temp manager
- **Annotated screenshots** — Set-of-Marks (SoM) element annotation with indices
- **Parameterized debug prompts** — targeted investigation plans
- **mcp-mux session-aware** multiplexing support
- **Process Reaper** — track and cleanup debug processes on session end
- Desktop UI debugging workflow

### Changed
- Server split into tool modules for better organization
- Screenshot transport via WebP for smaller payloads

### Fixed
- UI automation reliability — element cache + coordinate click fallback + downsampling
- Context import for tool registration
- Annotated screenshot size optimization

## [0.1.1] - 2026-01-12

### Added
- **UI Automation tools** for WPF/WinForms testing via pywinauto
  - `ui_get_window_tree`, `ui_find_element`, `ui_click_element`, `ui_send_keys`, `ui_get_element_info`, `ui_invoke_pattern`
- **MCP Spec Compliance** — resources, progress notifications, structured prompts, output search
- Agent hints in tool docstrings
- Git & Release workflow documentation

### Changed
- `pre_build=True` is now the default for `start_debug`

### Fixed
- Test mocking for `_find_netcoredbg` method

## [0.1.0] - 2026-01-10

### Added
- Initial release
- MCP server for .NET debugging via netcoredbg
- DAP protocol implementation
- Build management with automatic cleanup
- Breakpoint management
- Variable inspection
- Step debugging (into, over, out)
- Exception handling
