$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

# One expressly selected attempt at a distinct Remote Desktop child session on this
# disposable hosted guest. The fixture records the real preconditions, enables the
# documented child session feature, proves through independent WTS observations that a new
# child session exists, closes only its client, and observes natural session disappearance
# before restoring the feature. Ambiguous admission, ownership or cleanup fails the job
# instead of being reported as a child session. It opens no listener, changes no firewall or
# trust setting, stores no credentials, creates no scheduled task and sends no input.
if (!$IsWindows -or ![Environment]::Is64BitProcess -or $env:GITHUB_ACTIONS -cne 'true' -or
    $env:GITHUB_EVENT_NAME -cne 'workflow_dispatch' -or $env:GITHUB_REPOSITORY -cne 'thebtf/netcoredbg-mcp' -or
    $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or $env:RUNNER_ARCH -cne 'X64' -or
    $env:GITHUB_JOB -cne 'child-session-readiness' -or !$env:RUNNER_TEMP -or
    $env:GITHUB_SHA -cnotmatch '^[a-f0-9]{40}$' -or $env:GITHUB_RUN_ID -notmatch '^[1-9][0-9]*$' -or
    $env:GITHUB_RUN_ATTEMPT -cne '1' -or !$env:ImageVersion)
{
    throw 'Child session readiness requires the first attempt of the dedicated hosted Windows x64 job.'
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
    private static extern bool WTSGetChildSessionId(out uint sessionId);

    public static bool ObserveChild(out uint sessionId, out int error)
    {
        var success = WTSGetChildSessionId(out sessionId);
        error = success ? 0 : Marshal.GetLastPInvokeError();
        return success;
    }

    [DllImport("wtsapi32.dll", ExactSpelling = true, SetLastError = true)]
    static extern bool WTSQuerySessionInformationW(IntPtr server, uint session, int kind, out IntPtr data, out uint size);

    [DllImport("wtsapi32.dll")]
    static extern void WTSFreeMemory(IntPtr data);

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
    $errorCode = 0
    $success = [HostedChildSessionReadiness]::ObserveChild([ref]$child, [ref]$errorCode)
    if ($success -and $child -ne [HostedChildSessionReadiness]::InvalidSession)
    { return @{ status = 'Present'; sessionId = $child; error = $null } }
    # The API documents the invalid ID on success. The hosted read-only probe observed ERROR_NOT_FOUND.
    if ($success -or $errorCode -eq 1168)
    { return @{ status = 'Absent'; sessionId = $null; error = $errorCode } }
    return @{ status = 'Unknown'; sessionId = $null; error = $errorCode }
}

function Write-Result($state)
{
    $state | ConvertTo-Json -Depth 6 | Tee-Object -FilePath $resultPath
}

$parent = [Diagnostics.Process]::GetCurrentProcess()
try { $parentSession = [uint32]$parent.SessionId } finally { $parent.Dispose() }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
try { $parentSid = $identity.User.Value } finally { $identity.Dispose() }
$original = Read-Feature
$preexisting = Read-Child
$service = Get-Service -Name TermService -ErrorAction SilentlyContinue
$rdpClass = '{8B918B82-7985-4C24-89DF-C33AD2BBFBCD}'
$registered = Test-Path -LiteralPath "Registry::HKEY_CLASSES_ROOT\CLSID\$rdpClass\InprocServer32"
$markerId = [guid]::NewGuid().ToString('N')

