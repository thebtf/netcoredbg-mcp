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
    $entry = $ast.EndBlock.Statements | Where-Object { $_ -is [Management.Automation.Language.IfStatementAst] } | Select-Object -First 1
    [scriptblock]::Create($entry.Clauses[0].Item1.Extent.Text)
}
$hosted = [ordered]@{
    GITHUB_ACTIONS = 'true'; GITHUB_EVENT_NAME = 'workflow_dispatch'; GITHUB_REPOSITORY = 'thebtf/netcoredbg-mcp'
    NCD031_RUNNER_ENVIRONMENT = 'github-hosted'; GITHUB_JOB = 'parity'; PARITY_CARD = 'NCD-031'
    PARITY_MODE = 'owned-reads'; PARITY_JOB_ID = ''; PARITY_POINTER_CASE = 'physical-click'; PARITY_READ_PROFILE = 'primary'
    NCD031_DISPLAY_MODE = 'guest-publisher'; GITHUB_RUN_ATTEMPT = '1'; RUNNER_OS = 'Windows'
    RUNNER_ARCH = 'X64'; ImageOS = 'win25'; RUNNER_TEMP = 'C:\NoStageInThisCheck'
    RASTER_JOB_ID = ''; RASTER_ROOT = ''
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
        { throw 'The admitted qualification job was rejected by its controller or staging child.' }
    }
    foreach ($jobId in @('', '0', 'not-a-job-id'))
    {
        $env:PARITY_JOB_ID = $jobId
        foreach ($boundary in $boundaries)
        {
            if (!(& $boundary))
            { throw 'The controller or staging child admitted qualification without an exact numeric job ID.' }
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
        RASTER_JOB_ID = '0'; RASTER_ROOT = ''; GITHUB_RUN_ATTEMPT = '2'; NCD031_RUNNER_ENVIRONMENT = 'self-hosted' }
    foreach ($name in $badRaster.Keys)
    {
        [Environment]::SetEnvironmentVariable($name, $badRaster[$name])
        foreach ($boundary in $boundaries)
        {
            if (!(& $boundary))
            { throw "The controller or staging child admitted the wrong raster $name."
            }
        }
        $original = if ($raster.ContainsKey($name)) { $raster[$name] } else { $hosted[$name] }
        [Environment]::SetEnvironmentVariable($name, $original)
    }
} finally
{
    foreach ($name in $prior.Keys)
    { [Environment]::SetEnvironmentVariable($name, $prior[$name])
    }
}
Write-Output 'Controller and staging child admit the exact pointer and raster jobs and reject mismatched hosted inputs.'
