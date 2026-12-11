function Get-EvidenceRoot
{
    $deadline = (Get-Date).AddSeconds(30)
    do
    {
        $drives = @(Get-CimInstance Win32_LogicalDisk -Filter "VolumeName='NCD051OUT' AND DriveType=2")
        if ($drives.Count -gt 1)
        { throw 'Multiple NCD051OUT removable volumes'
        }
        if ($drives.Count -eq 1)
        {
            $root = "$($drives[0].DeviceID)\evidence"
            if (Test-Path -LiteralPath $root -PathType Container)
            { return $root
            }
        }
        Start-Sleep -Seconds 1
    } while ((Get-Date) -lt $deadline)
    throw 'Cannot find the prepared evidence directory on NCD051OUT'
}

function Write-Evidence($Path, $Value)
{
    $json = ConvertTo-Json -InputObject $Value -Depth 8
    [IO.File]::WriteAllText("$Path.pending", $json + "`n", [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath "$Path.pending" -Destination $Path
}

function Invoke-GuestProcess($Executable, $Arguments, $WorkingDirectory, $LogPrefix, [int]$TimeoutMs)
{
    $start = [Diagnostics.ProcessStartInfo]::new($Executable, $Arguments)
    $start.WorkingDirectory = $WorkingDirectory
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $stdout = $stderr = $process = $null
    $stdoutPipe = $stderrPipe = $null
    try
    {
        $stdout = [IO.File]::Create("$LogPrefix.stdout.log")
        $stderr = [IO.File]::Create("$LogPrefix.stderr.log")
        $process = [Diagnostics.Process]::Start($start)
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $stdoutPipe = $process.StandardOutput.BaseStream
        $stderrPipe = $process.StandardError.BaseStream
        $copies = [Threading.Tasks.Task[]]@($stdoutPipe.CopyToAsync($stdout), $stderrPipe.CopyToAsync($stderr))
        $result = @{ pid = $process.Id; status = 'timeout'; exitCode = $null }
        if ($process.WaitForExit([int][Math]::Max(0L, $TimeoutMs - $clock.ElapsedMilliseconds)))
        {
            $result.exitCode = $process.ExitCode
            $remaining = [int][Math]::Max(0L, $TimeoutMs - $clock.ElapsedMilliseconds)
            if (-not [Threading.Tasks.Task]::WaitAll($copies, $remaining))
            { $result.status = 'log-timeout'
            } elseif ($result.exitCode -isnot [int])
            { $result.status = 'exit-unavailable'
            } else
            { $result.status = 'exited'
            }
        }
        return $result
    } finally
    {
        foreach ($resource in @($stdoutPipe, $stderrPipe, $process, $stdout, $stderr))
        {
            if ($null -ne $resource)
            { $resource.Dispose()
            }
        }
    }
}

function Import-DesktopObservation
{
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

public static class GuestAppExecLink {
    private const uint OpenExisting = 3;
    private const uint ShareReadWriteDelete = 7;
    private const uint OpenReparsePoint = 0x00200000;
    private const uint GetReparsePoint = 0x000900A8;
    private const uint AppExecLinkTag = 0x8000001B;
    private const int MaxReparseBytes = 16 * 1024;

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern SafeFileHandle CreateFileW(string path, uint access, uint share, IntPtr security,
        uint disposition, uint flags, IntPtr template);

    [DllImport("kernel32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool DeviceIoControl(SafeFileHandle file, uint control, IntPtr input, int inputLength,
        [Out] byte[] output, int outputLength, out int returned, IntPtr overlapped);

    public static string Inspect(string path, string family, string appId, string target) {
        using (var file = CreateFileW(path, 0, ShareReadWriteDelete, IntPtr.Zero,
                                      OpenExisting, OpenReparsePoint, IntPtr.Zero)) {
            if (file.IsInvalid)
                return "open-win32-" + Marshal.GetLastWin32Error();
            var bytes = new byte[MaxReparseBytes];
            int returned;
            if (!DeviceIoControl(file, GetReparsePoint, IntPtr.Zero, 0, bytes, bytes.Length, out returned, IntPtr.Zero))
                return "reparse-win32-" + Marshal.GetLastWin32Error();
            return Validate(bytes, returned, family, appId, target);
        }
    }

    // Windows does not publish an AppExecLink payload contract. Accept only the known v3 layout.
    public static string Validate(byte[] bytes, int length, string family, string appId, string target) {
        if (length < 12 || length > bytes.Length || length > MaxReparseBytes || (length & 1) != 0 ||
            BitConverter.ToUInt16(bytes, 4) != length - 8)
            return "malformed-reparse";
        if (BitConverter.ToUInt32(bytes, 0) != AppExecLinkTag || BitConverter.ToUInt16(bytes, 6) != 0 ||
            BitConverter.ToUInt32(bytes, 8) != 3)
            return "unsupported-reparse";
        string[] fields;
        try {
            fields = new UnicodeEncoding(false, false, true).GetString(bytes, 12, length - 12).Split('\0');
        } catch (DecoderFallbackException) {
            return "malformed-reparse";
        }
        if (fields.Length != 5 || fields[4] != "")
            return "malformed-reparse";
        if (!String.Equals(fields[0], family, StringComparison.OrdinalIgnoreCase) ||
            !String.Equals(fields[1], appId, StringComparison.OrdinalIgnoreCase) ||
            !String.Equals(fields[2], target, StringComparison.OrdinalIgnoreCase) || fields[3] != "0")
            return "redirector-mismatch";
        return null;
    }
}

public static class GuestDesktop {
    [DllImport("kernel32.dll")]
    public static extern uint WTSGetActiveConsoleSessionId();

    [DllImport("kernel32.dll")]
    private static extern uint GetCurrentThreadId();

    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr GetThreadDesktop(uint threadId);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr GetProcessWindowStation();

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool GetUserObjectInformation(IntPtr handle, int index,
        StringBuilder name, int bytes, out int required);

    private static string Name(IntPtr handle) {
        var name = new StringBuilder(256);
        int required;
        if (handle == IntPtr.Zero || !GetUserObjectInformation(handle, 2, name, name.Capacity * 2, out required))
            throw new Win32Exception(Marshal.GetLastWin32Error());
        return name.ToString();
    }

    public static string Desktop() { return Name(GetThreadDesktop(GetCurrentThreadId())); }
    public static string WindowStation() { return Name(GetProcessWindowStation()); }
}
'@
}

$InterpreterName = '^(python[0-9.]*w?|pyw?|pypy[0-9.]*|ipy|micropython|graalpy)\.(exe|com|cmd|bat)$'

$AppInstallerName = 'Microsoft.DesktopAppInstaller'
$AppInstallerFamily = 'Microsoft.DesktopAppInstaller_8wekyb3d8bbwe'
$AppInstallerPublisher = 'CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US'
$RedirectorId = 'PythonRedirector'
$RedirectorExe = 'AppInstallerPythonRedirector.exe'
$RedirectorEntry = 'Windows.FullTrustApplication'
$PythonAliases = 'python.exe', 'python3.exe'

function Get-AppInstallerRedirectorPackage($UserScope)
{
    $packages = @(Get-AppxPackage -Name $AppInstallerName @UserScope)
    if ($packages.Count -ne 1) { return }
    $package = $packages[0]
    $fullName = $package.PackageFullName
    if ($package.Name -cne $AppInstallerName -or $package.PackageFamilyName -cne $AppInstallerFamily -or
        $package.Publisher -cne $AppInstallerPublisher -or $package.IsDevelopmentMode -ne $false -or
        [string]$package.Status -cne 'Ok' -or [string]$package.SignatureKind -cnotin 'Store', 'System' -or
        $fullName -cnotmatch '\AMicrosoft\.DesktopAppInstaller_[0-9]{1,5}(?:\.[0-9]{1,5}){3}_x64__8wekyb3d8bbwe\z' -or
        -not [StringComparer]::OrdinalIgnoreCase.Equals($package.InstallLocation, "$env:SystemDrive\Program Files\WindowsApps\$fullName"))
    { return }

    $manifest = Get-AppxPackageManifest -Package $fullName @UserScope
    $ns = [Xml.XmlNamespaceManager]::new($manifest.NameTable)
    $ns.AddNamespace('f', 'http://schemas.microsoft.com/appx/manifest/foundation/windows10')
    $ns.AddNamespace('uap5', 'http://schemas.microsoft.com/appx/manifest/uap/windows10/5')
    $ns.AddNamespace('uap8', 'http://schemas.microsoft.com/appx/manifest/uap/windows10/8')
    $identity = $manifest.SelectSingleNode('/f:Package/f:Identity', $ns)
    if (-not $identity -or $identity.GetAttribute('Name') -cne $AppInstallerName -or
        $identity.GetAttribute('Publisher') -cne $AppInstallerPublisher)
    { return }

    $extensions = '/f:Package/f:Applications/f:Application/f:Extensions/uap5:Extension[@Category="windows.appExecutionAlias"]'
    $nodes = $manifest.SelectNodes("$extensions/uap5:AppExecutionAlias/*[self::uap5:ExecutionAlias or self::uap8:ExecutionAlias]", $ns)
    $declared = @(
        foreach ($alias in $nodes) {
            $name = $alias.GetAttribute('Alias')
            if ($name -cnotin $PythonAliases) { continue }
            $extension = $alias.ParentNode.ParentNode
            $application = $extension.ParentNode.ParentNode
            if ($application.GetAttribute('Id') -cne $RedirectorId -or
                $application.GetAttribute('Executable') -cne $RedirectorExe -or
                $application.GetAttribute('EntryPoint') -cne $RedirectorEntry -or
                $extension.GetAttribute('Executable') -cnotin '', $RedirectorExe -or
                $extension.GetAttribute('EntryPoint') -cnotin '', $RedirectorEntry)
            { return }
            $name
        }
    )
    if (($declared | Sort-Object) -join ',' -cne ($PythonAliases -join ',')) { return }
    [ordered]@{
        fullName = $fullName
        family = $package.PackageFamilyName
        signatureKind = [string]$package.SignatureKind
        status = [string]$package.Status
        developmentMode = $package.IsDevelopmentMode
        publisher = $package.Publisher
        applicationId = $RedirectorId
        executable = $RedirectorExe
        entryPoint = $RedirectorEntry
        aliases = $PythonAliases
    }
}

function Get-InterpreterInventory
{
    param([string]$Account, [string]$AccountSid, [switch]$IncludeSystemDrive)

    $patterns = 'python*.exe', 'py.exe', 'pyw.exe', 'pypy*.exe', 'ipy.exe', 'micropython.exe', 'graalpy.exe', 'python*.dll', 'python*.cmd', 'python*.bat'
    $windowsWhere = Join-Path $env:SystemRoot 'System32\where.exe'
    $volumeMatches = @()
    $scanExit = $null
    $volumeListingExit = $null
    if ($IncludeSystemDrive) {
        & $windowsWhere /q /r "$env:SystemDrive\" @patterns
        $scanExit = $LASTEXITCODE
        if ($scanExit -eq 0) {
            $volumeMatches = @(& $windowsWhere /r "$env:SystemDrive\" @patterns)
            $volumeListingExit = $LASTEXITCODE
        }
    }
    & $windowsWhere /q @patterns
    $pathExit = $LASTEXITCODE
    $pathMatches = @()
    $pathListingExit = $null
    if ($pathExit -eq 0) {
        $pathMatches = @(& $windowsWhere @patterns)
        $pathListingExit = $LASTEXITCODE
    }

    $registryMatches = @(
        foreach ($hive in 'HKLM', 'HKCU')
        {
            foreach ($software in 'Software', 'Software\WOW6432Node')
            {
                $base = "${hive}:\$software"
                if (Test-Path -LiteralPath "$base\Python")
                {
                    Get-ChildItem -LiteralPath "$base\Python" -Recurse | ForEach-Object Name
                }
                $apps = "$base\Microsoft\Windows\CurrentVersion\App Paths"
                if (Test-Path -LiteralPath $apps)
                {
                    Get-ChildItem -LiteralPath $apps | Where-Object PSChildName -Match $InterpreterName | ForEach-Object Name
                }
                $uninstall = "$base\Microsoft\Windows\CurrentVersion\Uninstall"
                if (Test-Path -LiteralPath $uninstall)
                {
                    Get-ItemProperty -Path "$uninstall\*" |
                        Where-Object DisplayName -Match 'Python|Anaconda|Miniconda|PyPy' |
                        Select-Object -ExpandProperty DisplayName
                }
            }
        }
    )
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $localAppData = "$env:SystemDrive\Users\$Account\AppData\Local"
    $aliasRoot = "$localAppData\Microsoft\WindowsApps"
    $allowed = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($alias in $PythonAliases) {
        [void]$allowed.Add("$aliasRoot\$alias")
        [void]$allowed.Add("$aliasRoot\$AppInstallerFamily\$alias")
    }
    $reported = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($match in ($volumeMatches + $pathMatches)) { [void]$reported.Add($match) }
    $possible = @($reported.Where({ $allowed.Contains($_) }))
    $package = $null
    $packageRefusal = 'profile-unproven'
    if ($possible.Count) {
        try {
            $scope = @{}
            if ($IncludeSystemDrive) {
                $scope.User = $AccountSid
                $profile = Get-CimInstance Win32_UserProfile -Filter "SID='$AccountSid'"
                $observedLocalAppData = if ($profile -and -not $profile.Special) { "$($profile.LocalPath)\AppData\Local" }
            } else {
                $observedLocalAppData = [Environment]::GetFolderPath('LocalApplicationData')
            }
            if ([StringComparer]::OrdinalIgnoreCase.Equals($observedLocalAppData, $localAppData)) {
                $packageRefusal = 'package-unproven'
                $package = Get-AppInstallerRedirectorPackage $scope
            }
        } catch {
            $packageRefusal += '-metadata-unavailable'
        }
    }

    $admitted = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $refusals = [Collections.Generic.List[object]]::new()
    $appId = "$AppInstallerFamily!$RedirectorId"
    $target = if ($package) { "$env:SystemDrive\Program Files\WindowsApps\$($package.fullName)\$RedirectorExe" }
    $redirects = @(
        foreach ($match in $possible) {
            $reason = if ($package) {
                [GuestAppExecLink]::Inspect($match, $AppInstallerFamily, $appId, $target)
            } else { $packageRefusal }
            if ($reason) {
                $refusals.Add([ordered]@{ path = $match; reason = $reason })
                continue
            }
            [void]$admitted.Add($match)
            [ordered]@{
                path = $match
                reparseTag = '0x8000001b'
                reparseVersion = 3
                packageFamily = $AppInstallerFamily
                aumid = $appId
                target = $target
                applicationType = '0'
            }
        }
    )
    [ordered]@{
        account = $Account
        accountSid = $AccountSid
        observerSid = $identity.User.Value
        observerPid = $PID
        systemDrive = $env:SystemDrive
        patterns = $patterns
        volumeSearchExitCode = $scanExit
        volumeListingExitCode = $volumeListingExit
        volumeMatches = $volumeMatches
        path = $env:PATH
        pathSearchExitCode = $pathExit
        pathListingExitCode = $pathListingExit
        pathMatches = $pathMatches
        registryMatches = $registryMatches
        appInstallerPackage = $package
        appInstallerRedirects = $redirects
        appInstallerRedirectRefusals = $refusals.ToArray()
        interpreterCandidates = @($reported.Where({ -not $admitted.Contains($_) }))
    }
}

function Assert-CleanInterpreterInventory($Inventory, [switch]$IncludeSystemDrive)
{
    foreach ($scope in 'path', 'volume') {
        $matches = $Inventory["${scope}Matches"]
        $searchExit = $Inventory["${scope}SearchExitCode"]
        $listingExit = $Inventory["${scope}ListingExitCode"]
        if ($scope -eq 'volume' -and -not $IncludeSystemDrive) {
            $complete = -not $matches.Count -and $null -eq $searchExit -and $null -eq $listingExit
        } elseif ($matches.Count) {
            $complete = $searchExit -eq 0 -and $listingExit -eq 0
        } else {
            $complete = $searchExit -eq 1 -and $null -eq $listingExit
        }
        if (-not $complete) { throw "The $scope interpreter search is incomplete" }
    }
    if ($Inventory.interpreterCandidates.Count -or $Inventory.registryMatches.Count) {
        throw 'An interpreter candidate or registration was found'
    }
}
