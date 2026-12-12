param([Parameter(Mandatory)][ValidatePattern('^ncd051[a-f0-9]{10}$')][string]$Account)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\GuestEvidence.ps1"

function Get-ProcessAudit($FirstRecord, $LastRecord, [ValidateSet(4688, 4689)][int]$EventId = 4688)
{
    $filter = "*[System[Provider[@Name='Microsoft-Windows-Security-Auditing'] and (EventID=$EventId) and (EventRecordID > $FirstRecord) and (EventRecordID <= $LastRecord)]]"
    $records = @(Get-BoundedWindowsEvent -LogName Security -FilterXPath $filter -MaxEvents 10000)
    if ($records.Count -eq 10000)
    { throw 'Process creation audit exceeded the evidence bound'
    }
    foreach ($record in $records)
    {
        $fields = @{}
        foreach ($data in ([xml]$record.ToXml()).Event.EventData.Data)
        { $fields[$data.Name] = $data.InnerText
        }
        if ($EventId -eq 4689)
        {
            [ordered]@{
                recordId = $record.RecordId
                createdUtc = $record.TimeCreated.ToUniversalTime().ToString('o')
                pid = [Convert]::ToInt64($fields.ProcessId, 16)
                image = $fields.ProcessName
                status = $fields.Status
            }
            continue
        }
        [ordered]@{
            recordId = $record.RecordId
            createdUtc = $record.TimeCreated.ToUniversalTime().ToString('o')
            pid = [Convert]::ToInt64($fields.NewProcessId, 16)
            parentPid = [Convert]::ToInt64($fields.ProcessId, 16)
            image = $fields.NewProcessName
            parentImage = $fields.ParentProcessName
            creatorSid = $fields.SubjectUserSid
            targetSid = $fields.TargetUserSid
            integritySid = $fields.MandatoryLabel
        }
    }
}

if (-not [Security.Principal.WindowsIdentity]::GetCurrent().IsSystem)
{
    throw 'The observer must run as LocalSystem'
}
$evidence = Get-EvidenceRoot
$started = Join-Path $evidence 'observer-start.json'
if (Test-Path -LiteralPath $started)
{ exit 1
}
Write-Evidence $started @{ observerPid = $PID; utc = (Get-Date).ToUniversalTime().ToString('o') }

