using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Interop;
using System.Windows.Threading;
using Microsoft.Win32;
using NativeDiscoveryFixture;

namespace ProviderAttachFixture;

internal sealed class FileDialogScene
{
    private const uint GwOwner = 4;
    private const uint WmClose = 0x0010;

    private readonly Window _owner;
    private readonly IntPtr _ownerHandle;
    private Window? _alternateOwner;
    private IntPtr _alternateOwnerHandle;
    private IntPtr DialogOwnerHandle => _alternateOwner is null ? _ownerHandle : _alternateOwnerHandle;
    private readonly uint _threadId;
    private readonly string _scratch;
    private readonly string _directory;
    private readonly string _inputPath;
    private readonly string _outputPath;
    private readonly bool _decoy;
    private bool _cancelPendingOpen;
    private readonly Action _openModelessSibling;
    private readonly Func<Window?> _modelessSibling;
    private readonly string _processStartTicks = DiscoveryContract.ProcessStartTicks();
    private readonly DiscoveryObservationWriter _writer;
    private readonly DispatcherTimer _timer;

    private FileStream? _input;
    private LiteralPromptOpenFile? _literalInput;
    private bool _useLiteralInput;
    private string? _literalInputSha256;
    private long _sequence;
    private long _generation;
    private long? _openSeq;
    private long? _closeSeq;
    private string? _kind;
    private string _phase = "idle";
    private string? _expectedPath;
    private IntPtr _dialogHandle;
    private bool _dialogVisible;
    private bool? _dialogResult;
    private int _fileOkCount;
    private string? _editStateHash;
    private bool _dialogDestroyed;
    private bool _closePosted;
    private bool _fileOkClosePosted;
    private string? _fileOkRejectedPath;
    private string? _outcome;
    private string? _acceptedPath;
    private string? _returnedPath;
    private string? _markerRead;
    private string? _markerWritten;
    private string? _commandError;
    private string? _error;
    private Action? _afterStop;

    internal FileDialogScene(Window owner, string scratch, bool decoy, Action openModelessSibling, Func<Window?> modelessSibling)
    {
        _openModelessSibling = openModelessSibling;
        _modelessSibling = modelessSibling;
        _owner = owner;
        _ownerHandle = new WindowInteropHelper(owner).Handle;
        _threadId = GetWindowThreadProcessId(_ownerHandle, out _);
        _scratch = scratch;
        _decoy = decoy;
        _directory = Path.Combine(scratch, FileDialogContract.DataDirectory);
        _inputPath = Path.Combine(_directory, FileDialogContract.InputFile);
        _outputPath = Path.Combine(_directory, FileDialogContract.OutputFile);
        _writer = new DiscoveryObservationWriter(scratch, FileDialogContract.ObservationFile(decoy));
        _timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(DiscoveryContract.PollIntervalMilliseconds) };
        _timer.Tick += OnTick;
        if (!IsOrdinaryDirectory(scratch))
        {
            Console.Error.WriteLine("File-dialog witness requires an ordinary run-owned scratch directory.");
            return;
        }

        try
        {
            Directory.CreateDirectory(_directory);
            if (!IsOrdinaryDirectory(_directory))
                throw new IOException("The dialog work directory is not an ordinary directory.");

            // Keep the fixture-created file open without sharing write or delete access.
            _input = new FileStream(_inputPath, FileMode.CreateNew, FileAccess.ReadWrite, FileShare.Read);
            _input.Write(Encoding.UTF8.GetBytes(FileDialogContract.InputMarker));
            _input.Flush();
            using var initial = new FileStream(Path.Combine(_directory, FileDialogContract.InitialFile),
                FileMode.CreateNew, FileAccess.Write, FileShare.Read);
            if (!decoy && Environment.GetEnvironmentVariable(LiteralPromptOpenFile.NonceVariable) is { } nonce)
                _literalInput = LiteralPromptOpenFile.Attach(nonce, scratch);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            _input?.Dispose();
            _input = null;
            _error = $"marker_setup_failed:{error.GetType().Name}";
        }

