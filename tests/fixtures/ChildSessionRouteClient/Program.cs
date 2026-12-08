using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text.Json;
using System.Windows.Forms;

// First-attempt route for a distinct Remote Desktop child session. This program changes
// no machine setting: it refuses to run unless the host already enabled child sessions,
// requires that no child session exists, connects through the stock Remote Desktop ActiveX
// control with the credential-free ConnectToChildSession property, writes the connected
// marker, and holds that connection until the host signals stop or closes stdin. It sends no input
// and supplies no credentials.
internal static class Program
{
    private const string ControlClass = "{8B918B82-7985-4C24-89DF-C33AD2BBFBCD}";
    private const string ChildProperty = "ConnectToChildSession";

    [STAThread]
    private static int Main(string[] args)
    {
        var evidence = new Dictionary<string, object?>
        {
            ["sourceSha"] = Environment.GetEnvironmentVariable("GITHUB_SHA"),
            ["run"] = Environment.GetEnvironmentVariable("GITHUB_RUN_ID"),
            ["attempt"] = Environment.GetEnvironmentVariable("GITHUB_RUN_ATTEMPT"),
            ["controlClass"] = ControlClass,
            ["childProperty"] = ChildProperty,
            ["inputSent"] = false,
            ["credentialsSupplied"] = false,
            ["status"] = "NOT_STARTED",
        };
        var code = 1;
        string? output = null;
        try
        {
            if (args.Length != 6 || !Console.IsInputRedirected || !Equals(evidence["attempt"], "1"))
            {
                evidence["status"] = "ARGUMENTS_INVALID";
                return 2;
            }

            output = Path.GetFullPath(args[0]);
            var connectedMarker = Path.GetFullPath(args[1]);
            var stopFile = Path.GetFullPath(args[2]);
            if (!int.TryParse(args[3], out var parentSession) || parentSession <= 0)
            {
                evidence["status"] = "PARENT_SESSION_INVALID";
                return 2;
            }

            if (!Guid.TryParseExact(args[5], "N", out var markerId))
                throw new RouteFailure("MARKER_ID_INVALID");
            evidence["parentSession"] = parentSession;
            evidence["connectedMarker"] = connectedMarker;
            evidence["markerId"] = markerId.ToString("N");
            evidence["stopFile"] = stopFile;

            var input = Task.Run(() => Console.Read());
            bool StopRequested() => File.Exists(stopFile) || input.IsCompleted;
            if (StopRequested()) throw new RouteFailure("STOP_REQUESTED_BEFORE_ACTIVATION");
            if (File.Exists(connectedMarker)) throw new RouteFailure("MARKER_PRESENT");

            using (var identity = WindowsIdentity.GetCurrent())
            {
                var sid = identity.User?.Value;
                if (sid is null || sid != args[4]) throw new RouteFailure("PARENT_IDENTITY_MISMATCH");
                evidence["parentSid"] = sid;
                evidence["parentUserName"] = Environment.UserName;
            }

            using (var process = Process.GetCurrentProcess())
            {
                evidence["clientSession"] = process.SessionId;
                evidence["clientPid"] = process.Id;
                evidence["clientStartTicks"] = process.StartTime.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture);
                if (process.SessionId != parentSession) throw new RouteFailure("SESSION_MISMATCH");
            }

            if (!Wts.WTSIsChildSessionsEnabled(out var enabled))
            {
                evidence["featureError"] = Marshal.GetLastPInvokeError();
                throw new RouteFailure("FEATURE_READ_FAILED");
            }
            evidence["featureEnabled"] = enabled;
            if (!enabled) throw new RouteFailure("FEATURE_DISABLED");

            RequireChildAbsent(evidence);

            using var form = new Form
            {
                Text = "NCD-032 child session route",
                StartPosition = FormStartPosition.Manual,
                Location = new Point(-32000, -32000),
                Size = new Size(800, 600),
                ShowInTaskbar = false,
                FormBorderStyle = FormBorderStyle.None,
            };
            var host = new RdpControlHost { Dock = DockStyle.Fill };
            form.Controls.Add(host);
            form.Show();
            host.CreateControl();

            var activation = Stopwatch.StartNew();
            IMsRdpExtendedSettings? settings = null;
            IMsTscAxClient? client = null;
            while (activation.Elapsed < TimeSpan.FromSeconds(30) && client is null)
            {
                if (StopRequested()) throw new RouteFailure("STOP_REQUESTED_DURING_ACTIVATION");
                Application.DoEvents();
                if (host.Client is { } instance)
                {
                    if (instance is IMsRdpExtendedSettings extended) settings = extended;
                    if (instance is IMsTscAxClient typed) client = typed;
                }
                Thread.Sleep(100);
            }
            if (client is null) throw new RouteFailure("CLIENT_INTERFACE_UNAVAILABLE");
            if (settings is null) throw new RouteFailure("EXTENDED_SETTINGS_UNAVAILABLE");

            // The control is only writable once it is in the running state; AxHost reports that
            // with InvalidActiveXStateException, so the first write is retried until it lands.
            object requested = true;
            object? readback;
            var activationDeadline = Environment.TickCount64 + 30000;
            while (true)
            {
                if (StopRequested()) throw new RouteFailure("STOP_REQUESTED_DURING_ACTIVATION");
                try
                {
                    settings.SetProperty(ChildProperty, ref requested);
                    readback = settings.GetProperty(ChildProperty);
                    break;
                }
                catch (AxHost.InvalidActiveXStateException)
                {
                    if (Environment.TickCount64 > activationDeadline)
                        throw new RouteFailure("CONTROL_NOT_ACTIVE");
                    Application.DoEvents();
                    Thread.Sleep(200);
                }
            }
            evidence["childPropertyReadback"] = readback is null ? null : Convert.ToString(readback, System.Globalization.CultureInfo.InvariantCulture);
            evidence["childPropertyReadbackType"] = readback?.GetType().Name;
            if (!IsTrue(readback)) throw new RouteFailure("CHILD_PROPERTY_NOT_ACCEPTED");

            client.DesktopWidth = 800;
            client.DesktopHeight = 600;
            client.Server = "localhost";
            try { evidence["controlVersion"] = client.Version; }
            catch (COMException) { }

            evidence["status"] = "CONNECTION_ADMISSION";
            RequireChildAbsent(evidence);
            if (StopRequested()) throw new RouteFailure("STOP_REQUESTED_BEFORE_CONNECT");

            var connection = Stopwatch.StartNew();
            evidence["status"] = "CONNECT_SUBMITTED";
            try
            {
                client.Connect();
                var ready = WaitUntil(() => StopRequested() || client.Connected == 1, TimeSpan.FromSeconds(150));
                evidence["connectMilliseconds"] = connection.ElapsedMilliseconds;
                if (StopRequested()) throw new RouteFailure("STOP_REQUESTED_BEFORE_CONNECTED");
                if (!ready) throw new RouteFailure("CONNECT_NOT_OBSERVED");

                evidence["connected"] = true;
                evidence["status"] = "CONNECTED";
                var pendingMarker = connectedMarker + ".pending";
                using (var stream = new FileStream(pendingMarker, FileMode.CreateNew, FileAccess.Write))
                    JsonSerializer.Serialize(stream, evidence);
                File.Move(pendingMarker, connectedMarker);

                if (!WaitUntil(StopRequested, TimeSpan.FromSeconds(300)))
                    throw new RouteFailure("STOP_SIGNAL_TIMEOUT");
                evidence["stopSignalObserved"] = File.Exists(stopFile);
                evidence["stdinEofObserved"] = input.IsCompletedSuccessfully && input.Result == -1;
            }
            finally
            {
                evidence["disconnectIssued"] = false;
                try
                {
                    if (client.Connected != 0)
                    {
                        client.Disconnect();
                        evidence["disconnectIssued"] = true;
                    }
                    evidence["disconnected"] = WaitUntil(() => client.Connected == 0, TimeSpan.FromSeconds(15));
                }
                catch (COMException error) { evidence["disconnectError"] = error.HResult; }
            }

            if (!Equals(evidence.GetValueOrDefault("disconnected"), true))
                throw new RouteFailure("CLIENT_DISCONNECT_UNCONFIRMED");
            evidence["status"] = "CONNECTED_AND_RELEASED";
            code = 0;
        }
        catch (RouteFailure failure)
        {
            evidence["status"] = failure.Status;
        }
        catch (Exception error)
        {
            evidence["status"] = "UNEXPECTED_FAILURE";
            evidence["failure"] = $"{error.GetType().Name}: {error.Message}";
        }
        finally
        {
            if (output is not null)
            {
                try
                {
                    File.WriteAllText(output, JsonSerializer.Serialize(evidence, new JsonSerializerOptions { WriteIndented = true }));
                }
                catch (Exception error)
                {
                    Console.Error.WriteLine(error.Message);
                    code = 1;
                }
            }
        }

