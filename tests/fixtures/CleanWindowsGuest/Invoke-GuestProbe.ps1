param([Parameter(Mandatory)][ValidatePattern('^ncd051[a-f0-9]{10}$')][string]$Account, [switch]$StockFirst, [switch]$GuestPaired, [switch]$GuestProduct)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\GuestEvidence.ps1"

function Get-ProbeArguments
{
    param([string]$Payload, [string]$Workspace, [string]$Evidence, [bool]$Stock, [bool]$Paired, [bool]$Product)
    if (($Stock -and $Paired) -or ($Product -and -not $Paired))
    { throw 'Conflicting Windows guest observation modes' }
    $base = '"{0}" "{1}" "{2}"' -f $Payload, $Workspace, $Evidence
    if ($Product) { return "$base --guest-product" }
    if ($Paired) { return "$base --guest-ordinary" }
    if ($Stock) { return "$base --stock-first" }
    return $base
}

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
    $inventory = Get-InterpreterInventory -Account $Account -AccountSid $identity.User.Value
    Write-Evidence (Join-Path $evidence 'interpreter-user.json') $inventory
    Assert-CleanInterpreterInventory $inventory

    $receipt.phase = 'interpreter-failure-control'
    $scratch = (New-Item -Path (Join-Path $env:LOCALAPPDATA 'NCD051Probe') -ItemType Directory).FullName
    $missing = Join-Path $scratch 'python.exe'
    $controlResult = Join-Path $evidence 'interpreter-launch-control.json'
    $powershell = Join-Path $PSHOME 'powershell.exe'
    $controlArgs = "-NoProfile -NonInteractive -File `"$PSScriptRoot\Measure-MissingInterpreter.ps1`" `"$missing`" `"$controlResult`""
    $launcher = Invoke-GuestProcess $powershell $controlArgs $PWD.ProviderPath (Join-Path $evidence 'interpreter-launch') 15000
    $receipt.launcherPid = $launcher.pid
    $receipt.launcherStatus = $launcher.status
    $receipt.launcherExitCode = $launcher.exitCode
    if ($launcher.status -ne 'exited' -or $launcher.exitCode -ne 0)
    { throw 'Interpreter control launcher did not exit successfully'
    }
    $control = Get-Content -LiteralPath $controlResult -Raw | ConvertFrom-Json
    if ($control.launcherPid -ne $launcher.pid -or $control.sessionId -ne $session -or
        $control.executable -cne $missing -or $control.createdProcess -ne $false -or $control.nativeErrorCode -ne 2)
    {
        throw 'The separate interpreter launcher did not report the expected Win32 file-not-found failure'
    }

    $receipt.phase = 'input-device'
    $receipt.inputDevice = Get-InputDeviceBinding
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
    $digestProcess = Invoke-GuestProcess $client $controlArguments $controlWorkspace (Join-Path $evidence 'digest-control') 30000
    $workspaceEmpty = @(Get-ChildItem -LiteralPath $controlWorkspace -Force).Count -eq 0
    Write-Evidence (Join-Path $evidence 'digest-control.json') ([ordered]@{
            pid = $digestProcess.pid
            exitCode = $digestProcess.exitCode
            status = $digestProcess.status
            workspaceEmpty = $workspaceEmpty
            workspace = $controlWorkspace
        })
    if ($digestProcess.status -ne 'exited' -or $digestProcess.exitCode -eq 0 -or -not $workspaceEmpty -or
        (@(Get-ChildItem -LiteralPath $controlEvidence -Force -Name | Sort-Object) -join ',') -cne 'failure.json,package-digest.json')
    { throw 'The separate digest control did not refuse before staging and setup'
    }
    $packageDigest = Get-Content -LiteralPath (Join-Path $controlEvidence 'package-digest.json') -Raw | ConvertFrom-Json
    if ($packageDigest.path -cne (Join-Path $payload 'candidate.zip') -or $packageDigest.actual -cne $digest.Substring(0, 64) -or
        $packageDigest.expected -cne $wrongDigest -or $packageDigest.accepted -isnot [bool] -or $packageDigest.accepted)
    { throw 'The separate digest control did not record rejection of the altered sidecar for the stock candidate.zip'
    }

    if ($GuestPaired)
    {
        if ($StockFirst)
        { throw 'Conflicting Windows guest observation modes' 
        }
        $receipt.phase = 'guest-stock-control'
        $directWorkspace = (New-Item -Path (Join-Path $scratch 'direct-control') -ItemType Directory).FullName
        $directEvidence = (New-Item -Path (Join-Path $evidence 'direct-control') -ItemType Directory).FullName
        $directArguments = '"{0}" "{1}" "{2}" --guest-stock-control' -f $payload, $directWorkspace, $directEvidence
        $direct = Invoke-GuestProcess $client $directArguments $directWorkspace $directEvidence 300000
        $receipt.directClient = $direct
        if ($direct.status -ne 'exited' -or $direct.exitCode -ne 0)
        { throw 'The direct control did not reach receiver readiness and natural retirement. Ordinary MCP was not started.' 
        }
    }

    $receipt.phase = if ($StockFirst)
    { 'stock-first' 
    } else
    { 'ordinary-mcp-client' 
    }
    $workspace = (New-Item -Path (Join-Path $scratch 'client') -ItemType Directory).FullName
    $clientEvidence = (New-Item -Path (Join-Path $evidence 'client') -ItemType Directory).FullName
    $arguments = Get-ProbeArguments $payload $workspace $clientEvidence $StockFirst.IsPresent $GuestPaired.IsPresent $GuestProduct.IsPresent
    $process = Invoke-GuestProcess $client $arguments $workspace (Join-Path $evidence 'client') 300000
    $receipt.clientPid = $process.pid
    $receipt.clientStatus = $process.status
    $receipt.clientExitCode = $process.exitCode
    if ($process.status -ne 'exited')
    { throw 'The consumer did not produce a verified exit within its task budget'
    }
    if ($process.exitCode -ne 0)
    { throw 'The consumer returned a failure'
    }
    $receipt.status = if ($GuestPaired)
    { 'guest-pair-observed' 
    } elseif ($StockFirst)
    { 'stock-first-observed' 
    } else
    { 'completed' 
    }
} catch
{
    $receipt.error = $_.Exception.Message
} finally
{
    Write-Evidence (Join-Path $evidence 'user-completion.json') $receipt
}
if ($receipt.status -eq 'incomplete')
{ exit 1
}
