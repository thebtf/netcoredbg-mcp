param([switch]$Worker, [switch]$Preflight, [string]$Manifest)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if ($Worker -and $Preflight) { throw 'Inspection and worker modes are mutually exclusive.' }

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
if ($Preflight) {
    Write-Host "CLIPBOARD_PREFLIGHT directBatchEntitlement=$hasDirectGrant denyApplies=$denyApplies; inspected policy only, no task registered and no clipboard API used."
    return
}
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
