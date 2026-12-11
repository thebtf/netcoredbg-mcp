param(
    [Parameter(Mandatory)][UInt32]$TargetPid,
    [Parameter(Mandatory)][Int64]$ExpectedStartTicks,
    [Parameter(Mandatory)][Int64]$WindowHandle,
    [switch]$SelectorFault,
    [switch]$ReadMatches,
    [switch]$EmptySelection,
    [switch]$ReadOnlyRange,
    [switch]$ToggleNames
)

$ErrorActionPreference = 'Stop'
$traceReadMatches = $ReadMatches -and -not $SelectorFault
function Write-ReadMatchesPhase([string]$Status, [string]$Phase)
{
    [Console]::Error.WriteLine("ReadMatches phase $Status $Phase $($readMatchesClock.ElapsedMilliseconds)ms")
    [Console]::Error.Flush()
}
if ($traceReadMatches)
{
    $readMatchesClock = [Diagnostics.Stopwatch]::StartNew()
    Write-ReadMatchesPhase entered startup
}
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
if ($traceReadMatches)
{
    Write-ReadMatchesPhase completed startup
    Write-ReadMatchesPhase entered window-bind
}
$window = [Windows.Automation.AutomationElement]::FromHandle([IntPtr]$WindowHandle)
if ($window.Current.ProcessId -ne $TargetPid -or $window.Current.Name -cne 'Discovery Main')
{
    throw 'The supplied handle is not the bound fixture main window.'
}
if ($traceReadMatches)
{
    Write-ReadMatchesPhase completed window-bind
}

function Get-NamedReceiver([string]$Id, [string]$Name, [Windows.Automation.AutomationPattern]$Pattern)
{
    $byId = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, $Id)
    $byName = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::NameProperty, $Name)
    $rootId = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, 'PatternGroup')
    $scope = [Windows.Automation.TreeScope]::Descendants
    $roots = $window.FindAll($scope, $rootId)
    $matches = $window.FindAll($scope, [Windows.Automation.OrCondition]::new($byId, $byName))
    $ids = 0
    $names = 0
    $receiver = $null
    foreach ($match in $matches)
    {
        if ($match.Current.AutomationId -ceq $Id)
        {
            $ids++
            $receiver = $match
        }
        if ($match.Current.Name -ceq $Name)
        { $names++
        }
    }
    $scoped = if ($roots.Count -eq 1)
    { $roots[0].FindAll($scope, $byId).Count
    } else
    { 0
    }
    $observed = $null
    $patternObject = $null
    if ($ids -eq 1 -and $receiver.Current.ProcessId -eq $TargetPid)
    {
        $observed = [ordered]@{
            automationId = $receiver.Current.AutomationId
            name = $receiver.Current.Name
            type = $receiver.Current.ControlType.ProgrammaticName
            enabled = $receiver.Current.IsEnabled
            hasPattern = $receiver.TryGetCurrentPattern($Pattern, [ref]$patternObject)
        }
    }
    [ordered]@{ roots = $roots.Count; ids = $ids; names = $names; scoped = $scoped; receiver = $observed }
}