        Publish();
        _timer.Start();
    }

    internal void StopThen(Action finish)
    {
        _afterStop = finish;
        if (_phase is not ("opening" or "open"))
            Stop();
    }

    private void Stop()
    {
        _timer.Stop();
        _input?.Dispose();
        _alternateOwner?.Close();
        _afterStop?.Invoke();
    }

    private void OnTick(object? sender, EventArgs args)
    {
        if (_phase is "opening" or "open")
        {
            var candidate = FindDialog();
            _dialogVisible = candidate != IntPtr.Zero && (_dialogHandle == IntPtr.Zero || _dialogHandle == candidate);
            if (_dialogVisible)
            {
                _dialogHandle = candidate;
                _phase = "open";
            }
        }

        if (_afterStop is not null)
        {
            if (_dialogVisible && !_closePosted)
                TryClose();
            return;
        }

        if (!IsOrdinaryDirectory(_scratch))
            return;
        if (FileDialogContract.TryRead(_scratch, _decoy, _sequence) is { } command)
        {
            _sequence = command.Sequence;
            _commandError = null;
            switch (command.Action)
            {
                case FileDialogContract.Open:
                case FileDialogContract.VetoOpen:
                case FileDialogContract.Save:
                    QueueDialog(command);
                    break;
                case FileDialogContract.OpenModelessSibling:
                    _openModelessSibling();
                    break;
                case FileDialogContract.OpenAlternate:
                    if (_alternateOwner is not null || _phase != "idle")
                    {
                        _commandError = "alternate_owner_requires_an_idle_scene";
                        break;
                    }
                    _alternateOwner = new Window { Title = "Discovery Alternate File Owner", Width = 410, Height = 260 };
                    _alternateOwner.Show();
                    _alternateOwnerHandle = new WindowInteropHelper(_alternateOwner).Handle;
                    QueueDialog(command);
                    break;
                case FileDialogContract.CloseOriginalOwner:
                    if (_alternateOwner is null || !_dialogVisible || !IsWindow(_ownerHandle))
                        _commandError = "original_owner_or_alternate_picker_not_live";
                    else
                        _owner.Close();
                    break;
                case FileDialogContract.Sample:
                    _editStateHash = _dialogVisible ? ReadEditState() : null;
                    break;
                case FileDialogContract.Close:
                    if (TryClose())
                        _closeSeq = command.Sequence;
                    else
                        _commandError = "no_unique_owned_dialog_to_close";
                    break;
            }
        }
        Publish();
    }

    private void QueueDialog(DiscoveryCommand command)
    {
        if (_phase is "opening" or "open" || _dialogVisible)
        {
            _commandError = "dialog_already_open";
            return;
        }
        if (_input is null || !IsOrdinaryDirectory(_directory))
        {
            _commandError = "marker_setup_unavailable";
            return;
        }

        ++_generation;
        _openSeq = command.Sequence;
        _closeSeq = null;
        _kind = command.Action == FileDialogContract.Save ? "save" : "open";
        _cancelPendingOpen = command.Action == FileDialogContract.VetoOpen;
        _useLiteralInput = _literalInput is not null && _alternateOwner is null &&
            command.Action == FileDialogContract.Open;
        _literalInputSha256 = null;
        _expectedPath = _useLiteralInput ? LiteralPromptOpenFile.Path : _kind == "open" ? _inputPath : _outputPath;
        _dialogHandle = IntPtr.Zero;
        _dialogVisible = false;
        _dialogResult = null;
        _fileOkCount = 0;
        _editStateHash = null;
        _dialogDestroyed = false;
        _closePosted = false;
        _fileOkClosePosted = false;
        _fileOkRejectedPath = null;
        _outcome = _acceptedPath = _returnedPath = _markerRead = _markerWritten = _error = null;
        _phase = "opening";
        // Let the command tick return so the same dispatcher can publish inside the native dialog's modal loop.
        _owner.Dispatcher.BeginInvoke(new Action(ShowDialog));
    }

    private void ShowDialog()
    {
        try
        {
            if (_afterStop is not null)
            {
                _outcome = "error";
                _error = "stopped_before_showing_dialog";
                return;
            }

            FileDialog dialog = _kind == "open"
                ? new OpenFileDialog()
                : new SaveFileDialog { CreateTestFile = false, OverwritePrompt = false };
            var navigationRoot = _directory;
            if (_useLiteralInput)
            {
                _literalInput!.ValidatePath();
                navigationRoot = Path.GetDirectoryName(LiteralPromptOpenFile.Path)!;
            }
            dialog.Title = FileDialogContract.Title;
            dialog.InitialDirectory = navigationRoot;
            dialog.DefaultDirectory = navigationRoot;
            dialog.RootDirectory = navigationRoot;
            dialog.FileName = FileDialogContract.InitialFile;
            dialog.AddToRecent = false;
            dialog.AddExtension = false;
            dialog.CheckFileExists = false;
            dialog.CheckPathExists = false;
            dialog.DereferenceLinks = false;
            dialog.ValidateNames = false;
            dialog.FileOk += (_, args) =>
            {
                ++_fileOkCount;
                if (!_cancelPendingOpen)
                    return;

                args.Cancel = true;
                if (_fileOkCount != 1)
                    return;

                _fileOkRejectedPath = dialog.FileName;
                // Post the close so the shell gets the FileOk veto before handling WM_CLOSE.
                _fileOkClosePosted = TryClose();
            };
            _dialogResult = dialog.ShowDialog(_alternateOwner ?? _owner);

            _dialogDestroyed = _dialogHandle != IntPtr.Zero && !IsWindow(_dialogHandle);
            if (!_dialogDestroyed)
            {
                _outcome = "error";
                _error = "dialog_lifetime_not_observed";
                return;
            }
            if (_dialogResult != true)
            {
                _outcome = _closePosted ? "closed" : "canceled";
                return;
            }

            _returnedPath = dialog.FileName;
            var accepted = FileDialogContract.CanonicalMatch(_returnedPath, _expectedPath!);
            if (accepted is null)
            {
                _outcome = "rejected";
                _error = "unexpected_returned_path";
                return;
            }
            if (!IsOrdinaryDirectory(_scratch) || !IsOrdinaryDirectory(_directory))
                throw new IOException("The fixture scratch directory changed.");

            if (_useLiteralInput)
            {
                (_markerRead, _literalInputSha256) = _literalInput!.Read(accepted);
            }
            else if (_kind == "open")
            {
                _input!.Position = 0;
                using var reader = new StreamReader(_input, Encoding.UTF8, leaveOpen: true);
                var marker = reader.ReadToEnd();
                if (marker != FileDialogContract.InputMarker)
                    throw new IOException("The Open marker changed.");
                _markerRead = marker;
            }
            else
            {
                using (var output = new FileStream(accepted, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                    output.Write(Encoding.UTF8.GetBytes(FileDialogContract.OutputMarker));
                _markerWritten = FileDialogContract.OutputMarker;
            }
            _acceptedPath = accepted;
            _outcome = "accepted";
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or InvalidOperationException or COMException)
        {
            _outcome = "error";
            _error = $"dialog_or_marker_failed:{error.GetType().Name}";
        }
        finally
        {
            _phase = "closed";
            _dialogVisible = _dialogHandle != IntPtr.Zero && MatchesOwnedDialog(_dialogHandle);
            Publish();
            if (_afterStop is not null)
                Stop();
        }
    }

    private bool TryClose()
    {
        if (_phase != "open" || _closePosted || _dialogHandle == IntPtr.Zero || FindDialog() != _dialogHandle)
            return false;
        _closePosted = PostMessageW(_dialogHandle, WmClose, IntPtr.Zero, IntPtr.Zero);
        return _closePosted;
    }

    private static bool IsOrdinaryDirectory(string path)
    {
        try
        {
            return (File.GetAttributes(path) & (FileAttributes.Directory | FileAttributes.ReparsePoint)) == FileAttributes.Directory;
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            return false;
        }
    }

    private IntPtr FindDialog()
    {
        if (_threadId == 0)
            return IntPtr.Zero;
        var match = IntPtr.Zero;
        EnumThreadWindows(_threadId, (handle, _) =>
        {
            if (!MatchesOwnedDialog(handle))
                return true;
            if (match != IntPtr.Zero)
            {
                match = IntPtr.Zero;
                return false;
            }
            match = handle;
            return true;
        }, IntPtr.Zero);
        return match;
    }

    private bool MatchesOwnedDialog(IntPtr handle)
    {
        if (!IsWindowVisible(handle) || GetWindow(handle, GwOwner) != DialogOwnerHandle ||
            GetWindowThreadProcessId(handle, out var pid) != _threadId || pid != (uint)Environment.ProcessId)
            return false;
        var text = new StringBuilder(64);
        if (GetClassNameW(handle, text, text.Capacity) == 0 || text.ToString() != "#32770")
            return false;
        return GetWindowTextW(handle, text, text.Capacity) != 0 && text.ToString() == FileDialogContract.Title;
    }

    private string? ReadEditState()
    {
        var edits = new List<string>();
        EnumChildWindows(_dialogHandle, (handle, _) =>
        {
            if (!IsWindowVisible(handle) || GetWindowThreadProcessId(handle, out var pid) != _threadId ||
                pid != (uint)Environment.ProcessId)
                return true;
            var className = new StringBuilder(64);
            if (GetClassNameW(handle, className, className.Capacity) == 0 || className.ToString() != "Edit")
                return true;
            var text = new StringBuilder(GetWindowTextLengthW(handle) + 1);
            var length = GetWindowTextW(handle, text, text.Capacity);
            edits.Add($"{DiscoveryContract.HandleText(handle)}:{length}:{text}");
            return true;
        }, IntPtr.Zero);
        if (edits.Count == 0)
            return null;
        edits.Sort(StringComparer.Ordinal);
        return Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(string.Join("\n", edits)))).ToLowerInvariant();
    }

    private void Publish()
    {
        if (!IsOrdinaryDirectory(_scratch))
            return;
        var sibling = _modelessSibling();
        var siblingHandle = sibling is null ? IntPtr.Zero : new WindowInteropHelper(sibling).Handle;
        var observation = new JsonObject
        {
            ["schemaVersion"] = 1,
            ["seq"] = _sequence,
            ["pid"] = Environment.ProcessId,
            ["processStartTicks"] = _processStartTicks,
            ["role"] = _decoy ? "decoy" : "main",
            ["phase"] = _phase,
            ["generation"] = _generation,
            ["openSeq"] = _openSeq,
            ["kind"] = _kind,
            ["title"] = FileDialogContract.Title,
            ["ownerHandle"] = DiscoveryContract.HandleText(DialogOwnerHandle),
            ["dialogHandle"] = _dialogHandle == IntPtr.Zero ? null : DiscoveryContract.HandleText(_dialogHandle),
            ["dialogVisible"] = _dialogVisible,
            ["modelessSiblingHandle"] = siblingHandle != IntPtr.Zero && IsWindowVisible(siblingHandle) &&
                GetWindow(siblingHandle, GwOwner) == _ownerHandle ? DiscoveryContract.HandleText(siblingHandle) : null,
            ["dialogResult"] = _dialogResult,
            ["fileOkCount"] = _fileOkCount,
            ["pendingCancel"] = _cancelPendingOpen && _kind == "open"
                ? new JsonObject { ["rejectedPath"] = _fileOkRejectedPath, ["closePosted"] = _fileOkClosePosted }
                : null,
            ["editStateHash"] = _editStateHash,
            ["dialogDestroyed"] = _dialogDestroyed,
            ["expectedPath"] = _expectedPath,
            ["openPath"] = _inputPath,
            ["savePath"] = _outputPath,
            ["outcome"] = _outcome,
            ["acceptedPath"] = _acceptedPath,
            ["returnedPath"] = _returnedPath,
            ["markerRead"] = _markerRead,
            ["markerWritten"] = _markerWritten,
            ["closeSeq"] = _closeSeq,
            ["commandError"] = _commandError,
            ["error"] = _error,
        };
        if (_useLiteralInput)
        {
            observation["literalFileIdentity"] = _literalInput!.Identity;
            observation["literalReadSha256"] = _literalInputSha256;
        }
        if (_alternateOwner is not null)
        {
            using var process = Process.GetCurrentProcess();
            observation["originalOwnerHandle"] = DiscoveryContract.HandleText(_ownerHandle);
            observation["originalOwnerDestroyed"] = !IsWindow(_ownerHandle);
            observation["processMainHandle"] = DiscoveryContract.HandleText(process.MainWindowHandle);
        }
        _writer.Write(observation);
    }

    private delegate bool EnumWindowCallback(IntPtr handle, IntPtr parameter);

    [DllImport("user32.dll")] private static extern bool EnumThreadWindows(uint threadId, EnumWindowCallback callback, IntPtr parameter);
    [DllImport("user32.dll")] private static extern bool EnumChildWindows(IntPtr parent, EnumWindowCallback callback, IntPtr parameter);
    [DllImport("user32.dll")] private static extern bool IsWindow(IntPtr handle);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr handle);
    [DllImport("user32.dll")] private static extern IntPtr GetWindow(IntPtr handle, uint command);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr handle, out uint processId);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)] private static extern int GetClassNameW(IntPtr handle, StringBuilder value, int capacity);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)] private static extern int GetWindowTextW(IntPtr handle, StringBuilder value, int capacity);
    [DllImport("user32.dll", ExactSpelling = true)] private static extern int GetWindowTextLengthW(IntPtr handle);
    [DllImport("user32.dll", ExactSpelling = true)] private static extern bool PostMessageW(IntPtr handle, uint message, IntPtr wParam, IntPtr lParam);
}
