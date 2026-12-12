using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using FlaUI.Core;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using FlaUI.Core.Exceptions;
using FlaUI.Core.Patterns;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

/// <summary>
/// One already-authorized pattern action on one element of the bound process. The shape is
/// the invoke command's: <see cref="Prepare"/> may read the target and the element but never
/// dispatches, <see cref="Execute"/> runs at most once, and the element is re-resolved and
/// re-verified against the runtime identity captured by prepare immediately before the
/// provider call.
///
/// Pattern writes do not send input. A Grid gesture needs its own row permit. Once a write has been attempted, an
/// unconfirmed outcome is reported as unknown and is never retried.
///
/// Selection follows the released bridge: <c>ui_toggle</c> runs the released priority
/// cascade over its published criteria (exact AutomationId, then XPath, then name and
/// control type together, optionally scoped by <c>root_id</c>), and the two
/// ExpandCollapse actions resolve their published <c>automation_id</c> alone. Every
/// candidate is read only after its owning process and window are verified against the
/// bound target, so no selector can reach another process's UI.
/// </summary>
internal sealed partial class NativeUiActionCommand : IDisposable
{
    private const int MaximumNodes = 4_096;
    private readonly Process _process;
    private readonly string _processIdentity;
    private readonly IntPtr _hwnd;
    private readonly UiActionKind _kind;
    private readonly UiActionRequest _request;
    private readonly UIA3Automation _automation;
    private readonly int[] _rootRuntimeId;
    private readonly int[] _elementRuntimeId;
    private readonly DialogTarget? _fileDialog;
    private readonly GridMutation? _gridMutation;
    private readonly ListMutation? _listMutation;
    private int _commitStarted;

    private NativeUiActionCommand(
        Process process, string processIdentity, IntPtr hwnd, UiActionKind kind, UiActionRequest request,
        UIA3Automation automation, int[] rootRuntimeId, int[] elementRuntimeId,
        GridMutation? gridMutation = null, DialogTarget? fileDialog = null, ListMutation? listMutation = null)
    {
        _process = process;
        _processIdentity = processIdentity;
        _hwnd = hwnd;
        _kind = kind;
        _request = request;
        _automation = automation;
        _rootRuntimeId = rootRuntimeId;
        _elementRuntimeId = elementRuntimeId;
        _gridMutation = gridMutation;
        _listMutation = listMutation;
        _fileDialog = fileDialog;
    }