$report = [ordered]@{ pid = $TargetPid; started = "$ExpectedStartTicks"; hwnd = "$WindowHandle" }
if ($SelectorFault)
{
    $byId = [Windows.Automation.AutomationElement]::AutomationIdProperty
    $scope = [Windows.Automation.TreeScope]::Descendants
    $fault = $window.FindAll($scope, [Windows.Automation.PropertyCondition]::new($byId, 'ArmableSelectorWitness'))
    $toggle = $window.FindAll($scope, [Windows.Automation.PropertyCondition]::new($byId, 'PatternToggle'))
    if ($fault.Count -ne 1 -or $toggle.Count -ne 1 -or $fault[0].Current.ProcessId -ne $TargetPid -or
        $toggle[0].Current.ProcessId -ne $TargetPid)
    {
        throw "Expected unique owned IDs before arming; fault matches: $($fault.Count), toggle matches: $($toggle.Count)."
    }
    while ($null -ne ($command = [Console]::ReadLine()))
    {
        if ($command -cne 'read')
        {
            throw 'Unknown selector observation command.'
        }
        $process.Refresh()
        if ($process.HasExited -or $process.StartTime.ToUniversalTime().Ticks -ne $ExpectedStartTicks)
        {
            throw 'The target process retired during selector inspection.'
        }
        $report = [ordered]@{ pid = $TargetPid; started = "$ExpectedStartTicks"; hwnd = "$WindowHandle";
            readerPid = $PID
            runtimeId = $fault[0].GetRuntimeId()
        }
        try
        {
            $report['property'] = $fault[0].GetCurrentPropertyValue($byId, $true)
        } catch
        {
            $failure = $_.Exception.GetBaseException()
            $report['propertyError'] = [ordered]@{ type = $failure.GetType().FullName; hresult = $failure.HResult }
        }
        $report['unaffectedId'] = $toggle[0].GetCurrentPropertyValue($byId, $true)
        [Console]::WriteLine(($report | ConvertTo-Json -Compress -Depth 5))
    }
    return
} elseif ($ReadMatches)
{
    $id = [Windows.Automation.AutomationElement]::AutomationIdProperty
    $scope = [Windows.Automation.TreeScope]::Descendants
    $rootCondition = [Windows.Automation.PropertyCondition]::new($id, 'AmbiguousReadScope')
    Write-ReadMatchesPhase entered scope-lookup
    $roots = $window.FindAll($scope, $rootCondition)
    Write-ReadMatchesPhase completed scope-lookup
    if ($roots.Count -ne 1 -or $roots[0].Current.ProcessId -ne $TargetPid)
    {
        throw 'The read probes do not share one owned root.'
    }
    $markerCondition = [Windows.Automation.PropertyCondition]::new($id, 'AmbiguousReadMarker')
    Write-ReadMatchesPhase entered scoped-lookup
    $scopedMatches = $roots[0].FindAll($scope, $markerCondition)
    Write-ReadMatchesPhase completed scoped-lookup
    $names = @(
        foreach ($match in $scopedMatches)
        {
            if ($match.Current.ProcessId -ne $TargetPid)
            {
                throw 'Foreign read marker.'
            }
            $match.Current.Name
        }
    )
    Write-ReadMatchesPhase entered window-lookup
    $windowMatches = $window.FindAll($scope, $markerCondition)
    Write-ReadMatchesPhase completed window-lookup
    $all = @(
        foreach ($match in $windowMatches)
        {
            if ($match.Current.ProcessId -ne $TargetPid)
            {
                throw 'Foreign window-wide read marker.'
            }
            $match.Current.Name
        }
    )
    $report['rootId'] = $roots[0].Current.AutomationId
    $report['readMatches'] = $names
    $report['windowMatches'] = $all
} elseif ($ReadOnlyRange)
{
    $element = [Windows.Automation.AutomationElement]
    $scope = [Windows.Automation.TreeScope]::Descendants
    $rootId = [Windows.Automation.PropertyCondition]::new($element::AutomationIdProperty, 'PatternGroup')
    $rangeId = [Windows.Automation.PropertyCondition]::new($element::AutomationIdProperty, 'PatternReadOnlyRange')
    $roots = $window.FindAll($scope, $rootId)
    $matches = $window.FindAll($scope, $rangeId)
    $scoped = $null
    if ($roots.Count -eq 1 -and $roots[0].Current.ProcessId -eq $TargetPid)
    {
        $scoped = $roots[0].FindAll($scope, $rangeId).Count
    }
    $range = $null
    $receiver = $null
    if ($matches.Count -eq 1 -and $matches[0].Current.ProcessId -eq $TargetPid)
    {
        $current = $matches[0].Current
        $receiver = [ordered]@{
            type = $current.ControlType.ProgrammaticName
            offscreen = $current.IsOffscreen
            enabled = $current.IsEnabled
            readOnly = $null
            value = $null
        }
        if ($matches[0].TryGetCurrentPattern([Windows.Automation.RangeValuePattern]::Pattern, [ref]$range))
        {
            $receiver['readOnly'] = $range.Current.IsReadOnly
            $receiver['value'] = $range.Current.Value
        }
    }
    $report['readerPid'] = $PID
    $report['rangeLookup'] = [ordered]@{
        windowMatches = $matches.Count
        scopeRoots = $roots.Count
        scopedMatches = $scoped
        receiver = $receiver
    }
} elseif ($ToggleNames)
{
    $element = [Windows.Automation.AutomationElement]
    $scope = [Windows.Automation.TreeScope]::Descendants
    $roots = $window.FindAll($scope, [Windows.Automation.PropertyCondition]::new($element::AutomationIdProperty, 'PatternGroup'))
    if ($roots.Count -ne 1 -or $roots[0].Current.ProcessId -ne $TargetPid)
    {
        throw 'The Toggle scope is not uniquely owned.'
    }
    $name = [Windows.Automation.PropertyCondition]::new($element::NameProperty, 'Pattern option')
    $type = [Windows.Automation.PropertyCondition]::new($element::ControlTypeProperty, [Windows.Automation.ControlType]::CheckBox)
    $report['readerPid'] = $PID
    $report['toggleIds'] = @(
        foreach ($toggle in $roots[0].FindAll($scope, [Windows.Automation.AndCondition]::new($name, $type)))
        {
            $pattern = $null
            if ($toggle.Current.ProcessId -ne $TargetPid -or -not $toggle.Current.IsEnabled -or
                -not $toggle.TryGetCurrentPattern([Windows.Automation.TogglePattern]::Pattern, [ref]$pattern))
            {
                throw 'Name witness found a foreign, disabled, or unsupported toggle.'
            }
            $toggle.Current.AutomationId
        }
    )
} elseif ($EmptySelection)
{
    $property = [Windows.Automation.AutomationElement]::AutomationIdProperty
    $match = [Windows.Automation.PropertyCondition]::new($property, 'PatternEmptyList')
    $lists = $window.FindAll([Windows.Automation.TreeScope]::Descendants, $match)
    if ($lists.Count -ne 1 -or $lists[0].Current.ProcessId -ne $TargetPid)
    {
        throw 'The empty selection list is not uniquely owned.'
    }
    $report['emptyList'] = [ordered]@{ id = $lists[0].Current.AutomationId; type = $lists[0].Current.ControlType.ProgrammaticName;
        children = $lists[0].FindAll([Windows.Automation.TreeScope]::Children, [Windows.Automation.Condition]::TrueCondition).Count
    }
} else
{
    $report['button'] = Get-NamedReceiver 'PatternInvoke' 'Pattern action' ([Windows.Automation.InvokePattern]::Pattern)
}
$process.Refresh()
if ($process.HasExited -or $process.StartTime.ToUniversalTime().Ticks -ne $ExpectedStartTicks)
{
    throw 'The target process retired during provider inspection.'
}
$report | ConvertTo-Json -Compress -Depth 5
