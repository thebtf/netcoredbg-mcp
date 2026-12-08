$ErrorActionPreference = 'Stop'

if (!$IsWindows -or ![Environment]::Is64BitProcess -or $env:GITHUB_ACTIONS -cne 'true' -or
    $env:GITHUB_EVENT_NAME -cne 'workflow_dispatch' -or $env:GITHUB_REPOSITORY -cne 'thebtf/netcoredbg-mcp' -or
    $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or $env:RUNNER_ARCH -cne 'X64' -or
    $env:GITHUB_JOB -cne 'child-session-readiness' -or !$env:RUNNER_TEMP)
{
    throw 'Child session readiness requires the dedicated hosted Windows x64 job.'
}

Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;

public static class HostedChildSessionReadiness
{
    [DllImport("wtsapi32.dll", SetLastError = true)]
    public static extern bool WTSIsChildSessionsEnabled(out bool enabled);

    [DllImport("wtsapi32.dll", SetLastError = true)]
    public static extern bool WTSGetChildSessionId(out uint sessionId);
}
'@

$enabled = $false
$settingsRead = [HostedChildSessionReadiness]::WTSIsChildSessionsEnabled([ref]$enabled)
$settingsError = if (!$settingsRead)
{ [Runtime.InteropServices.Marshal]::GetLastPInvokeError()
}
$child = [uint32]::MaxValue
$childRead = [HostedChildSessionReadiness]::WTSGetChildSessionId([ref]$child)
$childError = if (!$childRead)
{ [Runtime.InteropServices.Marshal]::GetLastPInvokeError()
}
$parent = [Diagnostics.Process]::GetCurrentProcess()
try
{ $parentSession = $parent.SessionId
} finally
{ $parent.Dispose()
}

$rdpClass = '{8B918B82-7985-4C24-89DF-C33AD2BBFBCD}'
$registered = Test-Path -LiteralPath "Registry::HKEY_CLASSES_ROOT\CLSID\$rdpClass\InprocServer32"
$service = Get-Service -Name TermService -ErrorAction SilentlyContinue
$interactive = [Environment]::UserInteractive
$status = if (!$settingsRead -or !$childRead)
{ 'WTS_READ_FAILED'
} elseif (!$interactive -or $parentSession -eq 0)
{ 'NO_INTERACTIVE_PARENT'
} elseif ($child -ne [uint32]::MaxValue)
{ 'EXISTING_CHILD_PRESERVED'
} elseif (!$registered)
{ 'RDP_CLIENT_NOT_REGISTERED'
} elseif (!$enabled)
{ 'CHILD_SESSIONS_DISABLED'
} else
{ 'READY_TO_ATTEMPT_INERT_CONNECTION'
}

[ordered]@{
    sourceSha = $env:GITHUB_SHA; run = $env:GITHUB_RUN_ID; attempt = $env:GITHUB_RUN_ATTEMPT; image = $env:ImageVersion
    status = $status; parentSession = $parentSession; interactive = $interactive
    childSessionsEnabled = if ($settingsRead)
    { $enabled
    }; settingsError = $settingsError
    childSession = if ($childRead -and $child -ne [uint32]::MaxValue)
    { $child
    }; childError = $childError
    rdpClass = $rdpClass; registered = $registered; terminalServices = if ($service)
    { [string]$service.Status
    }
    connectionAttempted = $false
} | ConvertTo-Json | Tee-Object -FilePath (Join-Path $env:RUNNER_TEMP 'child-session-readiness.json')

if (!$settingsRead -or !$childRead)
{ exit 1
}
