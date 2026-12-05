param([switch]$Worker, [switch]$HostedAdmission, [string]$Manifest)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if ($Worker -and $HostedAdmission) { throw 'Inspection and worker modes are mutually exclusive.' }

function Get-IdentityFacts
{
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    try
    {
        $groups = @($identity.Groups | ForEach-Object Value)
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public static class ClipboardLogonProbe {
  [StructLayout(LayoutKind.Sequential)] struct Luid { public uint Low; public int High; }
  [StructLayout(LayoutKind.Sequential)] struct Stats { public Luid Token, Authentication; public long Expiration; public uint Type, Level, Charged, Available, Groups, Privileges; public Luid Modified; }
  [DllImport("advapi32.dll", SetLastError=true)] static extern bool GetTokenInformation(SafeAccessTokenHandle token, int info, out Stats data, int size, out int needed);
  public static string Station(SafeAccessTokenHandle token) { int size=Marshal.SizeOf<Stats>(); if(!GetTokenInformation(token,10,out var s,size,out int needed) || needed!=size) throw new InvalidOperationException("Logon identity unavailable.");return $"Service-0x{unchecked((uint)s.Authentication.High):x}-{s.Authentication.Low:x}$"; }
}
'@
        return @{ account = $identity.User.Value; logon = [ClipboardLogonProbe]::Station($identity.AccessToken); batch = $groups -contains 'S-1-5-3'; interactive = $groups -contains 'S-1-5-4' }
    } finally
    { $identity.Dispose() 
    }
}

if ($Worker)
{
    $context = Get-Content -LiteralPath $Manifest -Raw | ConvertFrom-Json -AsHashtable
    foreach ($k in @('RUNNER_OS','RUNNER_ARCH','RUNNER_ENVIRONMENT','RUNNER_TEMP','GITHUB_ACTIONS','GITHUB_REPOSITORY','GITHUB_SHA','GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT','PARITY_MODE','PARITY_SCRATCH','PARITY_PACKAGE','PARITY_DEBUGGER','PROVIDER_REFERENCE_WHEEL','PROVIDER_REFERENCE_SHA'))
    {
        [Environment]::SetEnvironmentVariable($k, $context.env[$k], 'Process')
    }
    $f = Get-IdentityFacts
    if ($env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:GITHUB_REPOSITORY -ne 'thebtf/netcoredbg-mcp' -or $env:PARITY_MODE -ne 'provider-clipboard' -or !$f.batch -or $f.interactive -or $f.account -ne $context.owner.account -or $f.logon -eq $context.owner.logon)
    { throw 'Private noninteractive batch logon was not established.' 
    }
    Add-Type -TypeDefinition @'
using System;
using System.Text;
using System.Runtime.InteropServices;
public static class ClipboardStationProbe {
  [DllImport("user32.dll")] static extern IntPtr GetProcessWindowStation();
  [DllImport("user32.dll", CharSet=CharSet.Unicode, ExactSpelling=true)] static extern bool GetUserObjectInformationW(IntPtr h,int n,StringBuilder name,int size,out int needed);
  public static string Current() { var n=new StringBuilder(256); if(!GetUserObjectInformationW(GetProcessWindowStation(),2,n,512,out _)) throw new InvalidOperationException("Station unknown");return n.ToString(); }
}
'@
    $expected = $f.logon
    $actual = [ClipboardStationProbe]::Current()
    if ($actual -ine $expected)
    { throw 'Private default window station does not match this batch logon.' 
    }
    $env:PROVIDER_CLIPBOARD_STATION = $actual
    Set-Location -LiteralPath $context.workspace
    $out = Join-Path $env:PARITY_SCRATCH 'provider-fields'
    @{ batch = $true; sameRunnerAccount = $true; distinctLogon = $true; station = $actual } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $out 'isolation.json')
    $python = Join-Path $env:PARITY_SCRATCH 'proof-driver/Scripts/python.exe'
    & $python -m tests.native_provider_clipboard *> (Join-Path $out 'worker.log')
    exit $LASTEXITCODE
}

