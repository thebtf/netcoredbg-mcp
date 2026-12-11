$ErrorActionPreference = 'Stop'
. .\GuestEvidence.ps1
$birth = [datetime]::UtcNow.AddMinutes(-1)
$userSid = 'S-1-5-21-1-2-3-1000'
$peer = 'C:\probe\installed\NetCoreDbg.Mcp.Stateless.exe'
$stock = 'C:\probe\stock\netcoredbg.exe'
$fixture = 'C:\probe\fixture\ProviderAttachFixture.exe'
$wer = 'C:\Windows\System32\WerFault.exe'
$launch = [ordered]@{
    tool = 'start_debug'; code = 'DEBUG_SESSION_NOT_FOUND'; state = 'idle'; invokeAttempted = $false
    peerExited = $true; peerExitCode = 0; stdoutEof = $true; stdinClosed = $true; cleanupErrors = @()
    client = @{ pid = 50 }; peer = @{ pid = 90; imagePath = $peer; startTicks = $birth.Ticks }
    stock = $stock; fixture = $fixture; startedUtc = $birth.AddSeconds(1); endedUtc = $birth.AddSeconds(7)
}
$starts = @(
    @{ recordId = 100; createdUtc = $birth; pid = 90; parentPid = 50; image = $peer; creatorSid = $userSid },
    @{ recordId = 102; createdUtc = $birth.AddSeconds(2); pid = 92; parentPid = 90; image = $stock; parentImage = $peer; creatorSid = $userSid },
    @{ recordId = 104; createdUtc = $birth.AddSeconds(3); pid = 94; parentPid = 92; image = $fixture; parentImage = $stock; creatorSid = $userSid },
    @{ recordId = 106; createdUtc = $birth.AddSeconds(4); pid = 96; parentPid = 92; image = $stock; parentImage = $stock; creatorSid = 'S-1-5-18'; targetSid = $userSid },
    @{ recordId = 107; createdUtc = $birth.AddSeconds(4); pid = 97; parentPid = 92; image = $wer; parentImage = $stock; creatorSid = 'S-1-5-18'; targetSid = $userSid }
)
$exits = @($starts | ForEach-Object {
    @{ recordId = 20 + $_.recordId; createdUtc = $birth.AddSeconds(6); pid = $_.pid; image = $_.image; status = '0x0' }
})
$complete = Get-OrdinaryRetirement $launch $starts $exits $userSid
$missingWerExit = Get-OrdinaryRetirement $launch $starts @($exits | Where-Object pid -ne 97) $userSid
$foreignExit = @($exits | Where-Object pid -ne 94) + @(@{ recordId = 124; createdUtc = $birth.AddSeconds(6); pid = 94; image = $peer; status = '0x0' })
$reused = $starts + @(@{ recordId = 130; createdUtc = $birth.AddSeconds(8); pid = 94; parentPid = 52; image = $fixture; creatorSid = $userSid })
$reusedResult = Get-OrdinaryRetirement $launch $reused $exits $userSid
$wrongImage = Get-OrdinaryRetirement $launch $starts $foreignExit $userSid
$launch.invokeAttempted = $true
$afterInvoke = Get-OrdinaryRetirement $launch $starts $exits $userSid
$owned = Get-LaunchOwnership $launch $launch.peer 50 $starts $userSid $launch.endedUtc
$reports = @{}
$report = '8839eddf-fd85-4559-9909-f1ece0220d53'
function New-Event($Provider, $When, $Fields)
{
    $record = [pscustomobject]@{ ProviderName = $Provider; TimeCreated = $When; RecordId = 500; Id = 1000; DataXml = "<Event><EventData>$Fields</EventData></Event>" }
    $record | Add-Member ScriptMethod ToXml { $this.DataXml }
    return $record
}
$stockFileTime = '0x{0:x}' -f $birth.AddSeconds(2).ToFileTimeUtc()
$fields = "<Data Name='ProcessId'>0x5c</Data><Data Name='AppPath'>$stock</Data><Data Name='ProcessCreationTime'>$stockFileTime</Data><Data Name='ModuleName'>dbgshim.dll</Data><Data Name='ExceptionCode'>c0000005</Data><Data Name='IntegratorReportId'>$report</Data>"
$fault = Convert-OwnedApplicationEvent (New-Event 'Application Error' $birth.AddSeconds(5) $fields) $owned $reports $launch.startedUtc $launch.endedUtc
$late = Convert-OwnedApplicationEvent (New-Event 'Application Error' $birth.AddSeconds(8) $fields) $owned $reports $launch.startedUtc $launch.endedUtc
$wrongBirth = $fields.Replace($stockFileTime, ('0x{0:x}' -f $birth.AddMinutes(-1).ToFileTimeUtc()))
$reusedFault = Convert-OwnedApplicationEvent (New-Event 'Application Error' $birth.AddSeconds(5) $wrongBirth) $owned $reports $launch.startedUtc $launch.endedUtc
$unboundWer = Convert-OwnedApplicationEvent (New-Event 'Windows Error Reporting' $birth.AddSeconds(6) "<Data Name='ReportId'>$([guid]::NewGuid())</Data>") $owned $reports $launch.startedUtc $launch.endedUtc
$boundWer = Convert-OwnedApplicationEvent (New-Event 'Windows Error Reporting' $birth.AddSeconds(6) "<Data Name='ReportId'>$report</Data>") $owned $reports $launch.startedUtc $launch.endedUtc
$runtime = Convert-OwnedApplicationEvent (New-Event '.NET Runtime' $birth.AddSeconds(5) '<Data>Application: netcoredbg.exe</Data>') $owned $reports $launch.startedUtc $launch.endedUtc
[ordered]@{
    retired = $complete; missingWerExit = $missingWerExit.status; wrongImage = $wrongImage.status
    reused = $reusedResult.status; afterInvoke = $afterInvoke.status
    fault = $fault; boundWer = $boundWer
    late = ($null -eq $late); reusedFault = ($null -eq $reusedFault)
    unboundWer = ($null -eq $unboundWer); runtime = ($null -eq $runtime)
} | ConvertTo-Json -Depth 7 -Compress
