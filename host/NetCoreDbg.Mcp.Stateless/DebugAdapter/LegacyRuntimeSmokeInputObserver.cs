using System.Runtime.InteropServices;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

/// <summary>
/// One passive input observer owned by the standalone host for an admitted smoke run. It records
/// only a sequence, the device kind and bounded observation health: no key codes, no text and no
/// pointer coordinates are read. An empty event list is observed evidence, never proof; every
/// barrier reports the observation it actually took, or refuses.
/// </summary>
public sealed class LegacyRuntimeSmokeInputSession(
    Func<string, string, bool, CancellationToken, Task<JsonObject>> window,
    Func<ValueTask> release) : IDisposable, IAsyncDisposable
{
    internal Task<JsonObject> Window(string caseId, string transitionId, bool afterAction, CancellationToken token) =>
        window(caseId, transitionId, afterAction, token);

    internal ValueTask ReleaseAsync() => release();

    public void Dispose() => release().AsTask().GetAwaiter().GetResult();

    public ValueTask DisposeAsync() => release();
}

public readonly record struct LegacyRuntimeSmokeInputOpen(LegacyRuntimeSmokeInputSession? Session, string? Failure)
{
    internal static LegacyRuntimeSmokeInputOpen Unavailable(string reason) => new(null, reason);

    internal static LegacyRuntimeSmokeInputOpen Available(LegacyRuntimeSmokeInputSession session) => new(session, null);
}

/// <summary>
/// Windows Raw Input primary observer with a session-local LASTINPUTINFO cross-check. The
/// registration, the message-only window and the pump thread live exactly as long as one smoke run
/// and are released on finish, refusal, cancellation and EOF. A low-level hook is never used: a
/// silent hook would return no events and must not pass.
/// </summary>
public sealed class LegacyRuntimeSmokeInputObserver : IDisposable
{
    private const uint RawMouse = 0, RawKeyboard = 1;
    private const ushort GenericDesktop = 0x01, MouseUsage = 0x02, KeyboardUsage = 0x06;
    private const uint RemoveRegistration = 0x00000001, InputSink = 0x00000100;
    private const uint RawInputHeaderCommand = 0x10000005;
    private const int InputDesktopInfo = 6;
    private const int MaxRecordedEvents = 64;
    private const int PumpTimeoutMs = 2000;
    private const uint Half = 0x80000000;
    private const uint FlushMessage = 0x8001;
    private const uint InputMessage = 0x00FF;
    private const uint QuitMessage = 0x0012;
    private const uint RemoveMessage = 0x0001;

    private sealed record Barrier(string Window, bool AfterAction)
    {
        public TaskCompletionSource<JsonObject> Reply { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
    }

    private readonly object _gate = new();
    private readonly JsonArray _events = new();
    private readonly TaskCompletionSource<string?> _ready = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly RawInputDevice[] _registrations = new RawInputDevice[2];
    private Thread? _pump;
    private uint _pumpThreadId;
    private Barrier? _barrier;
    private volatile bool _released;
    private string? _monitorFailure;
    private long _sequence;
    private int _pending;
    private bool _overflowed;
    private uint _lastInputTick;
    private bool _hasBeforeAction;

    private LegacyRuntimeSmokeInputObserver() { }

    internal static LegacyRuntimeSmokeInputOpen TryOpen()
    {
        if (!OperatingSystem.IsWindows())
            return LegacyRuntimeSmokeInputOpen.Unavailable("runtime input monitor requires a Windows desktop session");
        var observer = new LegacyRuntimeSmokeInputObserver();
        if (observer.Start() is { } failure)
        {
            try { observer.Dispose(); }
            catch (TimeoutException exception) { failure += $"; {exception.Message}"; }
            return LegacyRuntimeSmokeInputOpen.Unavailable(failure);
        }
        return LegacyRuntimeSmokeInputOpen.Available(
            new LegacyRuntimeSmokeInputSession(observer.Window, observer.ReleaseAsync));
    }

    private string? Start()
    {
        _pump = new Thread(Pump) { IsBackground = true, Name = "ncd-044-input-observer" };
        _pump.Start();
        return _ready.Task.Wait(PumpTimeoutMs) ? _ready.Task.Result : "input observer message pump did not start";
    }

