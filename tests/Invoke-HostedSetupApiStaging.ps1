param(
    [Parameter(Mandatory)] [string] $InfPath,
    [Parameter(Mandatory)] [string] $ExpectedSha256
)

$ErrorActionPreference = 'Stop'

if (!$IsWindows -or $env:GITHUB_ACTIONS -ne 'true' -or $env:GITHUB_EVENT_NAME -ne 'workflow_dispatch' -or
    $env:GITHUB_REPOSITORY -ne 'thebtf/netcoredbg-mcp' -or $env:NCD031_RUNNER_ENVIRONMENT -ne 'github-hosted' -or
    !(($env:GITHUB_JOB -ceq 'parity' -and $env:PARITY_CARD -ceq 'NCD-031' -and
            $env:PARITY_MODE -cin @('owned-reads', 'qualification') -and
            ($env:PARITY_MODE -cne 'qualification' -or $env:PARITY_JOB_ID -cmatch '^[1-9][0-9]*$') -and
            $env:PARITY_POINTER_CASE -ceq 'physical-click' -and $env:PARITY_READ_PROFILE -ceq 'primary') -or
        ($env:GITHUB_JOB -ceq 'raster-qualification' -and $env:PARITY_CARD -ceq 'NCD-036' -and
        $env:PARITY_MODE -ceq 'qualification' -and $env:RASTER_JOB_ID -cmatch '^[1-9][0-9]*$' -and $env:RASTER_ROOT)) -or
    $env:NCD031_DISPLAY_MODE -cne 'guest-publisher' -or
    $env:GITHUB_RUN_ATTEMPT -cne '1' -or
    $env:RUNNER_OS -ne 'Windows' -or $env:RUNNER_ARCH -ne 'X64' -or !$env:ImageOS -or !$env:RUNNER_TEMP)
{
    throw 'NO_TOPOLOGY: this operation requires the disposable hosted Windows x64 job.'
}

$source = [IO.Path]::GetFullPath($InfPath)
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
