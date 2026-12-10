param([Parameter(Mandatory)][ValidatePattern('^ncd051[a-f0-9]{10}$')][string]$Account)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\GuestEvidence.ps1"

$evidence = Get-EvidenceRoot
$receipt = [ordered]@{ status = 'incomplete'; wrapperPid = $PID; phase = 'desktop' }
try
{
    Import-DesktopObservation
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $groups = @($identity.Groups | ForEach-Object Value)
    $session = [Diagnostics.Process]::GetCurrentProcess().SessionId
    $console = [GuestDesktop]::WTSGetActiveConsoleSessionId()
    $desktop = [GuestDesktop]::Desktop()
    $station = [GuestDesktop]::WindowStation()
    $guestUser = "$env:COMPUTERNAME\$Account"
    Write-Evidence (Join-Path $evidence 'interactive-session.json') ([ordered]@{
            user = $identity.Name
            userSid = $identity.User.Value
            groupSids = $groups
            pid = $PID
            sessionId = $session
            consoleSessionId = $console
            desktop = $desktop
            windowStation = $station
            userInteractive = [Environment]::UserInteractive
            utc = (Get-Date).ToUniversalTime().ToString('o')
        })
    if ($identity.Name -ne $guestUser -or $identity.IsSystem -or $groups -contains 'S-1-5-32-544' -or
        $groups -notcontains 'S-1-5-32-545' -or -not [Environment]::UserInteractive -or
        $session -le 0 -or $session -ne $console -or $station -ne 'WinSta0' -or $desktop -ne 'Default')
    {
        throw 'Consumer has no standard-user token on the active console desktop'
    }
    $receipt.sessionId = $session

    $receipt.phase = 'user-interpreter-inventory'
    $inventory = Get-InterpreterInventory
    Write-Evidence (Join-Path $evidence 'interpreter-user.json') $inventory
    if ($inventory.pathMatches.Count -or $inventory.registryMatches.Count)
    {
        throw 'An interpreter path or registration was found under the consumer account'
    }

    $receipt.phase = 'interpreter-failure-control'
    $workspace = Join-Path $env:LOCALAPPDATA 'NCD051Probe'
    New-Item -Path $workspace -ItemType Directory | Out-Null
    $missing = Join-Path $workspace 'python.exe'
    $controlResult = Join-Path $evidence 'interpreter-launch-control.json'
    $powershell = Join-Path $PSHOME 'powershell.exe'
    $controlArgs = "-NoProfile -NonInteractive -File `"$PSScriptRoot\Measure-MissingInterpreter.ps1`" `"$missing`" `"$controlResult`""
    $launcher = Start-Process -FilePath $powershell -ArgumentList $controlArgs -PassThru `
        -RedirectStandardOutput (Join-Path $evidence 'interpreter-launch.stdout.log') `
        -RedirectStandardError (Join-Path $evidence 'interpreter-launch.stderr.log')
    $receipt.launcherPid = $launcher.Id
    if (-not $launcher.WaitForExit(15000))
    { throw 'Interpreter control launcher did not exit'
    }
    $launcher.Refresh()
    $control = Get-Content -LiteralPath $controlResult -Raw | ConvertFrom-Json
    if ($launcher.ExitCode -ne 0 -or $control.launcherPid -ne $launcher.Id -or $control.sessionId -ne $session -or
        $control.executable -cne $missing -or $control.createdProcess -ne $false -or $control.nativeErrorCode -ne 2)
    {
        throw 'The separate interpreter launcher did not report the expected Win32 file-not-found failure'
    }

    $receipt.phase = 'ordinary-mcp-client'
    $payload = Join-Path (Split-Path -Parent $PSScriptRoot) 'payload'
    $client = Join-Path $payload 'client\CleanWindowsMcpProbe.exe'
    $clientEvidence = (New-Item -Path (Join-Path $evidence 'client') -ItemType Directory).FullName
    $arguments = "`"$payload`" `"$workspace`" `"$clientEvidence`""
    $process = Start-Process -FilePath $client -ArgumentList $arguments -PassThru `
        -WorkingDirectory $workspace `
        -RedirectStandardOutput (Join-Path $evidence 'client.stdout.log') `
        -RedirectStandardError (Join-Path $evidence 'client.stderr.log')
    $receipt.clientPid = $process.Id
    if (-not $process.WaitForExit(270000))
    { throw 'The consumer did not exit within its task budget'
    }
    $process.Refresh()
    $receipt.clientExitCode = $process.ExitCode
    if ($process.ExitCode -ne 0)
    { throw 'The consumer returned a failure'
    }
    $receipt.status = 'completed'
} catch
{
    $receipt.error = $_.Exception.Message
} finally
{
    Write-Evidence (Join-Path $evidence 'user-completion.json') $receipt
}
if ($receipt.status -ne 'completed')
{ exit 1
}