$result = [ordered]@{ status = 'incomplete'; phase = 'desktop'; account = $Account }
try
{
    Import-DesktopObservation
    $deadline = (Get-Date).AddSeconds(90)
    $shell = $null
    do
    {
        $user = Get-LocalUser | Where-Object Name -eq $Account
        $console = [GuestDesktop]::WTSGetActiveConsoleSessionId()
        if ($user -and $console -gt 0 -and $console -ne [uint32]::MaxValue)
        {
            $shell = Get-CimInstance Win32_Process -Filter "Name='explorer.exe' AND SessionId=$console" |
                Where-Object { (Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid).Sid -eq $user.Sid.Value } |
                Select-Object -First 1
        }
        if (-not $shell)
        { Start-Sleep -Seconds 2
        }
    } until ($shell -or (Get-Date) -ge $deadline)
    if (-not $shell)
    { throw 'No Explorer shell owned by the disposable user on the active console'
    }
    $result.consoleSessionId = $console
    $result.explorerPid = $shell.ProcessId
    $result.userSid = $user.Sid.Value
    if (Get-LocalGroupMember -SID 'S-1-5-32-544' | Where-Object SID -eq $user.Sid)
    {
        throw 'The disposable account is in the local Administrators group'
    }

    $winlogon = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
    Set-ItemProperty -LiteralPath $winlogon -Name AutoAdminLogon -Value '0'
    foreach ($name in 'DefaultPassword', 'AutoLogonCount')
    {
        if ((Get-Item -LiteralPath $winlogon).Property -contains $name)
        {
            Remove-ItemProperty -LiteralPath $winlogon -Name $name
        }
    }

    $result.phase = 'windows-edition-and-license'
    $windows = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
    $licenses = @(Get-CimInstance SoftwareLicensingProduct -Filter "ApplicationID='55c92734-d682-4d71-983e-d6ec3f16059f' AND PartialProductKey IS NOT NULL" |
            Select-Object Name, Description, LicenseStatus, GracePeriodRemaining)
    Write-Evidence (Join-Path $evidence 'windows.json') ([ordered]@{
            productName = $windows.ProductName
            editionId = $windows.EditionID
            installationType = $windows.InstallationType
            build = "$($windows.CurrentBuildNumber).$($windows.UBR)"
            is64Bit = [Environment]::Is64BitOperatingSystem
            licenses = $licenses
        })
    if ($windows.InstallationType -cne 'Server' -or $windows.EditionID -notmatch 'DatacenterEval$' -or
        -not [Environment]::Is64BitOperatingSystem -or $licenses.Count -ne 1 -or
        -not ($licenses[0].LicenseStatus -eq 1 -or
            ($licenses[0].LicenseStatus -eq 2 -and $licenses[0].GracePeriodRemaining -gt 0)))
    {
        throw 'Desktop Experience evaluation edition or stock license/grace state could not be admitted'
    }

    $result.phase = 'machine-interpreter-inventory'
    $inventory = Get-InterpreterInventory -Account $Account -AccountSid $user.Sid.Value -IncludeSystemDrive
    Write-Evidence (Join-Path $evidence 'interpreter-machine.json') $inventory
    Assert-CleanInterpreterInventory $inventory -IncludeSystemDrive

    $result.phase = 'process-audit'
    $subcategory = '{0cce922b-69ae-11d9-bed3-505054503030}'
    $auditpol = Join-Path $env:SystemRoot 'System32\auditpol.exe'
    & $auditpol /set "/subcategory:$subcategory" /success:enable | Out-Null
    if ($LASTEXITCODE -ne 0)
    { throw 'Windows refused process creation auditing'
    }
    & $auditpol /get "/subcategory:$subcategory" /r | Set-Content -LiteralPath (Join-Path $evidence 'process-audit-policy.csv')
    if ($LASTEXITCODE -ne 0)
    { throw 'Windows failed to report its process audit policy'
    }
    $termination = '{0cce922c-69ae-11d9-bed3-505054503030}'
    & $auditpol /set "/subcategory:$termination" /success:enable | Out-Null
    $exitAuditAvailable = $LASTEXITCODE -eq 0
    $firstRecord = (Get-WinEvent -LogName Security -MaxEvents 1).RecordId
    $result.auditStartRecordId = $firstRecord

    $result.phase = 'input-device'
    $inputDevice = Get-InputDeviceBinding
    $result.phase = 'interactive-task'
    $powershell = Join-Path $PSHOME 'powershell.exe'
    $arguments = "-NoProfile -NonInteractive -File `"$PSScriptRoot\Invoke-GuestProbe.ps1`" $Account"
    $stockFirst = Test-Path -LiteralPath (Join-Path $PSScriptRoot 'stock-first') -PathType Leaf
    $guestPaired = Test-Path -LiteralPath (Join-Path $PSScriptRoot 'guest-paired') -PathType Leaf
    $guestProduct = Test-Path -LiteralPath (Join-Path $PSScriptRoot 'guest-product') -PathType Leaf
    if (($guestPaired -and $stockFirst) -or ($guestProduct -and -not $guestPaired))
    {
        throw 'Conflicting Windows guest scope markers'
    }
    $completed = 'completed'
    if ($guestPaired)
    {
        $completed = 'guest-pair-observed'
        $arguments += ' -GuestPaired'
        if ($guestProduct) { $arguments += ' -GuestProduct' }
    }
    if ($stockFirst)
    {
        $completed = 'stock-first-observed'
        $arguments += ' -StockFirst'
    }
    $principal = New-ScheduledTaskPrincipal -UserId $user.Sid.Value -LogonType Interactive -RunLevel Limited
    $action = New-ScheduledTaskAction -Execute $powershell -Argument $arguments
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 6)
    $task = Register-ScheduledTask -TaskName 'NCD051InteractiveProbe' -Action $action -Principal $principal -Settings $settings
    $result.taskLogonType = [string]$task.Principal.LogonType
    $result.taskRunLevel = [string]$task.Principal.RunLevel
    if ($result.taskLogonType -ne 'Interactive' -or $result.taskRunLevel -ne 'Limited')
    {
        throw 'Task Scheduler did not register the expected interactive limited principal'
    }
    $userResult = Join-Path $evidence 'user-completion.json'
    $clientEvidence = Join-Path $evidence 'client'
    $ordinary = $null
    $retirement = $null
    Start-ScheduledTask -InputObject $task
    try
    {
        $deadline = (Get-Date).AddMinutes(6)
        do
        {
            Start-Sleep -Seconds 1
            if (-not $stockFirst -and -not $guestPaired -and -not $retirement)
            {
                $ordinary = Read-LaunchReceipt (Join-Path $clientEvidence 'ordinary-launch-refusal.json')
                if ($ordinary -and $ordinary.tool -ceq 'start_debug')
                {
                    if ($exitAuditAvailable)
                    {
                        try
                        {
                            $mark = (Get-WinEvent -LogName Security -MaxEvents 1).RecordId
                            $launchStarts = @(Get-ProcessAudit $firstRecord $mark)
                            $launchExits = @(Get-ProcessAudit $firstRecord $mark 4689)
                            $retirement = Get-OrdinaryRetirement $ordinary $launchStarts $launchExits $user.Sid.Value
                        } catch
                        {
                            $exitAuditAvailable = $false
                        }
                    }
                    if (-not $exitAuditAvailable)
                    { $retirement = [ordered]@{ status = 'unobserved'; reason = 'exit-audit-unavailable'; clientPid = $ordinary.client.pid }
                    }
                    if ($retirement.status -eq 'pending')
                    { $retirement = $null
                    }
                    if ($retirement)
                    { Write-Evidence (Join-Path $clientEvidence 'ordinary-retirement.json') $retirement
                    }
                }
            }
            $finished = (Test-Path -LiteralPath $userResult) -and
            (Get-ScheduledTask -TaskName $task.TaskName).State -ne 'Running'
        } until ($finished -or (Get-Date) -ge $deadline)
    } finally
    {
        $lastRecord = (Get-WinEvent -LogName Security -MaxEvents 1).RecordId
        $starts = @(Get-ProcessAudit $firstRecord $lastRecord)
        Write-Evidence (Join-Path $evidence 'process-starts.json') $starts
        if ($guestProduct)
        {
            if (-not $exitAuditAvailable) { throw 'The product journey requires Windows process exit auditing' }
            $exits = @(Get-ProcessAudit $firstRecord $lastRecord 4689)
            Write-Evidence (Join-Path $evidence 'process-exits.json') $exits
        }
        $endDevice = Get-InputDeviceBinding
        if ($endDevice.device -ne $inputDevice.device)
        {
            throw 'The NCD051IN DOS-device mapping changed during the audited task'
        }
        $installedClient = Join-Path (Split-Path -Parent $PSScriptRoot) 'payload\client\CleanWindowsMcpProbe.exe'
        Write-Evidence (Join-Path $evidence 'process-audit.json') ([ordered]@{
                successEventId = 4688
                firstRecordId = $firstRecord
                endRecordId = $lastRecord
                eventCount = $starts.Count
                inputDevice = $inputDevice
                clientImagePath = $installedClient
                clientImageSha256 = (Get-FileHash -LiteralPath $installedClient -Algorithm SHA256).Hash.ToLowerInvariant()
                powershellImagePath = $powershell
            })
        if ($stockFirst -or $guestPaired)
        {
            $directEvidence = if ($guestPaired)
            { Join-Path $evidence 'direct-control' 
            } else
            { $clientEvidence 
            }
            $direct = Read-LaunchReceipt (Join-Path $directEvidence 'direct-comparison.json')
            if ($direct.adapter)
            {
                $events = Get-OwnedApplicationObservation $direct $direct.adapter $direct.client.pid $starts $user.Sid.Value
                Write-Evidence (Join-Path $directEvidence 'launch-application-events.json') @{ direct = $events }
            }
        } elseif ($ordinary -and $ordinary.tool -ceq 'start_debug')
        {
            if (-not $retirement)
            {
                $retirement = [ordered]@{ status = 'unobserved'; reason = 'terminal-ownership-unconfirmed'; clientPid = $ordinary.client.pid }
                Write-Evidence (Join-Path $clientEvidence 'ordinary-retirement.json') $retirement
            }
            $direct = Read-LaunchReceipt (Join-Path $clientEvidence 'direct-comparison.json')
            $observations = [ordered]@{
                ordinary = Get-OwnedApplicationObservation $ordinary $ordinary.peer $ordinary.client.pid $starts $user.Sid.Value
                direct = @{ status = 'unobserved'; reason = 'no-direct-adapter-lifetime' }
            }
            if ($direct.adapter)
            {
                $observations.direct = Get-OwnedApplicationObservation $direct $direct.adapter $ordinary.client.pid $starts $user.Sid.Value
            }
            Write-Evidence (Join-Path $clientEvidence 'launch-application-events.json') $observations
        }
    }
    if (-not $finished)
    { throw 'The standard-user task did not leave a terminal receipt'
    }
    $taskResult = (Get-ScheduledTaskInfo -TaskName $task.TaskName).LastTaskResult
    $result.lastTaskResult = $taskResult
    $consumer = Get-Content -LiteralPath $userResult -Raw | ConvertFrom-Json
    if ($taskResult -ne 0 -or $consumer.status -ne $completed -or $consumer.sessionId -ne $console)
    {
        throw 'The standard-user task did not complete on the admitted console session'
    }
    $result.status = $completed
} catch
{
    $result.error = $_.Exception.Message
} finally
{
    Write-Evidence (Join-Path $evidence 'guest-completion.json') $result
    & (Join-Path $env:SystemRoot 'System32\shutdown.exe') /s /t 0
}
if ($result.status -eq 'incomplete')
{ exit 1
}
