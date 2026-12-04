param(
    [Parameter(Mandatory)][UInt32]$TargetPid,
    [Parameter(Mandatory)][Int64]$ExpectedStartTicks,
    [Parameter(Mandatory)][Int64]$WindowHandle
)

$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -cne 'true' -or $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or
    $env:RUNNER_OS -cne 'Windows' -or -not $env:RUNNER_TEMP)
{
    throw 'Provider witness requires a disposable hosted Windows runner.'
}

Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$process = Get-Process -Id $TargetPid
if ($process.StartTime.ToUniversalTime().Ticks -ne $ExpectedStartTicks)
{
    throw 'The target process no longer owns this fixture lifetime.'
}
$window = [Windows.Automation.AutomationElement]::FromHandle([IntPtr]$WindowHandle)
if ($window.Current.ProcessId -ne $TargetPid -or $window.Current.Name -cne 'Discovery Main')
{
    throw 'The supplied handle is not the bound fixture main window.'
}

function Get-NamedReceiver([string]$Id, [string]$Name, [Windows.Automation.AutomationPattern]$Pattern)
{
    $byId = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, $Id)
    $byName = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::NameProperty, $Name)
    $rootId = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, 'PatternGroup')
    $scope = [Windows.Automation.TreeScope]::Descendants
    $roots = $window.FindAll($scope, $rootId)
    $byIdInWindow = $window.FindAll($scope, $byId)
    $byNameInWindow = $window.FindAll($scope, $byName)
    $receiver = if ($roots.Count -eq 1)
    {
        $found = $roots[0].FindAll($scope, $byId)
        if ($found.Count -eq 1)
        { $found[0] 
        }
    }
    $observed = $null
    $patternObject = $null
    if ($receiver -and $receiver.Current.ProcessId -eq $TargetPid)
    {
        $observed = [ordered]@{
            automationId = $receiver.Current.AutomationId
            name = $receiver.Current.Name
            type = $receiver.Current.ControlType.ProgrammaticName
            enabled = $receiver.Current.IsEnabled
            hasPattern = $receiver.TryGetCurrentPattern($Pattern, [ref]$patternObject)
        }
    }
    [ordered]@{ roots = $roots.Count; ids = $byIdInWindow.Count; names = $byNameInWindow.Count; receiver = $observed }
}

$button = Get-NamedReceiver 'PatternInvoke' 'Pattern action' ([Windows.Automation.InvokePattern]::Pattern)
$tri = Get-NamedReceiver 'PatternTriState' 'Three states' ([Windows.Automation.TogglePattern]::Pattern)
$process.Refresh()
if ($process.HasExited -or $process.StartTime.ToUniversalTime().Ticks -ne $ExpectedStartTicks)
{
    throw 'The target process retired during provider inspection.'
}
[ordered]@{ pid = $TargetPid; started = "$ExpectedStartTicks"; hwnd = "$WindowHandle"; button = $button; tri = $tri } | ConvertTo-Json -Compress -Depth 5