$result = [ordered]@{
    sourceSha = $source; run = $env:GITHUB_RUN_ID; attempt = $env:GITHUB_RUN_ATTEMPT; image = $env:ImageVersion
    device = [System.Net.Dns]::GetHostName(); parentSession = $parentSession; parentSid = $parentSid
    parentWinStation = [HostedChildSessionReadiness]::SessionString($parentSession, 6)
    parentState = [HostedChildSessionReadiness]::ConnectState($parentSession)
    parentUserName = [HostedChildSessionReadiness]::SessionString($parentSession, 5)
    interactive = [Environment]::UserInteractive; userName = [Environment]::UserName
    originalFeatureEnabled = $original; preexistingChild = $preexisting
    terminalServices = if ($service) { [string]$service.Status }; rdpClass = $rdpClass; registered = $registered
    route = 'stock-rdp-activex-connecttochildsession'
    stage = 'ADMISSION'; status = 'STARTING'; featureEnableAttempted = $false; featureEnabledByThisAttempt = $false
    featureEnabled = $original; featureRestored = $null; cleanupProven = $false
    childSession = $null; childSessionAfter = $null; childUserName = $null; childWinStation = $null
    childState = $null; childStateAfter = $null; childStateFirstObserved = $null; childObservedMilliseconds = $null
    clientPid = $null; clientStartTicks = $null; clientSession = $null; clientExitCode = $null; clientExited = $false
    markerId = $markerId; connected = $false; established = $false; processTerminated = $false
    inputSent = $false; credentialsSupplied = $false; listenerOpened = $false; firewallChanged = $false
    trustChanged = $false; taskCreated = $false; unrelatedSessionsTouched = $false
}
Write-Result $result

$admitted = !$original -and $preexisting.status -eq 'Absent' -and $parentSession -gt 0 -and $parentSid -and
    $result.parentWinStation -and $result.parentState -eq 0 -and $result.parentUserName -and
    $result.parentUserName -eq $result.userName -and $result.interactive -and
    $service -and $service.Status -eq 'Running' -and $registered
if (!$admitted)
{
    $result.status = if ($preexisting.status -eq 'Unknown') { 'CHILD_ABSENCE_UNCONFIRMED' }
        elseif ($preexisting.status -eq 'Present') { 'EXISTING_CHILD_PRESERVED' }
        elseif (!$service -or $service.Status -ne 'Running') { 'TERMINAL_SERVICES_UNAVAILABLE' }
        elseif (!$registered) { 'RDP_CLIENT_NOT_REGISTERED' }
        elseif ($original) { 'FEATURE_ALREADY_CHANGED' }
        else { 'NO_CONFIRMED_INTERACTIVE_PARENT' }
    Write-Result $result
    exit 1
}