    internal async Task<JsonObject> Window(string caseId, string transitionId, bool afterAction, CancellationToken token)
    {
        string window = afterAction ? "after_action" : "before_action";
        token.ThrowIfCancellationRequested();
        Barrier barrier;
        lock (_gate)
        {
            if (_released) return Unavailable(window, "input observer was released before this window");
            if (_pumpThreadId == 0) return Unavailable(window, "input observer message pump is not running");
            if (_barrier is not null) return Unavailable(window, "input observer already has a pending barrier");
            barrier = new Barrier(window, afterAction);
            if (!PostThreadMessageW(_pumpThreadId, FlushMessage, IntPtr.Zero, IntPtr.Zero))
                return Unavailable(window, "input observer could not post a barrier");
            _barrier = barrier;
        }

        try
        {
            return await barrier.Reply.Task.WaitAsync(TimeSpan.FromMilliseconds(PumpTimeoutMs), token).ConfigureAwait(false);
        }
        catch (TimeoutException)
        {
            return Unavailable(window, "input observer event queue stalled");
        }
    }

    private JsonObject Snapshot(Barrier barrier, IntPtr window, uint thread)
    {
        if (!PumpDesktopReceivesInput(thread))
            _monitorFailure ??= "input observer pump desktop is not receiving input";
        if (!HasActiveRegistrations(window))
            _monitorFailure ??= "input observer could not confirm its Raw Input registrations";
        if (!DrainInput(window))
            _monitorFailure ??= "input observer could not drain its Raw Input queue within the barrier bound";
        if (_monitorFailure is { } failure) return Unavailable(barrier.Window, failure);
        if (ReadLastInput() is not { } sample) return Unavailable(barrier.Window, "GetLastInputInfo failed");
        if (barrier.AfterAction && !_hasBeforeAction)
            return Unavailable(barrier.Window, "input monitor missing baseline");

        int depth = _pending;
        _pending = 0;
        uint elapsed = unchecked(sample - _lastInputTick);
        _lastInputTick = sample;
        if (!barrier.AfterAction) _hasBeforeAction = true;
        if (_overflowed) return Contaminated(barrier.Window, "input exceeded the observer's bounded record", depth);
        if (depth > 0)
            return Contaminated(barrier.Window, barrier.AfterAction
                ? "input arrived during the monitored action"
                : "input arrived before the monitored action", depth);
        if (elapsed >= Half) return Unavailable(barrier.Window, "input monitor tick regressed");
        if (elapsed != 0)
            return Unproven(barrier.Window, $"last-input tick advanced by {elapsed} ms without a reported input event");
        return Healthy(barrier.Window, depth, sample);
    }

    private JsonObject Healthy(string window, int depth, uint tick) => new()
    {
        ["status"] = "PASS",
        ["basis"] = "win32_raw_input",
        ["window"] = window,
        ["monitor"] = new JsonObject
        {
            ["events"] = Events(),
            ["sequence"] = _sequence,
            ["queue_depth"] = depth,
            ["registration"] = "active",
            ["last_input_tick_ms"] = tick,
        },
    };

    private JsonObject Contaminated(string window, string summary, int depth) => new()
    {
        ["status"] = "DIRTY",
        ["basis"] = "win32_raw_input",
        ["window"] = window,
        ["source"] = "unattributable",
        ["summary"] = summary,
        ["monitor"] = new JsonObject
        {
            ["events"] = Events(),
            ["sequence"] = _sequence,
            ["queue_depth"] = depth,
            ["registration"] = "active",
        },
    };

    private static JsonObject Unproven(string window, string reason) => new()
    {
        ["status"] = "BLOCKED",
        ["basis"] = "monitor_unobserved_input",
        ["window"] = window,
        ["reason"] = reason,
    };

    private static JsonObject Unavailable(string window, string reason) => new()
    {
        ["status"] = "BLOCKED",
        ["basis"] = "monitor_unavailable",
        ["window"] = window,
        ["reason"] = reason,
    };

    private JsonArray Events() => (JsonArray)_events.DeepClone();

