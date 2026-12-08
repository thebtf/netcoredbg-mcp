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
    PARITY_MODE = 'owned-reads'; PARITY_POINTER_CASE = 'physical-click'; PARITY_READ_PROFILE = 'primary'
    NCD031_DISPLAY_MODE = 'guest-publisher'; GITHUB_RUN_ATTEMPT = '1'; RUNNER_OS = 'Windows'
    RUNNER_ARCH = 'X64'; ImageOS = 'win25'; RUNNER_TEMP = 'C:\NoStageInThisCheck'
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
} finally
{
    foreach ($name in $prior.Keys)
    { [Environment]::SetEnvironmentVariable($name, $prior[$name])
    }
}
Write-Output 'Controller and staging child agree on one admitted and four refused hosted inputs.'
