$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$path = Join-Path $PSScriptRoot 'Invoke-HostedDisplayTopology.ps1'
$ast = [Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors)
if ($errors)
{
    throw ($errors -join [Environment]::NewLine)
}

$predicates = foreach ($name in @('Test-ExactDriverStarted', 'Set-HiDpiConfiguration', 'Test-ObservedHiDpi', 'Test-PnpRepeatAllowed', 'Read-OwnedSetupApi')) {
    $predicate = $ast.EndBlock.Statements | Where-Object Name -eq $name
    if (!$predicate) { throw "The $name predicate was not found." }
    $predicate.Extent.Text
}
. ([scriptblock]::Create(($predicates -join [Environment]::NewLine)))

$id = 'ROOT\MttVDD\7a3cdfe21e5b4c6699ae734297d065aa'
$exact = "Instance ID: $id`r`nStatus: Started`r`nDriver Name: oem12.inf`r`n"
$wrongDevice = $exact.Replace($id, 'ROOT\MttVDD\9aa70c7afccc496dbdb47c976ac9eca1')
$wrongDriver = $exact.Replace('oem12.inf', 'oem13.inf')
$stopped = $exact.Replace('Started', 'Disabled')
$split = "$stopped`r`n$wrongDevice"
$cases = @(
    @{ name = 'exact'; stdout = $exact; expected = $true },
    @{ name = 'wrong instance'; stdout = $wrongDevice; expected = $false },
    @{ name = 'wrong INF'; stdout = $wrongDriver; expected = $false },
    @{ name = 'different records'; stdout = $split; expected = $false },
    @{ name = 'duplicate exact record'; stdout = "$exact`r`n$exact"; expected = $false },
    @{ name = 'truncated'; stdout = $exact; truncated = $true; expected = $false },
    @{ name = 'nonzero exit'; stdout = $exact; exitCode = 1; expected = $false }
)
foreach ($case in $cases)
{
    $receipt = @{ exitCode = ($case.exitCode ?? 0); stdoutTruncated = $case.truncated; stdout = $case.stdout }
    if ((Test-ExactDriverStarted $receipt $id 'oem12.inf') -ne $case.expected)
    {
        throw "Unexpected binding verdict for $($case.name)."
    }
}
Write-Output "$($cases.Count) offline exact-driver receipt controls passed."

Add-Type -Path (Join-Path $PSScriptRoot 'fixtures/HostedDisplayTopology.cs')
$edid = [HostedDisplayTopology]::CreateHiDpiDescriptor()
if ($edid.Length -ne 128 -or ([Convert]::ToHexString([byte[]]$edid[0..7])) -cne '00FFFFFFFFFFFF00' -or
    ($edid | Measure-Object -Sum).Sum % 256 -ne 0 -or $edid[126] -ne 0) { throw 'Invalid EDID base block.' }
$vendor = ([int]$edid[8] -shl 8) -bor $edid[9]
$vendorCode = -join ((10,5,0) | ForEach-Object { [char](64 + (($vendor -shr $_) -band 31)) })
$product = [BitConverter]::ToUInt16($edid, 10)
$label = $vendorCode + $product.ToString('X4')
$activeWidth = ([int]($edid[58] -band 0xf0) -shl 4) -bor $edid[56]
$activeHeight = ([int]($edid[61] -band 0xf0) -shl 4) -bor $edid[59]
$blankWidth = ([int]($edid[58] -band 0x0f) -shl 8) -bor $edid[57]
$blankHeight = ([int]($edid[61] -band 0x0f) -shl 8) -bor $edid[60]
$rate = 10000 * [BitConverter]::ToUInt16($edid, 54) / (($activeWidth + $blankWidth) * ($activeHeight + $blankHeight))
if ($label -cne 'NCDD031' -or !$edid[12] -or $edid[21] -ne 29 -or $edid[22] -ne 16 -or
    ($edid[24] -band 2) -eq 0 -or $activeWidth -ne 3840 -or $activeHeight -ne 2160 -or $rate -ne 60) {
    throw 'The descriptor does not declare the new unique 4K 60 Hz compact monitor.'
}
Write-Output 'EDID identity, size, preferred timing and checksum passed.'

