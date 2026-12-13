$ErrorActionPreference = 'Stop'

$boundaries = foreach ($script in @('Invoke-HostedDisplayTopology.ps1', 'Invoke-HostedSetupApiStaging.ps1'))
{
    $tokens = $null
    $errors = $null
    $path = Join-Path $PSScriptRoot $script
    $ast = [Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors)
    if ($errors)
    { throw ($errors -join [Environment]::NewLine)
    }
    if ($script -ceq 'Invoke-HostedDisplayTopology.ps1')
    { $controllerAst = $ast }
    else
    { $stagingAst = $ast }
    $entry = $ast.EndBlock.Statements | Where-Object { $_ -is [Management.Automation.Language.IfStatementAst] } | Select-Object -First 1
    [scriptblock]::Create($entry.Clauses[0].Item1.Extent.Text)
}
$hosted = [ordered]@{
    GITHUB_ACTIONS = 'true'; GITHUB_EVENT_NAME = 'workflow_dispatch'; GITHUB_REPOSITORY = 'thebtf/netcoredbg-mcp'
    NCD031_RUNNER_ENVIRONMENT = 'github-hosted'; GITHUB_JOB = 'parity'; PARITY_CARD = 'NCD-031'
    PARITY_MODE = 'owned-reads'; PARITY_JOB_ID = ''; PARITY_POINTER_CASE = 'physical-click'; PARITY_READ_PROFILE = 'primary'
    NCD031_DISPLAY_MODE = 'guest-publisher'; GITHUB_RUN_ATTEMPT = '1'; RUNNER_OS = 'Windows'
    RUNNER_ARCH = 'X64'; ImageOS = 'win25'; ImageVersion = ''; RUNNER_TEMP = 'C:\NoStageInThisCheck'
    RASTER_JOB_ID = ''; RASTER_ROOT = ''; RUNNER_ENVIRONMENT = ''; GITHUB_RUN_ID = ''; GITHUB_SHA = ''
    PARITY_DISPATCH_MODE = ''; PARITY_INSTALL_PLATFORM = ''; PARITY_SCRATCH = ''; PARITY_RUN_TITLE = ''
    CANDIDATE_SCOPE = ''; CANDIDATE_MODE = ''; CANDIDATE_RUN = ''
}
$prior = @{}
$Mode = 'guest-publisher'
try
{
    foreach ($name in $hosted.Keys)
    {
        $prior[$name] = [Environment]::GetEnvironmentVariable($name)
        [Environment]::SetEnvironmentVariable($name, $hosted[$name])
    }
    foreach ($boundary in $boundaries)
    {
        if (& $boundary)
        { throw 'The admitted job was rejected by its controller or staging child.'
        }
    }
    $bad = @{ GITHUB_JOB = 'display-topology'; PARITY_POINTER_CASE = 'scroll'; GITHUB_RUN_ATTEMPT = '2'; NCD031_RUNNER_ENVIRONMENT = 'self-hosted' }
    foreach ($name in $bad.Keys)
    {
        [Environment]::SetEnvironmentVariable($name, $bad[$name])
        foreach ($boundary in $boundaries)
        {
            if (!(& $boundary))
            { throw "The controller or the staging child admitted the wrong $name."
            }
        }
        [Environment]::SetEnvironmentVariable($name, $hosted[$name])
    }

    $env:PARITY_MODE = 'qualification'
    $env:PARITY_JOB_ID = '147731915198'
    foreach ($boundary in $boundaries)
    {
        if (& $boundary)
        { throw 'The admitted qualification job was rejected by its controller or staging child.'
        }
    }
    foreach ($jobId in @('', '0', 'not-a-job-id'))
    {
        $env:PARITY_JOB_ID = $jobId
        foreach ($boundary in $boundaries)
        {
            if (!(& $boundary))
            { throw 'The controller or staging child admitted qualification without an exact numeric job ID.'
            }
        }
    }
    $raster = @{
        GITHUB_JOB = 'raster-qualification'; PARITY_CARD = 'NCD-036'; PARITY_MODE = 'qualification'
        RASTER_JOB_ID = '147731915199'; RASTER_ROOT = 'C:\NoStageInThisCheck\raster'
        PARITY_JOB_ID = '147731915198'; PARITY_POINTER_CASE = ''; PARITY_READ_PROFILE = ''
    }
    foreach ($name in $raster.Keys)
    { [Environment]::SetEnvironmentVariable($name, $raster[$name])
    }
    foreach ($boundary in $boundaries)
    {
        if (& $boundary)
        { throw 'A valid raster job was rejected by its controller or staging child.'
        }
    }
    $badRaster = @{ GITHUB_JOB = 'parity'; PARITY_CARD = 'NCD-031'; PARITY_MODE = 'owned-reads';
        RASTER_JOB_ID = '0'; RASTER_ROOT = ''; GITHUB_RUN_ATTEMPT = '2'; NCD031_RUNNER_ENVIRONMENT = 'self-hosted'
    }
    foreach ($name in $badRaster.Keys)
    {
        [Environment]::SetEnvironmentVariable($name, $badRaster[$name])
        foreach ($boundary in $boundaries)
        {
            if (!(& $boundary))
            { throw "The controller or staging child admitted the wrong raster $name."
            }
        }
        $original = if ($raster.ContainsKey($name))
        { $raster[$name]
        } else
        { $hosted[$name]
        }
        [Environment]::SetEnvironmentVariable($name, $original)
    }

    $LeaseId = '7a3cdfe21e5b4c6699ae734297d065aa'
    $integrated = @{
        GITHUB_JOB = 'parity'; PARITY_CARD = 'NCD-006'; PARITY_MODE = 'qualification'
        PARITY_DISPATCH_MODE = 'qualification'; PARITY_INSTALL_PLATFORM = 'windows-x64'; PARITY_READ_PROFILE = 'both'
        PARITY_RUN_TITLE = 'Native replacement / NCD-006'
        RUNNER_ENVIRONMENT = 'github-hosted'; GITHUB_RUN_ID = '48250650099'; PARITY_JOB_ID = '148119920134'
        GITHUB_SHA = 'f6bf64a035cc2657b6b1b4cb3586c5c762e1232f'
        ImageOS = 'win25-vs2026'; ImageVersion = '20261207.335.1'
        PARITY_SCRATCH = 'C:\NoStageInThisCheck\native-replacement-48250650099-1'
        NCD031_RUNNER_ENVIRONMENT = ''; NCD031_DISPLAY_MODE = ''
        RASTER_JOB_ID = ''; RASTER_ROOT = ''; PARITY_POINTER_CASE = ''
    }
    foreach ($name in $integrated.Keys)
    { [Environment]::SetEnvironmentVariable($name, $integrated[$name]) }
    $imageVersions = [ordered]@{ 'win25-vs2026' = $integrated.ImageVersion; win25 = '20261203.1' }
    foreach ($image in $imageVersions.Keys)
    {
        $env:ImageOS = $image
        $env:ImageVersion = $imageVersions[$image]
        foreach ($boundary in $boundaries)
        {
            if (& $boundary)
            { throw "The controller or staging child rejected the admitted integrated image $image." }
        }
    }
    $env:ImageOS = $integrated.ImageOS
    $env:ImageVersion = $integrated.ImageVersion
    $badIntegrated = @{
        GITHUB_ACTIONS = 'false'; GITHUB_EVENT_NAME = 'push'; GITHUB_REPOSITORY = 'foreign/netcoredbg-mcp'
        GITHUB_JOB = 'raster-qualification'; PARITY_CARD = 'NCD-036'; PARITY_MODE = 'owned-reads'
        PARITY_DISPATCH_MODE = 'preflight'; PARITY_INSTALL_PLATFORM = 'linux-x64'; PARITY_READ_PROFILE = 'primary'
        RUNNER_ENVIRONMENT = 'self-hosted'; RUNNER_OS = 'Linux'; RUNNER_ARCH = 'ARM64'; ImageOS = 'win22'; ImageVersion = ''
        GITHUB_RUN_ATTEMPT = '2'; GITHUB_RUN_ID = '0'; GITHUB_SHA = 'not-a-sha'; RUNNER_TEMP = 'C:\AnotherRunner'
        PARITY_SCRATCH = 'C:\NoStageInThisCheck\native-replacement-48250650098-1'
    }
    foreach ($name in $badIntegrated.Keys)
    {
        [Environment]::SetEnvironmentVariable($name, $badIntegrated[$name])
        foreach ($boundary in $boundaries)
        {
            if (!(& $boundary))
            { throw "The controller or staging child admitted the wrong integrated $name." }
        }
        $original = if ($integrated.ContainsKey($name)) { $integrated[$name] } else { $hosted[$name] }
        [Environment]::SetEnvironmentVariable($name, $original)
    }
    $observer = @{
        PARITY_DISPATCH_MODE = 'diagnostic'; PARITY_RUN_TITLE = 'Candidate diagnostic / candidate-ui / windows-x64'
        CANDIDATE_SCOPE = 'candidate-ui'; CANDIDATE_MODE = 'diagnostic'; CANDIDATE_RUN = '123/1'
    }
    foreach ($name in $observer.Keys)
    { [Environment]::SetEnvironmentVariable($name, $observer[$name]) }
    foreach ($boundary in $boundaries)
    {
        if (& $boundary) { throw 'The registered candidate UI job was rejected.' }
        foreach ($name in $observer.Keys)
        {
            [Environment]::SetEnvironmentVariable($name, '')
            if (!(& $boundary)) { throw "The candidate UI job was admitted without $name." }
            [Environment]::SetEnvironmentVariable($name, $observer[$name])
        }
    }
    foreach ($name in $observer.Keys)
    { [Environment]::SetEnvironmentVariable($name, $integrated[$name]) }
    $downstream = @{
        PARITY_MODE = 'ui-downstream'; PARITY_DISPATCH_MODE = 'diagnostic'
        PARITY_RUN_TITLE = 'Native diagnostic / NCD-006 / ui-downstream'
    }
    foreach ($name in $downstream.Keys)
    { [Environment]::SetEnvironmentVariable($name, $downstream[$name]) }
    foreach ($boundary in $boundaries)
    {
        if (& $boundary)
        { throw 'The registered downstream job was rejected by its controller or staging child.' }
    }
    foreach ($name in $downstream.Keys)
    {
        [Environment]::SetEnvironmentVariable($name, $integrated[$name])
        foreach ($boundary in $boundaries)
        {
            if (!(& $boundary))
            { throw "The downstream display path admitted a mixed $name." }
        }
        [Environment]::SetEnvironmentVariable($name, $downstream[$name])
    }
    foreach ($image in @('win22', 'Win25', 'win25-vs2026-preview', 'win25,win25-vs2026'))
    {
        $env:ImageOS = $image
        foreach ($boundary in $boundaries)
        {
            if (!(& $boundary))
            { throw "The downstream display path admitted the wrong image $image." }
        }
    }
    $env:ImageOS = $integrated.ImageOS
    $env:GITHUB_RUN_ATTEMPT = '2'
    foreach ($boundary in $boundaries)
    {
        if (!(& $boundary))
        { throw 'The downstream display path admitted a rerun.' }
    }
    $env:GITHUB_RUN_ATTEMPT = '1'
    foreach ($jobId in @('', '0', '-1', '01', 'not-a-job-id', "148119920134`n"))
    {
        $env:PARITY_JOB_ID = $jobId
        foreach ($boundary in $boundaries)
        {
            if (!(& $boundary))
            { throw 'The integrated route admitted a noncanonical job ID.' }
        }
    }
} finally
{
    foreach ($name in $prior.Keys)
    { [Environment]::SetEnvironmentVariable($name, $prior[$name])
    }
}
Write-Output 'Controller and staging child admit exact pointer, raster and integrated jobs and reject mismatched hosted inputs.'