        return code;
    }

    private static void RequireChildAbsent(Dictionary<string, object?> evidence)
    {
        var found = Wts.WTSGetChildSessionId(out var existing);
        var error = found ? 0 : Marshal.GetLastPInvokeError();
        evidence["existingChildError"] = error;
        if (found && existing != uint.MaxValue)
        {
            evidence["existingChild"] = existing;
            throw new RouteFailure("EXISTING_CHILD_PRESENT");
        }
        if (!found && error != 1168) throw new RouteFailure("CHILD_ABSENCE_UNCONFIRMED");
    }

    private static bool IsTrue(object? value)
    {
        try
        {
            return value switch
            {
                null => false,
                bool flag => flag,
                _ => Convert.ToInt64(value, System.Globalization.CultureInfo.InvariantCulture) != 0,
            };
        }
        catch (Exception error) when (error is FormatException or InvalidCastException or OverflowException)
        {
            return false;
        }
    }

    private static bool WaitUntil(Func<bool> condition, TimeSpan timeout)
    {
        var until = Environment.TickCount64 + (long)timeout.TotalMilliseconds;
        while (Environment.TickCount64 < until)
        {
            Application.DoEvents();
            if (condition()) return true;
            Thread.Sleep(200);
        }
        Application.DoEvents();
        return condition();
    }

    private sealed class RouteFailure(string status) : Exception(status)
    {
        public string Status { get; } = status;
    }

    // AxHost supplies the OLE site the stock control needs; the typed client interfaces
    // below are queried from the instance it activates.
    private sealed class RdpControlHost : AxHost
    {
        public RdpControlHost() : base(ControlClass) { }

        public object? Client => GetOcx();
    }
}

