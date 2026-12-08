$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$path = Join-Path $PSScriptRoot 'Invoke-HostedDisplayTopology.ps1'
$ast = [Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors)
if ($errors)
{
    throw ($errors -join [Environment]::NewLine)
}

# Load only the pure receipt predicate, never the hosted probe entry point.
$predicate = $ast.EndBlock.Statements | Where-Object Name -eq 'Test-ExactDriverStarted'
if (!$predicate)
{
    throw 'The exact-device receipt predicate was not found.'
}
. ([scriptblock]::Create($predicate.Extent.Text))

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