    private void Pump()
    {
        uint thread = GetCurrentThreadId();
        IntPtr window = IntPtr.Zero;
        bool mouseRegistered = false, keyboardRegistered = false;
        try
        {
            // PostThreadMessage requires a queue even when release races startup.
            PeekMessageW(out _, IntPtr.Zero, 0, 0, 0);
            lock (_gate)
            {
                if (_released) return;
                _pumpThreadId = thread;
            }

            if (!PumpDesktopReceivesInput(thread))
            {
                _ready.TrySetResult("input observer pump desktop is not receiving input");
                return;
            }
            uint registered = (uint)_registrations.Length;
            if (GetRegisteredRawInputDevices(_registrations, ref registered, (uint)Marshal.SizeOf<RawInputDevice>()) != 0)
            {
                _ready.TrySetResult("input observer could not acquire exclusive Raw Input registration");
                return;
            }
            window = CreateWindowExW(0, "STATIC", "ncd-044-input-observer", 0, 0, 0, 0, 0,
                MessageWindow, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
            if (window == IntPtr.Zero)
            {
                _ready.TrySetResult($"CreateWindowExW failed for Raw Input: {Marshal.GetLastWin32Error()}");
                return;
            }
            mouseRegistered = RegisterDevice(MouseUsage, InputSink, window);
            keyboardRegistered = mouseRegistered && RegisterDevice(KeyboardUsage, InputSink, window);
            if (!keyboardRegistered)
            {
                _ready.TrySetResult($"RegisterRawInputDevices failed: {Marshal.GetLastWin32Error()}");
                return;
            }
            if (ReadLastInput() is not { } initialTick)
            {
                _ready.TrySetResult("GetLastInputInfo failed at input observer startup");
                return;
            }
            _lastInputTick = initialTick;
            _ready.TrySetResult(null);

            while (!_released && GetMessageW(out var message, IntPtr.Zero, 0, 0) > 0)
            {
                if (message.Hwnd == window && message.Message == InputMessage)
                    Record(message);
                else if (message.Hwnd == IntPtr.Zero && message.Message == FlushMessage)
                    CompleteBarrier(window, thread);
            }
        }
        finally
        {
            lock (_gate)
            {
                _pumpThreadId = 0;
                if (_barrier is { } barrier)
                    barrier.Reply.TrySetResult(Unavailable(barrier.Window, "input observer message pump stopped"));
                _barrier = null;
            }
            if (keyboardRegistered) RegisterDevice(KeyboardUsage, RemoveRegistration, IntPtr.Zero);
            if (mouseRegistered) RegisterDevice(MouseUsage, RemoveRegistration, IntPtr.Zero);
            if (window != IntPtr.Zero) DestroyWindow(window);
            _ready.TrySetResult("input observer message pump stopped during startup");
        }
    }

    private void CompleteBarrier(IntPtr window, uint thread)
    {
        Barrier? barrier;
        lock (_gate) barrier = _barrier;
        if (barrier is null) return;

        JsonObject result = Snapshot(barrier, window, thread);
        lock (_gate)
        {
            if (!ReferenceEquals(_barrier, barrier)) return;
            _barrier = null;
            barrier.Reply.TrySetResult(result);
        }
    }

    private bool DrainInput(IntPtr window)
    {
        // Posted barrier messages can overtake Raw Input, even on the same pump.
        for (int i = 0; i < MaxRecordedEvents; i++)
        {
            if (!PeekMessageW(out var message, window, InputMessage, InputMessage, RemoveMessage)) return true;
            if (message.Message == QuitMessage)
            {
                PostQuitMessage(message.WParam.ToInt32());
                return false;
            }
            if (message.Hwnd != window || message.Message != InputMessage) return false;
            Record(message);
        }
        return !PeekMessageW(out _, window, InputMessage, InputMessage, 0);
    }

    private void Record(WindowMessage message)
    {
        uint headerSize = (uint)Marshal.SizeOf<RawInputHeader>();
        uint size = headerSize;
        try
        {
            if (GetRawInputData(message.LParam, RawInputHeaderCommand, out var header, ref size, headerSize) != headerSize
                || header.Size <= headerSize || header.Type is not (RawMouse or RawKeyboard))
            {
                _monitorFailure ??= "input observer could not read a valid Raw Input header";
                return;
            }

            _sequence++;
            if (_pending < MaxRecordedEvents) _pending++;
            if (_events.Count >= MaxRecordedEvents)
            {
                _overflowed = true;
                return;
            }
            _events.Add(new JsonObject
            {
                ["sequence"] = _sequence,
                ["kind"] = header.Type == RawMouse ? "mouse" : "keyboard",
                ["source"] = "unattributable",
            });
        }
        finally
        {
            if ((message.WParam.ToInt64() & 0xFF) == 0)
                DefWindowProcW(message.Hwnd, message.Message, message.WParam, message.LParam);
        }
    }

    private static bool PumpDesktopReceivesInput(uint thread)
    {
        IntPtr desktop = GetThreadDesktop(thread);
        return desktop != IntPtr.Zero
            && GetUserObjectInformationW(desktop, InputDesktopInfo, out int receivingInput, sizeof(int), out _)
            && receivingInput != 0;
    }

    private static bool RegisterDevice(ushort usage, uint flags, IntPtr target)
    {
        var device = new RawInputDevice { UsagePage = GenericDesktop, Usage = usage, Flags = flags, Target = target };
        return RegisterRawInputDevices(in device, 1, (uint)Marshal.SizeOf<RawInputDevice>());
    }

    private bool HasActiveRegistrations(IntPtr window)
    {
        uint capacity = (uint)_registrations.Length;
        if (GetRegisteredRawInputDevices(_registrations, ref capacity, (uint)Marshal.SizeOf<RawInputDevice>())
            != _registrations.Length) return false;
        bool mouse = false, keyboard = false;
        foreach (var entry in _registrations)
        {
            if (entry.UsagePage != GenericDesktop || entry.Target != window || (entry.Flags & InputSink) == 0) continue;
            mouse |= entry.Usage == MouseUsage;
            keyboard |= entry.Usage == KeyboardUsage;
        }
        return mouse && keyboard;
    }

    private static uint? ReadLastInput()
    {
        var info = new LastInputInfo { Size = (uint)Marshal.SizeOf<LastInputInfo>() };
        return GetLastInputInfo(ref info) ? info.Tick : null;
    }

    private ValueTask ReleaseAsync()
    {
        Release();
        return ValueTask.CompletedTask;
    }

    public void Dispose() => Release();

    private void Release()
    {
        lock (_gate)
        {
            if (_released) return;
            _released = true;
            if (_barrier is { } barrier)
                barrier.Reply.TrySetResult(Unavailable(barrier.Window, "input observer was released during this window"));
            _barrier = null;
            if (_pumpThreadId != 0) PostThreadMessageW(_pumpThreadId, QuitMessage, IntPtr.Zero, IntPtr.Zero);
        }
        if (_pump?.Join(PumpTimeoutMs) == false)
            throw new TimeoutException("input observer shutdown could not be confirmed");
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct RawInputHeader
    {
        public uint Type;
        public uint Size;
        public IntPtr Device;
        public IntPtr WParam;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct RawInputDevice
    {
        public ushort UsagePage;
        public ushort Usage;
        public uint Flags;
        public IntPtr Target;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct LastInputInfo
    {
        public uint Size;
        public uint Tick;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct WindowMessage
    {
        public IntPtr Hwnd;
        public uint Message;
        public IntPtr WParam;
        public IntPtr LParam;
        public uint Time;
        public int X;
        public int Y;
        public uint Private;
    }

    private static readonly IntPtr MessageWindow = new(-3);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool RegisterRawInputDevices(in RawInputDevice device, uint count, uint size);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern uint GetRegisteredRawInputDevices([Out] RawInputDevice[] devices, ref uint count, uint size);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern uint GetRawInputData(IntPtr input, uint command, out RawInputHeader data, ref uint size,
        uint headerSize);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool GetLastInputInfo(ref LastInputInfo info);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateWindowExW(uint extendedStyle, string className, string windowName, uint style,
        int x, int y, int width, int height, IntPtr parent, IntPtr menu, IntPtr instance, IntPtr parameter);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool DestroyWindow(IntPtr window);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr GetThreadDesktop(uint thread);

    [DllImport("user32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool GetUserObjectInformationW(IntPtr handle, int index, out int info, uint length,
        out uint required);

    [DllImport("user32.dll", ExactSpelling = true)]
    private static extern IntPtr DefWindowProcW(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern void PostQuitMessage(int exitCode);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool PostThreadMessageW(uint thread, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern int GetMessageW(out WindowMessage message, IntPtr window, uint min, uint max);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool PeekMessageW(out WindowMessage message, IntPtr window, uint min, uint max, uint remove);

    [DllImport("kernel32.dll")]
    private static extern uint GetCurrentThreadId();
}