$config = [xml]@'
<vdd_settings>
  <monitors><count>1</count></monitors>
  <global><g_refresh_rate>90</g_refresh_rate><g_refresh_rate>60</g_refresh_rate></global>
  <resolutions>
    <resolution><width>1920</width><height>1080</height><refresh_rate>60</refresh_rate></resolution>
    <resolution><width>3840</width><height>2160</height><refresh_rate>60</refresh_rate></resolution>
  </resolutions>
  <edid><CustomEdid>false</CustomEdid><PreventSpoof>false</PreventSpoof><CustomDisplayId>true</CustomDisplayId><EdidCeaOverride>true</EdidCeaOverride></edid>
  <auto_resolutions><preferred_mode><fallback_width>1920</fallback_width><fallback_height>1080</fallback_height></preferred_mode></auto_resolutions>
</vdd_settings>
'@
Set-HiDpiConfiguration $config
$settings = $config.vdd_settings
if (@($settings.resolutions.resolution).Count -ne 1 -or $settings.resolutions.resolution.width -ne '3840' -or
    @($settings.global.g_refresh_rate).Count -ne 1 -or $settings.global.g_refresh_rate -ne '60' -or
    $settings.edid.CustomEdid -ne 'true' -or $settings.edid.PreventSpoof -ne 'true' -or
    $settings.edid.CustomDisplayId -ne 'false' -or $settings.edid.EdidCeaOverride -ne 'false') {
    throw 'The pinned driver would not use the standalone owned descriptor and one preferred mode.'
}
Write-Output 'Single-display driver configuration passed.'

$primary = @{ Name = '\\.\DISPLAY1'; Hwnd = 100; Primary = $true; Left = 0; Top = 0; Right = 1024; Bottom = 768; Dpi = 96 }
$secondary = @{ Name = '\\.\DISPLAY2'; Hwnd = 101; Primary = $false; Left = 1024; Top = 0; Right = 4864; Bottom = 2160; Dpi = 144;
                Interfaces = @('\\?\DISPLAY#NCDD031#owned') }
$topologies = @(
    @{ name = 'observed distinct DPI'; p = $primary; s = $secondary; count = 2; expected = 'ADMITTED' },
    @{ name = 'equal DPI'; p = $primary; s = $secondary.Clone(); count = 2; expected = 'EQUAL_DPI' },
    @{ name = 'same HWND'; p = $primary; s = $secondary.Clone(); count = 2; expected = 'OBSERVERS_UNCONFIRMED' },
    @{ name = 'unknown monitor'; p = $primary; s = $secondary.Clone(); count = 2; expected = 'DESCRIPTOR_UNCONFIRMED' },
    @{ name = 'primary DPI changed'; p = $primary.Clone(); s = $secondary; count = 2; expected = 'PRIMARY_CHANGED' },
    @{ name = 'unexpected extra monitors'; p = $primary; s = $secondary; count = 3; expected = 'OBSERVERS_UNCONFIRMED' }
)
$topologies[1].s.Dpi = 96
$topologies[2].s.Hwnd = 100
$topologies[3].s.Interfaces = @('\\?\DISPLAY#DELA1BC#foreign')
$topologies[4].p.Dpi = 120
foreach ($case in $topologies) {
    $actual = Test-ObservedHiDpi $primary @($case.p, $case.s) $case.count
    if ($actual -ne $case.expected) { throw "Wrong admission for $($case.name): $actual" }
}
Write-Output "$($topologies.Count) offline owned topology controls passed."

$repeatCases = @(
    @{ arguments = @('/enum-drivers', '/instanceid', 'ROOT\MttVDD\owned'); exited = $true; expected = $true },
    @{ arguments = @('/enum-devices'); exited = $true; expected = $true },
    @{ arguments = @('/enum-drivers'); exited = $false; expected = $false },
    @{ arguments = @('/remove-device', 'ROOT\MttVDD\owned'); exited = $true; expected = $false },
    @{ arguments = @('/delete-driver', 'oem12.inf'); exited = $true; expected = $false },
    @{ arguments = @('/add-driver', 'MttVDD.inf'); exited = $true; expected = $false }
)
foreach ($case in $repeatCases)
{
    if ((Test-PnpRepeatAllowed $case.arguments $case.exited) -ne $case.expected)
    { throw "Wrong repeat verdict for $($case.arguments[0]) with exited=$($case.exited)."
    }
}
Write-Output "$($repeatCases.Count) offline PnP repeat controls passed."