$reader = $controllerAst.EndBlock.Statements | Where-Object Name -eq 'Read-LiveDisplayRelease'
. ([scriptblock]::Create($reader.Extent.Text))
$identity = @{ leaseId = $LeaseId; controllerPid = '412'; runId = '48250650099'; attempt = '1'; jobId = '148119920134'; sha = $integrated.GITHUB_SHA }
foreach ($state in @('completed', 'aborted'))
{
    $json = @{ identity = $identity; state = $state } | ConvertTo-Json -Compress
    if ((Read-LiveDisplayRelease $json $identity) -cne $state)
    { throw "The controller did not accept a same-run $state signal." }
}
$invalid = @(
    '{}', 'not JSON',
    (@{ identity = $identity; state = @('completed') } | ConvertTo-Json -Compress),
    (@{ identity = $identity; state = 'running' } | ConvertTo-Json -Compress),
    (@{ identity = $identity; state = 'completed'; path = 'C:\unowned' } | ConvertTo-Json -Compress)
)
foreach ($key in $identity.Keys)
{
    $foreign = $identity.Clone()
    $foreign[$key] = 'wrong'
    $invalid += (@{ identity = $foreign; state = 'completed' } | ConvertTo-Json -Compress)
}
foreach ($json in $invalid)
{
    $rejected = $false
    try { $null = Read-LiveDisplayRelease $json $identity }
    catch { $rejected = $true }
    if (!$rejected)
    { throw 'The controller accepted a malformed or foreign release signal.' }
}
Write-Output 'Controller release reader accepts same-run completion and abort and rejects foreign or malformed signals.'

