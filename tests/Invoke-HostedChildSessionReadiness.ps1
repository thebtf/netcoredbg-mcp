$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

# One expressly selected attempt at a distinct Remote Desktop child session on this
# disposable hosted guest. The fixture records the real preconditions, enables the
# documented child session feature, proves through independent WTS observations that a new
# child session exists, retires only the session and process it created, and restores the
# exact original feature value. Ambiguous admission, ownership or cleanup fails the job
# instead of being reported as a child session. It opens no listener, changes no firewall or
# trust setting, stores no credentials, creates no scheduled task and sends no input.
if (!$IsWindows -or ![Environment]::Is64BitProcess -or $env:GITHUB_ACTIONS -cne 'true' -or
    $env:GITHUB_EVENT_NAME -cne 'workflow_dispatch' -or $env:GITHUB_REPOSITORY -cne 'thebtf/netcoredbg-mcp' -or
    $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or $env:RUNNER_ARCH -cne 'X64' -or
    $env:GITHUB_JOB -cne 'child-session-readiness' -or !$env:RUNNER_TEMP -or
    $env:GITHUB_SHA -cnotmatch '^[a-f0-9]{40}$' -or $env:GITHUB_RUN_ID -notmatch '^[1-9][0-9]*$' -or
    $env:GITHUB_RUN_ATTEMPT -notmatch '^[1-9][0-9]*$' -or !$env:ImageVersion)
{
    throw 'Child session readiness requires the dedicated hosted Windows x64 job.'
}

$source = (git rev-parse HEAD).Trim()
if ($source -cne $env:GITHUB_SHA)
{ throw 'The checked-out source does not match the hosted run.' 
}
$out = Join-Path $env:RUNNER_TEMP 'child-session-readiness'
if (Test-Path -LiteralPath $out)
{ throw 'Unexpected existing readiness output.' 
}
New-Item -ItemType Directory -Path $out | Out-Null
$resultPath = Join-Path $out 'child-session-readiness.json'
$marker = Join-Path $out 'child-session-connected.json'
$stop = Join-Path $out 'child-session-stop.signal'

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class HostedChildSessionReadiness
{
    public const uint InvalidSession = 0xFFFFFFFF;

    [DllImport("wtsapi32.dll", SetLastError = true)]
    public static extern bool WTSIsChildSessionsEnabled(out bool enabled);

    [DllImport("wtsapi32.dll", SetLastError = true)]
    public static extern bool WTSEnableChildSessions(bool enable);

    [DllImport("wtsapi32.dll", SetLastError = true)]
    public static extern bool WTSGetChildSessionId(out uint sessionId);

    [DllImport("wtsapi32.dll", ExactSpelling = true, SetLastError = true)]
    static extern bool WTSQuerySessionInformationW(IntPtr server, uint session, int kind, out IntPtr data, out uint size);

    [DllImport("wtsapi32.dll")]
    static extern void WTSFreeMemory(IntPtr data);

    [DllImport("wtsapi32.dll", SetLastError = true)]
    public static extern bool WTSLogoffSession(IntPtr server, uint session, bool wait);

    private const int WtsUserName = 5;
    private const int WtsWinStationName = 6;
    private const int WtsConnectState = 8;

    public static string SessionString(uint session, int kind)
    {
        if (!WTSQuerySessionInformationW(IntPtr.Zero, session, kind, out var data, out var size)) return null;
        try { return data == IntPtr.Zero || size < 2 ? null : Marshal.PtrToStringUni(data); }
        finally { WTSFreeMemory(data); }
    }

    public static int? ConnectState(uint session)
    {
        if (!WTSQuerySessionInformationW(IntPtr.Zero, session, WtsConnectState, out var data, out var size)) return null;
        try { return data == IntPtr.Zero || size < sizeof(int) ? null : Marshal.ReadInt32(data); }
        finally { WTSFreeMemory(data); }
    }
}
'@

function Read-Feature
{
    $value = $false
    if (![HostedChildSessionReadiness]::WTSIsChildSessionsEnabled([ref]$value))
    { throw "Child session feature read failed with Win32 $([Runtime.InteropServices.Marshal]::GetLastPInvokeError())." 
    }
    [bool]$value
}

function Read-Child
{
    $child = [uint32]::MaxValue
    if ([HostedChildSessionReadiness]::WTSGetChildSessionId([ref]$child) -and
        $child -ne [HostedChildSessionReadiness]::InvalidSession)
    { [uint32]$child 
    } else
    { $null 
    }
}

function Write-Result($state)
{
    $state | ConvertTo-Json -Depth 6 | Tee-Object -FilePath $resultPath
}