$owned = 'ROOT\MttVDD\owned'
$header = ">>>  [Device Install (DiInstallDevice) - $owned]"
$msSample = @(
    $header
    '>>>  Section start 2018/11/15 12:26:41.659'
    '<<<  Section end 2018/11/15 12:26:41.751'
    '<<<  [Exit status: SUCCESS]'
)
$unsuccessful = @(
    $header
    '>>>  Section start 2018/11/15 12:26:41.659'
    '<<<  Section end 2018/11/15 12:26:41.751'
    '<<<  [Exit status: FAILURE(0x00000005)]'
)
$unowned = @(
    '>>>  [Device Install (DiInstallDevice) - ROOT\Other\foreign]'
    '>>>  Section start 2018/11/15 12:26:41.659'
    '<<<  Section end 2018/11/15 12:26:41.751'
    '<<<  [Exit status: SUCCESS]'
)
$filterCases = @(
    @{ name = 'Microsoft sample section start, end and exit status'; log = $msSample; status = 'captured'; rows = @($msSample) },
    @{ name = 'failed exit status'; log = $unsuccessful; status = 'captured'; rows = @($unsuccessful) },
    @{ name = 'foreign section is not owned'; log = $unowned; status = 'unavailable'; rows = @() }
)
foreach ($case in $filterCases)
{
    $evidence = [ordered]@{ pnp = [ordered]@{ setupApi = [ordered]@{ status = 'unavailable'; reason = 'unset'; beforeByteOffset = 0L; rows = @() } } }
    $bytes = [Text.Encoding]::Latin1.GetBytes(($case.log -join "
") + "
")
    $stream = [IO.MemoryStream]::new($bytes, $false)
    try
    { Read-OwnedSetupApi $stream @($owned)
    } finally
    { $stream.Dispose()
    }
    $receipt = $evidence.pnp.setupApi
    if ($receipt.status -ne $case.status -or (($receipt.rows -join "`n") -cne ($case.rows -join "`n")))
    { throw "Wrong SetupAPI filter result for $($case.name): $($receipt.status) / $($receipt.rows -join '|')"
    }
}
Write-Output "$($filterCases.Count) offline owned SetupAPI line controls passed."

class HostedDeviceStub
{
    [bool] $ThrowOnDispose
    [bool] $Disposed
    HostedDeviceStub([bool] $throwOnDispose)
    { $this.ThrowOnDispose = $throwOnDispose
    }
    [void] Dispose()
    {
        $this.Disposed = $true
        if ($this.ThrowOnDispose)
        { throw [ComponentModel.Win32Exception]::new(6, 'SetupDiDestroyDeviceInfoList failed')
        }
    }
}
class HostedPublisherStub
{
    static [bool] $RemoveCalled = $false
    static [bool] $Added = $false
    static [int] $RemoveCalls = 0
    static [int] $ContainsAfterRemove = 0
    static [bool] Contains([string] $sha)
    {
        if ([HostedPublisherStub]::RemoveCalled)
        { [HostedPublisherStub]::ContainsAfterRemove++
        }
        return [HostedPublisherStub]::Added
    }
    [void] Remove()
    { [HostedPublisherStub]::RemoveCalled = $true; [HostedPublisherStub]::RemoveCalls++; [HostedPublisherStub]::Added = $false
    }
}

$cleanupFunctions = foreach ($name in @('Write-Stage', 'Invoke-BoundedCommand', 'Read-SetupApiStageReceipt',
        'Invoke-SetupApiStage', 'Retire-OwnedDisplay', 'Restore-GuestPublisher', 'Restore-OwnedPublisher'))
{
    $definition = $ast.EndBlock.Statements | Where-Object Name -eq $name
    if (!$definition)
    { throw "Missing $name."
    }
    $definition.Extent.Text
}
. ([scriptblock]::Create(($cleanupFunctions -join [Environment]::NewLine)))

function Save-Evidence
{
    $lastStage = $evidence.stages[-1]
    $failedNames = @($failedStages | Where-Object { $_ -notlike '*=*' })
    $failedReceipts = @($failedStages | Where-Object { $_ -like '*=*' })
    if ($lastStage.name -in $failedNames -or "$($lastStage.name)=$($lastStage.state)" -in $failedReceipts)
    { throw "Simulated receipt write failure for $($lastStage.name) / $($lastStage.state)"
    }
}

$Mode = 'offline'
$cleanupStarted = $true
$evidence = @{
    stages = [Collections.Generic.List[object]]::new()
    cleanup = @{ errors = @() }
    pnp = @{}
}
$ownedTemp = Join-Path $PSScriptRoot ".ncd-031-evidence-$([Guid]::NewGuid().ToString('N'))"
$null = New-Item -ItemType Directory -Path $ownedTemp
try
{
    $script:expectedInstanceId = 'ROOT\MttVDD\owned'
    $device = [HostedDeviceStub]::new($true)
    $script:removedDevice = $null
    $script:deviceEvents = [Collections.Generic.List[string]]::new()
    $pnp = @{ instanceId = $script:expectedInstanceId; registerState = 'registered' }
    $failedStages = @('device.remove-exact-root')
    function Invoke-Pnp([string] $Stage, [string[]] $Arguments)
    {
        if ($Stage -cne 'device.remove' -or $Arguments.Count -ne 2 -or $Arguments[0] -cne '/remove-device' -or $script:removedDevice)
        { throw 'Unexpected or repeated device removal.'
        }
        $script:removedDevice = $Arguments[1]
        $script:deviceEvents.Add('remove')
        [ordered]@{ state = 'exited'; exitCode = 0 }
    }
    $absence = {
        param($id)
        if ($id -cne $script:expectedInstanceId)
        { throw 'Unexpected instance in the absence check.'
        }
        $absent = $script:removedDevice -ceq $id
        $script:deviceEvents.Add($(if ($absent) { 'absent' } else { 'present' }))
        $absent
    }
    $retired = Retire-OwnedDisplay $device $pnp $evidence.cleanup $absence
    if (!$retired -or !$device.Disposed -or !$evidence.cleanup.setupSetCloseError -or !$evidence.cleanup.deviceAbsent -or
        $script:removedDevice -cne $script:expectedInstanceId -or !($evidence.cleanup.errors -like '*device.remove-exact-root*') -or
        ($script:deviceEvents -join ',') -cne 'present,remove,absent')
    { throw 'SetupAPI close/receipt failure prevented or obscured retirement of the original owned instance.'
    }

    $script:removedDevice = $null
    $pnp.registerState = 'unknown'
    try
    {
        Retire-OwnedDisplay $device $pnp @{ errors = @() } $absence
        throw 'Removal should be refused without confirmed registration.'
    } catch
    {
        if ($_.Exception.Message -notlike 'Registration ownership is unknown*')
        { throw
        }
    }
    if ($script:removedDevice)
    { throw 'Unknown registration removal mutated the instance.'
    }

    $failedStages = @('offline.command')
    $childPath = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    $cleanupMarker = Join-Path $ownedTemp 'cleanup.marker'
    $childArgs = @('-NoProfile', '-NonInteractive', '-Command',
        "Add-Content -LiteralPath '$($cleanupMarker.Replace("'", "''"))' -Value 1 -Encoding utf8")
    $command = Invoke-BoundedCommand 'offline.command' $childPath $childArgs 5000 512
    $commandErrors = @($evidence.cleanup.errors -like '*offline.command*')
    $cleanupRuns = if (Test-Path -LiteralPath $cleanupMarker)
    { @(Get-Content -LiteralPath $cleanupMarker).Count
    } else
    { 0
    }
    if ($command.state -cne 'exited' -or $command.exitCode -ne 0 -or !$command.processExited -or
        $commandErrors.Count -ne 2 -or $cleanupRuns -ne 1)
    { throw 'Bounded cleanup did not run once and retain both receipt errors.'
    }
    $cleanupStarted = $false
    $refusedMarker = Join-Path $ownedTemp 'refused.marker'
    $refusedArgs = @('-NoProfile', '-NonInteractive', '-Command',
        "Add-Content -LiteralPath '$($refusedMarker.Replace("'", "''"))' -Value 1 -Encoding utf8")
    try
    {
        Invoke-BoundedCommand 'offline.command' $childPath $refusedArgs 5000 512
        throw 'Expected a pre-dispatch refusal outside cleanup.'
    } catch
    {
        if ($_.Exception.Message -notlike 'Simulated receipt write failure* / start')
        { throw
        }
    }
    $refusedRuns = if (Test-Path -LiteralPath $refusedMarker)
    { @(Get-Content -LiteralPath $refusedMarker).Count
    } else
    { 0
    }
    if ($refusedRuns -ne 0)
    { throw 'A refused start receipt still dispatched the child process.'
    }
    $cleanupStarted = $true

    $stagedInf = Join-Path $ownedTemp 'oem12.inf'
    [IO.File]::WriteAllText($stagedInf, 'owned staging fixture')
    $stagingChild = Join-Path $ownedTemp 'staging-child.ps1'
    [IO.File]::WriteAllText($stagingChild, @"
param([string] `$InfPath, [string] `$ExpectedSha256)
[Console]::Out.WriteLine('NCD031-SETUPCOPYOEMINFW-START')
[Console]::Out.Flush()
`$ack = [ordered]@{ previousNonInteractive = `$true; copied = `$true; destinationInf = `$InfPath }
[Console]::Out.WriteLine('NCD031-STAGING ' + (`$ack | ConvertTo-Json -Compress))
[Console]::Out.Flush()
"@)
    $stagingHelper = $stagingChild
    $cleanupStarted = $false
    $evidence.pnp.stage = $null
    $failedStages = @('driver.stage=exited')
    try
    {
        Invoke-SetupApiStage $stagedInf 'ABC'
        throw 'Expected staging to fail when its terminal receipt cannot be recorded.'
    } catch
    {
        if ($_.Exception.Message -notlike '*Simulated receipt write failure for driver.stage / exited*')
        { throw
        }
    }
    $retained = $evidence.pnp.stage
    if (!$retained -or $retained.state -cne 'exited' -or $retained.exitCode -ne 0 -or !$retained.copyMarkerObserved -or
        $retained.nativeStatus -cne 'copied' -or $retained.native.copied -ne $true -or
        $retained.native.destinationInf -cne $stagedInf -or $retained.publishedInf -cne 'oem12.inf' -or
        $retained.backend -cne 'setupapi-noninteractive-setupcopyoeminfw')
    { throw 'A terminal receipt failure discarded the copied staging acknowledgement cleanup depends on.'
    }
    $failedStages = @('driver.stage=start')
    $evidence.pnp.stage = $null
    try
    {
        Invoke-SetupApiStage $stagedInf 'ABC'
        throw 'Expected the staging start refusal to fail the stage.'
    } catch
    {
        if ($_.Exception.Message -notlike 'Simulated receipt write failure for driver.stage / start' -or
            $null -ne $evidence.pnp.stage)
        { throw
        }
    }
    $cleanupStarted = $true

    [HostedPublisherStub]::Added = $true
    [HostedPublisherStub]::RemoveCalled = $false
    [HostedPublisherStub]::RemoveCalls = 0
    [HostedPublisherStub]::ContainsAfterRemove = 0
    $publisher = @{
        presentBefore = $false; presentAtStaging = $true; presentAfter = $null; baselineRestored = $null
        addState = 'owned'; removeState = 'not-attempted'; signerSha256 = 'ABC'
    }
    $failedStages = @('publisher.restore', 'publisher.remove-owned')
    Restore-OwnedPublisher $publisher ([HostedPublisherStub]::new()) {
        [HostedPublisherStub]::Contains($publisher.signerSha256)
    }
    if (![HostedPublisherStub]::RemoveCalled -or [HostedPublisherStub]::Added -or !$publisher.baselineRestored -or
        $publisher.presentAfter -ne $false -or $publisher.removeState -ne 'removed' -or
        [HostedPublisherStub]::RemoveCalls -ne 1 -or [HostedPublisherStub]::ContainsAfterRemove -ne 1 -or
        !($evidence.cleanup.errors -like '*publisher.remove-owned*'))
    { throw 'Publisher cleanup did not restore and re-observe the same store after failed receipts.'
    }
    Write-Output 'Owned cleanup controls passed for exact instance ownership, bounded dispatch, retained staging acknowledgement and publisher restoration.'
} finally
{
    if (Test-Path -LiteralPath $ownedTemp)
    { Remove-Item -LiteralPath $ownedTemp -Recurse -Force
    }
}