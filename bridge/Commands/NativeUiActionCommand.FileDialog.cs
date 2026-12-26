using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Conditions;
using FlaUI.Core.Definitions;
using FlaUI.Core.Patterns;

namespace FlaUIBridge.Commands;

internal sealed partial class NativeUiActionCommand
{
    private const uint DialogOwnerRelationship = 4; // GW_OWNER
    private const uint DialogRootAncestor = 2; // GA_ROOT
    private const string DialogWindowClass = "#32770";
    private const string FileNameComboId = "1148";
    private const string ShellFileNameHostId = "FileNameControlHost";
    private const int ShellFileNameEditId = 1001;
    private const string ShellFileNameEditAutomationId = "1001";
    private const uint DialogWmGetText = 0x000D;
    private const uint DialogEmSetSel = 0x00B1;
    private const uint DialogEmReplaceSel = 0x00C2;
    private const uint DialogSmtoAbortIfHung = 0x0002;
    private const uint DialogSmtoErrorOnExit = 0x0020;
    private const uint DialogEditTimeoutMs = 1_000;
    private const int StandardAcceptId = 1;

    private sealed record DialogTarget(IntPtr Hwnd, int[] RuntimeId, DialogControl Combo, DialogControl Field,
        DialogControl Button, string FileNameHostId, bool UsesCombo, uint NativeEditThread);

    private sealed record DialogControl(IntPtr Hwnd, int[] RuntimeId);

    private sealed record DialogFields(AutomationElement Root, AutomationElement Combo, AutomationElement Field,
        AutomationElement Button, IValuePattern Value, IInvokePattern Invoke, DialogTarget Target);

    private static JsonObject? PrepareFileDialog(AutomationElement root, List<AutomationElement> windows, int pid,
        IntPtr ownerHwnd, UiActionRequest request, out DialogTarget? target)
    {
        target = null;
        if (NativeUiActionContract.FileDialogInputError(request) is not null)
            return Refused(NativeUiActionContract.RefusedInvalidArguments);
        if (!NativeUiInvokeCommand.IsRootBound(root, pid, ownerHwnd) ||
            FileDialogGetAncestor(ownerHwnd, DialogRootAncestor) != ownerHwnd)
            return DialogTargetRefusal("file-dialog-prepare-owner");

        var failure = ResolveFileDialog(windows, pid, ownerHwnd, request.AcceptButton!, out var fields);
        if (failure is not null) return failure;
        if (fields is null || !DialogHasNoCompetitors(ownerHwnd, fields.Target.Hwnd) ||
            !FileDialogControlsHold(fields, fields.Target, windows, pid, ownerHwnd, request.AcceptButton!))
            return DialogTargetRefusal("file-dialog-prepare-controls");
        target = fields.Target;
        return null;
    }

    private JsonObject AcceptFileDialog(DialogTarget target, AutomationElement root, List<AutomationElement> windows)
    {
        var path = _request.DialogPath!;
        var pid = _process.Id;
        var attempted = false;
        bool OwnerHolds(AutomationElement candidate) =>
            NativeUiInvokeCommand.IsRootBound(candidate, pid, _hwnd) &&
            NativeUiInvokeCommand.ReadRuntimeId(candidate).AsSpan().SequenceEqual(_rootRuntimeId) &&
            FileDialogGetAncestor(_hwnd, DialogRootAncestor) == _hwnd &&
            NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, _hwnd);