if ($env:RUNNER_OS -ne 'Windows' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:RUNNER_ARCH -ne 'X64' -or $env:GITHUB_REPOSITORY -ne 'thebtf/netcoredbg-mcp' -or $env:PARITY_MODE -ne 'provider-clipboard')
{ throw 'Only the dedicated GitHub-hosted Windows job is admitted.' 
}
$scratch = Join-Path $env:RUNNER_TEMP "native-replacement-$env:GITHUB_RUN_ID-$env:GITHUB_RUN_ATTEMPT"
if ([IO.Path]::GetFullPath($env:PARITY_SCRATCH) -ine [IO.Path]::GetFullPath($scratch))
{ throw 'Unexpected runner scratch.' 
}
$out = Join-Path $scratch 'provider-fields'
New-Item -ItemType Directory -Path $out | Out-Null
if ($HostedAdmission)
{
    if ($env:GITHUB_ACTIONS -cne 'true' -or $env:GITHUB_JOB -cne 'clipboard-preflight' -or
        $env:GITHUB_SHA -cnotmatch '^[a-f0-9]{40}$' -or
        $env:GITHUB_RUN_ID -notmatch '^[1-9][0-9]*$' -or
        $env:GITHUB_RUN_ATTEMPT -notmatch '^[1-9][0-9]*$' -or !$env:ImageVersion)
    { throw 'Not the exact dedicated hosted admission job.' }
    $source = (git rev-parse HEAD).Trim()
    if ($source -cne $env:GITHUB_SHA) { throw 'The checked-out source does not match the hosted run.' }
    $f = Get-IdentityFacts
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;

public static class HostedClipboardSessionProbe
{
    [DllImport("kernel32.dll")] static extern uint WTSGetActiveConsoleSessionId();
    [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] static extern IntPtr GetProcessWindowStation();
    [DllImport("user32.dll")] static extern IntPtr GetThreadDesktop(uint thread);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern bool GetUserObjectInformationW(IntPtr h, int index, StringBuilder name, int size, out int needed);
    [DllImport("wtsapi32.dll", ExactSpelling = true, SetLastError = true)]
    static extern bool WTSQuerySessionInformationW(IntPtr server, uint session, int kind, out IntPtr data, out uint size);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr data);

    public static uint ActiveConsole() => WTSGetActiveConsoleSessionId();
    public static string Station() => ObjectName(GetProcessWindowStation());
    public static string Desktop() => ObjectName(GetThreadDesktop(GetCurrentThreadId()));

    static string ObjectName(IntPtr handle)
    {
        const int UoiName = 2;
        var name = new StringBuilder(256);
        if (handle == IntPtr.Zero || !GetUserObjectInformationW(handle, UoiName, name, name.Capacity * sizeof(char), out _))
            throw new InvalidOperationException("Window station or thread desktop not observed.");
        return name.ToString();
    }

    public static ushort ClientProtocol(uint session)
    {
        const int WtsClientProtocolType = 16;
        if (!WTSQuerySessionInformationW(IntPtr.Zero, session, WtsClientProtocolType, out var data, out var size))
            throw new Win32Exception(Marshal.GetLastWin32Error());
        try
        {
            if (data == IntPtr.Zero || size != sizeof(ushort)) throw new InvalidOperationException("Unexpected protocol metadata.");
            return unchecked((ushort)Marshal.ReadInt16(data));
        }
        finally { WTSFreeMemory(data); }
    }
}
'@
    $process = [Diagnostics.Process]::GetCurrentProcess()
    try { $session = $process.SessionId } finally { $process.Dispose() }
    $console = [HostedClipboardSessionProbe]::ActiveConsole()
    $protocol = [HostedClipboardSessionProbe]::ClientProtocol([uint32]$session)
    $station = [HostedClipboardSessionProbe]::Station()
    $desktop = [HostedClipboardSessionProbe]::Desktop()
    $eligible = $session -gt 0 -and $session -eq $console -and $protocol -eq 0 -and
        $f.interactive -and !$f.batch -and [Environment]::UserInteractive -and
        $station -ieq 'WinSta0' -and $desktop -ieq 'Default'
    @{
        sourceSha = $source; runId = [long]$env:GITHUB_RUN_ID; runAttempt = [int]$env:GITHUB_RUN_ATTEMPT
        runnerImage = $env:ImageVersion; sessionId = $session; consoleSessionId = $console
        clientProtocol = $protocol; interactiveToken = $f.interactive; batchToken = $f.batch
        userInteractive = [Environment]::UserInteractive; station = $station; desktop = $desktop
        topologyEligible = $eligible; clipboardOpened = $false; accessorIdentitiesProven = $false
    } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $out 'host-admission.json')
    if (!$eligible) { throw 'No existing hosted local interactive session was positively identified.' }
    Write-Host 'Hosted console topology observed. Clipboard and actual accessors were not exercised.'
    return
}
$account = [Security.Principal.WindowsIdentity]::GetCurrent()
try { $owner = @{ account = $account.User.Value } } finally { $account.Dispose() }
$policy = Join-Path $scratch 'original-user-rights.inf'
& secedit.exe /export /mergedpolicy /cfg $policy /areas USER_RIGHTS /quiet
$lines = Get-Content -LiteralPath $policy
function Get-Assignment($right)
{
    $line = @($lines | Where-Object { $_ -match "^\s*$right\s*=" })
    if ($line.Count -eq 0)
    { return 
    }
    if ($line.Count -ne 1)
    { throw 'Ambiguous existing assignment.' 
    }
    ($line[0].Split('=', 2)[1]).Split(',') | ForEach-Object { $_.Trim().TrimStart('*') }
}
# Task Scheduler can grant batch rights on registration. Do not register if this exact account
# lacks the existing direct assignment, even if a group would suffice to log on. Never edit policy.
$allowed = @(Get-Assignment 'SeBatchLogonRight'); $denied = @(Get-Assignment 'SeDenyBatchLogonRight')
$me = [Security.Principal.WindowsIdentity]::GetCurrent()
try
{ $subjects = @($owner.account) + @($me.Groups | ForEach-Object Value) 
} finally
{ $me.Dispose() 
}
$hasDirectGrant = $allowed -contains $owner.account
$denyApplies = @($subjects | Where-Object { $denied -contains $_ }).Count -ne 0
@{ existingDirectBatchRight = $hasDirectGrant; explicitDeny = $denyApplies; clipboardOpened = $false } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $out 'admission.json')
if (!$hasDirectGrant -or $denyApplies)
{ throw 'CLIPBOARD_ISOLATION_UNAVAILABLE: no existing direct batch entitlement or a denial applies. No rights, task or clipboard changed.' 
}
$owner = Get-IdentityFacts
$captured = @{}; foreach ($k in @('RUNNER_OS','RUNNER_ARCH','RUNNER_ENVIRONMENT','RUNNER_TEMP','GITHUB_ACTIONS','GITHUB_REPOSITORY','GITHUB_SHA','GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT','PARITY_MODE','PARITY_SCRATCH','PARITY_PACKAGE','PARITY_DEBUGGER','PROVIDER_REFERENCE_WHEEL','PROVIDER_REFERENCE_SHA'))
{ $captured[$k] = [Environment]::GetEnvironmentVariable($k) 
}
$manifest = Join-Path $scratch 'clipboard-context.json'
@{ owner=$owner; env=$captured; workspace=$env:GITHUB_WORKSPACE } | ConvertTo-Json | Set-Content -LiteralPath $manifest
$name = 'netcoredbg-clipboard-proof-' + [guid]::NewGuid().ToString('N')
$action = New-ScheduledTaskAction -Execute (Get-Process -Id $PID).Path -Argument "-NoProfile -NonInteractive -File `"$PSCommandPath`" -Worker -Manifest `"$manifest`"" -WorkingDirectory $env:GITHUB_WORKSPACE
$principal = New-ScheduledTaskPrincipal -UserId $owner.account -LogonType S4U -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 8)
Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Settings $settings | Out-Null
try
{
    Start-ScheduledTask -TaskName $name
    $timer = [Diagnostics.Stopwatch]::StartNew()
    do
    {
        Start-Sleep -Seconds 2
        $info = Get-ScheduledTaskInfo -TaskName $name
        $state = (Get-ScheduledTask -TaskName $name).State
        if ($timer.Elapsed.TotalMinutes -ge 9)
        { throw 'Private proof did not complete.' 
        }
    } while ($state -in 'Running','Queued' -or $info.LastRunTime.Year -lt 2000)
    $log = Join-Path $out 'worker.log'; if (Test-Path -LiteralPath $log)
    { Get-Content -LiteralPath $log 
    }
    if ($info.LastTaskResult -ne 0 -or !(Test-Path -LiteralPath (Join-Path $out 'compared.json')))
    { throw "CLIPBOARD_ISOLATION_OR_PROOF_FAILED: batch result $($info.LastTaskResult)." 
    }
} finally
{
    Stop-ScheduledTask -TaskName $name
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
}