$guard = $stagingAst.EndBlock.Statements | Where-Object {
    $_ -is [Management.Automation.Language.IfStatementAst] -and
    $_.Clauses[0].Item1.Extent.Text -ceq '$env:PARITY_CARD -ceq ''NCD-006'''
}
$validateSource = [scriptblock]::Create('& ' + $guard.Clauses[0].Item2.Extent.Text)
$root = Join-Path ([IO.Path]::GetTempPath()) ([Guid]::NewGuid().ToString('N'))
$originalRunnerTemp, $originalParityScratch = $env:RUNNER_TEMP, $env:PARITY_SCRATCH
try
{
    $env:RUNNER_TEMP = $root
    $env:PARITY_SCRATCH = Join-Path $root 'native-replacement-48480170016-1'
    $display = Join-Path $env:PARITY_SCRATCH 'hosted-display'
    $driver = Join-Path $display 'setup\driver'
    $null = [IO.Directory]::CreateDirectory($driver)
    [IO.File]::WriteAllText((Join-Path $display 'controller.lock'), '')
    $expectedSha256 = '2CB2BBF71A3174BC37E5E12BE245EB8B767B6B3AAC0AB2B36DA55CCC61F943B9'
    $infPath = $source = Join-Path $driver 'MttVDD.inf'
    [IO.File]::WriteAllText($source, '')
    & $validateSource

    $external = [IO.Directory]::CreateDirectory((Join-Path $root 'outside'))
    [IO.File]::WriteAllText((Join-Path $external.FullName 'MttVDD.inf'), '')
    $link = Join-Path $driver 'linked'
    $null = New-Item -ItemType Junction -Path $link -Target $external.FullName
    $infPath = $source = Join-Path $link 'MttVDD.inf'
    $linkRefused = $false
    try
    { & $validateSource }
    catch
    {
        if ($_.Exception.Message -cne 'The integrated display staging source traverses a reparse point.')
        { throw }
        $linkRefused = $true
    }
    if (!$linkRefused)
    { throw 'The staging guard accepted a junction in the driver ancestry.' }
} finally
{
    $env:RUNNER_TEMP, $env:PARITY_SCRATCH = $originalRunnerTemp, $originalParityScratch
    if ([IO.Directory]::Exists($root))
    { Remove-Item -LiteralPath $root -Recurse -Force }
}
Write-Output 'Staging source accepts the owned directory ancestry and rejects a real junction before SetupAPI.'
