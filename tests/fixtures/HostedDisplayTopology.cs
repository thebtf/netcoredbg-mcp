using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Threading;

public static class HostedDisplayTopology
{
    private const uint Apply = 0x80;
    private const uint TopologyExtend = 0x04;
    private const uint UseDatabaseCurrent = 0x0f;

    public static int Extend() => SetDisplayConfig(0, IntPtr.Zero, 0, IntPtr.Zero, Apply | TopologyExtend);
    public static int Restore() => SetDisplayConfig(0, IntPtr.Zero, 0, IntPtr.Zero, Apply | UseDatabaseCurrent);

    public static object[] Observe()
    {
        var previous = SetThreadDpiAwarenessContext(new IntPtr(-4)); // Per-monitor aware v2.
        if (previous == IntPtr.Zero)
            throw new Win32Exception();
        try
        {
            var handles = new List<IntPtr>();
            bool Collect(IntPtr monitor, IntPtr dc, IntPtr bounds, IntPtr data)
            {
                handles.Add(monitor);
                return true;
            }
            if (!EnumDisplayMonitors(IntPtr.Zero, IntPtr.Zero, Collect, IntPtr.Zero))
                throw new Win32Exception();
            if (handles.Count == 0 || handles.Count != GetSystemMetrics(80)) // SM_CMONITORS excludes mirror pseudo-monitors.
                throw new InvalidOperationException("Could not identify all visible monitors unambiguously.");
            return handles.ConvertAll(ObserveMonitor).ToArray();
        }
        finally
        {
            if (SetThreadDpiAwarenessContext(previous) == IntPtr.Zero)
                throw new Win32Exception();
        }
    }

    private static object ObserveMonitor(IntPtr monitor)
    {
        var info = new MonitorInfo { Size = (uint)Marshal.SizeOf<MonitorInfo>(), Name = "" };
        if (!GetMonitorInfoW(monitor, ref info))
            return new { Monitor = monitor.ToInt64(), BoundsError = new Win32Exception().NativeErrorCode };

        var bounds = info.Bounds;
        var (hwnd, dpi, observerError, closeError) = ObserveWindow(monitor, bounds);
        return new
        {
            info.Name, Primary = (info.Flags & 1) != 0,
            bounds.Left, bounds.Top, bounds.Right, bounds.Bottom,
            Monitor = monitor.ToInt64(), Hwnd = hwnd, Dpi = dpi, ObserverError = observerError,
            ObserverCloseError = closeError,
        };
    }

