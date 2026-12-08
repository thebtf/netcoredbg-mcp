$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$path = Join-Path $PSScriptRoot 'Invoke-HostedDisplayTopology.ps1'
$ast = [Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors)
if ($errors)
{
    throw ($errors -join [Environment]::NewLine)
}

$predicates = foreach ($name in @('Test-ExactDriverStarted', 'Set-HiDpiConfiguration', 'Test-ObservedHiDpi')) {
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
