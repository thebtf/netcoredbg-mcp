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

function Import-DesktopObservation
{
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;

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

function Get-InterpreterInventory
{
    param([switch]$IncludeSystemDrive)

    $patterns = 'python*.exe', 'py.exe', 'pyw.exe', 'pypy*.exe', 'ipy.exe', 'micropython.exe', 'graalpy.exe', 'python*.dll', 'python*.cmd', 'python*.bat'
    $windowsWhere = Join-Path $env:SystemRoot 'System32\where.exe'
    $volumeMatches = @()
    $scanExit = $null
    if ($IncludeSystemDrive) {
        & $windowsWhere /q /r "$env:SystemDrive\" @patterns
        $scanExit = $LASTEXITCODE
        if ($scanExit -notin 0, 1) { throw "System volume interpreter search failed ($scanExit)" }
        if ($scanExit -eq 0) { $volumeMatches = @(& $windowsWhere /r "$env:SystemDrive\" @patterns) }
    }
    & $windowsWhere /q @patterns
    $pathExit = $LASTEXITCODE
    $pathMatches = @()
    if ($pathExit -eq 0) { $pathMatches = @(& $windowsWhere @patterns) }
    if ($pathExit -notin 0, 1)
    { throw "PATH interpreter search failed ($pathExit)"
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
    [ordered]@{
        systemDrive = $env:SystemDrive
        patterns = $patterns
        volumeSearchExitCode = $scanExit
        volumeMatches = $volumeMatches
        path = $env:PATH
        pathSearchExitCode = $pathExit
        pathMatches = $pathMatches
        registryMatches = $registryMatches
    }
}