    private static (long? Hwnd, uint? Dpi, string Error, int? CloseError) ObserveWindow(IntPtr monitor, Rect bounds)
    {
        var window = CreateWindowExW(0, "STATIC", "NCD-031 DPI observer", 0x80000000,
            bounds.Left + (bounds.Right - bounds.Left) / 2 - 8,
            bounds.Top + (bounds.Bottom - bounds.Top) / 2 - 8,
            16, 16, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
        if (window == IntPtr.Zero)
            return (null, null, "CreateWindowExW failed: " + new Win32Exception().NativeErrorCode, null);

        uint? dpi = null;
        string error = null;
        int? closeError = null;
        try
        {
            if (MonitorFromWindow(window, 0) != monitor)
                error = "The observer HWND did not resolve to its monitor.";
            else
            {
                var measured = GetDpiForWindow(window);
                if (measured != 0)
                    dpi = measured;
                else
                    error = "GetDpiForWindow returned zero.";
            }
        }
        finally
        {
            if (!DestroyWindow(window))
                closeError = new Win32Exception().NativeErrorCode;
        }
        return (window.ToInt64(), dpi, error, closeError);
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Rect { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct MonitorInfo
    {
        public uint Size;
        public Rect Bounds, Work;
        public uint Flags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string Name;
    }

    private delegate bool MonitorEnum(IntPtr monitor, IntPtr dc, IntPtr rect, IntPtr data);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool EnumDisplayMonitors(IntPtr dc, IntPtr rect, MonitorEnum callback, IntPtr data);
    [DllImport("user32.dll")]
    private static extern int GetSystemMetrics(int index);
    [DllImport("user32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool GetMonitorInfoW(IntPtr monitor, ref MonitorInfo info);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern IntPtr CreateWindowExW(uint exStyle, string cls, string title, uint style, int x, int y,
        int width, int height, IntPtr parent, IntPtr menu, IntPtr instance, IntPtr param);
    [DllImport("user32.dll")]
    private static extern IntPtr MonitorFromWindow(IntPtr hwnd, uint flags);
    [DllImport("user32.dll")]
    private static extern uint GetDpiForWindow(IntPtr hwnd);
    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool DestroyWindow(IntPtr hwnd);
    [DllImport("user32.dll")]
    private static extern int SetDisplayConfig(uint pathCount, IntPtr paths, uint modeCount, IntPtr modes, uint flags);
}

public sealed class HostedGuestPublisher
{
    private const uint X509AsnEncoding = 1;
    private const uint AddNewOnly = 1;
    private readonly X509Store store = new X509Store(StoreName.TrustedPublisher, StoreLocation.LocalMachine);
    private IntPtr ownedContext;

    private HostedGuestPublisher(byte[] signerDer)
    {
        try
        {
            store.Open(OpenFlags.OpenExistingOnly | OpenFlags.ReadWrite);
            if (!CertAddEncodedCertificateToStore(store.StoreHandle, X509AsnEncoding, signerDer,
                (uint)signerDer.Length, AddNewOnly, out ownedContext))
                throw new Win32Exception();
        }
        catch
        {
            store.Dispose();
            throw;
        }
    }

    public static HostedGuestPublisher Add(byte[] signerDer) => new HostedGuestPublisher(signerDer);

    public static bool Contains(string signerSha256)
    {
        using var reader = new X509Store(StoreName.TrustedPublisher, StoreLocation.LocalMachine);
        reader.Open(OpenFlags.OpenExistingOnly | OpenFlags.ReadOnly);
        var certificates = reader.Certificates;
        try
        {
            foreach (var certificate in certificates)
                if (certificate.GetCertHashString(HashAlgorithmName.SHA256) == signerSha256)
                    return true;
            return false;
        }
        finally
        {
            foreach (var certificate in certificates)
                certificate.Dispose();
        }
    }

    public void Remove()
    {
        if (ownedContext == IntPtr.Zero)
            throw new InvalidOperationException("No owned certificate context to retire.");
        try
        {
            // Windows consumes this exact context even if deletion fails. Never retry by lookup.
            var context = ownedContext;
            ownedContext = IntPtr.Zero;
            if (!CertDeleteCertificateFromStore(context))
                throw new Win32Exception();
        }
        finally
        {
            store.Dispose();
        }
    }

    [DllImport("crypt32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool CertAddEncodedCertificateToStore(IntPtr store, uint encoding, byte[] der,
        uint size, uint disposition, out IntPtr context);

    [DllImport("crypt32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool CertDeleteCertificateFromStore(IntPtr context);
}

public sealed class HostedDisplayDevice : IDisposable
{
    private readonly ManualResetEventSlim ready = new ManualResetEventSlim();
    private readonly Created callback;
    private IntPtr handle;

    public HostedDisplayDevice() => callback = OnCreated;

    public int? CreateResult { get; private set; }
    public int? CallbackResult { get; private set; }
    public string InstanceId { get; private set; } = "";
    public bool HandleClosed { get; private set; }

    public void Create(string instance)
    {
        var hardwareIds = Marshal.StringToHGlobalUni("MttVDD\0");
        try
        {
            var info = new CreateInfo
            {
                Size = (uint)Marshal.SizeOf<CreateInfo>(), Instance = instance, HardwareIds = hardwareIds,
                Flags = 0x01 | 0x02 | 0x08, Description = "NCD-031 hosted topology probe",
            };
            CreateResult = SwDeviceCreate("NcdTopology", @"HTREE\ROOT\0", ref info, 0,
                IntPtr.Zero, callback, IntPtr.Zero, out handle);
        }
        finally
        {
            Marshal.FreeHGlobal(hardwareIds);
        }
    }

    public bool WaitForCallback(int milliseconds) => ready.Wait(milliseconds);

    public void Dispose()
    {
        if (handle != IntPtr.Zero)
        {
            SwDeviceClose(handle);
            handle = IntPtr.Zero;
            HandleClosed = true;
        }
        ready.Dispose();
    }

    private void OnCreated(IntPtr device, int result, IntPtr data, IntPtr instanceId)
    {
        CallbackResult = result;
        InstanceId = Marshal.PtrToStringUni(instanceId) ?? "";
        ready.Set();
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct CreateInfo
    {
        public uint Size;
        [MarshalAs(UnmanagedType.LPWStr)] public string Instance;
        public IntPtr HardwareIds, CompatibleIds, Container;
        public uint Flags;
        [MarshalAs(UnmanagedType.LPWStr)] public string Description;
        public IntPtr Location, Security;
    }

    private delegate void Created(IntPtr device, int result, IntPtr data, IntPtr instanceId);

    [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int SwDeviceCreate(string enumerator, string parent, ref CreateInfo info,
        uint propertyCount, IntPtr properties, Created callback, IntPtr context, out IntPtr device);
    [DllImport("cfgmgr32.dll")]
    private static extern void SwDeviceClose(IntPtr device);
}
