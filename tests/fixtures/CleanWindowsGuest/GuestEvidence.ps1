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

function Get-InputDeviceBinding
{
    $drive = Split-Path -Qualifier $PSScriptRoot
    $volumes = @(Get-CimInstance Win32_LogicalDisk -Filter "VolumeName='NCD051IN' AND DriveType=5")
    if ($volumes.Count -ne 1 -or $volumes[0].DeviceID -ne $drive)
    { throw 'The guest observer is not on the unique NCD051IN optical volume'
    }
    [ordered]@{
        drive = $volumes[0].DeviceID
        volume = $volumes[0].VolumeName
        driveType = $volumes[0].DriveType
        device = [GuestDesktop]::CurrentDosDevice($drive)
    }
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
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern uint QueryDosDeviceW(string name, [Out] char[] paths, uint capacity);

    public static string CurrentDosDevice(string drive) {
        var paths = new char[4096];
        uint length = QueryDosDeviceW(drive, paths, (uint)paths.Length);
        if (length == 0) throw new Win32Exception(Marshal.GetLastWin32Error());
        return new string(paths, 0, Array.IndexOf(paths, '\0', 0, (int)length));
    }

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

function Read-LaunchReceipt($Path)
{
    if (Test-Path -LiteralPath $Path)
    {
        try { Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json -ErrorAction Stop }
        catch { return }
    }
}

function Get-BoundedWindowsEvent
{
    param($LogName, $FilterXPath, $FilterHashtable, [int]$MaxEvents)
    try
    {
        if ($FilterXPath)
        { Get-WinEvent -LogName $LogName -FilterXPath $FilterXPath -MaxEvents $MaxEvents -ErrorAction Stop }
        else
        { Get-WinEvent -FilterHashtable $FilterHashtable -MaxEvents $MaxEvents -ErrorAction Stop }
    }
    catch
    {
        if ($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound,*') { throw }
    }
}

function Get-LaunchOwnership($Launch, $Root, $ClientPid, $Starts, $OwnerSid, [datetime]$End)
{
    $birth = [datetime]::new([long]$Root.startTicks, [DateTimeKind]::Utc)
    $roots = @($Starts | Where-Object {
        $_.pid -eq $Root.pid -and $_.parentPid -eq $ClientPid -and $_.image -ieq $Root.imagePath -and
        ($_.creatorSid -eq $OwnerSid -or $_.targetSid -eq $OwnerSid) -and
        [Math]::Abs((([datetime]$_.createdUtc).ToUniversalTime() - $birth).TotalSeconds) -le 2
    })
    if ($roots.Count -ne 1) { return }
    $owned = @{}
    $owned[[long]$Root.pid] = $roots[0]
    foreach ($event in ($Starts | Sort-Object { $_.recordId }))
    {
        $created = ([datetime]$event.createdUtc).ToUniversalTime()
        if ($event.recordId -le $roots[0].recordId -or $created -gt $End) { continue }
        $eventPid = [long]$event.pid
        if ($owned.ContainsKey($eventPid)) { return }
        $parent = $owned[[long]$event.parentPid]
        if ($parent -and $event.parentImage -ieq $parent.image)
        {
            if ($event.creatorSid -ne $OwnerSid -and $event.targetSid -ne $OwnerSid) { return }
            $owned[$eventPid] = $event
        }
        elseif ($event.image -ieq $Launch.stock -or $event.image -ieq $Launch.fixture) { return }
    }
    return $owned
}

function Get-OrdinaryRetirement($Launch, $Starts, $Exits, $OwnerSid)
{
    $result = [ordered]@{ status = 'unobserved'; reason = 'ordinary-peer-not-terminal'; clientPid = $Launch.client.pid }
    if ($Launch.tool -cne 'start_debug' -or $Launch.state -cne 'idle' -or -not $Launch.code -or
        $Launch.invokeAttempted -ne $false -or $Launch.peerExited -ne $true -or $null -eq $Launch.peerExitCode -or
        $Launch.stdinClosed -ne $true -or $Launch.stdoutEof -ne $true -or @($Launch.cleanupErrors).Count -ne 0)
    { return $result }

    $result.status = 'pending'
    $result.reason = 'terminal-ownership-unconfirmed'
    $owned = Get-LaunchOwnership $Launch $Launch.peer $Launch.client.pid $Starts $OwnerSid ([datetime]::UtcNow)
    if (-not $owned) { return $result }
    $stock = @($owned.Values | Where-Object { $_.image -ieq $Launch.stock -and $_.parentPid -eq $Launch.peer.pid })
    if ($stock.Count -ne 1) { return $result }
    $processes = @(
        foreach ($start in ($owned.Values | Sort-Object { $_.recordId }))
        {
            $terminal = @($Exits | Where-Object {
                $_.pid -eq $start.pid -and $_.image -ieq $start.image -and $_.recordId -gt $start.recordId -and
                ([datetime]$_.createdUtc).ToUniversalTime() -ge ([datetime]$start.createdUtc).ToUniversalTime()
            })
            if ($terminal.Count -ne 1 -or $terminal[0].status -notmatch '^0x[0-9a-f]{1,8}$') { break }
            [ordered]@{
                pid = $start.pid; parentPid = $start.parentPid; image = $start.image
                startRecordId = $start.recordId; exitRecordId = $terminal[0].recordId
                startUtc = $start.createdUtc; exitUtc = $terminal[0].createdUtc; exitStatus = $terminal[0].status
            }
        }
    )
    if ($processes.Count -ne $owned.Count) { return $result }
    if ([Convert]::ToUInt32($processes[0].exitStatus, 16) -ne ([long]$Launch.peerExitCode -band 4294967295L))
    { return $result }
    $result.status = 'retired'
    $result.reason = 'original-process-exits-audited'
    $result.processes = $processes
    return $result
}

function Convert-OwnedApplicationEvent($Record, $Owned, $FaultReports, [datetime]$Begin, [datetime]$End)
{
    $utc = $Record.TimeCreated.ToUniversalTime()
    if ($utc -lt $Begin -or $utc -gt $End) { return }
    $fields = @{}
    foreach ($field in ([xml]$Record.ToXml()).Event.EventData.Data)
    {
        if ($field.Name) { $fields[[string]$field.Name] = $field.InnerText }
    }
    $reportId = [guid]::Empty
    if ($Record.ProviderName -eq 'Windows Error Reporting')
    {
        if (-not [guid]::TryParse($fields.ReportId, [ref]$reportId) -or -not $FaultReports.ContainsKey($reportId)) { return }
        $fault = $FaultReports[$reportId]
        if ($utc -lt ([datetime]$fault.utc).ToUniversalTime()) { return }
        $processId = $fault.pid
        $appPath = $fault.image
    }
    else
    {
        if ($fields.ProcessId -notmatch '^0x[0-9a-f]{1,16}$' -or $fields.ProcessCreationTime -notmatch '^0x[0-9a-f]{1,16}$') { return }
        $processId = [Convert]::ToInt64($fields.ProcessId, 16)
        $start = $Owned[$processId]
        if (-not $start -or $fields.AppPath -ine $start.image) { return }
        $appPath = $start.image
        $birth = [datetime]::FromFileTimeUtc([Convert]::ToInt64($fields.ProcessCreationTime, 16))
        if ($utc -lt $birth -or [Math]::Abs((([datetime]$start.createdUtc).ToUniversalTime() - $birth).TotalSeconds) -gt 2) { return }
        if ($Record.ProviderName -eq 'Application Error')
        { [void][guid]::TryParse($fields.IntegratorReportId, [ref]$reportId) }
    }
    $result = [ordered]@{
        provider = $Record.ProviderName; id = $Record.Id; recordId = $Record.RecordId; utc = $utc.ToString('o')
        pid = $processId; image = $appPath
    }
    if ($Record.ProviderName -eq 'Application Error')
    {
        if ($fields.ModuleName -match '^[a-z0-9_.-]{1,128}$') { $result.moduleName = $fields.ModuleName }
        if ($fields.ExceptionCode -match '^(?:0x)?[a-f0-9]{8}$') { $result.exceptionCode = $fields.ExceptionCode }
        if ($reportId -ne [guid]::Empty) { $FaultReports[$reportId] = $result }
    }
    return $result
}

function Get-OwnedApplicationObservation($Launch, $Root, $ClientPid, $Starts, $OwnerSid)
{
    $result = [ordered]@{ status = 'unobserved'; providers = [ordered]@{} }
    $begin = ([datetime]$Launch.startedUtc).ToUniversalTime()
    $end = ([datetime]$Launch.endedUtc).ToUniversalTime()
    $owned = Get-LaunchOwnership $Launch $Root $ClientPid $Starts $OwnerSid $end
    if (-not $owned) { $result.reason = 'launch-ownership-unconfirmed'; return $result }
    $reports = @{}
    foreach ($provider in @(@('Application Error', 1000), @('.NET Runtime', 1026), @('Windows Error Reporting', 1001)))
    {
        $name, $eventId = $provider
        try
        {
            $filter = @{ LogName = 'Application'; ProviderName = $name; Id = $eventId; StartTime = $begin; EndTime = $end }
            $records = @(Get-BoundedWindowsEvent -FilterHashtable $filter -MaxEvents 128)
            if ($records.Count -ge 128) { throw 'Application event evidence bound exceeded' }
            $events = @(foreach ($record in $records) { Convert-OwnedApplicationEvent $record $owned $reports $begin $end })
            $result.providers[$name] = if ($events.Count) { @{ status = 'observed'; events = $events }
            } else { @{ status = 'unobserved'; reason = 'no-attributable-record' } }
            if ($events.Count) { $result.status = 'observed' }
        }
        catch { $result.providers[$name] = @{ status = 'unobserved'; reason = 'query-or-schema-unavailable' } }
    }
    return $result
}
