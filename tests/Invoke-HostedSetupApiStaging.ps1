param(
    [Parameter(Mandatory)] [string] $InfPath,
    [Parameter(Mandatory)] [string] $ExpectedSha256
)

$ErrorActionPreference = 'Stop'

if (!$IsWindows -or $env:GITHUB_ACTIONS -ne 'true' -or $env:GITHUB_EVENT_NAME -ne 'workflow_dispatch' -or
    $env:GITHUB_REPOSITORY -ne 'thebtf/netcoredbg-mcp' -or
    $env:RUNNER_OS -ne 'Windows' -or $env:RUNNER_ARCH -ne 'X64' -or !$env:ImageOS -or !$env:RUNNER_TEMP -or
    $env:GITHUB_RUN_ATTEMPT -cne '1' -or
    !(($env:NCD031_RUNNER_ENVIRONMENT -eq 'github-hosted' -and $env:NCD031_DISPLAY_MODE -ceq 'guest-publisher' -and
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
        $env:GITHUB_SHA -cmatch '\A[a-f0-9]{40}\z' -and
        $env:PARITY_JOB_ID -cmatch '\A[1-9][0-9]*\z' -and $env:GITHUB_RUN_ID -cmatch '\A[1-9][0-9]*\z' -and
        $env:PARITY_SCRATCH -and [IO.Path]::IsPathFullyQualified($env:PARITY_SCRATCH) -and
        [IO.Path]::IsPathFullyQualified($env:RUNNER_TEMP) -and
        [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetFullPath($env:PARITY_SCRATCH)) -eq
        [IO.Path]::GetFullPath((Join-Path $env:RUNNER_TEMP "native-replacement-$env:GITHUB_RUN_ID-1")))))
{
    throw 'NO_TOPOLOGY: this operation requires the disposable hosted Windows x64 job.'
}

$source = [IO.Path]::GetFullPath($InfPath)
if ($env:PARITY_CARD -ceq 'NCD-006')
{
    $displayRoot = Join-Path $env:PARITY_SCRATCH 'hosted-display'
    $stagedDriver = [IO.Path]::GetFullPath((Join-Path $displayRoot 'setup\driver'))
    if (![IO.Path]::IsPathFullyQualified($InfPath) -or
        !(Test-Path -LiteralPath (Join-Path $displayRoot 'controller.lock') -PathType Leaf) -or
        !$source.StartsWith("$stagedDriver\", [StringComparison]::OrdinalIgnoreCase) -or
        $ExpectedSha256 -cne '2CB2BBF71A3174BC37E5E12BE245EB8B767B6B3AAC0AB2B36DA55CCC61F943B9')
    { throw 'The staging source is not the pinned INF owned by the integrated display controller.' }
    $tempRoot = [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetFullPath($env:RUNNER_TEMP))
    $item = Get-Item -LiteralPath $source -Force
    while ($item -and $item.FullName -ne $tempRoot)
    {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)
        { throw 'The integrated display staging source traverses a reparse point.' }
        $item = if ($item -is [IO.DirectoryInfo]) { $item.Parent } else { $item.Directory }
    }
    if (!$item)
    { throw 'The integrated display staging source left the runner scratch.' }
}
$runnerTemp = [IO.Path]::GetFullPath($env:RUNNER_TEMP).TrimEnd('\') + '\'
if (![IO.Path]::IsPathFullyQualified($InfPath) -or !$source.StartsWith($runnerTemp, [StringComparison]::OrdinalIgnoreCase) -or
    [IO.Path]::GetFileName($source) -ne 'MttVDD.inf' -or
    (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash -ne $ExpectedSha256)
{
    throw 'The staging source does not match the verified INF in the hosted runner scratch directory.'
}

Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class Ncd031SetupApi
{
    private const uint SpostPath = 1;
    private const uint SpCopyNoOverwrite = 0x8;

    [DllImport("setupapi.dll", ExactSpelling = true)]
    public static extern bool SetupSetNonInteractiveMode(bool nonInteractiveFlag);

    [DllImport("setupapi.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern bool SetupCopyOEMInfW(string sourceInfFileName, string sourceMediaLocation,
        uint sourceMediaType, uint copyStyle, StringBuilder destinationInfFileName, uint destinationInfFileNameSize,
        IntPtr requiredSize, IntPtr destinationInfFileNameComponent);

    public static bool Copy(string source, StringBuilder destination, out uint error)
    {
        bool copied = SetupCopyOEMInfW(source, null, SpostPath, SpCopyNoOverwrite, destination,
            (uint)destination.Capacity, IntPtr.Zero, IntPtr.Zero);
        error = copied ? 0u : unchecked((uint)Marshal.GetLastWin32Error());
        return copied;
    }
}
'@

$destination = [Text.StringBuilder]::new(260)
$lastError = [uint32]0
$previous = [Ncd031SetupApi]::SetupSetNonInteractiveMode($true)
[Console]::Out.WriteLine('NCD031-SETUPCOPYOEMINFW-START')
[Console]::Out.Flush()
$copied = [Ncd031SetupApi]::Copy($source, $destination, [ref]$lastError)
$errorFileExists = 80
$receipt = [ordered]@{
    previousNonInteractive = $previous
    copied = $copied
    lastError = if (!$copied)
    { $lastError
    }
    lastErrorHex = if (!$copied)
    { '0x{0:X8}' -f $lastError
    }
    destinationInf = if ($copied -or $lastError -eq $errorFileExists)
    { $destination.ToString()
    }
}
[Console]::Out.WriteLine('NCD031-STAGING ' + ($receipt | ConvertTo-Json -Compress))
[Console]::Out.Flush()
