using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text;

[assembly: DefaultDllImportSearchPaths(DllImportSearchPath.System32)]

public static class HostedDisplayTopology
{
    private const uint Apply = 0x80;
    private const uint TopologyExtend = 0x04;
    private const uint UseDatabaseCurrent = 0x0f;

    public static int Extend() => SetDisplayConfig(0, IntPtr.Zero, 0, IntPtr.Zero, Apply | TopologyExtend);
    public static int Restore() => SetDisplayConfig(0, IntPtr.Zero, 0, IntPtr.Zero, Apply | UseDatabaseCurrent);

    public static byte[] CreateHiDpiDescriptor() => Convert.FromHexString(
        "00FFFFFFFFFFFF00386431D03100434E01240104A21D107806EE91A3544C9926" +
        "0F50540000000101010101010101010101010101010108E80030F2705A80B058" +
        "8A0022A41000001E000000FC004E43443033312048694450490A000000FF004E" +
        "43443033312D4450490A20200000001000000000000000000000000000000021");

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
            Interfaces = ActiveMonitorInterfaces(info.Name),
            ObserverCloseError = closeError,
        };
    }

    private static string[] ActiveMonitorInterfaces(string name)
    {
        var paths = new List<string>();
        for (uint index = 0; ; index++)
        {
            var device = new DisplayDevice { Size = (uint)Marshal.SizeOf<DisplayDevice>() };
            if (!EnumDisplayDevicesW(name, index, ref device, 1)) // EDD_GET_DEVICE_INTERFACE_NAME.
                return paths.ToArray();
            if ((device.Flags & 1) != 0 && !string.IsNullOrEmpty(device.DeviceId))
                paths.Add(device.DeviceId);
        }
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

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct DisplayDevice
    {
        public uint Size;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string Name;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Description;
        public uint Flags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string DeviceId;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string DeviceKey;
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
    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern bool EnumDisplayDevicesW(string adapter, uint index, ref DisplayDevice device, uint flags);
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
    private const uint DifRegisterDevice = 0x19;
    private const uint SpdrpHardwareId = 1;
    private const uint SpditCompatDriver = 2;
    private const uint DiEnumSingleInf = 0x00010000;
    private const uint DiQuietInstall = 0x00800000;
    private const uint DiAllowExcludedDrivers = 0x00000800;
    private const uint DiidNoFinishInstallUi = 2;
    private const uint LocatePhantom = 1;
    private const uint CrNoSuchDevnode = 0x0D;
    private const int ErrorNoMoreItems = 259;
    private static readonly IntPtr InvalidHandle = new IntPtr(-1);
    private static readonly Guid DisplayClass = new Guid("4d36e968-e325-11ce-bfc1-08002be10318");
    public const string HardwareId = @"ROOT\MttVDD";

    private IntPtr devices = InvalidHandle;
    private DeviceInfo device = new DeviceInfo { Size = (uint)Marshal.SizeOf<DeviceInfo>() };

    public static bool IsAbsent(string instanceId)
    {
        uint result = CM_Locate_DevNodeW(out _, instanceId, LocatePhantom);
        if (result == CrNoSuchDevnode) return true;
        if (result == 0) return false;
        throw new InvalidOperationException($"CM_Locate_DevNodeW returned CONFIGRET 0x{result:X8}.");
    }

    public void Register(string instanceId)
    {
        var displayClass = DisplayClass;
        devices = SetupDiCreateDeviceInfoList(ref displayClass, IntPtr.Zero);
        Require(devices != InvalidHandle, nameof(SetupDiCreateDeviceInfoList));
        bool previous = SetupSetNonInteractiveMode(true);
        try
        {
            Require(SetupDiCreateDeviceInfoW(devices, instanceId, ref displayClass, null,
                IntPtr.Zero, 0, ref device), nameof(SetupDiCreateDeviceInfoW));
            var hardwareIds = Encoding.Unicode.GetBytes(HardwareId + "\0\0");
            Require(SetupDiSetDeviceRegistryPropertyW(devices, ref device, SpdrpHardwareId,
                hardwareIds, (uint)hardwareIds.Length), nameof(SetupDiSetDeviceRegistryPropertyW));
            Require(SetupDiCallClassInstaller(DifRegisterDevice, devices, ref device), "DIF_REGISTERDEVICE");
        }
        finally
        {
            SetupSetNonInteractiveMode(previous);
        }
    }

    public bool Bind(string publishedInfPath)
    {
        bool previous = SetupSetNonInteractiveMode(true);
        try
        {
            var options = new DeviceInstallParams { Size = (uint)Marshal.SizeOf<DeviceInstallParams>() };
            Require(SetupDiGetDeviceInstallParamsW(devices, ref device, ref options), nameof(SetupDiGetDeviceInstallParamsW));
            options.Flags |= DiEnumSingleInf | DiQuietInstall;
            options.FlagsEx |= DiAllowExcludedDrivers;
            options.DriverPath = publishedInfPath;
            Require(SetupDiSetDeviceInstallParamsW(devices, ref device, ref options), nameof(SetupDiSetDeviceInstallParamsW));
            Require(SetupDiBuildDriverInfoList(devices, ref device, SpditCompatDriver), nameof(SetupDiBuildDriverInfoList));
            var driver = new DriverInfo { Size = (uint)Marshal.SizeOf<DriverInfo>() };
            Require(SetupDiEnumDriverInfoW(devices, ref device, SpditCompatDriver, 0, ref driver), nameof(SetupDiEnumDriverInfoW));
            var extra = new DriverInfo { Size = driver.Size };
            if (SetupDiEnumDriverInfoW(devices, ref device, SpditCompatDriver, 1, ref extra))
                throw new InvalidOperationException("The owned INF exposed multiple compatible driver nodes.");
            int error = Marshal.GetLastWin32Error();
            if (error != ErrorNoMoreItems)
                throw new Win32Exception(error, "SetupDiEnumDriverInfoW could not establish a unique driver node.");
            Require(DiInstallDevice(IntPtr.Zero, devices, ref device, ref driver, DiidNoFinishInstallUi,
                out bool needsReboot), nameof(DiInstallDevice));
            return needsReboot;
        }
        finally
        {
            SetupSetNonInteractiveMode(previous);
        }
    }

    public void Dispose()
    {
        if (devices != InvalidHandle)
        {
            var ownedSet = devices;
            devices = InvalidHandle;
            Require(SetupDiDestroyDeviceInfoList(ownedSet), nameof(SetupDiDestroyDeviceInfoList));
        }
    }

    private static void Require(bool succeeded, string operation)
    {
        if (!succeeded)
        {
            int error = Marshal.GetLastWin32Error();
            throw new Win32Exception(error, $"{operation} failed (0x{error:X8}).");
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct DeviceInfo
    {
        public uint Size;
        public Guid ClassGuid;
        public uint DevInst;
        public IntPtr Reserved;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct DeviceInstallParams
    {
        public uint Size, Flags, FlagsEx;
        public IntPtr Parent, InstallMessageHandler, Context, FileQueue, ClassInstallReserved;
        public uint Reserved;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string DriverPath;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct DriverInfo
    {
        public uint Size, Type;
        public IntPtr Reserved;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string Description;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string Manufacturer;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string Provider;
        public System.Runtime.InteropServices.ComTypes.FILETIME Date;
        public ulong Version;
    }

    [DllImport("cfgmgr32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern uint CM_Locate_DevNodeW(out uint devInst, string instanceId, uint flags);
    [DllImport("setupapi.dll", ExactSpelling = true)]
    private static extern bool SetupSetNonInteractiveMode(bool nonInteractive);
    [DllImport("setupapi.dll", ExactSpelling = true, SetLastError = true)]
    private static extern IntPtr SetupDiCreateDeviceInfoList(ref Guid classGuid, IntPtr parent);
    [DllImport("setupapi.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern bool SetupDiCreateDeviceInfoW(IntPtr set, string instanceId, ref Guid classGuid,
        string description, IntPtr parent, uint flags, ref DeviceInfo device);
    [DllImport("setupapi.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool SetupDiCallClassInstaller(uint installFunction, IntPtr set, ref DeviceInfo device);
    [DllImport("setupapi.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool SetupDiSetDeviceRegistryPropertyW(IntPtr set, ref DeviceInfo device, uint property,
        byte[] value, uint size);
    [DllImport("setupapi.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern bool SetupDiGetDeviceInstallParamsW(IntPtr set, ref DeviceInfo device, ref DeviceInstallParams options);
    [DllImport("setupapi.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern bool SetupDiSetDeviceInstallParamsW(IntPtr set, ref DeviceInfo device, ref DeviceInstallParams options);
    [DllImport("setupapi.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool SetupDiBuildDriverInfoList(IntPtr set, ref DeviceInfo device, uint type);
    [DllImport("setupapi.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern bool SetupDiEnumDriverInfoW(IntPtr set, ref DeviceInfo device, uint type, uint index, ref DriverInfo driver);
    [DllImport("newdev.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool DiInstallDevice(IntPtr parent, IntPtr set, ref DeviceInfo device, ref DriverInfo driver,
        uint flags, [MarshalAs(UnmanagedType.Bool)] out bool needsReboot);
    [DllImport("setupapi.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool SetupDiDestroyDeviceInfoList(IntPtr set);
}