        try
        {
            if (!OwnerHolds(root)) return DialogTargetRefusal("file-dialog-commit-owner");
            if (ResolveFileDialog(windows, pid, _hwnd, _request.AcceptButton!, out var before) is { } failure)
                return failure;
            if (!DialogHasNoCompetitors(_hwnd, target.Hwnd)) return DialogTargetRefusal("file-dialog-other-window");
            if (before is null || !FileDialogControlsHold(before, target, windows, pid, _hwnd, _request.AcceptButton!) || !OwnerHolds(root))
                return DialogTargetRefusal("file-dialog-commit-controls");

            var usesNativeEdit = target.FileNameHostId == ShellFileNameHostId;
            if (usesNativeEdit && !ShellFileNameEditHolds(target, pid))
                return DialogTargetRefusal("file-dialog-native-filename-edit");

            var fileName = NativeUiActionContract.FormatDialogFileName(path);
            attempted = true;
            if (usesNativeEdit)
            {
                // Replacing the edit selection exercises the standard edit's change path,
                // unlike assigning its window text. Neither message changes global focus.
                const uint flags = DialogSmtoAbortIfHung | DialogSmtoErrorOnExit;
                if (FileDialogSendScalar(target.Field.Hwnd, DialogEmSetSel, UIntPtr.Zero, new IntPtr(-1),
                        flags, DialogEditTimeoutMs, out _) == IntPtr.Zero ||
                    !FileDialogControlsHold(before, target, windows, pid, _hwnd, _request.AcceptButton!) || !OwnerHolds(root) ||
                    !DialogHasNoCompetitors(_hwnd, target.Hwnd) || !ShellFileNameEditHolds(target, pid) ||
                    FileDialogSendText(target.Field.Hwnd, DialogEmReplaceSel, UIntPtr.Zero, fileName,
                        flags, DialogEditTimeoutMs, out _) == IntPtr.Zero)
                    return Unknown();
            }
            else
                before.Value.SetValue(fileName);

            if (!NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, _hwnd))
                return Unknown();
            windows = ElementCommands.GetProcessTopLevelWindows(_automation, pid);
            var currentOwner = windows.FirstOrDefault(window => ElementCommands.SafeHandle(window) == _hwnd);
            if (currentOwner is null || !OwnerHolds(currentOwner) ||
                ResolveFileDialog(windows, pid, _hwnd, _request.AcceptButton!, out var after) is not null ||
                after is null || !IsEnabledDialogControl(after.Button) || !DialogHasNoCompetitors(_hwnd, target.Hwnd) ||
                !FileDialogControlsHold(after, target, windows, pid, _hwnd, _request.AcceptButton!) || !OwnerHolds(currentOwner) ||
                (usesNativeEdit && (!ShellFileNameEditHolds(target, pid) || !ShellFileNameTextMatches(target.Field.Hwnd, fileName))) ||
                !after.Value.Value.TryGetValue(out var observed) || !RepresentsRequestedDialogPath(fileName, observed) ||
                !DialogHasNoCompetitors(_hwnd, target.Hwnd) ||
                !FileDialogControlsHold(after, target, windows, pid, _hwnd, _request.AcceptButton!) || !OwnerHolds(currentOwner) ||
                (usesNativeEdit && !ShellFileNameEditHolds(target, pid)) ||
                FileDialogGetOwner(target.Hwnd, DialogOwnerRelationship) != _hwnd ||
                !NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, _hwnd))
                return Unknown();

            after.Invoke.Invoke();
            return Succeeded(new JsonObject
            {
                ["completed"] = true,
                ["path"] = path,
                ["input_status"] = "acknowledged",
                ["application_outcome"] = "unconfirmed",
                // The earlier readback is not bound to the value consumed by Invoke.
                ["readback_confirmed"] = true,
                ["submit_invocation_returned"] = true,
                ["editMethod"] = usesNativeEdit ? $"replace_selection(edit id={ShellFileNameEditId} within id={ShellFileNameHostId})" :
                    target.UsesCombo ? $"set_value(id={target.FileNameHostId})" :
                    $"set_value(edit within id={target.FileNameHostId})",
                ["buttonMethod"] = "invoke(id=1)",
            });
        }
        catch (Exception)
        {
            return attempted ? Unknown() : SelectionRefusal("file-dialog-read");
        }
    }

    private static JsonObject? ResolveFileDialog(List<AutomationElement> windows, int pid, IntPtr ownerHwnd,
        string acceptName, out DialogFields? selected)
    {
        selected = null;
        AutomationElement? dialog = null;
        AutomationElement? combo = null;
        AutomationElement? field = null;
        string? fileNameHostId = null;
        IValuePattern? value = null;
        AutomationElement? button = null;
        var noMatch = "file-dialog-no-owned-modal";
        foreach (var window in windows)
        {
            var hwnd = ElementCommands.SafeHandle(window);
            if (hwnd == ownerHwnd || hwnd == IntPtr.Zero || !IsOwnedFileDialog(window, hwnd, pid, ownerHwnd)) continue;

            noMatch = "file-dialog-no-filename-combo";
            var boundary = new NativeRootBoundary(windows, window);
            // Filter discovery only. ElementHolds still follows raw parents back to the bound dialog.
            var cf = window.ConditionFactory;
            var walker = window.Automation.TreeWalkerFactory.GetCustomTreeWalker(new OrCondition(
                cf.ByControlType(ControlType.Window),
                cf.ByAutomationId(FileNameComboId),
                cf.ByAutomationId(ShellFileNameHostId),
                cf.ByControlType(ControlType.Edit),
                cf.ByAutomationId("1")));
            var pending = new Queue<(AutomationElement Element, bool InsideCombo)>();
            pending.Enqueue((window, false));
            var discovered = 1;
            AutomationElement? candidateCombo = null;
            string? candidateHostId = null;
            AutomationElement? candidateEdit = null;
            IValuePattern? editValue = null;
            var edits = 0;
            AutomationElement? submitButton = null;
            var submitCount = 0;
            while (pending.TryDequeue(out var node))
            {
                var (element, insideCombo) = node;
                if (!boundary.IsContentOfRoot(element)) continue;
                if (!element.Properties.ProcessId.TryGetValue(out var actualPid)) return SelectionRefusal("file-dialog-process");
                if (actualPid != pid) continue;
                var native = ElementCommands.SafeHandle(element);
                if (native != IntPtr.Zero && !IsDialogNativeContent(native, hwnd, pid)) continue;
                if (!element.Properties.ControlType.TryGetValue(out var type)) return SelectionRefusal("file-dialog-control-type");

                if (type == ControlType.ComboBox)
                {
                    if (!element.Properties.AutomationId.TryGetValue(out var id)) return SelectionRefusal("file-dialog-combo-id");
                    if (id == FileNameComboId || id == ShellFileNameHostId && element.ClassName == "AppControlHost")
                    {
                        if (candidateCombo is not null) return Refused(NativeUiActionContract.RefusedAmbiguous);
                        candidateCombo = element;
                        candidateHostId = id;
                        insideCombo = true;
                    }
                }
                else if (insideCombo && type == ControlType.Edit &&
                    (candidateHostId != ShellFileNameHostId ||
                        element.Properties.AutomationId.ValueOrDefault == ShellFileNameEditAutomationId && element.ClassName == "Edit") &&
                    ReadWritableDialogValue(element) is { } writable)
                {
                    candidateEdit = element;
                    editValue = writable;
                    ++edits;
                }
                else if (type == ControlType.Button && IsStandardDialogSubmit(element, native, hwnd))
                {
                    submitButton = element;
                    ++submitCount;
                }

                for (var child = walker.GetFirstChild(element); child is not null; child = walker.GetNextSibling(child))
                {
                    if (++discovered > MaximumNodes) return SelectionRefusal("file-dialog-tree-limit");
                    pending.Enqueue((child, insideCombo));
                }
            }

            if (candidateCombo is null) continue;
            noMatch = "file-dialog-no-writable-filename";
            if (edits > 1) return Refused(NativeUiActionContract.RefusedAmbiguous);
            var candidateValue = editValue ?? (candidateHostId == FileNameComboId ? ReadWritableDialogValue(candidateCombo) : null);
            if (candidateValue is null) continue;
            // A second standard dialog is ambiguous even if it has no button matching this request.
            if (dialog is not null) return Refused(NativeUiActionContract.RefusedAmbiguous);
            if (submitCount > 1)
                return Refused(NativeUiActionContract.RefusedAmbiguous);
            dialog = window;
            combo = candidateCombo;
            field = candidateEdit ?? candidateCombo;
            fileNameHostId = candidateHostId;
            value = candidateValue;
            button = submitButton;
        }

        if (dialog is null) return DialogTargetRefusal(noMatch);
        if (button is null || !DialogSubmitLabelMatches(button, acceptName))
            return DialogTargetRefusal("file-dialog-no-requested-button");
        if (!button.Patterns.Invoke.TryGetPattern(out var invoke))
            return Refused(NativeUiActionContract.RefusedPatternUnsupported);
        var dialogHwnd = ElementCommands.SafeHandle(dialog);
        var fieldControl = CaptureDialogControl(field!);
        var nativeEditThread = fileNameHostId == ShellFileNameHostId
            ? GetShellFileNameEditThread(fieldControl.Hwnd, dialogHwnd, pid) : 0;
        if (fileNameHostId == ShellFileNameHostId && nativeEditThread == 0)
            return DialogTargetRefusal("file-dialog-native-filename-edit");
        var target = new DialogTarget(dialogHwnd, NativeUiInvokeCommand.ReadRuntimeId(dialog),
            CaptureDialogControl(combo!), fieldControl, CaptureDialogControl(button),
            fileNameHostId!, ReferenceEquals(combo, field), nativeEditThread);
        selected = new DialogFields(dialog, combo!, field!, button, value!, invoke, target);
        return null;
    }

    private static JsonObject DialogTargetRefusal(string stage) => new()
    {
        ["status"] = "refused",
        ["code"] = NativeUiActionContract.RefusedTargetChanged,
        ["stage"] = stage,
    };

    private static bool FileDialogControlsHold(DialogFields fields, DialogTarget expected,
        List<AutomationElement> windows, int pid, IntPtr ownerHwnd, string acceptName) =>
        fields.Target.Hwnd == expected.Hwnd && fields.Target.UsesCombo == expected.UsesCombo &&
        fields.Target.FileNameHostId == expected.FileNameHostId &&
        fields.Target.NativeEditThread == expected.NativeEditThread &&
        IsOwnedFileDialog(fields.Root, expected.Hwnd, pid, ownerHwnd) &&
        DialogControlHolds(fields.Combo, expected.Combo, fields.Root, expected, windows, pid) &&
        (expected.UsesCombo || DialogControlHolds(fields.Field, expected.Field, fields.Root, expected, windows, pid)) &&
        DialogControlHolds(fields.Button, expected.Button, fields.Root, expected, windows, pid) &&
        IsStandardDialogSubmit(fields.Button, expected.Button.Hwnd, expected.Hwnd) &&
        DialogSubmitLabelMatches(fields.Button, acceptName);

    private static bool IsStandardDialogSubmit(AutomationElement element, IntPtr handle, IntPtr dialog) =>
        handle != IntPtr.Zero && FileDialogGetDialogItem(dialog, StandardAcceptId) == handle &&
        element.Properties.AutomationId.ValueOrDefault == "1" && element.ClassName == "Button";

    private static bool DialogSubmitLabelMatches(AutomationElement submit, string requested) =>
        submit.Properties.Name.TryGetValue(out var actual) && actual is not null && MatchesDialogButton(actual, requested);

    private static DialogControl CaptureDialogControl(AutomationElement control) =>
        new(ElementCommands.SafeHandle(control), NativeUiInvokeCommand.ReadRuntimeId(control));

    private static bool DialogControlHolds(AutomationElement control, DialogControl expected, AutomationElement root,
        DialogTarget target, List<AutomationElement> windows, int pid) =>
        ElementCommands.SafeHandle(control) == expected.Hwnd &&
        (expected.Hwnd == IntPtr.Zero || IsDialogNativeContent(expected.Hwnd, target.Hwnd, pid)) &&
        ElementHolds(root, control, pid, target.Hwnd, target.RuntimeId, expected.RuntimeId, windows);

    private static bool IsOwnedFileDialog(AutomationElement root, IntPtr hwnd, int pid, IntPtr ownerHwnd)
    {
        if (hwnd == IntPtr.Zero || hwnd == ownerHwnd || !FileDialogIsWindowVisible(hwnd) ||
            FileDialogGetOwner(hwnd, DialogOwnerRelationship) != ownerHwnd || FileDialogGetAncestor(hwnd, DialogRootAncestor) != hwnd ||
            ElementCommands.GetWindowThreadProcessId(hwnd, out var nativePid) == 0 || nativePid != (uint)pid ||
            !NativeUiInvokeCommand.IsRootBound(root, pid, hwnd)) return false;
        return ReadDialogWindowClass(hwnd) == DialogWindowClass;
    }

    private static string? ReadDialogWindowClass(IntPtr hwnd)
    {
        var name = new StringBuilder(256);
        var length = FileDialogGetClassName(hwnd, name, name.Capacity);
        return length == 0 ? null : name.ToString();
    }

    private static bool IsDialogNativeContent(IntPtr hwnd, IntPtr dialog, int pid) =>
        FileDialogGetAncestor(hwnd, DialogRootAncestor) == dialog &&
        ElementCommands.GetWindowThreadProcessId(hwnd, out var nativePid) != 0 && nativePid == (uint)pid;

    private static uint GetShellFileNameEditThread(IntPtr field, IntPtr dialog, int pid)
    {
        if (field == IntPtr.Zero || field == dialog || FileDialogGetAncestor(field, DialogRootAncestor) != dialog ||
            FileDialogGetControlId(field) != ShellFileNameEditId) return 0;
        var thread = ElementCommands.GetWindowThreadProcessId(field, out var fieldPid);
        if (thread == 0 || fieldPid != (uint)pid ||
            ElementCommands.GetWindowThreadProcessId(dialog, out var dialogPid) != thread || dialogPid != fieldPid)
            return 0;
        var name = new StringBuilder(16);
        return FileDialogGetClassName(field, name, name.Capacity) == 4 && name.ToString() == "Edit" ? thread : 0;
    }

    private static bool ShellFileNameEditHolds(DialogTarget target, int pid) =>
        target.NativeEditThread != 0 && GetShellFileNameEditThread(target.Field.Hwnd, target.Hwnd, pid) == target.NativeEditThread;

    private static bool ShellFileNameTextMatches(IntPtr hwnd, string path)
    {
        // Leave room for one extra character so a longer value cannot match through truncation.
        var text = new StringBuilder(path.Length + 2);
        return FileDialogReadText(hwnd, DialogWmGetText, new UIntPtr((uint)text.Capacity), text,
                   DialogSmtoAbortIfHung | DialogSmtoErrorOnExit, DialogEditTimeoutMs, out var copied) != IntPtr.Zero &&
               copied == new UIntPtr((uint)path.Length) && RepresentsRequestedDialogPath(path, text.ToString());
    }

    private static IValuePattern? ReadWritableDialogValue(AutomationElement element) =>
        IsEnabledDialogControl(element) && element.Patterns.Value.TryGetPattern(out var value) &&
        value.IsReadOnly.TryGetValue(out var readOnly) && !readOnly ? value : null;

    private static bool IsEnabledDialogControl(AutomationElement element) =>
        element.Properties.IsEnabled.TryGetValue(out var enabled) && enabled;

    private static bool MatchesDialogButton(string providerName, string requestedName)
    {
        if (providerName == requestedName) return true;
        if (!providerName.Contains('&')) return false;
        // Native button Names may expose the mnemonic marker. A doubled ampersand is literal.
        var name = new StringBuilder(providerName.Length);
        for (var i = 0; i < providerName.Length; ++i)
        {
            if (providerName[i] == '&')
            {
                if (i + 1 == providerName.Length || providerName[i + 1] != '&') continue;
                ++i;
            }
            name.Append(providerName[i]);
        }
        return name.ToString() == requestedName;
    }

    private static bool RepresentsRequestedDialogPath(string requested, string? observed)
    {
        if (requested == observed) return true;
        if (observed is null || requested.Length != observed.Length || requested.StartsWith(@"\\?\", StringComparison.Ordinal))
            return false;
        // Allow DOS/UNC separator spelling only. Case folding and path canonicalization
        // could disguise a different target in a case-sensitive directory or through a link.
        for (var i = 0; i < requested.Length; ++i)
        {
            if (requested[i] == observed[i]) continue;
            if (requested[i] is not ('/' or '\\') || observed[i] is not ('/' or '\\')) return false;
        }
        return true;
    }

    // Native owner chains expose confirmations even when UIA does not. A modeless sibling
    // outside the picker subtree cannot receive its addressed edit or Invoke.
    private static bool DialogHasNoCompetitors(IntPtr owner, IntPtr dialog) =>
        FileDialogIsWindowEnabled(dialog) && FileDialogEnumWindows((hwnd, _) =>
        {
            if (hwnd == owner || hwnd == dialog || !FileDialogIsWindowVisible(hwnd)) return true;
            var current = hwnd;
            for (var depth = 0; depth < 128; ++depth)
            {
                current = FileDialogGetOwner(current, DialogOwnerRelationship);
                if (current == IntPtr.Zero) return Marshal.GetLastPInvokeError() == 0;
                if (current == dialog)
                {
                    const int gwlExStyle = -20;
                    var dialogThread = ElementCommands.GetWindowThreadProcessId(dialog, out var dialogPid);
                    var popupThread = ElementCommands.GetWindowThreadProcessId(hwnd, out var popupPid);
                    return IsFileDialogTooltip(depth, (dialogThread, dialogPid), (popupThread, popupPid),
                        ReadDialogWindowClass(hwnd), GetWindowLong(hwnd, GwlStyle), GetWindowLong(hwnd, gwlExStyle));
                }
                if (current == owner) return ReadDialogWindowClass(hwnd) is not (null or DialogWindowClass);
            }
            return false;
        }, IntPtr.Zero);

    internal static bool IsFileDialogTooltip(int ownerDepth, (uint Thread, uint Process) dialog,
        (uint Thread, uint Process) popup, string? className, int style, int extendedStyle)
    {
        const int wsPopup = unchecked((int)0x80000000);
        const int wsExToolWindow = 0x80;
        return ownerDepth == 0 && dialog.Thread != 0 && dialog.Process != 0 && popup == dialog &&
            className == "tooltips_class32" && (style & wsPopup) != 0 && (extendedStyle & wsExToolWindow) != 0;
    }

    private delegate bool FileDialogWindowCallback(IntPtr hwnd, IntPtr parameter);

    [DllImport("user32.dll", EntryPoint = "EnumWindows")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool FileDialogEnumWindows(FileDialogWindowCallback callback, IntPtr parameter);

    [DllImport("user32.dll", EntryPoint = "GetWindow", SetLastError = true)]
    private static extern IntPtr FileDialogGetOwner(IntPtr hwnd, uint relationship);

    [DllImport("user32.dll", EntryPoint = "GetAncestor")]
    private static extern IntPtr FileDialogGetAncestor(IntPtr hwnd, uint flags);

    [DllImport("user32.dll", EntryPoint = "GetClassNameW", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int FileDialogGetClassName(IntPtr hwnd, StringBuilder name, int count);

    [DllImport("user32.dll", EntryPoint = "GetDlgItem", ExactSpelling = true)]
    private static extern IntPtr FileDialogGetDialogItem(IntPtr hwnd, int controlId);

    [DllImport("user32.dll", EntryPoint = "GetDlgCtrlID", ExactSpelling = true)]
    private static extern int FileDialogGetControlId(IntPtr hwnd);

    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern IntPtr FileDialogSendText(IntPtr hwnd, uint message, UIntPtr wParam, string text,
        uint flags, uint timeout, out UIntPtr result);

    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", ExactSpelling = true)]
    private static extern IntPtr FileDialogSendScalar(IntPtr hwnd, uint message, UIntPtr wParam, IntPtr lParam,
        uint flags, uint timeout, out UIntPtr result);

    [DllImport("user32.dll", EntryPoint = "SendMessageTimeoutW", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern IntPtr FileDialogReadText(IntPtr hwnd, uint message, UIntPtr wParam, [Out] StringBuilder text,
        uint flags, uint timeout, out UIntPtr result);

    [DllImport("user32.dll", EntryPoint = "IsWindowEnabled")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool FileDialogIsWindowEnabled(IntPtr hwnd);

    [DllImport("user32.dll", EntryPoint = "IsWindowVisible")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool FileDialogIsWindowVisible(IntPtr hwnd);
}
