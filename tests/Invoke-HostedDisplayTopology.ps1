param(
    [Parameter(Mandatory)] [ValidateSet('guest-publisher')] [string] $Mode,
    [string] $LeaseId
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

if (!$IsWindows -or $env:GITHUB_ACTIONS -ne 'true' -or $env:GITHUB_EVENT_NAME -ne 'workflow_dispatch' -or
    $env:GITHUB_REPOSITORY -ne 'thebtf/netcoredbg-mcp' -or $Mode -cne 'guest-publisher' -or
    $env:RUNNER_OS -ne 'Windows' -or $env:RUNNER_ARCH -ne 'X64' -or !$env:ImageOS -or !$env:RUNNER_TEMP -or
    $env:GITHUB_RUN_ATTEMPT -cne '1' -or
    !(($env:NCD031_RUNNER_ENVIRONMENT -eq 'github-hosted' -and $env:NCD031_DISPLAY_MODE -ceq $Mode -and
            !$LeaseId -and
            (($env:GITHUB_JOB -ceq 'parity' -and $env:PARITY_CARD -ceq 'NCD-031' -and
                $env:PARITY_MODE -cin @('owned-reads', 'qualification') -and
                ($env:PARITY_MODE -cne 'qualification' -or $env:PARITY_JOB_ID -cmatch '^[1-9][0-9]*$') -and
                $env:PARITY_POINTER_CASE -ceq 'physical-click' -and $env:PARITY_READ_PROFILE -ceq 'primary') -or
            ($env:GITHUB_JOB -ceq 'raster-qualification' -and $env:PARITY_CARD -ceq 'NCD-036' -and
            $env:PARITY_MODE -ceq 'qualification' -and $env:RASTER_JOB_ID -cmatch '^[1-9][0-9]*$' -and $env:RASTER_ROOT))) -or
        ($env:GITHUB_JOB -ceq 'parity' -and $env:PARITY_CARD -ceq 'NCD-006' -and
        (($env:CANDIDATE_SCOPE -ceq 'candidate-assembled' -and
            $(python -I -S -B (Join-Path $PSScriptRoot 'native_ui_assembly_admission.py')) -ceq 'ADMITTED') -or
        (!$env:CANDIDATE_SCOPE -and $env:PARITY_MODE -ceq 'qualification' -and $env:PARITY_DISPATCH_MODE -ceq 'qualification' -and
        $env:PARITY_RUN_TITLE -ceq 'Native replacement / NCD-006') -or
        ($env:PARITY_MODE -ceq 'qualification' -and $env:PARITY_DISPATCH_MODE -ceq 'diagnostic' -and
        $env:CANDIDATE_SCOPE -ceq 'candidate-ui' -and $env:CANDIDATE_MODE -ceq 'diagnostic' -and
        $env:CANDIDATE_RUN -cmatch '\A[1-9][0-9]*/[1-9][0-9]*\z' -and
        $env:PARITY_RUN_TITLE -ceq 'Candidate diagnostic / candidate-ui / windows-x64') -or
        ($env:PARITY_MODE -ceq 'ui-downstream' -and $env:PARITY_DISPATCH_MODE -ceq 'diagnostic' -and
        $env:PARITY_RUN_TITLE -ceq 'Native diagnostic / NCD-006 / ui-downstream')) -and
        $env:PARITY_INSTALL_PLATFORM -ceq 'windows-x64' -and $env:PARITY_READ_PROFILE -ceq 'both' -and
        $env:RUNNER_ENVIRONMENT -ceq 'github-hosted' -and
        $env:ImageOS -cin @('win25', 'win25-vs2026') -and $env:ImageVersion -and
        $env:RUNNER_OS -ceq 'Windows' -and $env:RUNNER_ARCH -ceq 'X64' -and
        $LeaseId -cmatch '\A[a-f0-9]{32}\z' -and $env:GITHUB_SHA -cmatch '\A[a-f0-9]{40}\z' -and
        $env:PARITY_JOB_ID -cmatch '\A[1-9][0-9]*\z' -and $env:GITHUB_RUN_ID -cmatch '\A[1-9][0-9]*\z' -and
        $env:PARITY_SCRATCH -and [IO.Path]::IsPathFullyQualified($env:PARITY_SCRATCH) -and
        [IO.Path]::IsPathFullyQualified($env:RUNNER_TEMP) -and
        [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetFullPath($env:PARITY_SCRATCH)) -eq
        [IO.Path]::GetFullPath((Join-Path $env:RUNNER_TEMP "native-replacement-$env:GITHUB_RUN_ID-1")))))
{
    throw 'NO_TOPOLOGY: this operation requires the disposable hosted Windows x64 job.'
}

$integrated = $env:PARITY_CARD -ceq 'NCD-006'
$raster = $env:GITHUB_JOB -ceq 'raster-qualification'
$observedStatus = if ($integrated)
{ 'DISPLAY_LIFETIME_COMPLETED' 
} elseif ($raster)
{ 'INSTALLED_RASTER_OBSERVED' 
} else
{ 'INSTALLED_CLICK_OBSERVED' 
}
$runnerEnvironment = $env:NCD031_RUNNER_ENVIRONMENT
$evidencePath = Join-Path $env:RUNNER_TEMP 'ncd-031-display-topology.json'
if ($integrated)
{
    $runnerEnvironment = $env:RUNNER_ENVIRONMENT
    $displayRoot = Join-Path $env:PARITY_SCRATCH 'hosted-display'
    foreach ($path in @($env:PARITY_SCRATCH, $displayRoot))
    {
        $directory = Get-Item -LiteralPath $path -Force
        if (!$directory.PSIsContainer -or ($directory.Attributes -band [IO.FileAttributes]::ReparsePoint))
        { throw 'NO_TOPOLOGY: the integrated display scratch must be an owned directory.' 
        }
    }
    $evidencePath = Join-Path $displayRoot 'display-topology.json'
    $readyPath = Join-Path $displayRoot 'ready.json'
    $releasePath = Join-Path $displayRoot 'release.json'
    if ((Test-Path -LiteralPath $evidencePath) -or (Test-Path -LiteralPath $readyPath))
    { throw 'NO_TOPOLOGY: the integrated display scratch already contains a controller receipt.' 
    }
    [IO.File]::Open((Join-Path $displayRoot 'controller.lock'), [IO.FileMode]::CreateNew).Dispose()
}
$cleanupStarted = $false
$evidence = [ordered]@{
    status = 'NO_TOPOLOGY'
    reason = 'Diagnostic did not complete; see the last recorded stage.'
    mode = $Mode
    stages = [Collections.Generic.List[object]]::new()
    runner = [ordered]@{
        name = $env:RUNNER_NAME; environment = $runnerEnvironment; image = $env:ImageOS
        imageVersion = $env:ImageVersion; os = [Runtime.InteropServices.RuntimeInformation]::OSDescription
        architecture = [Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture.ToString()
        session = $null; sha = $env:GITHUB_SHA; runId = $env:GITHUB_RUN_ID
        attempt = $env:GITHUB_RUN_ATTEMPT; job = $env:GITHUB_JOB; jobId = $(if ($raster)
            { $env:RASTER_JOB_ID
            } else
            { $env:PARITY_JOB_ID
            })
    }
    archive = [ordered]@{ version = '26.12.3'; assetId = 825458097; sha256 = $null; signatures = @() }
    pnp = [ordered]@{
        instanceId = $null; hardwareId = $null
        registerState = 'not-attempted'; bindState = 'not-attempted'; needsReboot = $null; started = $false
        publishedInf = $null; stagedInfSha256 = $null
        snapshots = [Collections.Generic.List[object]]::new()
        setupApi = [ordered]@{ status = 'unavailable'; reason = 'Staging did not start.'; beforeByteOffset = $null; rows = @() }
    }
    publisher = [ordered]@{
        policy = 'guest-only-leaf'
        store = 'LocalMachine\TrustedPublisher'
        signerSha256 = $null; presentBefore = $null; addState = 'not-attempted'; presentAtStaging = $null
        removeState = 'not-attempted'; presentAfter = $null; baselineRestored = $null
    }
    before = @(); during = @(); after = @()
    edid = [ordered]@{ sha256 = $null; hardwareId = 'NCDD031'; admission = 'NOT_ATTEMPTED' }
    cleanup = [ordered]@{ status = 'pending'; errors = @() }
}

if ($integrated)
{
    $evidence.lifetime = [ordered]@{
        identity = [ordered]@{
            leaseId = $LeaseId; controllerPid = [string]$PID; sha = $env:GITHUB_SHA
            runId = $env:GITHUB_RUN_ID; attempt = $env:GITHUB_RUN_ATTEMPT; jobId = $env:PARITY_JOB_ID
        }
        pair = @(); release = $null; afterRelease = @()
    }
}

function Read-LiveDisplayRelease([string] $Json, $Identity)
{
    $message = ConvertFrom-Json -InputObject $Json -AsHashtable -NoEnumerate
    if ($message -isnot [Collections.IDictionary] -or $message.Count -ne 2 -or
        $message.identity -isnot [Collections.IDictionary] -or $message.identity.Count -ne $Identity.Count)
    { throw 'Malformed display release signal.' 
    }
    foreach ($key in $Identity.Keys)
    {
        if ($message.identity[$key] -isnot [string] -or $message.identity[$key] -cne $Identity[$key])
        { throw 'The display release signal belongs to another controller or run.' 
        }
    }
    if ($message.state -isnot [string] -or $message.state -cnotin @('completed', 'aborted'))
    { throw 'Invalid display release state.' 
    }
    return $message.state
}

function Wait-LiveDisplayRelease([long] $Deadline)
{
    while ([Diagnostics.Stopwatch]::GetTimestamp() -lt $Deadline)
    {
        if (Test-Path -LiteralPath $releasePath)
        {
            $signal = Get-Item -LiteralPath $releasePath -Force
            if ($signal.PSIsContainer -or ($signal.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $signal.Length -gt 4096)
            { throw 'Invalid file for the display release signal.' 
            }
            return Read-LiveDisplayRelease ([IO.File]::ReadAllText($releasePath)) $evidence.lifetime.identity
        }
        Start-Sleep -Milliseconds 200
    }
    throw 'The caller did not release the owned display before its deadline.'
}

function Save-Evidence
{
    # Step cancellation must leave the last complete JSON checkpoint readable.
    $pendingPath = "$evidencePath.pending"
    $evidence | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $pendingPath -Encoding utf8
    [IO.File]::Move($pendingPath, $evidencePath, $true)
}

function Write-Stage([string] $Name, [string] $State, $Detail)
{
    $entry = [ordered]@{ name = $Name; state = $State; utc = [DateTime]::UtcNow.ToString('o'); detail = $Detail }
    $evidence.stages.Add($entry)
    try
    {
        Write-Host ('display-{0} {1}' -f $Mode, ($entry | ConvertTo-Json -Depth 5 -Compress))
        Save-Evidence
    } catch
    {
        if (!$cleanupStarted)
        { throw
        }
        $evidence.cleanup.errors += "Receipt write failed ($Name / ${State}): $($_.Exception.Message)"
    }
}

function Invoke-Stage([string] $Name, [scriptblock] $Action)
{
    Write-Stage $Name 'start'
    try
    {
        & $Action
        Write-Stage $Name 'completed'
    } catch
    {
        Write-Stage $Name 'failed' $_.Exception.Message
        throw
    }
}

function Initialize-GuestPublisher($Receipt, [scriptblock] $Observe, [scriptblock] $Add)
{
    $Receipt.presentBefore = & $Observe
    if ($Receipt.presentBefore)
    {
        $Receipt.addState = 'preexisting'
    } else
    {
        $Receipt.addState = 'unknown'
        & $Add
        $Receipt.addState = 'owned'
    }
    $Receipt.presentAtStaging = & $Observe
    if (!$Receipt.presentAtStaging)
    { throw 'The pinned publisher was not present before staging.'
    }
}

function Restore-GuestPublisher($Receipt, [scriptblock] $RemoveOwned, [scriptblock] $Observe)
{
    try
    {
        if ($Receipt.addState -eq 'owned')
        {
            $Receipt.removeState = 'unknown'
            & $RemoveOwned
            $Receipt.removeState = 'removed'
        }
    } finally
    {
        $Receipt.presentAfter = & $Observe
        $Receipt.baselineRestored = $Receipt.presentAfter -eq $Receipt.presentBefore
    }
    if (!$Receipt.baselineRestored)
    { throw 'The pinned publisher store baseline was not restored.'
    }
}

function Retire-OwnedDisplay($Device, $Pnp, $Cleanup, [scriptblock] $IsAbsent)
{
    try
    { $Device.Dispose()
    } catch
    {
        $Cleanup.setupSetCloseError = $_.Exception.GetBaseException().Message
        $Cleanup.errors += "Closing the owned SetupAPI device list failed: $($Cleanup.setupSetCloseError)"
    }
    Write-Stage 'device.close-setup-set' $(if ($Cleanup.setupSetCloseError)
        { 'failed'
        } else
        { 'completed'
        })
    $instanceId = $Pnp.instanceId
    $Cleanup.deviceRemoveState = 'not-attempted'
    if (!(& $IsAbsent $instanceId))
    {
        if ($Pnp.registerState -ne 'registered')
        { throw 'Registration ownership is unknown; the exact root instance will not be removed.'
        }
        $Cleanup.deviceRemoveState = 'unknown'
        Write-Stage 'device.remove-exact-root' 'unknown' $instanceId
        $Cleanup.removeDevice = Invoke-Pnp 'device.remove' @('/remove-device', $instanceId)
        if ($Cleanup.removeDevice.state -eq 'unknown')
        { throw 'The exact device removal outcome is unknown.'
        }
        $Cleanup.deviceRemoveState = 'exited'
    }
    $deadline = [Diagnostics.Stopwatch]::StartNew()
    do
    {
        $Cleanup.deviceAbsent = & $IsAbsent $instanceId
        if (!$Cleanup.deviceAbsent)
        { Start-Sleep -Milliseconds 500
        }
    } until ($Cleanup.deviceAbsent -or $deadline.Elapsed.TotalSeconds -ge 8)
    if (!$Cleanup.deviceAbsent)
    { throw 'The exact device instance remains registered, including phantom devices.'
    }
    Write-Stage 'device.verify-absent' 'absent' $instanceId
    return $true
}

function Restore-OwnedPublisher($Receipt, $Publisher, [scriptblock] $Observe)
{
    Write-Stage 'publisher.restore' 'start' ([ordered]@{} + $Receipt)
    Restore-GuestPublisher $Receipt {
        Write-Stage 'publisher.remove-owned' 'start' ([ordered]@{} + $Receipt)
        $Publisher.Remove()
    } $Observe
    Write-Stage 'publisher.restore' 'completed' $Receipt
}

function Invoke-BoundedCommand([string] $Stage, [string] $Command, [string[]] $Arguments,
    [int] $TimeoutMs, [int] $OutputLimit, [switch] $Inventory, [ref] $ResultSink)
{
    $start = [Diagnostics.ProcessStartInfo]::new($Command)
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    foreach ($argument in $Arguments)
    { $start.ArgumentList.Add($argument)
    }

    $result = [ordered]@{
        state = 'unknown'; exitCode = $null; pid = $null; processExited = $false; deadlineExceeded = $false
        stdout = ''; stderr = ''; stdoutTruncated = $false; stderrTruncated = $false
    }
    Write-Stage $Stage 'start' @{ arguments = $Arguments; timeoutMs = $TimeoutMs }
    $child = $null
    $streams = @{}
    try
    {
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $child = [Diagnostics.Process]::Start($start)
        $result.pid = $child.Id
        $streams = @{
            stdout = @{ reader = $child.StandardOutput; buffer = [char[]]::new(4096); text = [Text.StringBuilder]::new() }
            stderr = @{ reader = $child.StandardError; buffer = [char[]]::new(4096); text = [Text.StringBuilder]::new() }
        }
        foreach ($stream in $streams.Values)
        {
            $stream.read = $stream.reader.ReadAsync($stream.buffer, 0, $stream.buffer.Length)
        }
        while ($clock.ElapsedMilliseconds -lt $TimeoutMs)
        {
            foreach ($name in $streams.Keys)
            {
                $stream = $streams[$name]
                if (!$stream.read -or !$stream.read.IsCompleted)
                { continue
                }
                $count = $stream.read.GetAwaiter().GetResult()
                $stream.read = $null
                if ($count -eq 0)
                { continue
                }
                $kept = [Math]::Min($count, $OutputLimit - $stream.text.Length)
                $null = $stream.text.Append($stream.buffer, 0, $kept)
                if ($kept -lt $count)
                { $result["$($name)Truncated"] = $true
                }
                $stream.read = $stream.reader.ReadAsync($stream.buffer, 0, $stream.buffer.Length)
            }
            if ($child.HasExited -and !$streams.stdout.read -and !$streams.stderr.read)
            {
                $result.state = 'exited'
                $result.exitCode = $child.ExitCode
                $result.processExited = $true
                break
            }
            if (!$streams.stdout.read.IsCompleted -and !$streams.stderr.read.IsCompleted)
            {
                Start-Sleep -Milliseconds 15
            }
        }
        $result.deadlineExceeded = $result.state -eq 'unknown'
    } catch
    {
        $result.error = $_.Exception.Message
    } finally
    {
        foreach ($name in $streams.Keys)
        { $result[$name] = $streams[$name].text.ToString().TrimEnd()
        }
        $receipt = [ordered]@{} + $result
        if ($Inventory)
        {
            # Ownership checks use the complete inventory, but logs disclose only MttVDD entries.
            $ownedEntries = ($result.stdout -split '\r?\n\s*\r?\n') | Where-Object { $_ -match '(?im):[ \t]*MttVDD\.inf[ \t]*\r?$' }
            $ownedOutput = $ownedEntries -join ([Environment]::NewLine * 2)
            $receipt.stdout = $ownedOutput.Substring(0, [Math]::Min($ownedOutput.Length, 8192))
            $receipt.stdoutTruncated = $result.stdoutTruncated -or $ownedOutput.Length -gt 8192
            if ($receipt.stderr.Length -gt 8192)
            {
                $receipt.stderr = $receipt.stderr.Substring(0, 8192)
                $receipt.stderrTruncated = $true
            }
        }
        if ($null -ne $ResultSink)
        { $ResultSink.Value = $result
        }
        try
        {
            Write-Stage $Stage $result.state $receipt
        } finally
        {
            if ($child)
            {
                try
                {
                    if (!$child.HasExited)
                    {
                        try
                        { Write-Stage "$Stage.owned-process-cleanup" 'start' @{ pid = $result.pid }
                        } finally
                        {
                            try
                            { $child.Kill()
                            } catch
                            { if (!$child.HasExited)
                                { throw
                                }
                            }
                            $result.processExited = $child.WaitForExit(2000)
                        }
                        Write-Stage "$Stage.owned-process-cleanup" $(if ($result.processExited)
                            { 'completed'
                            } else
                            { 'unknown'
                            }) @{ pid = $result.pid }
                    } else
                    {
                        $result.processExited = $true
                    }
                } catch
                {
                    Write-Stage "$Stage.owned-process-cleanup" 'unknown' @{ pid = $result.pid; error = $_.Exception.Message }
                } finally
                {
                    $child.Dispose()
                }
            }
        }
    }
    return $result
}

function Test-PnpRepeatAllowed([string[]] $Arguments, [bool] $ProcessExited)
{
    $ProcessExited -and $Arguments[0] -in @('/enum-drivers', '/enum-devices')
}

function Invoke-Pnp([string] $Stage, [string[]] $Arguments, [int] $TimeoutMs = 8000, [switch] $Inventory)
{
    $key = ConvertTo-Json -InputObject $Arguments -Compress
    if ($unknownPnp.Contains($key))
    {
        Write-Stage $Stage 'blocked' 'An identical command has an unknown outcome and will not be replayed.'
        throw "PnP command not replayed ($Stage); see stages."
    }
    $limit = if ($Inventory)
    { 256KB
    } else
    { 8192
    }
    $result = Invoke-BoundedCommand $Stage $pnputil $Arguments $TimeoutMs $limit -Inventory:$Inventory
    if ($result.state -eq 'unknown' -and !(Test-PnpRepeatAllowed $Arguments $result.processExited))
    { $null = $unknownPnp.Add($key)
    }
    return $result
}

function Read-SetupApiStageReceipt($Child)
{
    $Child.backend = 'setupapi-noninteractive-setupcopyoeminfw'
    $Child.copyMarkerObserved = $false
    $Child.native = $null
    $prefix = 'NCD031-STAGING '
    foreach ($line in ($Child.stdout -split '\r?\n'))
    {
        if ($line -ceq 'NCD031-SETUPCOPYOEMINFW-START')
        { $Child.copyMarkerObserved = $true
        }
        if ($line.StartsWith($prefix, [StringComparison]::Ordinal) -and !$Child.stdoutTruncated)
        {
            $Child.native = $line.Substring($prefix.Length) | ConvertFrom-Json -ErrorAction SilentlyContinue
        }
    }
    $errorFileExists = 80
    $Child.nativeStatus = if ($Child.state -ne 'exited' -or $Child.exitCode -ne 0 -or
        !$Child.copyMarkerObserved -or $Child.native.copied -isnot [bool])
    { 'no-ack'
    } elseif ($Child.native.copied)
    { 'copied'
    } elseif ($Child.native.lastError -eq $errorFileExists)
    { 'rejected-preexisting'
    } else
    { 'refused'
    }
    $Child.publishedInf = $null
    if ($Child.native.destinationInf)
    {
        $name = [IO.Path]::GetFileName($Child.native.destinationInf)
        if ($name -match '\Aoem[0-9]+\.inf\z')
        { $Child.publishedInf = $name
        }
    }
    return $Child
}

function Invoke-SetupApiStage([string] $Inf, [string] $ExpectedSha256)
{
    $arguments = @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', $stagingHelper,
        '-InfPath', $Inf, '-ExpectedSha256', $ExpectedSha256)
    $child = $null
    try
    {
        $null = Invoke-BoundedCommand 'driver.stage' (Join-Path $PSHOME 'pwsh.exe') $arguments 25000 8192 -ResultSink ([ref] $child)
    } finally
    {
        # Cleanup needs the child's acknowledgement even when writing its terminal receipt fails.
        if ($null -ne $child)
        { $evidence.pnp.stage = Read-SetupApiStageReceipt $child
        }
    }
    Write-Stage 'driver.stage.receipt' $child.nativeStatus $child
}

function Add-PnpSnapshot([string] $InstanceId, [string] $Phase)
{
    $arguments = @('/enum-devices', '/instanceid', $InstanceId)
    if ($Phase -eq 'connected')
    { $arguments += '/connected'
    }
    $result = Invoke-Pnp "device.$Phase" $arguments
    $evidence.pnp.snapshots.Add([ordered]@{
            phase = $Phase; utc = [DateTime]::UtcNow.ToString('o'); result = $result
        })
    if ($result.state -eq 'unknown')
    { throw "PnP device $Phase outcome is unknown; see stages."
    }
    return $result
}

function Test-ExactDriverStarted($Result, [string] $InstanceId, [string] $PublishedInf)
{
    if ($Result.exitCode -ne 0 -or $Result.stdoutTruncated)
    { return $false
    }
    $instance = [regex]::Escape($InstanceId)
    $inf = [regex]::Escape($PublishedInf)
    $records = @($Result.stdout -split '(?im)(?=^Instance ID:)' | Where-Object {
            $_ -match "(?im)^Instance ID:[ \t]*$instance[ \t]*\r?$"
        })
    $records.Count -eq 1 -and $records[0] -match "(?im)^Driver Name:[ \t]*$inf[ \t]*\r?$" -and
    $records[0] -match '(?im)^Status:[ \t]*Started[ \t]*\r?$'
}

function Read-OwnedSetupApi([IO.Stream] $Log, [string[]] $OwnedIdentifiers)
{
    $receipt = $evidence.pnp.setupApi
    $offset = $receipt.beforeByteOffset
    $length = $Log.Length - $offset
    if ($length -lt 0)
    { $receipt.reason = 'The anchored log was truncated.'; return
    }
    if ($length -eq 0)
    { $receipt.reason = 'No bytes were appended to the anchored log.'; return
    }

    $startsAtLine = $offset -eq 0
    if (!$startsAtLine)
    {
        $Log.Position = $offset - 1
        $startsAtLine = $Log.ReadByte() -eq 10
    }
    $Log.Position = $offset
    $bytes = [byte[]]::new([Math]::Min($length, 256KB))
    $read = 0
    while ($read -lt $bytes.Length)
    {
        $count = $Log.Read($bytes, $read, $bytes.Length - $read)
        if ($count -eq 0)
        { break
        }
        $read += $count
    }
    $receipt.truncated = $length -gt $read
    $rows = [Text.Encoding]::Latin1.GetString($bytes, 0, $read).Split("`n")
    $identifiers = $OwnedIdentifiers | Where-Object { $_ } | ForEach-Object { [regex]::Escape($_) }
    $ownedHeader = '^>>>\s+\[[A-Za-z0-9 ()_-]+ - (?:' + ($identifiers -join '|') + ')\]\s*$'
    $ownedSection = $false
    $kept = [Collections.Generic.List[string]]::new()
    # Publish only owned section headers, status rows, and diagnostic codes, never the raw log or signer rows.
    for ($i = [int](!$startsAtLine); $i -lt $rows.Length - 1; $i++)
    {
        $row = $rows[$i].TrimEnd("`r")
        if ($row -match '^>>>\s+\[')
        { $ownedSection = $row -match $ownedHeader
        }
        if (!$ownedSection)
        { continue
        }
        if ($row -match $ownedHeader -or
            $row -match '^(?:>>>|<<<)\s+Section (?:start|end)\s+\d{4}/\d{2}/\d{2} [\d:.]+\s*$' -or
            $row -match '^(?:>>>\s+|<<<\s+\[)\d{4}/\d{2}/\d{2} [\d:.]+:? Section (?:start|end)\]?\s*$' -or
            $row -match '^<<<\s+\[Exit status: (?:SUCCESS|FAILURE(?:\(0x[0-9a-f]+\))?|0x[0-9a-f]+)\]\s*$' -or
            $row -match '^<<<\s+\[Exit Status\((?:SUCCESS|FAILURE(?:\(0x[0-9a-f]+\))?|0x[0-9a-f]+)\)\]\s*$' -or
            $row -match '^!+\s+(?:ndv|dvi|ump):\s+Device not started: Device has problem: 0x[0-9a-f]+: CM_PROB_[A-Z0-9_]+, problem status: 0x[0-9a-f]+\.?\s*$')
        {
            $kept.Add($row)
        } elseif ($row -match '^(!+\s+(?:ndv|dvi|ump|sto):).*?\b(0x[0-9a-f]+)\b')
        {
            $kept.Add("$($Matches[1]) $($Matches[2])")
        }
        if ($row -match '^<<<\s+\[Exit [Ss]tatus[:(]')
        { $ownedSection = $false
        }
        if ($kept.Count -eq 80)
        { $receipt.truncated = $true; break
        }
    }
    $receipt.rows = $kept.ToArray()
    if ($kept.Count -gt 0)
    {
        $receipt.status = 'captured'
        $receipt.reason = $null
    } else
    {
        $receipt.reason = 'No owned installation section was identified in the bounded appended bytes.'
    }
}

function Find-VddPackage([string] $Phase)
{
    $result = Invoke-Pnp "driver.inventory.$Phase" @('/enum-drivers') -Inventory
    if ($result.exitCode -ne 0 -or $result.stdoutTruncated)
    {
        throw "Complete PnP driver inventory unavailable ($Phase); see stages."
    }
    foreach ($entry in ($result.stdout -split '\r?\n\s*\r?\n'))
    {
        if ($entry -notmatch '(?im):[ \t]*MttVDD\.inf[ \t]*\r?$')
        {
            continue
        }
        if ($entry -notmatch '(?im):[ \t]*(oem[0-9]+\.inf)[ \t]*\r?$')
        {
            throw 'No published name for the MttVDD driver package.'
        }
        $Matches[1]
    }
}

function Observe-Layout
{
    $inventory = Invoke-Stage 'topology.observe' { [HostedDisplayTopology]::Observe() }
    foreach ($monitor in $inventory)
    {
        if ($null -ne $monitor.ObserverCloseError)
        {
            $evidence.cleanup.errors += "DestroyWindow failed for $($monitor.Name): $($monitor.ObserverCloseError)."
        }
    }
    return $inventory
}

function Find-ExtendedPair([object[]] $Inventory)
{
    $valid = $Inventory | Where-Object { $_.Name -and $_.Right -gt $_.Left -and $_.Bottom -gt $_.Top }
    $primary = $valid | Where-Object { $_.Primary -and $_.Name -eq $evidence.before[0].Name }
    if (!$primary)
    {
        return
    }
    foreach ($secondary in $valid)
    {
        if (!$secondary.Primary -and $secondary.Name -ne $primary.Name -and
            ($secondary.Right -le $primary.Left -or $secondary.Left -ge $primary.Right -or
            $secondary.Bottom -le $primary.Top -or $secondary.Top -ge $primary.Bottom))
        {
            return @($primary, $secondary)
        }
    }
}

function Get-LayoutKey([object[]] $Inventory, [switch] $IncludeMonitor)
{
    $fields = @('Name', 'Primary', 'Left', 'Top', 'Right', 'Bottom')
    if ($IncludeMonitor)
    { $fields += 'Monitor' 
    }
    if ($null -ne $evidence.before[0].Dpi)
    { $fields += 'Dpi'
    }
    if ($integrated)
    { $fields += 'Interfaces' 
    }
    ($Inventory | Sort-Object Name | Select-Object -Property $fields | ConvertTo-Json -Compress -AsArray)
}

function Set-HiDpiConfiguration([xml] $Configuration)
{
    $settings = $Configuration.vdd_settings
    $mode = $settings.SelectSingleNode('resolutions/resolution[width=3840 and height=2160 and refresh_rate=60]')
    $refresh = $settings.SelectSingleNode('global/g_refresh_rate[.=60]')
    if (!$mode -or !$refresh -or $settings.SelectSingleNode('monitors/count').InnerText -ne '1')
    {
        throw 'The pinned driver configuration did not expose one monitor and a 3840x2160 60 Hz mode.'
    }
    foreach ($node in @($mode, $refresh))
    {
        $parent = $node.ParentNode
        $parent.RemoveAll()
        $null = $parent.AppendChild($node)
    }
    foreach ($name in @('CustomEdid', 'PreventSpoof', 'CustomDisplayId', 'EdidCeaOverride'))
    {
        $settings.SelectSingleNode("edid/$name").InnerText = if ($name -in 'CustomEdid', 'PreventSpoof')
        { 'true'
        } else
        { 'false'
        }
    }
    $settings.SelectSingleNode('auto_resolutions/preferred_mode/fallback_width').InnerText = '3840'
    $settings.SelectSingleNode('auto_resolutions/preferred_mode/fallback_height').InnerText = '2160'
}

function Test-ObservedHiDpi($Baseline, [object[]] $Pair, [int] $InventoryCount)
{
    if ($InventoryCount -ne 2 -or $Pair.Count -ne 2 -or !$Pair[0].Hwnd -or !$Pair[1].Hwnd -or
        $Pair[0].Hwnd -eq $Pair[1].Hwnd -or !$Baseline.Dpi -or !$Pair[0].Dpi -or !$Pair[1].Dpi)
    {
        return 'OBSERVERS_UNCONFIRMED'
    }
    foreach ($name in @('Name', 'Primary', 'Left', 'Top', 'Right', 'Bottom', 'Dpi'))
    {
        if ($Baseline.$name -cne $Pair[0].$name)
        { return 'PRIMARY_CHANGED'
        }
    }
    $interfaces = @($Pair[1].Interfaces | Where-Object { $_ })
    if ($interfaces.Count -ne 1 -or !$interfaces[0].StartsWith('\\?\DISPLAY#NCDD031#', [StringComparison]::OrdinalIgnoreCase))
    {
        return 'DESCRIPTOR_UNCONFIRMED'
    }
    if ($Pair[0].Dpi -eq $Pair[1].Dpi)
    { return 'EQUAL_DPI'
    }
    return 'ADMITTED'
}

$pnputil = Join-Path $env:SystemRoot 'System32\pnputil.exe'
$stagingHelper = Join-Path $PSScriptRoot 'Invoke-HostedSetupApiStaging.ps1'
$nonce = [Guid]::NewGuid().ToString('N')
$scratch = Join-Path $env:RUNNER_TEMP "ncd-031-display-$nonce"
if ($integrated)
{
    $nonce = $LeaseId
    $scratch = Join-Path $displayRoot 'setup'
}
$config = 'C:\VirtualDisplayDriver'
$ownedPaths = @{ configuration = $false; scratch = $false }
$stagingAttempted = $false
$infHash = $null
$device = $null
$deviceRetired = $true
$setupLog = $null
$catalogSigner = $null
$publisherLease = @{ owned = $null }
$probeStatus = 'NO_TOPOLOGY'
$unknownPnp = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)

try
{
    Invoke-Stage 'runner.prerequisites' {
        $evidence.runner.session = (Get-Process -Id $PID).SessionId
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        try
        {
            $admin = [Security.Principal.WindowsPrincipal]::new($identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
        } finally
        {
            $identity.Dispose()
        }
        $evidence.runner.prerequisites = [ordered]@{
            elevated = $admin
            interactiveX64 = $evidence.runner.session -ne 0 -and $evidence.runner.architecture -eq 'X64'
            pnpUtilPresent = Test-Path -LiteralPath $pnputil -PathType Leaf
        }
        $unavailable = @($evidence.runner.prerequisites.Keys | Where-Object { !$evidence.runner.prerequisites[$_] })
        if ($unavailable.Count -ne 0)
        { throw "Hosted runner prerequisite unavailable: $($unavailable -join ', ')."
        }
    }

    if ($Mode -eq 'guest-publisher')
    {
        Invoke-Stage 'topology.load-observer' { Add-Type -Path (Join-Path $PSScriptRoot 'fixtures/HostedDisplayTopology.cs') }
        $evidence.before = @(Observe-Layout)
        if ($evidence.before.Count -ne 1 -or !$evidence.before[0].Primary -or
            $evidence.before[0].Left -ne 0 -or $evidence.before[0].Top -ne 0 -or
            $evidence.before[0].Right -le 0 -or $evidence.before[0].Bottom -le 0)
        {
            throw 'Expected the original single-primary hosted desktop at (0,0).'
        }
    }
    if (@(Find-VddPackage 'baseline').Count -ne 0)
    {
        throw 'A pre-existing VDD package is not owned by this probe.'
    }
    Invoke-Stage 'driver.configuration-baseline' {
        if ((Test-Path -LiteralPath $config) -or (Test-Path -LiteralPath 'HKLM:\SOFTWARE\MikeTheTech\VirtualDisplayDriver'))
        {
            throw 'A pre-existing VDD configuration is not owned by this probe.'
        }
    }

    Invoke-Stage 'scratch.create' {
        $null = New-Item -Path $scratch -ItemType Directory
        $ownedPaths.scratch = $true
    }
    $zip = Join-Path $scratch 'driver.zip'
    $contents = Join-Path $scratch 'driver'
    $uri = 'https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/download/26.12.3/VirtualDisplayDriver-x64.Driver.Only.zip'
    Invoke-Stage 'archive.download' { Invoke-WebRequest -Uri $uri -OutFile $zip -TimeoutSec 30 -MaximumRedirection 5 }
    Invoke-Stage 'archive.verify-sha256' {
        $evidence.archive.sha256 = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash
        if ($evidence.archive.sha256 -ne '9238068c6288e05445381e7bfb111d71e1a554d44f5f9293d5156d181c83c066')
        {
            throw 'The VDD ZIP does not match the pinned SHA-256.'
        }
    }
    Invoke-Stage 'archive.expand' { Expand-Archive -LiteralPath $zip -DestinationPath $contents }
    $files = @(Invoke-Stage 'archive.inventory' { Get-ChildItem -LiteralPath $contents -File -Recurse })
    $expected = @('MttVDD.cat', 'MttVDD.dll', 'MttVDD.inf', 'vdd_settings.xml')
    if (Compare-Object -ReferenceObject $expected -DifferenceObject @($files.Name))
    {
        throw 'The pinned VDD ZIP does not contain the four expected files.'
    }
    foreach ($file in ($files | Where-Object Extension -in '.cat', '.dll'))
    {
        $signer = Invoke-Stage "signature.$($file.Name)" {
            $signature = Get-AuthenticodeSignature -LiteralPath $file.FullName
            $certificate = $signature.SignerCertificate
            try
            {
                $thumbprint = $certificate.Thumbprint
                $evidence.archive.signatures += @{
                    file = $file.Name; status = $signature.Status.ToString(); message = $signature.StatusMessage
                    signer = $certificate.Subject; thumbprint = $thumbprint
                }
                if ($signature.Status -ne 'Valid' -or $thumbprint -ne '3CF8CF26D8BA266C3A483AB7D26D4A818E317D76')
                {
                    throw "Existing runner trust did not validate $($file.Name) against the pinned signer."
                }
                if ($Mode -eq 'guest-publisher' -and $file.Name -eq 'MttVDD.cat')
                {
                    if ($certificate.HasPrivateKey -or ($certificate.Extensions | Where-Object {
                                $_ -is [Security.Cryptography.X509Certificates.X509BasicConstraintsExtension] -and $_.CertificateAuthority
                            }))
                    { throw 'The pinned catalog signer is not a public leaf certificate.'
                    }
                    $certificate
                    $certificate = $null
                }
            } finally
            { if ($certificate)
                { $certificate.Dispose()
                }
            }
        }
        if ($signer)
        { $catalogSigner = $signer
        }
    }
    $inf = ($files | Where-Object Name -eq 'MttVDD.inf').FullName
    $infHash = Invoke-Stage 'driver.source-inf-hash' {
        $hash = (Get-FileHash -LiteralPath $inf -Algorithm SHA256).Hash
        if ($hash -cne '2CB2BBF71A3174BC37E5E12BE245EB8B767B6B3AAC0AB2B36DA55CCC61F943B9')
        {
            throw 'The pinned INF does not match the reviewed Display class and ROOT\MttVDD model.'
        }
        $hash
    }
    try
    {
        $setupLog = Invoke-Stage 'setupapi.open-baseline' {
            [IO.File]::Open((Join-Path $env:SystemRoot 'INF\setupapi.dev.log'),
                [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
        }
        $evidence.pnp.setupApi.beforeByteOffset = Invoke-Stage 'setupapi.anchor-baseline' { $setupLog.Length }
    } catch
    {
        $evidence.pnp.setupApi.reason = "Could not anchor SetupAPI.dev.log ($($_.Exception.GetBaseException().GetType().Name))."
    }
    if ($Mode -eq 'guest-publisher')
    {
        if (!$catalogSigner)
        { throw 'No OS-verified pinned catalog leaf was selected.'
        }
        $evidence.publisher.signerSha256 = $catalogSigner.GetCertHashString([Security.Cryptography.HashAlgorithmName]::SHA256)
        Invoke-Stage 'publisher.prepare' {
            Initialize-GuestPublisher $evidence.publisher {
                [HostedGuestPublisher]::Contains($evidence.publisher.signerSha256)
            } {
                Write-Stage 'publisher.add-new' 'start' ([ordered]@{} + $evidence.publisher)
                $publisherLease.owned = [HostedGuestPublisher]::Add($catalogSigner.RawData)
            }
        }
    }

    $stagingAttempted = $true
    Invoke-SetupApiStage $inf $infHash
    $stage = $evidence.pnp.stage
    switch ($stage.nativeStatus)
    {
        'no-ack'
        {
            $probeStatus = 'STAGING_NO_ACK'
            throw 'No acknowledged SetupCopyOEMInfW result; the operation was not replayed. See pnp.stage.'
        }
        'rejected-preexisting'
        {
            $probeStatus = 'STAGING_PREEXISTING'
            throw 'SetupCopyOEMInfW returned ERROR_FILE_EXISTS; the existing INF is not owned by this probe.'
        }
        'refused'
        {
            $probeStatus = 'STAGING_REFUSED'
            throw "SetupCopyOEMInfW refused the package ($($stage.native.lastErrorHex)); see pnp.stage."
        }
    }
    $probeStatus = 'STAGING_UNVERIFIED'
    $packages = @(Find-VddPackage 'staged')
    if ($packages.Count -ne 1)
    { throw 'The staged driver could not be identified uniquely.'
    }
    $published = Join-Path $env:SystemRoot "INF\$($packages[0])"
    $stagedInfHash = Invoke-Stage 'driver.staged-inf-hash' { (Get-FileHash -LiteralPath $published -Algorithm SHA256).Hash }
    if ($stagedInfHash -ne $infHash)
    {
        throw 'The staged INF does not match the verified package.'
    }
    if ($stage.publishedInf -ne $packages[0])
    {
        throw 'The native staging acknowledgement does not name the INF found by independent inventory.'
    }
    $evidence.pnp.publishedInf = $packages[0]
    $evidence.pnp.stagedInfSha256 = $stagedInfHash
    Save-Evidence

    Invoke-Stage 'device.create-configuration' {
        $null = New-Item -Path $config -ItemType Directory
        $ownedPaths.configuration = $true
    }
    Invoke-Stage 'device.write-high-dpi-descriptor' {
        $configuration = [xml][IO.File]::ReadAllText(($files | Where-Object Name -eq 'vdd_settings.xml').FullName)
        Set-HiDpiConfiguration $configuration
        $configuration.Save((Join-Path $config 'vdd_settings.xml'))
        $descriptor = Join-Path $config 'user_edid.bin'
        [IO.File]::WriteAllBytes($descriptor, [HostedDisplayTopology]::CreateHiDpiDescriptor())
        $evidence.edid.sha256 = (Get-FileHash -LiteralPath $descriptor -Algorithm SHA256).Hash
    }
    $pnp = $evidence.pnp
    $pnp.hardwareId = [HostedDisplayDevice]::HardwareId
    $pnp.instanceId = "$($pnp.hardwareId)\$nonce"
    if (![HostedDisplayDevice]::IsAbsent($pnp.instanceId))
    {
        throw 'The exact root instance already exists and is not owned by this probe.'
    }
    $device = [HostedDisplayDevice]::new()
    $deviceRetired = $false
    $pnp.registerState = 'unknown'
    Write-Stage 'device.register-root' 'unknown' $pnp.instanceId
    $device.Register($pnp.instanceId)
    $pnp.registerState = 'registered'
    Write-Stage 'device.register-root' 'registered' $pnp.instanceId

    $pnp.bindState = 'unknown'
    Write-Stage 'device.bind-exact-inf' 'unknown' @{ instanceId = $pnp.instanceId; publishedInf = $pnp.publishedInf }
    $pnp.needsReboot = $device.Bind($published)
    $pnp.bindState = 'acknowledged'
    Write-Stage 'device.bind-exact-inf' 'acknowledged' @{ needsReboot = $pnp.needsReboot }
    if ($pnp.needsReboot)
    { throw 'Binding the exact device requires reboot; no reboot was attempted.'
    }

    $deadline = [Diagnostics.Stopwatch]::StartNew()
    do
    {
        $null = Add-PnpSnapshot $pnp.instanceId 'poll'
        $connected = Add-PnpSnapshot $pnp.instanceId 'connected'
        $pnp.started = Test-ExactDriverStarted $connected $pnp.instanceId $pnp.publishedInf
        if (!$pnp.started)
        { Start-Sleep -Milliseconds 500
        }
    } until ($pnp.started -or $deadline.Elapsed.TotalSeconds -ge 12 -or $pnp.snapshots.Count -ge 48)
    if (!$pnp.started)
    { throw 'The owned device did not start with the staged INF; see pnp.snapshots.'
    }
    Write-Stage 'device.verify-bound' 'started' @{ instanceId = $pnp.instanceId; publishedInf = $pnp.publishedInf }

    $evidence.during = @(Observe-Layout)
    $pair = @(Find-ExtendedPair $evidence.during)
    if ($pair.Count -ne 2)
    {
        $evidence.extendWin32 = Invoke-Stage 'topology.extend' { [HostedDisplayTopology]::Extend() }
        if ($evidence.extendWin32 -ne 0)
        { throw 'Windows refused the extended guest topology.'
        }
    }

    $deadline.Restart()
    do
    {
        $evidence.during = @(Observe-Layout)
        $pair = @(Find-ExtendedPair $evidence.during)
        $evidence.edid.admission = Test-ObservedHiDpi $evidence.before[0] $pair $evidence.during.Count
        if ($evidence.edid.admission -eq 'ADMITTED')
        { break
        }
        Start-Sleep -Milliseconds 500
    } until ($deadline.Elapsed.TotalSeconds -ge 12)

    if ($pair.Count -ne 2)
    { throw 'No active extended monitor with a distinct physical offset; see during and extendWin32.'
    }
    if ($evidence.edid.admission -ne 'ADMITTED')
    {
        $probeStatus = 'PARTIAL_TOPOLOGY'
        $evidence.reason = "The observed topology did not qualify: $($evidence.edid.admission)."
    } elseif ($integrated)
    {
        $probeStatus = 'TOPOLOGY_ADMITTED'
        $evidence.lifetime.pair = $pair
        Invoke-Stage 'display.live' {
            $frequency = [Diagnostics.Stopwatch]::Frequency
            $leaseEnd = [Diagnostics.Stopwatch]::GetTimestamp() + 720L * $frequency
            $ready = [ordered]@{ identity = $evidence.lifetime.identity; pair = $pair; deadline = $leaseEnd / $frequency }
            $ready | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath "$readyPath.pending" -Encoding utf8
            [IO.File]::Move("$readyPath.pending", $readyPath)
            $evidence.lifetime.release = Wait-LiveDisplayRelease $leaseEnd
            $afterRelease = @(Observe-Layout)
            $evidence.lifetime.afterRelease = $afterRelease
            $observedPair = @(Find-ExtendedPair $afterRelease)
            if ((Test-ObservedHiDpi $evidence.before[0] $observedPair $afterRelease.Count) -cne 'ADMITTED' -or
                (Get-LayoutKey $afterRelease -IncludeMonitor) -cne (Get-LayoutKey $evidence.during -IncludeMonitor))
            { throw 'The owned live topology changed before the caller released it.' 
            }
        }
        if ($evidence.lifetime.release -ceq 'aborted')
        {
            $probeStatus = 'DISPLAY_LIFETIME_ABORTED'
            throw 'The caller aborted the live display observation.'
        }
        $probeStatus = $observedStatus
        $evidence.reason = 'The caller completed its observation on the admitted display and the layout remained unchanged.'
    } else
    {
        $probeStatus = 'TOPOLOGY_ADMITTED'
        $evidence.reason = 'The new descriptor reached the offset monitor, its real HWND has different DPI, and the primary is unchanged.'
        $stage = if ($raster)
        { 'raster.installed-capture'
        } else
        { 'pointer.installed-click'
        }
        Invoke-Stage $stage {
            $env:NCD031_LIVE_TOPOLOGY = ConvertTo-Json -InputObject $pair -Depth 5 -Compress
            try
            {
                if ($raster)
                { & python -m tests.native_raster_qualification capture $env:RASTER_ROOT $env:RASTER_JOB_ID
                } elseif ($env:PARITY_MODE -ceq 'qualification')
                { & python -m tests.native_pointer_qualification capture-offset
                } else
                { & python -m tests.native_pointer_scroll_consumer
                }
                if ($LASTEXITCODE -ne 0)
                { throw "Installed display observation ($stage) exited $LASTEXITCODE."
                }
            } finally
            {
                Remove-Item Env:NCD031_LIVE_TOPOLOGY
            }
            $afterCapture = @(Observe-Layout)
            if ((Get-LayoutKey $afterCapture) -cne (Get-LayoutKey $evidence.during))
            { throw "The live topology changed during $stage."
            }
            if ($raster)
            { $evidence.afterRaster = $afterCapture
            } else
            { $evidence.afterClick = $afterCapture
            }
        }
        $probeStatus = $observedStatus
        $evidence.reason = if ($raster)
        { 'Observed the installed raster journeys on the exact guest display before removing it.'
        } else
        { 'Observed the installed click at distinct DPI before removing the exact display fixture.'
        }
    }
} catch
{
    $evidence.reason = $_.Exception.Message
    if ($device -and $evidence.during.Count -eq 0)
    {
        try
        { $evidence.during = @(Observe-Layout)
        } catch
        { $evidence.duringError = $_.Exception.Message
        }
    }
} finally
{
    $cleanupStarted = $true
    if ($evidence.pnp.registerState -eq 'registered')
    {
        try
        { $null = Add-PnpSnapshot $evidence.pnp.instanceId 'beforeCleanup'
        } catch
        { $evidence.pnp.finalSnapshotError = $_.Exception.GetBaseException().GetType().Name
        }
    }
    if ($setupLog)
    {
        try
        {
            if ($null -ne $evidence.pnp.setupApi.beforeByteOffset)
            {
                $owned = @($inf)
                if ($evidence.pnp.registerState -eq 'registered')
                { $owned += $evidence.pnp.instanceId
                }
                if ($evidence.pnp.publishedInf)
                {
                    $owned += @($evidence.pnp.publishedInf, $published)
                }
                Invoke-Stage 'setupapi.read-owned' { Read-OwnedSetupApi $setupLog $owned }
            }
        } catch
        {
            $evidence.pnp.setupApi.reason = "Could not read appended SetupAPI.dev.log ($($_.Exception.GetBaseException().GetType().Name))."
        } finally
        {
            try
            { $setupLog.Dispose()
            } catch
            { $evidence.cleanup.errors += $_.Exception.Message
            }
        }
    }
    try
    { Save-Evidence
    } catch
    { $evidence.cleanup.errors += $_.Exception.Message
    }

    if ($device)
    {
        try
        {
            $deviceRetired = Retire-OwnedDisplay $device $evidence.pnp $evidence.cleanup {
                param($instanceId)
                [HostedDisplayDevice]::IsAbsent($instanceId)
            }
        } catch
        { $evidence.cleanup.errors += $_.Exception.Message
        }
    }
    if (!$deviceRetired)
    {
        $evidence.cleanup.errors += 'Exact device absence was not established; preserving the staged package, publisher and configuration for guest disposal.'
    }
    if ($stagingAttempted -and $deviceRetired)
    {
        try
        {
            $stage = $evidence.pnp.stage
            if (!$stage -or ($stage.state -eq 'unknown' -and !$stage.processExited))
            {
                throw 'Driver store cleanup cannot be established while the staging process may still run.'
            }
            $packages = @(Find-VddPackage 'before-cleanup')
            if ($packages.Count -gt 1)
            { throw 'Refusing deletion of ambiguous MttVDD packages.'
            }
            if ($stage.nativeStatus -eq 'rejected-preexisting')
            {
                $evidence.cleanup.existingPackagePreserved = $true
            } elseif ($stage.nativeStatus -eq 'no-ack')
            {
                throw 'No native acknowledgement established ownership or final absence; no package was deleted.'
            } elseif ($packages.Count -eq 1)
            {
                if ($stage.nativeStatus -ne 'copied' -or $stage.publishedInf -ne $packages[0])
                {
                    throw 'Refusing deletion of a package not identified by the native copy acknowledgement.'
                }
                $published = Join-Path $env:SystemRoot "INF\$($packages[0])"
                Invoke-Stage 'driver.cleanup-inf-hash' {
                    if ((Get-FileHash -LiteralPath $published -Algorithm SHA256).Hash -ne $infHash)
                    {
                        throw 'Refusing deletion of an INF that does not match the owned package.'
                    }
                }
                $evidence.cleanup.deleteDriver = Invoke-Pnp 'driver.delete' @('/delete-driver', $packages[0])
                $remainingPackages = @(Find-VddPackage 'after-cleanup')
                if ($evidence.cleanup.deleteDriver.exitCode -ne 0 -or $remainingPackages.Count -ne 0)
                {
                    throw 'The owned driver package was not proven removed.'
                }
            }
            if ($stage.state -eq 'unknown')
            {
                throw 'The staging command had an unknown outcome; this inventory cannot establish final absence.'
            }
            if ($stage.nativeStatus -eq 'copied')
            {
                if (!$stage.publishedInf -or (Test-Path -LiteralPath (Join-Path $env:SystemRoot "INF\$($stage.publishedInf)")))
                {
                    throw 'The INF reported by SetupCopyOEMInfW was not proven absent.'
                }
            }
            if ($stage.nativeStatus -ne 'rejected-preexisting')
            { $evidence.cleanup.packageAbsent = $true
            }
        } catch
        { $evidence.cleanup.errors += $_.Exception.Message
        }
    }
    if ($evidence.before.Count -gt 0)
    {
        try
        {
            $baseline = Get-LayoutKey $evidence.before
            $evidence.after = @(Observe-Layout)
            if ($device -and $deviceRetired -and (Get-LayoutKey $evidence.after) -ne $baseline)
            {
                $evidence.cleanup.restoreWin32 = Invoke-Stage 'topology.restore' { [HostedDisplayTopology]::Restore() }
                $deadline = [Diagnostics.Stopwatch]::StartNew()
                do
                {
                    $evidence.after = @(Observe-Layout)
                    if ((Get-LayoutKey $evidence.after) -eq $baseline)
                    { break
                    }
                    Start-Sleep -Milliseconds 500
                } until ($deadline.Elapsed.TotalSeconds -ge 8)
            }
            $evidence.cleanup.layoutRestored = (Get-LayoutKey $evidence.after) -eq $baseline
            if (!$evidence.cleanup.layoutRestored)
            { throw 'The final monitor inventory differs from the baseline.'
            }
        } catch
        { $evidence.cleanup.errors += $_.Exception.Message
        }
    }
    if ($deviceRetired -and $null -ne $evidence.publisher.presentBefore)
    {
        try
        {
            Restore-OwnedPublisher $evidence.publisher $publisherLease.owned {
                [HostedGuestPublisher]::Contains($evidence.publisher.signerSha256)
            }
        } catch
        {
            $evidence.cleanup.errors += $_.Exception.Message
            Write-Stage 'publisher.restore' 'unknown' $evidence.publisher
        }
    }
    if ($catalogSigner)
    {
        try
        { $catalogSigner.Dispose()
        } catch
        { $evidence.cleanup.errors += $_.Exception.Message
        }
    }
    foreach ($owned in @(@{ path = $config; remove = $ownedPaths.configuration -and $deviceRetired }, @{ path = $scratch; remove = $ownedPaths.scratch }))
    {
        if (!$owned.remove)
        { continue
        }
        try
        {
            $phase = if ($owned.path -eq $scratch)
            { 'scratch.remove'
            } else
            { 'device.remove-configuration'
            }
            Invoke-Stage $phase {
                Remove-Item -LiteralPath $owned.path -Recurse
                if (Test-Path -LiteralPath $owned.path)
                { throw "Owned path remains: $($owned.path)"
                }
                $evidence.cleanup["removed $($owned.path)"] = $true
            }
        } catch
        { $evidence.cleanup.errors += $_.Exception.Message
        }
    }
    if ($evidence.cleanup.errors.Count -eq 0)
    {
        $evidence.cleanup.status = 'completed'
        $evidence.status = $probeStatus
    } else
    {
        $evidence.cleanup.status = 'unknown'
        $evidence.observedStatus = $probeStatus
        $evidence.reason += ' Cleanup was not established; see cleanup.errors.'
    }
    Save-Evidence
}

Write-Host "$($evidence.status): $($evidence.reason)"
if ($evidence.status -cne $observedStatus)
{ exit 1
}
