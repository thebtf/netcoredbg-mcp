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
    $scratch = (New-Item -Path (Join-Path $env:LOCALAPPDATA 'NCD051Probe') -ItemType Directory).FullName
    $missing = Join-Path $scratch 'python.exe'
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

    $receipt.phase = 'package-digest-control'
    $payload = Join-Path (Split-Path -Parent $PSScriptRoot) 'payload'
    $client = Join-Path $payload 'client\CleanWindowsMcpProbe.exe'
    $digest = Get-Content -LiteralPath (Join-Path $payload 'candidate.sha256') -Raw
    if ($digest -cnotmatch '\A[0-9a-f]{64}\n\z')
    { throw 'The stock candidate.sha256 is not a canonical SHA-256 sidecar'
    }
    $prefix = '0'
    if ($digest[0] -eq '0')
    { $prefix = '1'
    }
    $wrongDigest = $prefix + $digest.Substring(1, 63)
    $sidecar = Join-Path $scratch 'digest-control.sha256'
    [IO.File]::WriteAllText($sidecar, "$wrongDigest`n", [Text.Encoding]::ASCII)
    $controlWorkspace = (New-Item -Path (Join-Path $scratch 'digest-control') -ItemType Directory).FullName
    $controlEvidence = (New-Item -Path (Join-Path $evidence 'digest-control') -ItemType Directory).FullName
    $controlArguments = '"{0}" "{1}" "{2}" --digest-control "{3}"' -f $payload, $controlWorkspace, $controlEvidence, $sidecar
    $digestProcess = Start-Process -FilePath $client -ArgumentList $controlArguments -PassThru `
        -WorkingDirectory $controlWorkspace `
        -RedirectStandardOutput (Join-Path $evidence 'digest-control.stdout.log') `
        -RedirectStandardError (Join-Path $evidence 'digest-control.stderr.log')
    $digestExit = $null
    if ($digestProcess.WaitForExit(30000))
    {
        $digestProcess.Refresh()
        $digestExit = $digestProcess.ExitCode
    }
    $workspaceEmpty = @(Get-ChildItem -LiteralPath $controlWorkspace -Force).Count -eq 0
    Write-Evidence (Join-Path $evidence 'digest-control.json') ([ordered]@{
            pid = $digestProcess.Id
            exitCode = $digestExit
            workspaceEmpty = $workspaceEmpty
            workspace = $controlWorkspace
        })
    if ($null -eq $digestExit -or $digestExit -eq 0 -or -not $workspaceEmpty -or
        (@(Get-ChildItem -LiteralPath $controlEvidence -Force -Name | Sort-Object) -join ',') -cne 'failure.json,package-digest.json')
    { throw 'The separate digest control did not refuse before staging and setup'
    }
    $packageDigest = Get-Content -LiteralPath (Join-Path $controlEvidence 'package-digest.json') -Raw | ConvertFrom-Json
    if ($packageDigest.path -cne (Join-Path $payload 'candidate.zip') -or $packageDigest.actual -cne $digest.Substring(0, 64) -or
        $packageDigest.expected -cne $wrongDigest -or $packageDigest.accepted -isnot [bool] -or $packageDigest.accepted)
    { throw 'The separate digest control did not record rejection of the altered sidecar for the stock candidate.zip'
    }

    $receipt.phase = 'ordinary-mcp-client'
    $workspace = (New-Item -Path (Join-Path $scratch 'client') -ItemType Directory).FullName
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
