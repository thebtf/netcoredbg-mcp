[CmdletBinding(DefaultParameterSetName = 'Proof')]
param(
    [Parameter(ParameterSetName = 'Hosted')][switch]$HostedAdmission,
    [Parameter(ParameterSetName = 'Integrated')][switch]$IntegratedAdmission
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$qualification = !$HostedAdmission -and !$IntegratedAdmission -and $env:PARITY_CARD -ceq 'NCD-033' -and $env:PARITY_MODE -ceq 'qualification'
$integrated = $IntegratedAdmission -and $env:PARITY_CARD -ceq 'NCD-006' -and
    $env:GITHUB_EVENT_NAME -ceq 'workflow_dispatch' -and $env:PARITY_MODE -ceq 'qualification' -and
    (($env:CANDIDATE_SCOPE -ceq 'candidate-assembled' -and
        $(python -I -S -B (Join-Path $PSScriptRoot 'native_ui_assembly_admission.py')) -ceq 'ADMITTED') -or
        (!$env:CANDIDATE_SCOPE -and $env:PARITY_DISPATCH_MODE -ceq 'qualification' -and
         $env:PARITY_RUN_TITLE -ceq 'Native replacement / NCD-006') -or
        ($env:CANDIDATE_SCOPE -ceq 'candidate-ui' -and $env:PARITY_DISPATCH_MODE -ceq 'diagnostic' -and
         $env:CANDIDATE_MODE -ceq 'diagnostic' -and $env:CANDIDATE_RUN -cmatch '\A[1-9][0-9]*/[1-9][0-9]*\z' -and
         $env:PARITY_RUN_TITLE -ceq 'Candidate diagnostic / candidate-ui / windows-x64')) -and $env:PARITY_INSTALL_PLATFORM -ceq 'windows-x64' -and
    $env:PARITY_READ_PROFILE -ceq 'both' -and $env:PARITY_JOB_ID -cmatch '^[1-9][0-9]*$'

if ($env:GITHUB_ACTIONS -cne 'true' -or $env:RUNNER_OS -cne 'Windows' -or
    $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or $env:RUNNER_ARCH -cne 'X64' -or
    $env:GITHUB_REPOSITORY -cne 'thebtf/netcoredbg-mcp' -or ($IntegratedAdmission -and !$integrated) -or
    (!$integrated -and !$qualification -and $env:PARITY_MODE -cne 'provider-clipboard') -or
    $env:GITHUB_JOB -cne $(if ($HostedAdmission) { 'clipboard-preflight' } else { 'parity' }) -or
    $env:GITHUB_SHA -cnotmatch '^[a-f0-9]{40}$' -or $env:GITHUB_RUN_ID -notmatch '^[1-9][0-9]*$' -or
    $env:GITHUB_RUN_ATTEMPT -notmatch '^[1-9][0-9]*$' -or !$env:ImageVersion -or !$env:RUNNER_TEMP)
{ throw 'Only the dedicated GitHub-hosted Windows job is admitted.' }

$source = (git rev-parse HEAD).Trim()
if ($source -cne $env:GITHUB_SHA) { throw 'The checked-out source does not match the hosted run.' }
$scratch = Join-Path $env:RUNNER_TEMP "native-replacement-$env:GITHUB_RUN_ID-$env:GITHUB_RUN_ATTEMPT"
if ([IO.Path]::GetFullPath($env:PARITY_SCRATCH) -ine [IO.Path]::GetFullPath($scratch))
{ throw 'Unexpected runner scratch.' }
$destination = if ($integrated) { Join-Path $scratch 'clipboard-host-admission.json' } else {
    $out = Join-Path $scratch $(if ($qualification) { 'evidence/clipboard' } else { 'provider-fields' })
    New-Item -ItemType Directory -Path $out | Out-Null
    Join-Path $out 'host-admission.json'
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
try { $groups = @($identity.Groups | ForEach-Object Value) } finally { $identity.Dispose() }
$interactive = $groups -contains 'S-1-5-4'
$batch = $groups -contains 'S-1-5-3'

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
    [DllImport("user32.dll", SetLastError = true)] static extern IntPtr GetThreadDesktop(uint thread);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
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
    $interactive -and !$batch -and [Environment]::UserInteractive -and
    $station -ieq 'WinSta0' -and $desktop -ieq 'Default'
$admission = @{
    sourceSha = $source; runId = [long]$env:GITHUB_RUN_ID; runAttempt = [int]$env:GITHUB_RUN_ATTEMPT
    runnerImage = $env:ImageVersion; job = $env:GITHUB_JOB; sessionId = $session; consoleSessionId = $console
    clientProtocol = $protocol; interactiveToken = $interactive; batchToken = $batch
    userInteractive = [Environment]::UserInteractive; station = $station; desktop = $desktop
    topologyEligible = $eligible; clipboardOpened = $false; accessorIdentitiesProven = $false
}
if ($integrated) {
    $admission.card = $env:PARITY_CARD
    $admission.jobId = [long]$env:PARITY_JOB_ID
    $admission.runnerImage = (@($env:ImageOS, $env:ImageVersion) | Where-Object { $_ }) -join ':'
    New-Item -ItemType File -Path $destination | Out-Null
}
$admission | ConvertTo-Json | Set-Content -LiteralPath $destination
if (!$eligible) { throw 'No existing hosted local interactive session was positively identified.' }
if ($HostedAdmission -or $integrated)
{
    Write-Host 'Hosted console topology observed. Clipboard and actual accessors were not exercised.'
    return
}

$env:PROVIDER_CLIPBOARD_SESSION = [string]$session
$env:PROVIDER_CLIPBOARD_STATION = $station
$driver = if ($qualification) { 'provider-qualification/published/proof-driver/Scripts/python.exe' } else { 'proof-driver/Scripts/python.exe' }
& (Join-Path $scratch $driver) -m tests.native_provider_clipboard
