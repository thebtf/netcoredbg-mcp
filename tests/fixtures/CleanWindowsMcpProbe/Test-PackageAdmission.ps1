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
    $members = New-Item -Path (Join-Path $root.FullName 'members') -ItemType Directory
    New-Item -Path (Join-Path $members.FullName 'bridge') -ItemType Directory | Out-Null
    foreach ($member in 'NetCoreDbg.Mcp.Stateless.exe', 'coreclr.dll', 'bridge/FlaUIBridge.exe')
    {
        [IO.File]::WriteAllText((Join-Path $members.FullName $member), 'Inert archive member.')
    }
    Compress-Archive -Path (Join-Path $members.FullName '*') -DestinationPath $archive
    $actual = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
    $prefix = '0'
    if ($actual[0] -eq '0')
    {
        $prefix = '1'
    }
    $wrong = $prefix + $actual.Substring(1)

    [IO.File]::WriteAllText((Join-Path $media.FullName 'candidate.sha256'), "$actual`n")
    $nonarchive = New-Item -Path (Join-Path $root.FullName 'nonarchive-payload') -ItemType Directory
    $nonarchivePath = Join-Path $nonarchive.FullName 'candidate.zip'
    [IO.File]::WriteAllText($nonarchivePath, 'An inert non-archive that this test never executes.')
    $nonarchiveHash = (Get-FileHash -LiteralPath $nonarchivePath -Algorithm SHA256).Hash.ToLowerInvariant()
    [IO.File]::WriteAllText((Join-Path $nonarchive.FullName 'candidate.sha256'), "$nonarchiveHash`n")

    $cases = @(
        @{ name = 'alternate-mismatch'; archive = $archive; actual = $actual; expected = $wrong; accepted = $false; alternate = $true },
        @{ name = 'alternate-match'; archive = $archive; actual = $actual; expected = $actual; accepted = $true; alternate = $true },
        @{ name = 'nonarchive'; archive = $nonarchivePath; actual = $nonarchiveHash; expected = $nonarchiveHash; accepted = $true; alternate = $false }
    )
    foreach ($case in $cases)
    {
        $name = $case.name
        $workspace = Join-Path $root.FullName "$name-work"
        $evidence = Join-Path $root.FullName "$name-evidence"
        $arguments = '"{0}" "{1}" "{2}"' -f (Split-Path -Parent $case.archive), $workspace, $evidence
        if ($case.alternate)
        {
            $sidecar = Join-Path $root.FullName "$name.sha256"
            [IO.File]::WriteAllText($sidecar, ($case.expected + "`n"))
            $arguments += ' --digest-control "{0}"' -f $sidecar
        }
        $process = Start-Process -FilePath $exe -ArgumentList $arguments `
            -Wait -PassThru -NoNewWindow -RedirectStandardOutput (Join-Path $root.FullName "$name.stdout") `
            -RedirectStandardError (Join-Path $root.FullName "$name.stderr")
        if ($process.ExitCode -ne 1 -or !(Test-Path -LiteralPath $workspace -PathType Container) -or
            @(Get-ChildItem -LiteralPath $workspace -Force).Count -ne 0)
        {
            throw "$name did not refuse before staging. Exit code $($process.ExitCode)."
        }
        $receipt = Get-Content -LiteralPath (Join-Path $evidence 'package-digest.json') -Raw | ConvertFrom-Json
        if ($receipt.path -cne $case.archive -or $receipt.actual -cne $case.actual -or $receipt.expected -cne $case.expected -or
            $receipt.accepted -isnot [bool] -or $receipt.accepted -ne $case.accepted -or
            @(Get-ChildItem -LiteralPath $evidence -Force -Name | Sort-Object) -join ',' -cne 'failure.json,package-digest.json')
        {
            throw "$name retained the wrong package admission evidence."
        }
    }
    'PACKAGE_ADMISSION_CONTROLS_PASSED'
} finally
{
    Remove-Item -LiteralPath $root.FullName -Recurse -Force
}
