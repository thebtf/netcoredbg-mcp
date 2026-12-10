param([Parameter(Mandatory)][ValidatePattern('^ncd051[a-f0-9]{10}$')][string]$Account)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\GuestEvidence.ps1"

if (-not [Security.Principal.WindowsIdentity]::GetCurrent().IsSystem)
{
    throw 'The specialize command did not run as LocalSystem'
}

$evidence = Get-EvidenceRoot
Write-Evidence (Join-Path $evidence 'specialize.json') ([ordered]@{
        pass = 'specialize'
        utc = (Get-Date).ToUniversalTime().ToString('o')
        observer = 'LocalSystem'
        inputVolume = 'NCD051IN'
        outputVolume = 'NCD051OUT'
        account = $Account
    })

$powershell = Join-Path $PSHOME 'powershell.exe'
$action = New-ScheduledTaskAction -Execute $powershell -Argument "-NoProfile -NonInteractive -File `"$PSScriptRoot\Observe-Guest.ps1`" $Account"
$principal = New-ScheduledTaskPrincipal -UserId 'S-1-5-18' -LogonType ServiceAccount
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName 'NCD051GuestObserver' -Action $action -Principal $principal `
    -Trigger (New-ScheduledTaskTrigger -AtLogOn) -Settings $settings | Out-Null
