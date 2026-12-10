param([Parameter(Mandatory)][ValidatePattern('^ncd051[a-f0-9]{10}$')][string]$Account)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\GuestEvidence.ps1"

function Get-ProcessStartAudit($FirstRecord)
{
    $records = @(Get-WinEvent -LogName Security -FilterXPath "*[System[(EventID=4688) and (EventRecordID > $FirstRecord)]]" -MaxEvents 10000)
    if ($records.Count -eq 10000)
    { throw 'Process creation audit exceeded the evidence bound'
    }
    foreach ($record in $records)
    {
        $fields = @{}
        foreach ($data in ([xml]$record.ToXml()).Event.EventData.Data)
        { $fields[$data.Name] = $data.InnerText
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
    $inventory = Get-InterpreterInventory -IncludeSystemDrive
    Write-Evidence (Join-Path $evidence 'interpreter-machine.json') $inventory
    if ($inventory.volumeMatches.Count -or $inventory.pathMatches.Count -or $inventory.registryMatches.Count)
    {
        throw 'An interpreter file or registration was found in the machine inventory'
    }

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
    $firstRecord = (Get-WinEvent -LogName Security -MaxEvents 1).RecordId
    $result.auditStartRecordId = $firstRecord

    $result.phase = 'interactive-task'
    $powershell = Join-Path $PSHOME 'powershell.exe'
    $arguments = "-NoProfile -NonInteractive -File `"$PSScriptRoot\Invoke-GuestProbe.ps1`" $Account"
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
    Start-ScheduledTask -InputObject $task
    try
    {
        $deadline = (Get-Date).AddMinutes(6)
        do
        {
            Start-Sleep -Seconds 1
            $finished = (Test-Path -LiteralPath $userResult) -and
            (Get-ScheduledTask -TaskName $task.TaskName).State -ne 'Running'
        } until ($finished -or (Get-Date) -ge $deadline)
    } finally
    {
        $starts = @(Get-ProcessStartAudit $firstRecord)
        Write-Evidence (Join-Path $evidence 'process-starts.json') $starts
    }
    if (-not $finished)
    { throw 'The standard-user task did not leave a terminal receipt'
    }
    $taskResult = (Get-ScheduledTaskInfo -TaskName $task.TaskName).LastTaskResult
    $result.lastTaskResult = $taskResult
    $consumer = Get-Content -LiteralPath $userResult -Raw | ConvertFrom-Json
    if ($taskResult -ne 0 -or $consumer.status -ne 'completed' -or $consumer.sessionId -ne $console)
    {
        throw 'The standard-user task did not complete on the admitted console session'
    }
    if ($starts | Where-Object { [IO.Path]::GetFileName($_.image) -match $InterpreterName })
    {
        throw 'Process creation auditing observed an interpreter launch'
    }
    $probe = Get-Content -LiteralPath (Join-Path $evidence 'client\terminal.json') -Raw | ConvertFrom-Json
    foreach ($process in $probe.client, $probe.peer, $probe.fixture)
    {
        if ($process.sessionId -ne $console -or -not ($starts | Where-Object {
                    $_.pid -eq $process.pid -and $_.image -eq $process.imagePath -and $_.creatorSid -eq $user.Sid.Value
                }))
        { throw 'Missing independent process start or same-session evidence for the client, peer or receiver'
        }
    }
    if (-not ($starts | Where-Object { $_.pid -eq $consumer.launcherPid -and $_.parentPid -eq $consumer.wrapperPid -and $_.image -eq $powershell }) -or
        $consumer.clientPid -ne $probe.client.pid -or -not ($starts | Where-Object {
                $_.pid -eq $consumer.clientPid -and $_.parentPid -eq $consumer.wrapperPid
            }))
    { throw 'Missing process parent evidence for the interpreter control or consumer'
    }
    $result.status = 'completed'
} catch
{
    $result.error = $_.Exception.Message
} finally
{
    Write-Evidence (Join-Path $evidence 'guest-completion.json') $result
    & (Join-Path $env:SystemRoot 'System32\shutdown.exe') /s /t 0
}
if ($result.status -ne 'completed')
{ exit 1
}