$parent = [Diagnostics.Process]::GetCurrentProcess()
try
{ $parentSession = [uint32]$parent.SessionId 
} finally
{ $parent.Dispose() 
}
$original = Read-Feature
$preexisting = Read-Child
$service = Get-Service -Name TermService -ErrorAction SilentlyContinue
$rdpClass = '{8B918B82-7985-4C24-89DF-C33AD2BBFBCD}'
$registered = Test-Path -LiteralPath "Registry::HKEY_CLASSES_ROOT\CLSID\$rdpClass\InprocServer32"

$result = [ordered]@{
    sourceSha = $source; run = $env:GITHUB_RUN_ID; attempt = $env:GITHUB_RUN_ATTEMPT; image = $env:ImageVersion
    device = [System.Net.Dns]::GetHostName(); parentSession = $parentSession
    parentWinStation = [HostedChildSessionReadiness]::SessionString($parentSession, 6)
    parentState = [HostedChildSessionReadiness]::ConnectState($parentSession)
    parentUserName = [HostedChildSessionReadiness]::SessionString($parentSession, 5)
    interactive = [Environment]::UserInteractive; userName = [Environment]::UserName
    originalFeatureEnabled = $original; preexistingChild = $preexisting
    terminalServices = if ($service)
    { [string]$service.Status 
    }; rdpClass = $rdpClass; registered = $registered
    route = 'stock-rdp-activex-connecttochildsession'
    featureEnabled = $false; featureRestored = $false
    childSession = $null; childSessionAfter = $null; childUserName = $null; childWinStation = $null
    childState = $null; childStateAfter = $null; childStateFirstObserved = $null; childObservedMilliseconds = $null
    clientPid = $null; clientSession = $null; clientExitCode = $null; connected = $false; established = $false
    logoffIssued = $false; processTerminated = $false
    inputSent = $false; credentialsSupplied = $false; listenerOpened = $false; firewallChanged = $false
    trustChanged = $false; taskCreated = $false; unrelatedSessionsTouched = $false
    status = 'STARTING'
}
Write-Result $result

$admitted = $original -eq $false -and $null -eq $preexisting -and $parentSession -gt 0 -and
[Environment]::UserInteractive -and $service -and $service.Status -eq 'Running' -and $registered
if (!$admitted)
{
    $result.status = if ($null -ne $preexisting)
    { 'EXISTING_CHILD_PRESERVED' 
    } elseif (-not $service -or $service.Status -ne 'Running')
    { 'TERMINAL_SERVICES_UNAVAILABLE' 
    } elseif (!$registered)
    { 'RDP_CLIENT_NOT_REGISTERED' 
    } elseif ($parentSession -le 0 -or ![Environment]::UserInteractive)
    { 'NO_INTERACTIVE_PARENT' 
    } else
    { 'FEATURE_ALREADY_CHANGED' 
    }
    Write-Result $result
    exit 1
}