    internal static JsonObject Prepare(
        JsonObject request, int boundProcessId, UIA3Automation automation, out NativeUiActionCommand? command)
    {
        command = null;
        if (request.Count != 7 || request["expectedTarget"] is not JsonObject expected ||
            request.Any(property => property.Key is not ("operation" or "action" or "processId" or
                "processIdentity" or "hwnd" or "selector" or "expectedTarget")) ||
            ReadString(request, "operation") != NativeUiActionContract.OperationPrepare ||
            !NativeUiActionContract.TryParseKind(ReadString(request, "action"), out var kind) ||
            kind == UiActionKind.Invoke || !IsExpectation(expected, kind) ||
            request["processId"] is not JsonValue pidValue || !pidValue.TryGetValue<int>(out var pid) || pid != boundProcessId ||
            ReadString(request, "processIdentity") is not { Length: > 0 } identity ||
            request["hwnd"] is not JsonValue hwndValue || !hwndValue.TryGetValue<long>(out var hwnd) || hwnd == 0 ||
            request["selector"] is not JsonObject selector ||
            !NativeUiActionContract.TryReadSelector(kind, selector, out var action))
        {
            return Refused(NativeUiActionContract.RefusedInvalidArguments);
        }

        Process? process = null;
        try
        {
            process = Process.GetProcessById(pid);
            // Keep the actual process handle open, not merely its reusable numeric PID.
            _ = process.SafeHandle;
            var handle = new IntPtr(hwnd);
            if (!NativeUiInvokeCommand.IsProcessWindowCurrent(process, identity, handle))
                return Refused(NativeUiActionContract.RefusedTargetChanged);

            var windows = ElementCommands.GetProcessTopLevelWindows(automation, pid);
            var main = windows.FirstOrDefault(window => ElementCommands.SafeHandle(window) == handle);
            if (main is null || !NativeUiInvokeCommand.IsRootBound(main, pid, handle))
                return Refused(NativeUiActionContract.RefusedTargetChanged);

            if (ReadString(expected, "processIdentity") != identity ||
                ReadString(expected, "hwnd") != hwnd.ToString(CultureInfo.InvariantCulture))
            {
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            }

            var rootId = NativeUiInvokeCommand.ReadRuntimeId(main);
            if (!RuntimeIdMatches(expected["rootRuntimeId"], rootId)) return Refused(NativeUiActionContract.RefusedTargetChanged);

            if (NativeUiActionContract.IsGridGesture(kind))
            {
                var grid = ResolveGridForMutation(main, handle, rootId, pid, windows, action.GridRequest!,
                    out var current, out var gridScope, out var searchRoot, out var denial);
                if (grid is null) return denial!;
                if (!current!()) return Refused(NativeUiActionContract.RefusedTargetChanged);
                var gridId = NativeUiInvokeCommand.ReadRuntimeId(grid);
                var pending = new NativeUiActionCommand(process, identity, handle, kind, action, automation, rootId,
                    gridId, new GridMutation(gridId, searchRoot!, null, null));
                var reply = pending.PrepareGridGesture(expected, grid, gridScope!);
                if (NativeUiActionContract.ReadStatus(reply) is "ready" or NativeUiGridContract.RevealReady)
                {
                    command = pending;
                    process = null;
                }
                return reply;
            }

            if (kind == UiActionKind.FileDialog)
            {
                if (PrepareFileDialog(main, windows, pid, handle, action, out var dialog) is { } denied)
                    return denied;
                if (expected["selectedDialog"] is JsonObject selected &&
                    (!NativeUiLegacyDiscoveryCommand.TryReadWindowIdentity(selected, out var selectedHwnd, out var selectedId, out _) ||
                     dialog!.Hwnd.ToInt64() != selectedHwnd || !dialog.RuntimeId.AsSpan().SequenceEqual(selectedId)))
                    return DialogTargetRefusal("file-dialog-selected-window");
                if (!NativeUiInvokeCommand.IsProcessWindowCurrent(process, identity, handle))
                    return Refused(NativeUiActionContract.RefusedTargetChanged);
                command = new NativeUiActionCommand(process, identity, handle, kind, action, automation,
                    rootId, dialog!.RuntimeId, fileDialog: dialog);
                process = null;
                return Ready(dialog.RuntimeId);
            }

            if (NativeUiActionContract.IsGridAction(kind))
            {
                var denied = PrepareGridMutation(kind, action.GridRequest!, main, handle, rootId, pid, windows,
                    out var mutation, out var current);
                if (denied is not null) return denied;
                if (!current!() || !NativeUiInvokeCommand.IsProcessWindowCurrent(process, identity, handle))
                    return Refused(NativeUiActionContract.RefusedTargetChanged);
                command = new NativeUiActionCommand(process, identity, handle, kind, action, automation,
                    rootId, mutation!.GridId, gridMutation: mutation);
                process = null;
                return Ready(mutation.GridId);
            }

            if (NativeUiActionContract.IsListAction(kind))
            {
                var picked = ResolveList(main, action, pid, windows);
                if (picked is null || !NativeUiInvokeCommand.IsProcessWindowCurrent(process, identity, handle))
                    return Refused(NativeUiActionContract.RefusedTargetChanged);
                command = new NativeUiActionCommand(process, identity, handle, kind, action, automation, rootId, picked.RecipientId,
                    listMutation: picked);
                process = null;
                return Ready(picked.RecipientId);
            }

            var resolution = Resolve(kind, main, action, pid, handle, windows, automation);
            switch (resolution.Status)
            {
                case ResolutionStatus.Blocked:
                    return new JsonObject { ["status"] = "blocked", ["result"] = resolution.Payload };
                case ResolutionStatus.Missing:
                case ResolutionStatus.Raised:
                    return new JsonObject { ["status"] = "failed", ["message"] = resolution.Message };
                case ResolutionStatus.Ambiguous:
                    return Refused(NativeUiActionContract.RefusedAmbiguous);
                case ResolutionStatus.Unreadable:
                    return SelectionRefusal("resolve");
            }

            var element = resolution.Element!;
            var elementId = NativeUiInvokeCommand.ReadRuntimeId(element);

            // Re-read the identities after the pattern probe so the command carries a
            // target that was the same element twice in a row.
            if (!ElementHolds(main, element, pid, handle, rootId, elementId, windows) ||
                !NativeUiInvokeCommand.IsProcessWindowCurrent(process, identity, handle))
            {
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            }

            command = new NativeUiActionCommand(process, identity, handle, kind, action, automation, rootId, elementId);
            process = null;
            return Ready(elementId);
        }
        catch (Exception)
        {
            return SelectionRefusal("prepare-read");
        }
        finally
        {
            process?.Dispose();
        }
    }

    /// <summary>
    /// The commit frame must echo the runtime identity this command prepared. A frame that
    /// names any other element, or none, is refused before anything is dispatched.
    /// </summary>
    internal bool HoldsPreparedIdentity(JsonNode? node) => NativeUiActionContract.MatchesPreparedRuntimeId(node, _elementRuntimeId);

    internal JsonObject Execute()
    {
        if (Interlocked.Exchange(ref _commitStarted, 1) != 0)
            return new JsonObject { ["status"] = "unknown" };
        JsonObject response;
        try
        {
            if (!NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, _hwnd))
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            var windows = ElementCommands.GetProcessTopLevelWindows(_automation, _process.Id);
            var main = windows.FirstOrDefault(window => ElementCommands.SafeHandle(window) == _hwnd);
            if (main is null || !NativeUiInvokeCommand.IsRootBound(main, _process.Id, _hwnd) ||
                !NativeUiInvokeCommand.ReadRuntimeId(main).SequenceEqual(_rootRuntimeId))
                return Refused(NativeUiActionContract.RefusedTargetChanged);

            if (_fileDialog is { } dialog) return AcceptFileDialog(dialog, main, windows);
            if (_gridMutation is { } mutation) return ApplyGridMutation(mutation, main, windows);
            if (_listMutation is { } list) return ApplyListMutation(list, main, windows);

            var resolution = Resolve(_kind, main, _request, _process.Id, _hwnd, windows, _automation);
            if (resolution.Status != ResolutionStatus.Resolved)
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            var element = resolution.Element!;
            if (!NativeUiInvokeCommand.ReadRuntimeId(element).SequenceEqual(_elementRuntimeId) ||
                !ElementHolds(main, element, _process.Id, _hwnd, _rootRuntimeId, _elementRuntimeId, windows) ||
                !NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, _hwnd))
            {
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            }

