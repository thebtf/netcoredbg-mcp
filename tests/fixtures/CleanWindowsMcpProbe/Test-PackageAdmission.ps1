#Requires -Version 7.0
param(
    [Parameter(Mandatory)][string]$Probe,
    [Parameter(Mandatory)][string]$ScratchParent
)

$ErrorActionPreference = 'Stop'
$exe = (Resolve-Path -LiteralPath $Probe).ProviderPath
$parent = (Resolve-Path -LiteralPath $ScratchParent).ProviderPath
$root = New-Item -Path (Join-Path $parent ('clean-windows-admission-' + [guid]::NewGuid())) -ItemType Directory
try
{
    $media = New-Item -Path (Join-Path $root.FullName 'payload') -ItemType Directory
    $archive = Join-Path $media.FullName 'candidate.zip'
    [IO.File]::WriteAllText($archive, 'An inert non-archive that this test never executes.')
    $actual = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
    $prefix = '0'
    if ($actual[0] -eq '0')
    {
        $prefix = '1'
    }
    $wrong = $prefix + $actual.Substring(1)

    $cases = @(
        @{ name = 'mismatch'; digest = "$wrong`n"; hashAccepted = $false },
        @{ name = 'nonarchive'; digest = "$actual`n"; hashAccepted = $true }
    )
    foreach ($case in $cases)
    {
        $name = $case.name
        [IO.File]::WriteAllText((Join-Path $media.FullName 'candidate.sha256'), $case.digest)
        $workspace = Join-Path $root.FullName "$name-work"
        $evidence = Join-Path $root.FullName "$name-evidence"
        $process = Start-Process -FilePath $exe -ArgumentList ('"{0}" "{1}" "{2}"' -f $media.FullName, $workspace, $evidence) `
            -Wait -PassThru -NoNewWindow -RedirectStandardOutput (Join-Path $root.FullName "$name.stdout") `
            -RedirectStandardError (Join-Path $root.FullName "$name.stderr")
        if ($process.ExitCode -ne 1 -or @(Get-ChildItem -LiteralPath $workspace -Force).Count -ne 0)
        {
            throw "$name did not refuse before staging. Exit code $($process.ExitCode)."
        }
        $receipt = Get-Content -LiteralPath (Join-Path $evidence 'package-digest.json') -Raw | ConvertFrom-Json
        $control = Get-Content -LiteralPath (Join-Path $evidence 'digest-control.json') -Raw | ConvertFrom-Json
        if ($receipt.actual -cne $actual -or ($receipt.expected + "`n") -cne $case.digest -or
            $receipt.accepted -ne $case.hashAccepted -or $control.actual -cne $actual -or
            $control.expected -cne $wrong -or $control.accepted -ne $false -or
            @(Get-ChildItem -LiteralPath $evidence -Name | Sort-Object) -join ',' -cne 'digest-control.json,failure.json,package-digest.json')
        {
            throw "$name retained the wrong package admission evidence."
        }
    }
    'PACKAGE_ADMISSION_CONTROLS_PASSED'
} finally
{
    Remove-Item -LiteralPath $root.FullName -Recurse -Force
}
