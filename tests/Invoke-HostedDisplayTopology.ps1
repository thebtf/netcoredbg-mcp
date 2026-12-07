$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

if (!$IsWindows -or $env:GITHUB_ACTIONS -ne 'true' -or $env:GITHUB_EVENT_NAME -ne 'workflow_dispatch' -or
    $env:GITHUB_REPOSITORY -ne 'thebtf/netcoredbg-mcp' -or $env:NCD031_RUNNER_ENVIRONMENT -ne 'github-hosted' -or
    $env:RUNNER_OS -ne 'Windows' -or $env:RUNNER_ARCH -ne 'X64' -or !$env:ImageOS -or !$env:RUNNER_TEMP)
{
    throw 'NO_TOPOLOGY: this operation requires the disposable hosted Windows x64 job.'
}

$evidencePath = Join-Path $env:RUNNER_TEMP 'ncd-031-display-topology.json'
$evidence = [ordered]@{
    status = 'NO_TOPOLOGY'
    reason = 'Probe did not complete.'
    runner = [ordered]@{
        name = $env:RUNNER_NAME; environment = $env:NCD031_RUNNER_ENVIRONMENT; image = $env:ImageOS
        imageVersion = $env:ImageVersion; os = [Runtime.InteropServices.RuntimeInformation]::OSDescription
        architecture = [Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture.ToString()
        session = (Get-Process -Id $PID).SessionId; sha = $env:GITHUB_SHA; runId = $env:GITHUB_RUN_ID
        attempt = $env:GITHUB_RUN_ATTEMPT; job = $env:GITHUB_JOB
    }
    archive = [ordered]@{ version = '26.12.3'; assetId = 825458097; sha256 = $null; signatures = @() }
    pnp = [ordered]@{ createHresult = $null; callbackHresult = $null; instanceId = $null }
    before = @(); during = @(); after = @()
    cleanup = [ordered]@{ errors = @() }
}

function Save-Evidence
{
    $evidence | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $evidencePath -Encoding utf8
}

function Invoke-Pnp([string[]] $Arguments)
{
    $output = & $pnputil @Arguments | Out-String
    return @{ exitCode = $LASTEXITCODE; output = $output.Trim() }
}

function Find-VddPackage
{
    $result = Invoke-Pnp @('/enum-drivers')
    if ($result.exitCode -ne 0)
    {
        throw "PnP inventory failed: $($result.exitCode) $($result.output)"
    }
    foreach ($entry in ($result.output -split '\r?\n\s*\r?\n'))
    {
        if ($entry -notmatch '(?im):[ \t]*MttVDD\.inf[ \t]*\r?$')
        {
            continue
        }
        if ($entry -notmatch '(?im):[ \t]*(oem[0-9]+\.inf)[ \t]*\r?$')
        {
            throw "No published name for the MttVDD driver package: $entry"
        }
        $Matches[1]
    }
}

function Find-ExtendedPair([object[]] $Inventory)
{
    $primary = $Inventory | Where-Object { $_.Primary -and $_.Name -eq $evidence.before[0].Name }
    if (!$primary)
    {
        return
    }
    foreach ($secondary in $Inventory)
    {
        if (!$secondary.Primary -and $secondary.Name -ne $primary.Name -and
            ($secondary.Right -le $primary.Left -or $secondary.Left -ge $primary.Right -or
            $secondary.Bottom -le $primary.Top -or $secondary.Top -ge $primary.Bottom))
        {
            return @($primary, $secondary)
        }
    }
}

function Get-LayoutKey([object[]] $Inventory)
{
    ($Inventory | Sort-Object Name | Select-Object Name, Primary, Left, Top, Right, Bottom, Dpi |
        ConvertTo-Json -Compress -AsArray)
}

$pnputil = Join-Path $env:SystemRoot 'System32\pnputil.exe'
$nonce = [Guid]::NewGuid().ToString('N')
$scratch = Join-Path $env:RUNNER_TEMP "ncd-031-display-$nonce"
$config = 'C:\VirtualDisplayDriver'
$configOwned = $false
$scratchOwned = $false
$stagingAttempted = $false
$infHash = $null
$device = $null
$probeStatus = 'NO_TOPOLOGY'

try
{
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    try
    {
        $admin = [Security.Principal.WindowsPrincipal]::new($identity).IsInRole('Administrator')
    }
    finally
    {
        $identity.Dispose()
    }
    if (!$admin -or $evidence.runner.session -eq 0 -or $evidence.runner.architecture -ne 'X64' -or
        !(Test-Path -LiteralPath $pnputil -PathType Leaf))
    {
        throw 'The hosted runner lacks an elevated interactive x64 process or inbox PnPUtil.'
    }

    Add-Type -Path (Join-Path $PSScriptRoot 'fixtures/HostedDisplayTopology.cs')
    $evidence.before = @([HostedDisplayTopology]::Observe())
    if ($evidence.before.Count -ne 1 -or !$evidence.before[0].Primary -or
        $evidence.before[0].Left -ne 0 -or $evidence.before[0].Top -ne 0)
    {
        throw 'Expected the original single-primary hosted desktop at (0,0).'
    }
    if (@(Find-VddPackage).Count -ne 0 -or (Test-Path -LiteralPath $config) -or
        (Test-Path -LiteralPath 'HKLM:\SOFTWARE\MikeTheTech\VirtualDisplayDriver'))
    {
        throw 'A pre-existing VDD package or configuration is not owned by this probe.'
    }
    Save-Evidence

    $null = New-Item -Path $scratch -ItemType Directory
    $scratchOwned = $true
    $zip = Join-Path $scratch 'driver.zip'
    $contents = Join-Path $scratch 'driver'
    $uri = 'https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/download/26.12.3/VirtualDisplayDriver-x64.Driver.Only.zip'
    Invoke-WebRequest -Uri $uri -OutFile $zip -TimeoutSec 30 -MaximumRedirection 5
    $evidence.archive.sha256 = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash
    if ($evidence.archive.sha256 -ne '9238068c6288e05445381e7bfb111d71e1a554d44f5f9293d5156d181c83c066') {
        throw 'The VDD ZIP does not match the pinned SHA-256.'
    }
    Expand-Archive -LiteralPath $zip -DestinationPath $contents
    $files = @(Get-ChildItem -LiteralPath $contents -File -Recurse)
    $expected = @('MttVDD.cat', 'MttVDD.dll', 'MttVDD.inf', 'vdd_settings.xml')
    if (Compare-Object -ReferenceObject $expected -DifferenceObject @($files.Name)) {
        throw 'The pinned VDD ZIP does not contain the four expected files.'
    }
    foreach ($file in ($files | Where-Object Extension -in '.cat', '.dll')) {
        $signature = Get-AuthenticodeSignature -LiteralPath $file.FullName
        $thumbprint = $signature.SignerCertificate.Thumbprint
        $evidence.archive.signatures += @{
            file = $file.Name; status = $signature.Status.ToString(); message = $signature.StatusMessage
            signer = $signature.SignerCertificate.Subject; thumbprint = $thumbprint
        }
        if ($signature.Status -ne 'Valid' -or $thumbprint -ne '3CF8CF26D8BA266C3A483AB7D26D4A818E317D76') {
            throw "Existing runner trust did not validate $($file.Name) against the pinned signer."
        }
    }
    $inf = ($files | Where-Object Name -eq 'MttVDD.inf').FullName
    $infHash = (Get-FileHash -LiteralPath $inf -Algorithm SHA256).Hash
    $null = New-Item -Path $config -ItemType Directory
    $configOwned = $true
    Copy-Item -LiteralPath ($files | Where-Object Name -eq 'vdd_settings.xml').FullName -Destination $config

    $stagingAttempted = $true
    $evidence.pnp.stage = Invoke-Pnp @('/add-driver', $inf)
    if ($evidence.pnp.stage.exitCode -ne 0) { throw 'PnPUtil refused staging; see pnp.stage.' }
    $packages = @(Find-VddPackage)
    if ($packages.Count -ne 1) { throw 'The staged driver could not be identified uniquely.' }
    $published = Join-Path $env:SystemRoot "INF\$($packages[0])"
    if ((Get-FileHash -LiteralPath $published -Algorithm SHA256).Hash -ne $infHash) {
        throw 'The staged INF does not match the verified package.'
    }
    $evidence.pnp.publishedInf = $packages[0]
    Save-Evidence

    $device = [HostedDisplayDevice]::new()
    $device.Create($nonce)
    if ($device.CreateResult -lt 0) { throw 'SwDeviceCreate failed; see pnp.createHresult.' }
    if (!$device.WaitForCallback(15000)) { throw 'SwDeviceCreate did not report enumeration within 15 seconds.' }
    if ($device.CallbackResult -lt 0 -or $device.InstanceId -notlike 'SWD\*') {
        throw 'Software-device enumeration failed; see pnp.callbackHresult and pnp.instanceId.'
    }

    $selectedInf = [regex]::Escape($packages[0])
    $deadline = [Diagnostics.Stopwatch]::StartNew()
    do {
        $evidence.pnp.connected = Invoke-Pnp @('/enum-devices', '/instanceid', $device.InstanceId, '/connected')
        $started = $evidence.pnp.connected.exitCode -eq 0 -and
            $evidence.pnp.connected.output -match "(?im):\s*$selectedInf[ \t]*\r?$" -and
            $evidence.pnp.connected.output -match '(?im)^Status:[ \t]*Started[ \t]*\r?$'
        if (!$started) { Start-Sleep -Milliseconds 500 }
    } until ($started -or $deadline.Elapsed.TotalSeconds -ge 12)
    if (!$started) { throw 'The owned device did not start with the staged INF; see pnp.connected.' }

    $evidence.during = @([HostedDisplayTopology]::Observe())
    if (!(Find-ExtendedPair $evidence.during)) {
        $evidence.extendWin32 = [HostedDisplayTopology]::Extend()
    }
    $deadline.Restart()
    do {
        $evidence.during = @([HostedDisplayTopology]::Observe())
        $pair = @(Find-ExtendedPair $evidence.during)
        if ($pair.Count -eq 2 -or ($null -ne $evidence.extendWin32 -and $evidence.extendWin32 -ne 0)) { break }
        Start-Sleep -Milliseconds 500
    } until ($deadline.Elapsed.TotalSeconds -ge 12)

    if ($pair.Count -ne 2) { throw 'No active extended monitor with a distinct physical offset; see during and extendWin32.' }
    if ($pair[0].Dpi -eq $pair[1].Dpi) {
        $probeStatus = 'PARTIAL_TOPOLOGY'
        $evidence.reason = 'The extended offset is real, but both observer HWNDs report the same DPI.'
    } else {
        $probeStatus = 'TOPOLOGY_ADMITTED'
        $evidence.reason = 'A distinct extended physical offset and unequal per-monitor HWND DPI were observed.'
    }
} catch {
    $evidence.reason = $_.Exception.Message
    if ($device -and $evidence.during.Count -eq 0) {
        try { $evidence.during = @([HostedDisplayTopology]::Observe()) }
        catch { $evidence.duringError = $_.Exception.Message }
    }
} finally {
    if ($device) {
        try {
            $device.Dispose()
            $evidence.cleanup.handleClosed = $device.HandleClosed
            $evidence.pnp.createHresult = $device.CreateResult
            $evidence.pnp.callbackHresult = $device.CallbackResult
            $evidence.pnp.instanceId = $device.InstanceId
            if ($device.InstanceId -like 'SWD\*') {
                $evidence.cleanup.removeDevice = Invoke-Pnp @('/remove-device', $device.InstanceId)
                $deadline = [Diagnostics.Stopwatch]::StartNew()
                do {
                    $remaining = Invoke-Pnp @('/enum-devices', '/instanceid', $device.InstanceId)
                    $evidence.cleanup.deviceAfter = $remaining
                    $absent = $remaining.exitCode -eq 0 -and
                        !$remaining.output.Contains($device.InstanceId, [StringComparison]::OrdinalIgnoreCase)
                    if (!$absent) { Start-Sleep -Milliseconds 500 }
                } until ($absent -or $deadline.Elapsed.TotalSeconds -ge 8)
                if (!$absent) {
                    throw 'Could not establish that the owned device was removed.'
                }
            } elseif ($device.CreateResult -ge 0) {
                throw 'No callback instance ID was available to verify removal.'
            }
        } catch { $evidence.cleanup.errors += $_.Exception.Message }
    }
    if ($stagingAttempted) {
        try {
            $packages = @(Find-VddPackage)
            if ($packages.Count -gt 1) { throw 'Refusing deletion of ambiguous MttVDD packages.' }
            if ($packages.Count -eq 1) {
                $published = Join-Path $env:SystemRoot "INF\$($packages[0])"
                if ((Get-FileHash -LiteralPath $published -Algorithm SHA256).Hash -ne $infHash) {
                    throw 'Refusing deletion of an INF that does not match the owned package.'
                }
                $evidence.cleanup.deleteDriver = Invoke-Pnp @('/delete-driver', $packages[0])
                if ($evidence.cleanup.deleteDriver.exitCode -ne 0 -or @(Find-VddPackage).Count -ne 0) {
                    throw 'The owned driver package was not removed.'
                }
            }
            $evidence.cleanup.packageAbsent = $true
        } catch { $evidence.cleanup.errors += $_.Exception.Message }
    }
    if ($evidence.before.Count -gt 0) {
        try {
            $baseline = Get-LayoutKey $evidence.before
            $evidence.after = @([HostedDisplayTopology]::Observe())
            if ($device -and $device.HandleClosed -and (Get-LayoutKey $evidence.after) -ne $baseline) {
                $evidence.cleanup.restoreWin32 = [HostedDisplayTopology]::Restore()
                $deadline = [Diagnostics.Stopwatch]::StartNew()
                do {
                    $evidence.after = @([HostedDisplayTopology]::Observe())
                    if ((Get-LayoutKey $evidence.after) -eq $baseline) { break }
                    Start-Sleep -Milliseconds 500
                } until ($deadline.Elapsed.TotalSeconds -ge 8)
            }
            $evidence.cleanup.layoutRestored = (Get-LayoutKey $evidence.after) -eq $baseline
            if (!$evidence.cleanup.layoutRestored) { throw 'The final monitor inventory differs from the baseline.' }
        } catch { $evidence.cleanup.errors += $_.Exception.Message }
    }
    foreach ($owned in @(@{ path = $config; remove = $configOwned }, @{ path = $scratch; remove = $scratchOwned })) {
        if (!$owned.remove) { continue }
        try {
            Remove-Item -LiteralPath $owned.path -Recurse
            if (Test-Path -LiteralPath $owned.path) { throw "Owned path remains: $($owned.path)" }
            $evidence.cleanup["removed $($owned.path)"] = $true
        } catch { $evidence.cleanup.errors += $_.Exception.Message }
    }
    if ($evidence.cleanup.errors.Count -eq 0) {
        $evidence.status = $probeStatus
    } else {
        $evidence.observedStatus = $probeStatus
        $evidence.reason += ' Cleanup was not established; see cleanup.errors.'
    }
    Save-Evidence
}

Write-Host "$($evidence.status): $($evidence.reason)"
if ($evidence.status -ne 'TOPOLOGY_ADMITTED') { exit 1 }
