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
    private const int Mouse = 0, Keyboard = 1;
    private const int MaxRecordedEvents = 64;
    private const int PumpTimeoutMs = 2000;
    private const uint Half = 0x80000000;
    private const uint FlushMessage = 0x8001;
    private const uint InputMessage = 0x00FF;
    private const uint QuitMessage = 0x0012;

    private readonly object _gate = new();
    private readonly JsonArray _events = new();
    private readonly ManualResetEventSlim _ready = new(false);
    private readonly ManualResetEventSlim _flushed = new(false);
    private IntPtr _window;
    private Thread? _pump;
    private uint _pumpThreadId;
    private string? _startupFailure;
    private long _sequence;
    private int _pending;
    private bool _overflowed;
    private uint _lastInputTick;
    private bool _hasBaseline;
    private bool _released;

    private LegacyRuntimeSmokeInputObserver() { }

    internal static LegacyRuntimeSmokeInputOpen TryOpen()
    {
        if (!OperatingSystem.IsWindows())
            return LegacyRuntimeSmokeInputOpen.Unavailable("runtime input monitor requires a Windows desktop session");
        if (!InputDesktopAvailable())
            return LegacyRuntimeSmokeInputOpen.Unavailable("no interactive input desktop is attached to this process");
        var observer = new LegacyRuntimeSmokeInputObserver();
        if (observer.Start() is { } failure)
        {
            observer.Dispose();
            return LegacyRuntimeSmokeInputOpen.Unavailable(failure);
        }
        return LegacyRuntimeSmokeInputOpen.Available(
            new LegacyRuntimeSmokeInputSession(observer.Window, observer.ReleaseAsync));
    }

    private string? Start()
    {
        _pump = new Thread(Pump) { IsBackground = true, Name = "ncd-044-input-observer" };
        _pump.Start();
        return _ready.Wait(PumpTimeoutMs) ? _startupFailure : "input observer message pump did not start";
    }

    internal async Task<JsonObject> Window(string caseId, string transitionId, bool afterAction, CancellationToken token)
    {
        string window = afterAction ? "after_action" : "before_action";
        if (_released) return Unavailable(window, "input observer was released before this window");
        if (_pump is not { IsAlive: true }) return Unavailable(window, "input observer message pump is not running");
        int depth = await FlushAsync().ConfigureAwait(false);
        if (depth < 0) return Unavailable(window, "input observer event queue stalled");
        token.ThrowIfCancellationRequested();
        if (ReadLastInput() is not { } sample) return Unavailable(window, "GetLastInputInfo failed");

        // `depth` is the number of device events observed since the previous barrier.
        int pending = depth;

        if (!afterAction)
        {
            uint moved = _hasBaseline ? Delta(_lastInputTick, sample) : 0;
            _lastInputTick = sample;
            _hasBaseline = true;
            if (moved >= Half) return Unavailable(window, "input monitor tick regressed");
            if (moved != 0)
                return Contaminated(window, "Windows last-input tick advanced between monitored windows",
                    depth, "global_input", null);
            if (_overflowed) return Contaminated(window, "input exceeded the observer's bounded record", depth, "physical", null);
            if (pending > 0) return Contaminated(window, "input arrived before the monitored action", depth, "physical", null);
            return Healthy(window, depth, sample);
        }

        if (!_hasBaseline) return Unavailable(window, "input monitor missing baseline");
        uint elapsed = Delta(_lastInputTick, sample);
        _lastInputTick = sample;
        if (elapsed >= Half) return Unavailable(window, "input monitor tick regressed");
        if (_overflowed) return Contaminated(window, "input exceeded the observer's bounded record", depth, "physical", null);
        if (pending > 0) return Contaminated(window, "input arrived during the monitored action", depth, "physical", null);
        if (elapsed != 0)
            // A moved timestamp with no reported device event is unproven, not an attributed event.
            return Unproven(window, $"last-input tick advanced by {elapsed} ms without a reported input event");
        return Healthy(window, depth, sample);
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

    private JsonObject Contaminated(string window, string summary, int depth, string source, string? eventSource) => new()
    {
        ["status"] = "DIRTY",
        ["basis"] = "win32_raw_input",
        ["window"] = window,
        ["source"] = source,
        ["summary"] = summary,
        ["monitor"] = new JsonObject
        {
            ["events"] = eventSource is null
                ? Events()
                : new JsonArray(new JsonObject { ["kind"] = "unattributed", ["source"] = eventSource }),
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

    private JsonArray Events()
    {
        lock (_gate)
        {
            var copy = new JsonArray();
            foreach (var item in _events) copy.Add(item?.DeepClone());
            return copy;
        }
    }

    private async Task<int> FlushAsync()
    {
        uint thread;
        lock (_gate) thread = _pumpThreadId;
        if (thread == 0) return -1;
        _flushed.Reset();
        if (!PostThreadMessageW(thread, FlushMessage, IntPtr.Zero, IntPtr.Zero)) return -1;
        bool drained = await Task.Run(() => _flushed.Wait(PumpTimeoutMs)).ConfigureAwait(false);
        if (!drained) return -1;
        lock (_gate)
        {
            // The returned depth is the number of device events observed since the previous barrier.
            int observed = _pending;
            _pending = 0;
            return observed;
        }
    }

    private void Pump()
    {
        _pumpThreadId = GetCurrentThreadId();
        // Force the thread message queue before the first barrier can post to it.
        PeekMessageW(out _, IntPtr.Zero, 0, 0, 0);
        _window = CreateWindowExW(0, "STATIC", "ncd-044-input-observer", 0, 0, 0, 0, 0,
            MessageWindow, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
        if (_window == IntPtr.Zero)
        {
            _startupFailure = $"CreateWindowExW failed for Raw Input: {Marshal.GetLastWin32Error()}";
            _ready.Set();
            return;
        }
        var devices = new[]
        {
            new RawInputDevice { UsagePage = 0x01, Usage = 0x02, Flags = 0x00000100, Target = _window },
            new RawInputDevice { UsagePage = 0x01, Usage = 0x06, Flags = 0x00000100, Target = _window },
        };
        if (!RegisterRawInputDevices(devices, (uint)devices.Length, (uint)Marshal.SizeOf<RawInputDevice>()))
        {
            _startupFailure = $"RegisterRawInputDevices failed: {Marshal.GetLastWin32Error()}";
            _ready.Set();
            return;
        }
        _ready.Set();
        try
        {
            while (GetMessageW(out var message, IntPtr.Zero, 0, 0) > 0)
            {
                if (message.Message == FlushMessage) _flushed.Set();
                else if (message.Message == InputMessage) Record(message.LParam);
            }
        }
        finally
        {
            var remove = new[]
            {
                new RawInputDevice { UsagePage = 0x01, Usage = 0x02, Flags = 0x00000001, Target = IntPtr.Zero },
                new RawInputDevice { UsagePage = 0x01, Usage = 0x06, Flags = 0x00000001, Target = IntPtr.Zero },
            };
            RegisterRawInputDevices(remove, (uint)remove.Length, (uint)Marshal.SizeOf<RawInputDevice>());
            if (_window != IntPtr.Zero) DestroyWindow(_window);
            _window = IntPtr.Zero;
        }
    }

    private void Record(IntPtr handle)
    {
        uint size = 0;
        uint header = (uint)Marshal.SizeOf<RawInputHeader>();
        if (GetRawInputData(handle, 0x10000003, IntPtr.Zero, ref size, header) == uint.MaxValue || size < header) return;
        IntPtr buffer = Marshal.AllocHGlobal((int)size);
        try
        {
            uint read = size;
            if (GetRawInputData(handle, 0x10000003, buffer, ref read, header) == uint.MaxValue) return;
            int type = Marshal.ReadInt32(buffer, 0);
            int kind = type switch { 0 => Mouse, 1 => Keyboard, _ => -1 };
            lock (_gate)
            {
                _sequence++;
                if (kind < 0) return;
                if (_events.Count >= MaxRecordedEvents) { _overflowed = true; return; }
                if (_pending < MaxRecordedEvents) _pending++;
                // Only the device kind is retained: no key code, text or pointer coordinate is read.
                _events.Add(new JsonObject
                {
                    ["sequence"] = _sequence,
                    ["kind"] = kind == Mouse ? "mouse" : "keyboard",
                    ["source"] = "physical",
                });
            }
        }
        finally { Marshal.FreeHGlobal(buffer); }
    }

    private static bool InputDesktopAvailable()
    {
        var desktop = OpenInputDesktop(0, false, 0x0001);
        if (desktop == IntPtr.Zero) return false;
        CloseDesktop(desktop);
        return true;
    }

    private static uint? ReadLastInput()
    {
        var info = new LastInputInfo { Size = (uint)Marshal.SizeOf<LastInputInfo>() };
        return GetLastInputInfo(ref info) ? info.Tick : null;
    }

    private static uint Delta(uint start, uint end) => end - start;

    private async ValueTask ReleaseAsync()
    {
        Release();
        await ValueTask.CompletedTask.ConfigureAwait(false);
    }

    public void Dispose() => Release();

    private void Release()
    {
        if (_released) return;
        _released = true;
        if (OperatingSystem.IsWindows())
        {
            uint thread;
            lock (_gate) thread = _pumpThreadId;
            if (thread != 0) PostThreadMessageW(thread, QuitMessage, IntPtr.Zero, IntPtr.Zero);
            _pump?.Join(PumpTimeoutMs);
        }
        _ready.Dispose();
        _flushed.Dispose();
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
    }

    private static readonly IntPtr MessageWindow = new(-3);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool RegisterRawInputDevices(RawInputDevice[] devices, uint count, uint size);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern uint GetRawInputData(IntPtr input, uint command, IntPtr data, ref uint size, uint headerSize);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool GetLastInputInfo(ref LastInputInfo info);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateWindowExW(uint extendedStyle, string className, string windowName, uint style,
        int x, int y, int width, int height, IntPtr parent, IntPtr menu, IntPtr instance, IntPtr parameter);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool DestroyWindow(IntPtr window);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool CloseDesktop(IntPtr desktop);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool PostThreadMessageW(uint thread, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern int GetMessageW(out WindowMessage message, IntPtr window, uint min, uint max);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool PeekMessageW(out WindowMessage message, IntPtr window, uint min, uint max, uint remove);

    [DllImport("kernel32.dll")]
    private static extern uint GetCurrentThreadId();
}