internal static class Wts
{
    [DllImport("wtsapi32.dll", SetLastError = true)]
    public static extern bool WTSIsChildSessionsEnabled(out bool enabled);

    [DllImport("wtsapi32.dll", SetLastError = true)]
    public static extern bool WTSGetChildSessionId(out uint sessionId);
}

[ComImport]
[Guid("302D8188-0052-4807-806A-362B628F9AC5")]
[InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface IMsRdpExtendedSettings
{
    void SetProperty([MarshalAs(UnmanagedType.BStr)] string name, [In, MarshalAs(UnmanagedType.Struct)] ref object value);

    [return: MarshalAs(UnmanagedType.Struct)]
    object GetProperty([MarshalAs(UnmanagedType.BStr)] string name);
}

[ComImport]
[Guid("8C11EFAE-92C3-11D1-BC1E-00C04FA31489")]
[InterfaceType(ComInterfaceType.InterfaceIsIDispatch)]
internal interface IMsTscAxClient
{
    [DispId(1)]
    string Server { set; }

    [DispId(6)]
    short Connected { get; }

    [DispId(12)]
    int DesktopWidth { set; }

    [DispId(13)]
    int DesktopHeight { set; }

    [DispId(21)]
    string Version { get; }

    [DispId(30)]
    void Connect();

    [DispId(31)]
    void Disconnect();
}