$client = $null
$established = $false
try
{
    if (![HostedChildSessionReadiness]::WTSEnableChildSessions($true))
    { throw "Child session enable failed with Win32 $([Runtime.InteropServices.Marshal]::GetLastPInvokeError())." 
    }
    $result.featureEnabled = Read-Feature
    if (!$result.featureEnabled)
    { throw 'The enabled child session setting was not observed.' 
    }
    if ($null -ne (Read-Child))
    { throw 'A child session already existed after enabling.' 
    }
    Write-Result $result

    $route = Join-Path $env:RUNNER_TEMP "ncd-032-child-session-route-$env:GITHUB_RUN_ID-$env:GITHUB_RUN_ATTEMPT"
    if (Test-Path -LiteralPath $route) { throw 'Unexpected existing route output.' }
    dotnet publish ./tests/fixtures/ChildSessionRouteClient/ChildSessionRouteClient.csproj -c Release -o $route | Out-Null

    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = Join-Path $route 'ChildSessionRouteClient.exe'
    $start.ArgumentList.Add((Join-Path $out 'client.json'))
    $start.ArgumentList.Add($marker)
    $start.ArgumentList.Add($stop)
    $start.ArgumentList.Add([string]$parentSession)
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.WorkingDirectory = $route
    $client = [Diagnostics.Process]::Start($start)
    $result.clientPid = $client.Id
    $result.clientSession = try
    { [uint32]$client.SessionId 
    } catch
    { $null 
    }
    Write-Result $result

    $deadline = [DateTime]::UtcNow.AddSeconds(180)
    $connection = [DateTime]::UtcNow
    while ([DateTime]::UtcNow -lt $deadline -and !(Test-Path -LiteralPath $marker) -and !$client.HasExited)
    { Start-Sleep -Milliseconds 500 
    }
    $result.connected = Test-Path -LiteralPath $marker

    # A new child session is proven only by independent WTS observations: a session id that is
    # not the parent's, in the active state, under the parent's own user, on its own WinStation.
    $observed = $null
    $active = [DateTime]::UtcNow.AddSeconds(60)
    do
    {
        $observed = Read-Child
        if ($null -ne $observed)
        {
            if ($null -eq $result.childStateFirstObserved)
            {
                $result.childStateFirstObserved = [HostedChildSessionReadiness]::ConnectState([uint32]$observed)
                $result.childObservedMilliseconds = [int]([DateTime]::UtcNow - $connection).TotalMilliseconds
            }
            $result.childSession = $observed
            $result.childState = [HostedChildSessionReadiness]::ConnectState([uint32]$observed)
            if ($result.childState -eq 0) { break }
        }
        Start-Sleep -Milliseconds 500
    } while ([DateTime]::UtcNow -lt $active)

    if ($null -ne $observed)
    {
        $result.childUserName = [HostedChildSessionReadiness]::SessionString([uint32]$observed, 5)
        $result.childWinStation = [HostedChildSessionReadiness]::SessionString([uint32]$observed, 6)
    }
    $established = $null -ne $observed -and $observed -ne $parentSession -and $result.connected -and
    $result.childState -eq 0 -and $result.childUserName -and
    (!$result.parentUserName -or $result.childUserName -eq $result.parentUserName) -and
    $result.childWinStation -and $result.childWinStation -ne $result.parentWinStation
    $result.established = $established
    Write-Result $result
    if (!$established)
    { throw 'No distinct child session was established by the documented route.' 
    }
    $result.status = 'CHILD_SESSION_ESTABLISHED'
    Write-Result $result
} catch
{
    $result.failure = $_.Exception.Message
    $result.status = 'CHILD_SESSION_NOT_ESTABLISHED'
} finally
{
    New-Item -ItemType File -Path $stop -Force | Out-Null
    if ($client)
    {
        if (!$client.WaitForExit(30000))
        {
            try
            { $client.Kill($true); $result.processTerminated = $true 
            } catch
            { $result.terminationFailure = $_.Exception.Message 
            }
            $client.WaitForExit(15000) | Out-Null
        }
        $result.clientExitCode = if ($client.HasExited)
        { $client.ExitCode 
        } else
        { $null 
        }
    }

    # Retire only a session this attempt created, and only while it is still that session.
    # Admission proved no child existed before the attempt, so a child that exists now was
    # created here even when a failed proof never recorded its id. A changed identity is
    # refused instead of being logged off.
    $current = Read-Child
    $own = $null -ne $current -and $current -ne $parentSession -and
        ($null -eq $result.childSession -or $current -eq $result.childSession)
    if ($own)
    {
        if ($null -eq $result.childSession) { $result.childSessionRecoveredForCleanup = $current }
        $result.childStateAfter = [HostedChildSessionReadiness]::ConnectState([uint32]$current)
        $result.logoffIssued = [HostedChildSessionReadiness]::WTSLogoffSession([IntPtr]::Zero, [uint32]$current, $true)
        if (!$result.logoffIssued)
        { $result.logoffError = [Runtime.InteropServices.Marshal]::GetLastPInvokeError() 
        }
        $drain = [DateTime]::UtcNow.AddSeconds(60)
        while ([DateTime]::UtcNow -lt $drain -and $null -ne (Read-Child))
        { Start-Sleep -Milliseconds 500 
        }
    } elseif ($null -ne $current -and $null -ne $result.childSession -and $current -ne $result.childSession)
    { $result.cleanupRefused = 'The observed child session changed identity.' 
    }
    $result.childSessionAfter = Read-Child

    try
    {
        if ((Read-Feature) -ne $original)
        {
            if (![HostedChildSessionReadiness]::WTSEnableChildSessions($original))
            { $result.restoreError = [Runtime.InteropServices.Marshal]::GetLastPInvokeError() 
            }
        }
        $result.featureRestored = (Read-Feature) -eq $original
        $result.featureEnabled = (Read-Feature)
    } catch
    {
        $result.featureRestored = $false
        $result.restoreFailure = $_.Exception.Message
    }

    if ($result.status -eq 'CHILD_SESSION_ESTABLISHED')
    {
        $result.status = if ($null -eq $result.childSessionAfter -and $result.featureRestored -and
            $result.clientExitCode -eq 0)
        { 'CHILD_SESSION_ROUTE_VERIFIED' 
        } else
        { 'CLEANUP_UNPROVEN' 
        }
    }
    Write-Result $result
}

if ($result.status -ne 'CHILD_SESSION_ROUTE_VERIFIED')
{ exit 1 
}