            response = _kind switch
            {
                UiActionKind.Toggle => Toggle(element),
                UiActionKind.SetValue => SetValue(element),
                UiActionKind.SelectItems => SelectItems(element, windows, main),
                UiActionKind.Realize => Realize(element, windows, main),
                _ => ExpandCollapse(element),
            };
        }
        catch (Exception)
        {
            // Nothing was dispatched before the provider call, so this is a refusal.
            return SelectionRefusal("commit-read");
        }

        return response;
    }

    /// <summary>
    /// The runtime identity prepare captured. The commit frame echoes it, so the second
    /// frame can only authorize the element the first frame actually resolved.
    /// </summary>
    internal int[] ElementRuntimeId => _elementRuntimeId;

    public void Dispose() => _process.Dispose();

    /// <summary>
    /// The released toggle: dispatch <c>TogglePattern.Toggle</c> once, then read the state
    /// the provider now reports. A state read that fails after the call cannot be told
    /// apart from a state the provider never applied, so it is reported as unknown, never
    /// as a refusal.
    /// </summary>
    private JsonObject Toggle(AutomationElement element)
    {
        if (!element.Patterns.Toggle.TryGetPattern(out var pattern))
            return Unsupported(element);
        try
        {
            pattern.Toggle();
        }
        catch (Exception)
        {
            return Unknown();
        }

        string newState;
        try
        {
            newState = NativeUiActionContract.ToggleStateName((int)pattern.ToggleState.Value);
        }
        catch (Exception)
        {
            return Unknown();
        }

        // Properties are read defensively exactly as the released bridge does, so a provider
        // that cannot report one of them still reports the toggle that happened.
        var info = ElementCommands.BuildElementInfo(element, includePatterns: false);
        info["toggled"] = true;
        info["newState"] = newState;
        return Succeeded(info);
    }

    /// <summary>
    /// The released <c>ui_set_value</c>: read the element's own Minimum and Maximum,
    /// answer an out-of-range request as data without calling the provider, and otherwise
    /// read the value the provider reports after the call.
    ///
    /// All three reads happen before the single dispatch, so a failed bound or value read
    /// is a refusal and never a partly applied write. Afterwards the provider's value is
    /// read again: a value equal to the request confirms it, a value that moved but equals
    /// neither the request nor the pre-call value is a control that snapped to its own
    /// step (a real range control does), and a value that did not move while the request
    /// asked for a different one is an unconfirmed write — reported unknown, never as the
    /// applied value.
    /// </summary>
    private JsonObject SetValue(AutomationElement element)
    {
        if (!element.Patterns.RangeValue.TryGetPattern(out var pattern))
            return Unsupported(element);

        var automationId = _request.AutomationId ?? string.Empty;
        double minimum, maximum, previous;
        try
        {
            minimum = pattern.Minimum.Value;
            maximum = pattern.Maximum.Value;
            previous = pattern.Value.Value;
        }
        catch (Exception)
        {
            // Nothing was written: the bounds and value the release compares were unreadable.
            return Refused(NativeUiActionContract.RefusedSelectionUnreadable);
        }

        var requested = _request.Value ?? double.NaN;
        if (!double.IsFinite(requested))
            return Refused(NativeUiActionContract.RefusedInvalidArguments);
        if (requested < minimum || requested > maximum)
            return Succeeded(NativeUiActionContract.OutOfRangePayload(automationId, requested, minimum, maximum));

        // A declared read-only range is a confirmed refusal; after SetValue starts a failure is uncertain.
        if (!pattern.IsReadOnly.TryGetValue(out var readOnly))
            return Refused(NativeUiActionContract.RefusedSelectionUnreadable);
        if (readOnly) return Failed(new InvalidOperationException().Message);
        try
        {
            pattern.SetValue(requested);
        }
        catch (Exception)
        {
            return Unknown();
        }

        double applied;
        try
        {
            applied = pattern.Value.Value;
        }
        catch (Exception)
        {
            return Unknown();
        }

        if (!double.IsFinite(applied) || applied < minimum || applied > maximum)
            return Unknown();
        // An unchanged value cannot evidence the write unless the request already matched
        // it; a moved value is the provider's own answer and is reported as observed.
        if (SameValue(applied, previous) && !SameValue(applied, requested))
            return Unknown();

        // The released output publishes the value it was asked to write, not a read-back
        // (PatternCommands.cs:254). The read above is only the evidence that the write
        // landed: a control that snaps to a different reading still reports the request,
        // so a client comparing equal values is comparing the request with itself.
        return Succeeded(NativeUiActionContract.SetValuePayload(automationId, requested, minimum, maximum));
    }

    /// <summary>
    /// Whether two provider values are the same reading. Equality of the parsed doubles is
    /// the only comparison the provider's own precision supports, so a value that moved
    /// by any amount is treated as moved.
    /// </summary>
    private static bool SameValue(double left, double right) => left == right;

    /// <summary>
    /// The released <c>ui_select_items</c> over SelectionItemPattern. The released bridge
    /// falls back to Ctrl+Click for an item without that pattern; this route does not,
    /// because physical input is never used — such a request reports the released
    /// "no selectable items" refusal instead of clicking, and nothing is selected.
    ///
    /// The item list follows the released <c>SelectionTargets</c> priority. A nonempty
    /// replacement must prove that exactly the requested rows remain selected; an add
    /// only confirms the rows it asked the provider to select.
    /// </summary>
    private JsonObject SelectItems(AutomationElement container, List<AutomationElement> windows, AutomationElement main)
    {
        var automationId = _request.AutomationId ?? string.Empty;
        var requested = _request.Indices ?? [];
        var mode = _request.Mode ?? NativeUiActionContract.ReplaceMode;

        var targets = NativeUiLegacyDiscoveryCommand.ActionSelectionTargets(container, _process.Id, windows, main);
        if (targets.Count == 0 && requested.Length != 0)
            return Unsupported(container);

        foreach (var index in requested)
        {
            if (index >= targets.Count)
            {
                // Keep the released error, but validate the entire batch before the first write.
                return Failed(new ArgumentOutOfRangeException($"Index {index} out of range (0..{targets.Count - 1})").Message);
            }
        }

        if (requested.Length != 0)
        {
            var boundary = new NativeRootBoundary(windows, main);
            var failure = mode == NativeUiActionContract.ReplaceMode
                ? ReplaceSelection(container, windows, main, boundary, targets, requested)
                : AddSelection(container, windows, main, boundary, targets, requested);
            if (failure is not null) return failure;
        }
        return Succeeded(NativeUiActionContract.SelectItemsPayload(automationId, requested, mode, NativeUiActionContract.SelectionMethod));
    }

    private JsonObject? AddSelection(AutomationElement container, List<AutomationElement> windows,
        AutomationElement main, NativeRootBoundary boundary, List<AutomationElement> targets, int[] requested)
    {
        if (!NativeSelectionTargets.TryPrepareAdditions<SelectionAddition, JsonObject>(requested, PrepareRow,
            out var rows, out var refusal)) return refusal;

        var attempted = false;
        try
        {
            foreach (var row in rows)
            {
                if (!OwnsAddition(row))
                    return attempted ? Unknown() : Refused(NativeUiActionContract.RefusedTargetChanged);
                attempted = true;
                row.Pattern.AddToSelection();
            }
            foreach (var row in rows)
                if (!OwnsAddition(row) || !row.Pattern.IsSelected.TryGetValue(out var selected) || !selected)
                    return Unknown();
            return null;
        }
        catch (Exception) when (attempted) { return Unknown(); }

        (SelectionAddition, JsonObject?) PrepareRow(int index)
        {
            var row = targets[index];
            if (!row.Patterns.SelectionItem.TryGetPattern(out var pattern))
                return (default, Refused(NativeUiActionContract.RefusedPatternUnsupported));
            if (RowOwnerRefusal(row, pattern, boundary, enumerated: true) is { } ownerRefusal)
                return (default, SelectionRefusal("row-container-" + ownerRefusal));
            return (new(row, NativeUiInvokeCommand.ReadRuntimeId(row), pattern), null);
        }

        bool OwnsAddition(SelectionAddition row) => SelectionContainerCurrent(container, windows, main) &&
            NativeUiInvokeCommand.ReadRuntimeId(row.Element).AsSpan().SequenceEqual(row.RuntimeId) &&
            RowOwnerRefusal(row.Element, row.Pattern, boundary, enumerated: true) is null;
    }

    private readonly record struct SelectionAddition(AutomationElement Element, int[] RuntimeId, ISelectionItemPattern Pattern);

    private readonly record struct SelectionRow(int[] RuntimeId, bool WasSelected);

    private JsonObject? ReplaceSelection(AutomationElement container, List<AutomationElement> windows,
        AutomationElement main, NativeRootBoundary boundary, List<AutomationElement> targets, int[] requested)
    {
        var before = new SelectionRow[targets.Count];
        var hasSelectionToClear = false;
        var hadEnumeratedSelection = false;
        var hasUnlistedSelection = false;
        var indices = new Dictionary<string, int>(targets.Count, StringComparer.Ordinal);
        var expected = new bool[targets.Count];
        foreach (var index in requested) expected[index] = true;
        for (int i = 0; i < targets.Count; ++i)
        {
            if (!targets[i].Patterns.SelectionItem.TryGetPattern(out var pattern))
                return Refused(NativeUiActionContract.RefusedPatternUnsupported);
            var identity = NativeUiInvokeCommand.ReadRuntimeId(targets[i]);
            if (!indices.TryAdd(string.Join(',', identity), i) || !pattern.IsSelected.TryGetValue(out var selected))
                return SelectionRefusal("row-read");
            if (expected[i] && RowOwnerRefusal(targets[i], pattern, boundary, enumerated: true) is { } ownerRefusal)
                return SelectionRefusal("row-container-" + ownerRefusal);
            hadEnumeratedSelection |= selected;
            hasSelectionToClear |= selected && !expected[i];
            before[i] = new(identity, selected);
        }

        var stockMultiSelect = false;
        if (container.FrameworkType == FrameworkType.WinForms && container.ControlType == ControlType.List &&
            NativeUiActionContract.IsWinFormsListBoxClass(container.Properties.ClassName.ValueOrDefault))
        {
            var handle = ElementCommands.SafeHandle(container);
            if (handle == IntPtr.Zero || ElementCommands.GetWindowThreadProcessId(handle, out var owner) == 0 || owner != (uint)_process.Id)
                return Refused(NativeUiActionContract.RefusedSelectionUnreadable);
            var style = GetWindowLong(handle, GwlStyle);
            if (style == 0 && Marshal.GetLastPInvokeError() != 0)
                return Refused(NativeUiActionContract.RefusedSelectionUnreadable);
            // Select uses SelectedIndex on this provider, so it can add without dropping old rows.
            stockMultiSelect = NativeUiActionContract.IsMultiSelectListBoxStyle(style);
        }
        if (!CheckAggregate(beforeDispatch: true)) return SelectionRefusal("aggregate-read");

        if (stockMultiSelect && hasUnlistedSelection) return Failed(NativeUiActionContract.StockListReplacementUnsupported);
        var clearWithProvider = stockMultiSelect && hasSelectionToClear;
        if (clearWithProvider)
            for (int i = 0; i < before.Length; ++i)
                if (before[i].WasSelected && !expected[i] && CurrentPattern(i) is null)
                    return Refused(NativeUiActionContract.RefusedSelectionUnreadable);

        var attempted = false;
        try
        {
            if (clearWithProvider)
            {
                for (int i = 0; i < before.Length; ++i)
                {
                    if (!before[i].WasSelected || expected[i]) continue;
                    var pattern = CurrentPattern(i);
                    if (pattern is null) return ChangedTarget();
                    var earlierWrite = attempted;
                    attempted = true;
                    pattern.RemoveFromSelection();
                    if (!pattern.IsSelected.TryGetValue(out var stillSelected)) return Unknown();
                    if (stillSelected)
                    {
                        // Some WinForms versions advertise the pattern but do nothing here.
                        // Do not add a row, retry, or claim a clean refusal after a partial removal.
                        return !earlierWrite && SelectionMatches(original: true)
                            ? Failed(NativeUiActionContract.StockListReplacementUnsupported) : Unknown();
                    }
                }
            }

            if (!NativeSelectionTargets.TryApplyReplacement<ISelectionItemPattern>(requested, CurrentPattern, ApplyRequestedRow))
                return ChangedTarget();
            return SelectionMatches(original: false) ? null : Unknown();
        }
        catch (Exception) when (attempted) { return Unknown(); }

        JsonObject ChangedTarget() => attempted ? Unknown() : Refused(NativeUiActionContract.RefusedTargetChanged);

        ISelectionItemPattern? CurrentPattern(int index)
        {
            var row = targets[index];
            return SelectionContainerCurrent(container, windows, main) && IsOwnedProcess(row) &&
                boundary.IsContentOfRoot(row) &&
                NativeUiInvokeCommand.ReadRuntimeId(row).AsSpan().SequenceEqual(before[index].RuntimeId) &&
                row.Patterns.SelectionItem.TryGetPattern(out var pattern) &&
                RowOwnerRefusal(row, pattern, boundary, enumerated: true) is null ? pattern : null;
        }

        void ApplyRequestedRow(ISelectionItemPattern pattern, bool first)
        {
            attempted = true;
            if (first) pattern.Select();
            else pattern.AddToSelection();
        }

        bool SelectionMatches(bool original)
        {
            if (!SelectionContainerCurrent(container, windows, main)) return false;
            var current = NativeUiLegacyDiscoveryCommand.ActionSelectionTargets(container, _process.Id, windows, main);
            if (current.Count != before.Length) return false;
            for (int i = 0; i < current.Count; ++i)
            {
                if (!NativeUiInvokeCommand.ReadRuntimeId(current[i]).AsSpan().SequenceEqual(before[i].RuntimeId) ||
                    !current[i].Patterns.SelectionItem.TryGetPattern(out var pattern) ||
                    !pattern.IsSelected.TryGetValue(out var selected) ||
                    selected != (original ? before[i].WasSelected : expected[i]) ||
                    (selected && RowOwnerRefusal(current[i], pattern, boundary, enumerated: true) is not null)) return false;
            }
            return CheckAggregate(beforeDispatch: false, original: original) && SelectionContainerCurrent(container, windows, main);
        }

        bool CheckAggregate(bool beforeDispatch, bool original = false)
        {
            if (!container.Patterns.Selection.TryGetPattern(out var selection)) return !beforeDispatch || !stockMultiSelect;
            if (!selection.Selection.TryGetValue(out var selected) || selected is null || selected.Length > MaximumNodes) return false;
            if (beforeDispatch && stockMultiSelect)
            {
                var aggregate = NativeSelectionTargets.ReconcileStockSelection(selected, hadEnumeratedSelection, row =>
                {
                    if (!IsOwnedProcess(row)) return NativeSelectionTargets.StockSelection.Contradiction;
                    if (indices.TryGetValue(SelectionRuntimeKey(row), out var index))
                        return before[index].WasSelected ? NativeSelectionTargets.StockSelection.Enumerated
                            : NativeSelectionTargets.StockSelection.Contradiction;
                    return IsOwnedVirtualRow(row) ? NativeSelectionTargets.StockSelection.Unlisted
                        : NativeSelectionTargets.StockSelection.Contradiction;
                });
                hasUnlistedSelection = aggregate == NativeSelectionTargets.StockSelection.Unlisted;
                return aggregate != NativeSelectionTargets.StockSelection.Contradiction;
            }

            foreach (var row in selected)
            {
                if (!IsOwnedProcess(row)) return false;
                if (indices.TryGetValue(SelectionRuntimeKey(row), out var index))
                {
                    if (!(original ? before[index].WasSelected : expected[index]) && !beforeDispatch) return false;
                }
                // A virtualized but genuinely owned row can be selected before replacement.
                // It cannot remain selected once the exact requested set has been applied.
                else if (!beforeDispatch || !IsOwnedVirtualRow(row)) return false;
            }
            return true;
        }

        bool IsOwnedProcess(AutomationElement row) => row.Properties.ProcessId.TryGetValue(out var pid) && pid == _process.Id;
        bool IsOwnedVirtualRow(AutomationElement row) => row.Patterns.SelectionItem.TryGetPattern(out var pattern) &&
            RowOwnerRefusal(row, pattern, boundary, enumerated: false) is null;
    }

    private bool SelectionContainerCurrent(AutomationElement container, List<AutomationElement> windows, AutomationElement main) => ElementHolds(main, container, _process.Id, _hwnd, _rootRuntimeId, _elementRuntimeId, windows) &&
        NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, _hwnd);

    private string? RowOwnerRefusal(AutomationElement row, ISelectionItemPattern pattern, NativeRootBoundary boundary, bool enumerated) =>
        RowOwnerRefusal(_automation, _process.Id, _elementRuntimeId, row, pattern, boundary, enumerated);

    internal static string? RowOwnerRefusal(UIA3Automation automation, int processId, int[] containerId,
        AutomationElement row, ISelectionItemPattern pattern, NativeRootBoundary boundary, bool enumerated)
    {
        try
        {
            return ObserveRowOwner(automation, processId, containerId, row, pattern, boundary, enumerated);
        }
        catch (Exception exception) when (exception is InvalidOperationException or COMException or PropertyNotSupportedException)
        {
            return "provider-owner-unreadable";
        }
    }

    private static string? ObserveRowOwner(UIA3Automation automation, int processId, int[] containerId,
        AutomationElement row, ISelectionItemPattern pattern, NativeRootBoundary boundary, bool enumerated)
    {
        if (pattern is not FlaUI.UIA3.Patterns.SelectionItemPattern current) return "pattern";
        if (automation.WrapNativeElement(current.NativePattern.CurrentSelectionContainer) is { } owner)
        {
            if (!owner.Properties.ProcessId.TryGetValue(out var pid)) return "provider-pid-unreadable";
            if (pid != processId) return "provider-other-process";
            return NativeUiInvokeCommand.ReadRuntimeId(owner).AsSpan().SequenceEqual(containerId)
                ? null : "provider-other-element";
        }
        if (!enumerated) return "provider-absent";

        // A missing owner is only resolvable for an enumerated row under the nearest
        // selection-capable ancestor. An explicit different owner is never overridden.
        var refusal = "ancestor-unresolved";
        var belongs = NativeSelectionTargets.HasNearestOwner(row, static element => element.Parent, parent =>
        {
            if (!parent.Properties.ProcessId.TryGetValue(out var parentPid) || parentPid != processId ||
                !boundary.IsContentOfRoot(parent))
            {
                refusal = "ancestor-outside-root";
                return NativeSelectionTargets.Ancestor.Refused;
            }
            var selection = parent.Patterns.Selection.TryGetPattern(out _);
            if (NativeUiInvokeCommand.ReadRuntimeId(parent).AsSpan().SequenceEqual(containerId))
            {
                if (selection) return NativeSelectionTargets.Ancestor.RequestedContainer;
                // Stock Avalonia ListBox exposes SelectionItem on its rows but no Selection on the list.
                var stockAvaloniaList = parent.ControlType == ControlType.List && row.ControlType == ControlType.ListItem &&
                    parent.Properties.FrameworkId.ValueOrDefault == "Avalonia" && row.Properties.FrameworkId.ValueOrDefault == "Avalonia" &&
                    parent.Properties.ClassName.ValueOrDefault == "ListBox" && row.Properties.ClassName.ValueOrDefault == "ListBoxItem";
                refusal = "ancestor-missing-selection";
                return stockAvaloniaList ? NativeSelectionTargets.Ancestor.RequestedContainer : NativeSelectionTargets.Ancestor.Refused;
            }
            if (selection || parent.ControlType is ControlType.List or ControlType.DataGrid or ControlType.Tree or ControlType.ComboBox or ControlType.Tab)
            {
                refusal = "ancestor-nested-selection";
                return NativeSelectionTargets.Ancestor.Refused;
            }
            return NativeSelectionTargets.Ancestor.Intermediate;
        });
        return belongs ? null : refusal;
    }

    private const int GwlStyle = -16;

    [DllImport("user32.dll", EntryPoint = "GetWindowLongW", SetLastError = true)]
    private static extern int GetWindowLong(IntPtr hwnd, int index);

    private static string SelectionRuntimeKey(AutomationElement item) =>
        string.Join(',', NativeUiInvokeCommand.ReadRuntimeId(item));

    /// <summary>
    /// The released expand/collapse: an element already in the requested state is answered
    /// without a provider call, so <c>was_already</c> is the read truth rather than an
    /// inference. The released payload carries the requested <c>automation_id</c>.
    /// </summary>
    private JsonObject ExpandCollapse(AutomationElement element)
    {
        if (!element.Patterns.ExpandCollapse.TryGetPattern(out var pattern))
            return Unsupported(element);

        bool already;
        try
        {
            already = NativeUiActionContract.AlreadySatisfied(_kind, (int)pattern.ExpandCollapseState.Value);
        }
        catch (Exception)
        {
            // The state was never read, so nothing has been dispatched.
            return Refused(NativeUiActionContract.RefusedSelectionUnreadable);
        }

        if (!already)
        {
            try
            {
                if (_kind == UiActionKind.Expand)
                    pattern.Expand();
                else
                    pattern.Collapse();
            }
            catch (Exception)
            {
                return Unknown();
            }
        }

        var automationId = _request.AutomationId ?? string.Empty;
        var payload = _kind == UiActionKind.Expand
            ? NativeUiActionContract.ExpandPayload(automationId, already)
            : NativeUiActionContract.CollapsePayload(automationId, already);
        return Succeeded(payload);
    }

    /// <summary>
    /// The released element resolution of one action, bounded to the bound process's own
    /// windows. <c>ui_toggle</c> runs the released cascade; the two ExpandCollapse actions
    /// resolve their exact <c>automation_id</c> in the bound main window, as the released
    /// bridge does, and report the released not-found text for a miss.
    /// </summary>
    private static Resolution Resolve(
        UiActionKind kind, AutomationElement main, UiActionRequest request, int pid, IntPtr hwnd,
        List<AutomationElement> windows, UIA3Automation automation)
    {
        try
        {
            if (kind == UiActionKind.Toggle)
                return ResolveToggle(main, request, pid, hwnd, windows, automation);
            var resolved = ResolveAutomationId(main, main, request.AutomationId!, pid, windows);
            return kind == UiActionKind.Realize && resolved.Status == ResolutionStatus.Missing
                ? Resolution.Raised($"Container not found: {request.AutomationId}") : resolved;
        }
        catch (ExactAutomationIdMismatchException error)
        {
            // The released bridge answers this as data and the action never ran.
            error.Payload["action"] = NativeUiActionContract.Tool(kind);
            return Resolution.Blocked(error.Payload);
        }
        catch (ArgumentException error)
        {
            // A control type the released parser does not know is raised, not resolved.
            return Resolution.Raised(error.Message);
        }
        catch (InvalidOperationException error)
        {
            return Resolution.Raised(error.Message);
        }
        catch (Exception)
        {
            return Resolution.Unreadable();
        }
    }

    private static Resolution ResolveToggle(
        AutomationElement main, UiActionRequest request, int pid, IntPtr hwnd, List<AutomationElement> windows,
        UIA3Automation automation)
    {
        var scope = main;
        if (!string.IsNullOrWhiteSpace(request.RootId))
        {
            var root = ResolveScopedRoot(main, windows, request.RootId, pid, hwnd);
            if (root.Status != ResolutionStatus.Resolved)
                return root;
            scope = root.Element!;
        }

        var paramsNode = new JsonObject
        {
            ["automationId"] = request.AutomationId,
            ["name"] = request.Name,
            ["controlType"] = request.ControlType,
            ["xpath"] = request.XPath,
        };
        // The released toggle runs its cascade in strict AutomationId mode, so an
        // automation_id that resolves nothing is the released BLOCKED payload.
        if (!string.IsNullOrWhiteSpace(request.AutomationId))
        {
            var exact = ResolveAutomationId(main, scope, request.AutomationId, pid, windows);
            if (exact.Status == ResolutionStatus.Missing)
                throw new ExactAutomationIdMismatchException(ElementCommands.BuildExactAutomationIdMismatchPayload(paramsNode));
            return exact;
        }
        var element = ElementCommands.FindElementCascade(scope, paramsNode, automation, strictAutomationId: true);
        if (!HoldsBoundProcess(element, pid, hwnd))
            return Resolution.Unreadable();
        return Resolution.Resolved(element);
    }

    /// <summary>
    /// The released resolution of the three automation-id-only actions: the exact id is
    /// looked up in the bound main window, and a miss is the released raised text for that
    /// action. The element must belong to the bound process and to the bound root window.
    /// </summary>
    private static Resolution ResolveAutomationId(AutomationElement main, AutomationElement scope, string id, int pid,
        List<AutomationElement> windows)
    {
        try
        {
            var element = NativeUiLegacyDiscoveryCommand.UniqueActionIdDescendant(scope, id, pid,
                new NativeRootBoundary(windows, main), windows.Count);
            if (element is null) return new Resolution(ResolutionStatus.Missing, null, null, NativeUiActionContract.MissingAutomationIdText(id));
            return HoldsBoundProcess(element, pid, ElementCommands.SafeHandle(main)) ? Resolution.Resolved(element) : Resolution.Unreadable();
        }
        catch (System.Reflection.AmbiguousMatchException)
        {
            return new Resolution(ResolutionStatus.Ambiguous, null, null, null);
        }
        catch (Exception)
        {
            return Resolution.Unreadable();
        }
    }

    /// <summary>
    /// The released <c>root_id</c> scope: a top-level window of the bound process that
    /// matches by AutomationId or name, else one descendant AutomationId unique across the
    /// bound windows. Ambiguity and absence are refusals, never a silent first match.
    /// </summary>
    private static Resolution ResolveScopedRoot(AutomationElement main, List<AutomationElement> windows, string rootId, int pid, IntPtr hwnd)
    {
        var windowMatches = windows.Where(window => MatchesWindowIdentity(window, rootId)).ToList();
        if (windowMatches.Count == 1)
            return ElementCommands.SafeHandle(windowMatches[0]) == hwnd ? Resolution.Resolved(windowMatches[0]) : Resolution.Unreadable();
        if (windowMatches.Count > 1)
            return Resolution.Raised($"Ambiguous root '{rootId}': {windowMatches.Count} top-level windows match. " +
                "Use set_active_window with a more specific criterion, or pass rootAutomationId as the unique " +
                "AutomationId.");

        var descendant = ResolveAutomationId(main, main, rootId, pid, windows);
        return descendant.Status != ResolutionStatus.Missing ? descendant :
            Resolution.Raised($"Root element not found: '{rootId}'. Use get_tree to verify the element " +
                "exists or use set_active_window to target a top-level window by name.");
    }

    private static bool MatchesWindowIdentity(AutomationElement window, string rootId)
    {
        try
        {
            if (window.Properties.AutomationId.IsSupported && window.Properties.AutomationId.Value == rootId)
                return true;
        }
        catch (Exception)
        {
            // An unread identity is not a match.
        }

        try
        {
            return window.Properties.Name.IsSupported && window.Properties.Name.Value == rootId;
        }
        catch (Exception)
        {
            return false;
        }
    }

    /// <summary>
    /// The released pre-dispatch refusal for an element without the action's pattern. The
    /// element row is read defensively because the released message is built from it.
    /// </summary>
    private JsonObject Unsupported(AutomationElement element)
    {
        var patterns = new List<string>();
        try
        {
            foreach (var pattern in element.GetSupportedPatterns())
                patterns.Add(pattern.Name);
        }
        catch (Exception)
        {
            // A provider that cannot enumerate its patterns still reports the refusal.
        }

        return new JsonObject
        {
            ["status"] = "failed",
            ["message"] = NativeUiActionContract.UnsupportedPatternText(
                _kind, _request.AutomationId ?? string.Empty, SafeControlType(element), SafeName(element), patterns),
        };
    }

    /// <summary>
    /// The two identity facts an action depends on: the element belongs to the bound
    /// process and to the bound root window, and it is still the element whose runtime
    /// identity prepare captured.
    /// </summary>
    private static bool ElementHolds(
        AutomationElement root, AutomationElement element, int pid, IntPtr hwnd,
        int[] rootRuntimeId, int[] elementRuntimeId, List<AutomationElement> windows)
    {
        if (!NativeUiInvokeCommand.IsRootBound(root, pid, hwnd) ||
            !NativeUiInvokeCommand.ReadRuntimeId(root).SequenceEqual(rootRuntimeId) ||
            !NativeUiInvokeCommand.ReadRuntimeId(element).SequenceEqual(elementRuntimeId))
        {
            return false;
        }

        var boundary = new NativeRootBoundary(windows, root);
        AutomationElement? current = element;
        for (var depth = 0; current is not null && depth < 128; ++depth, current = current.Parent)
        {
            if (!current.Properties.ProcessId.TryGetValue(out var actual) || actual != pid ||
                !boundary.IsContentOfRoot(current)) return false;
            if (NativeUiInvokeCommand.ReadRuntimeId(current).AsSpan().SequenceEqual(rootRuntimeId))
                return ElementCommands.SafeHandle(current) == hwnd;
        }
        return false;
    }

    private static bool HoldsBoundProcess(AutomationElement element, int pid, IntPtr hwnd)
    {
        try
        {
            return element.Properties.ProcessId.IsSupported && element.Properties.ProcessId.Value == pid &&
                ElementCommands.TryResolveOwningTopLevelHwnd(element, new[] { hwnd }, out var owning) && owning == hwnd;
        }
        catch (Exception)
        {
            return false;
        }
    }

    private static string SafeName(AutomationElement element)
    {
        try { return element.Name ?? string.Empty; }
        catch (Exception) { return string.Empty; }
    }

    private static string SafeControlType(AutomationElement element)
    {
        try { return element.ControlType.ToString(); }
        catch (Exception) { return "?"; }
    }

    /// <summary>
    /// The action expectation names the bound incarnation and window the host already
    /// holds, including the previously observed top-level root runtime identity. The element
    /// itself is independently resolved in prepare and compared again before dispatch.
    /// </summary>
    private static bool IsExpectation(JsonObject expected, UiActionKind kind) =>
        IsRuntimeId(expected["rootRuntimeId"]) && !string.IsNullOrWhiteSpace(ReadString(expected, "processIdentity")) &&
        IsPositiveInteger(ReadString(expected, "hwnd")) &&
        (!NativeUiActionContract.IsGridGesture(kind) ||
            IsPositiveInteger(ReadString(expected, "anchorHwnd")) && IsRuntimeId(expected["anchorRuntimeId"])) &&
        expected.All(property => property.Key is "processIdentity" or "hwnd" or "rootRuntimeId" ||
            (NativeUiActionContract.IsGridGesture(kind) && (property.Key is "anchorHwnd" or "anchorRuntimeId")) ||
            (kind == UiActionKind.FileDialog && property is { Key: "selectedDialog", Value: JsonObject }));

    private static bool IsPositiveInteger(string? text) =>
        long.TryParse(text, NumberStyles.None, CultureInfo.InvariantCulture, out var value) && value > 0;

    private static bool IsRuntimeId(JsonNode? node) => node is JsonArray { Count: >= 1 and <= 64 } values &&
        values.All(value => value is JsonValue number && number.TryGetValue<int>(out _));

    private static bool RuntimeIdMatches(JsonNode? node, int[] runtimeId) => node is JsonArray values &&
        values.Count == runtimeId.Length && values.Select(value => value!.GetValue<int>()).SequenceEqual(runtimeId);

    private static JsonObject SelectionRefusal(string stage) => new()
    {
        ["status"] = "refused",
        ["code"] = NativeUiActionContract.RefusedSelectionUnreadable,
        ["stage"] = stage,
    };

    private static JsonObject Refused(string code) => new() { ["status"] = "refused", ["code"] = code };

    private static JsonObject Failed(string message) => new() { ["status"] = "failed", ["message"] = message };

    private static JsonObject Ready(int[] runtimeId) => new()
    {
        ["status"] = "ready",
        ["elementRuntimeId"] = new JsonArray(runtimeId.Select(value => (JsonNode)JsonValue.Create(value)!).ToArray()),
    };

    private static JsonObject Unknown() => new() { ["status"] = "unknown" };

    private static JsonObject Succeeded(JsonObject result) => new() { ["status"] = "succeeded", ["result"] = result };

    private static string? ReadString(JsonObject source, string name) =>
        source[name] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private enum ResolutionStatus
    {
        Resolved,
        Missing,
        Ambiguous,

        /// <summary>The released cascade returned a data payload and ran nothing.</summary>
        Blocked,
        /// <summary>The released backend raised this text; the tool surfaces it as an error.</summary>
        Raised,
        Unreadable,
    }

    private readonly record struct Resolution(ResolutionStatus Status, AutomationElement? Element, JsonObject? Payload, string? Message)
    {
        internal static Resolution Resolved(AutomationElement element) =>
            new(ResolutionStatus.Resolved, element, null, null);

        internal static Resolution Blocked(JsonObject payload) =>
            new(ResolutionStatus.Blocked, null, payload, null);

        internal static Resolution Raised(string message) =>
            new(ResolutionStatus.Raised, null, null, message);

        internal static Resolution Unreadable() => new(ResolutionStatus.Unreadable, null, null, null);
    }
}
