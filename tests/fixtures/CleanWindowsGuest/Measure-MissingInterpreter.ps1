param(
    [Parameter(Mandatory)][string]$Executable,
    [Parameter(Mandatory)][string]$Evidence
)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\GuestEvidence.ps1"

if (-not [IO.Path]::IsPathRooted($Executable) -or
    [IO.Path]::GetFileName($Executable) -cne 'python.exe' -or
    (Test-Path -LiteralPath $Executable))
{
    throw 'The control requires a known-absent absolute Python executable'
}

$start = [Diagnostics.ProcessStartInfo]::new($Executable)
$start.WorkingDirectory = Split-Path -Parent $Executable
$start.UseShellExecute = $false
$receipt = [ordered]@{
    launcherPid = $PID
    sessionId = [Diagnostics.Process]::GetCurrentProcess().SessionId
    executable = $start.FileName
    workingDirectory = $start.WorkingDirectory
    method = 'Process.Start (UseShellExecute=false)'
    requestedUtc = (Get-Date).ToUniversalTime().ToString('o')
    createdProcess = $null
    nativeErrorCode = $null
}
try
{
    $unexpected = [Diagnostics.Process]::Start($start)
    $receipt.createdProcess = $null -ne $unexpected
    if ($unexpected)
    { $receipt.unexpectedPid = $unexpected.Id
    }
} catch
{
    $failure = $_.Exception.GetBaseException()
    if ($failure -isnot [ComponentModel.Win32Exception])
    { throw
    }
    $receipt.createdProcess = $false
    $receipt.nativeErrorCode = $failure.NativeErrorCode
    $receipt.message = $failure.Message
} finally
{
    $receipt.observedUtc = (Get-Date).ToUniversalTime().ToString('o')
    Write-Evidence $Evidence $receipt
}
if ($receipt.createdProcess -ne $false -or $receipt.nativeErrorCode -ne 2)
{ exit 1
}