$client = $null
$ownedHandle = $false
$launchAttempted = $false
try
{
    $result.stage = 'BUILD'
    Write-Result $result
    $route = Join-Path $env:RUNNER_TEMP "ncd-032-child-session-route-$env:GITHUB_RUN_ID-$env:GITHUB_RUN_ATTEMPT"
    if (Test-Path -LiteralPath $route) { throw 'Unexpected existing route output.' }
    dotnet publish ./tests/fixtures/ChildSessionRouteClient/ChildSessionRouteClient.csproj -c Release -o $route | Out-Null

    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = Join-Path $route 'ChildSessionRouteClient.exe'
    $start.ArgumentList.Add((Join-Path $out 'client.json'))
    $start.ArgumentList.Add($marker)
    $start.ArgumentList.Add($stop)
    $start.ArgumentList.Add([string]$parentSession)
    $start.ArgumentList.Add($parentSid)
    $start.ArgumentList.Add($markerId)
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.WorkingDirectory = $route

    $result.stage = 'FEATURE_ADMISSION'
    Write-Result $result
    if (Read-Feature) { throw 'The feature changed after initial admission.' }
    $result.childBeforeEnable = Read-Child
    if ($result.childBeforeEnable.status -ne 'Absent') { throw 'Child absence was not confirmed before enabling.' }
    $result.featureEnableAttempted = $true
    if (![HostedChildSessionReadiness]::WTSEnableChildSessions($true))
    { throw "Child session enable failed with Win32 $([Runtime.InteropServices.Marshal]::GetLastPInvokeError())." }
    $result.featureEnabledByThisAttempt = $true
    $result.featureEnabled = Read-Feature
    if (!$result.featureEnabled) { throw 'The enabled child session setting was not observed.' }
    $result.childAfterEnable = Read-Child
    if ($result.childAfterEnable.status -ne 'Absent') { throw 'Child absence was not confirmed after enabling.' }

    $result.stage = 'CLIENT_START'
    Write-Result $result
    $launchAttempted = $true
    $client = [Diagnostics.Process]::Start($start)
    $ownedHandle = $client.Handle -ne [IntPtr]::Zero
    $result.clientPid = $client.Id
    $result.clientStartTicks = $client.StartTime.ToUniversalTime().Ticks.ToString([Globalization.CultureInfo]::InvariantCulture)
    $result.clientSession = $client.SessionId
    if (!$ownedHandle -or $result.clientSession -ne $parentSession) { throw 'Client lifetime or parent session was not confirmed.' }

    $result.stage = 'CONNECTED_MARKER'
    Write-Result $result
    $connection = [Diagnostics.Stopwatch]::StartNew()
    while ($connection.Elapsed.TotalSeconds -lt 180 -and !(Test-Path -LiteralPath $marker) -and !$client.HasExited)
    { Start-Sleep -Milliseconds 500 }
    if ($client.HasExited -or !(Test-Path -LiteralPath $marker)) { throw 'No live client published a connected marker.' }
    $proof = Get-Content -LiteralPath $marker -Raw | ConvertFrom-Json -AsHashtable
    if ($proof -isnot [System.Collections.IDictionary] -or $proof.status -cne 'CONNECTED' -or
        $proof.connected -isnot [bool] -or !$proof.connected -or
        $result.clientPid -ne $proof.clientPid -or $result.clientStartTicks -cne $proof.clientStartTicks -or
        $parentSession -ne $proof.clientSession -or $parentSession -ne $proof.parentSession -or
        $parentSid -cne $proof.parentSid -or $result.userName -cne $proof.parentUserName -or
        $marker -cne $proof.connectedMarker -or $markerId -cne $proof.markerId -or
        $source -cne $proof.sourceSha -or $result.run -cne $proof.run -or $result.attempt -cne $proof.attempt)
    { throw 'The connected marker did not identify the original client and hosted attempt.' }
    $result.connected = $true

    $result.stage = 'CHILD_OBSERVATION'
    Write-Result $result
    $active = [Diagnostics.Stopwatch]::StartNew()
    while ($active.Elapsed.TotalSeconds -lt 60 -and !$client.HasExited)
    {
        $observed = Read-Child
        $result.childObservation = $observed
        if ($observed.status -eq 'Unknown') { throw 'WTS could not confirm the child session state.' }
        if ($observed.status -eq 'Present')
        {
            if ($null -ne $result.childSession -and $result.childSession -ne $observed.sessionId)
            { throw 'The observed child session changed identity.' }
            $result.childSession = $observed.sessionId
            $result.childState = [HostedChildSessionReadiness]::ConnectState($observed.sessionId)
            if ($null -eq $result.childObservedMilliseconds)
            {
                $result.childStateFirstObserved = $result.childState
                $result.childObservedMilliseconds = $connection.ElapsedMilliseconds
            }
            if ($observed.sessionId -ne $parentSession -and $result.childState -eq 0)
            {
                $result.childUserName = [HostedChildSessionReadiness]::SessionString($observed.sessionId, 5)
                $result.childWinStation = [HostedChildSessionReadiness]::SessionString($observed.sessionId, 6)
                $confirmed = Read-Child
                $result.childObservation = $confirmed
                $result.established = $confirmed.status -eq 'Present' -and $confirmed.sessionId -eq $observed.sessionId -and
                    !$client.HasExited -and $result.childUserName -eq $result.parentUserName -and
                    $result.childWinStation -and $result.childWinStation -ne $result.parentWinStation
                if ($result.established) { break }
                if ($confirmed.status -ne 'Present' -or $confirmed.sessionId -ne $observed.sessionId)
                { throw 'WTS did not confirm the same child after the independent observation.' }
            }
        }
        Start-Sleep -Milliseconds 500
    }
    if (!$result.established) { throw 'No distinct active child station under the parent user was confirmed.' }
    $result.status = 'CHILD_SESSION_ESTABLISHED'
    Write-Result $result
} catch
{
    $result.failure = $_.Exception.Message
    $result.failureStage = $result.stage
    $result.status = 'CHILD_SESSION_NOT_ESTABLISHED'
} finally
{
    $result.stage = 'CLIENT_EOF'
    if ($client)
    {
        try { New-Item -ItemType File -Path $stop | Out-Null }
        catch { $result.stopSignalFailure = $_.Exception.Message }
        try { $client.StandardInput.Close() }
        catch { $result.eofFailure = $_.Exception.Message }
        try
        {
            if (!$client.WaitForExit(30000) -and $ownedHandle)
            {
                $client.Kill()
                $result.processTerminated = $true
                $client.WaitForExit(15000) | Out-Null
            }
        } catch { $result.terminationFailure = $_.Exception.Message }
        try
        {
            $result.clientExited = $client.HasExited
            if ($result.clientExited) { $result.clientExitCode = $client.ExitCode }
        } catch { $result.exitObservationFailure = $_.Exception.Message }
        finally { $client.Dispose() }
    }

    if ($result.featureEnabledByThisAttempt)
    {
        $result.stage = 'NATURAL_CHILD_DRAIN'
        try
        {
            $drain = [Diagnostics.Stopwatch]::StartNew()
            do
            {
                $current = Read-Child
                $result.childSessionAfter = $current.sessionId
                $result.childAfter = $current
                $result.childStateAfter = if ($current.status -eq 'Present')
                { [HostedChildSessionReadiness]::ConnectState($current.sessionId) }
                if ($current.status -eq 'Absent' -or !$result.clientExited) { break }
                Start-Sleep -Milliseconds 500
            } while ($drain.Elapsed.TotalSeconds -lt 60)

            $result.stage = 'FEATURE_RESTORE'
            if ((!$launchAttempted -or $result.clientExited) -and $current.status -eq 'Absent')
            {
                $result.featureEnabled = Read-Feature
                if ($result.featureEnabled)
                {
                    $result.childBeforeRestore = Read-Child
                    if ($result.childBeforeRestore.status -eq 'Absent')
                    {
                        if (![HostedChildSessionReadiness]::WTSEnableChildSessions($false))
                        { throw "Child session restore failed with Win32 $([Runtime.InteropServices.Marshal]::GetLastPInvokeError())." }
                        $result.featureEnabled = Read-Feature
                        $result.featureRestored = !$result.featureEnabled
                        $result.childAfterRestore = Read-Child
                    }
                }
            }
        } catch { $result.cleanupFailure = $_.Exception.Message }

        $result.cleanupProven = $result.featureRestored -eq $true -and
            $result.childAfterRestore.status -eq 'Absent' -and
            (!$launchAttempted -or ($result.clientExited -and !$result.processTerminated))
    }

    if ($result.featureEnableAttempted -and (!$result.cleanupProven -or ($result.established -and $result.clientExitCode -ne 0)))
    {
        $result.status = 'CLEANUP_UNPROVEN'
        $result.cleanupDisposition = 'Leave the dedicated disposable worker to retire.'
    }
    elseif ($result.status -eq 'CHILD_SESSION_ESTABLISHED')
    { $result.status = 'CHILD_SESSION_ROUTE_VERIFIED' }
    $result.stage = 'COMPLETE'
    Write-Result $result
}

if ($result.status -ne 'CHILD_SESSION_ROUTE_VERIFIED') { exit 1 }
