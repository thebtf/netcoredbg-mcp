using ModelContextProtocol.Protocol;
using Xunit;

namespace NetCoreDbg.Mcp.Host.PromptTests;

/// <summary>
/// Fixed and parameterized prompts/get rendering for every one of the eight prompts,
/// proven against the direct Python server baseline: same description, same message
/// count, same roles, and same rendered text except for explicitly listed native corrections.
/// </summary>
[Collection(PythonBaselineCollection.Name)]
public sealed class PromptRenderingTests
{
    private readonly PythonBaselineFixture _python;

    public PromptRenderingTests(PythonBaselineFixture python) => _python = python;

    [Theory]
    [InlineData("debug")]
    [InlineData("debug-gui")]
    [InlineData("debug-exception")]
    [InlineData("debug-visual")]
    [InlineData("debug-mistakes")]
    [InlineData("dap-escape-hatch")]
    public async Task GetPrompt_ArgumentLessPrompt_MatchesDirectPythonBaseline(string name)
    {
        await using var native = await NativePromptsHost.StartAsync();

        var nativeResult = await native.Client.GetPromptAsync(name);
        var pythonResult = await _python.Server.Client.GetPromptAsync(name);

        AssertResultsEqual(pythonResult, nativeResult, name switch
        {
            "debug-exception" => 2,
            "debug-gui" or "debug-visual" or "debug-mistakes" => 0,
            _ => -1,
        }, name switch
        {
            "debug-exception" => [ExceptionOutput],
            "debug-gui" => [VariableArgument, GuiFallback,
                ("container_automation_id=\"VirtList\", property=", "container_automation_id=\"VirtList\", prop_name="),
                ("container_automation_id=\"CueDataGrid\",\n    property=\"AutomationId\"", "container_automation_id=\"CueDataGrid\",\n    prop_name=\"AutomationId\"")],
            "debug-visual" => [VariableArgument],
            "debug-mistakes" => [VariableArgument,
                ("new_scopes[0].ref", "new_scopes[\"data\"][0][\"variablesReference\"]")],
            _ => [],
        });
    }

    [Theory]
    [InlineData("NullReferenceException", "gui")]
    [InlineData("NullReferenceException", "console")]
    [InlineData("something totally unknown xyz", "console")]
    [InlineData("something totally unknown xyz", "gui")]
    [InlineData("Deadlock detected in UI thread", "gui")]
    [InlineData("high CPU usage under load", "console")]
    [InlineData("crash", "console")]
    [InlineData("InvalidOperationException", "console")]
    [InlineData("TaskCanceledException", "console")]
    public async Task GetPrompt_Investigate_MatchesDirectPythonBaseline(string symptom, string appType)
    {
        await using var native = await NativePromptsHost.StartAsync();
        var arguments = new Dictionary<string, object?> { ["symptom"] = symptom, ["app_type"] = appType };

        var nativeResult = await native.Client.GetPromptAsync("investigate", arguments);
        var pythonResult = await _python.Server.Client.GetPromptAsync("investigate", arguments);

        AssertResultsEqual(pythonResult, nativeResult, 0, symptom switch
        {
            "NullReferenceException" => [VariableArgument, InvestigationOutput,
                ("### Step 5: Verify fix\n```\nset_variable(ref=..., name=\"suspect\", value=\"new object()\")\ncontinue_execution()\n# If it works → confirms the null was the issue\n```", "### Step 5: Verify fix\nFix the assignment that produced null, or handle null before the dereference if null is valid.\nSave the source. Make sure the debug launch has `build_project` set.\nRemove the diagnostic breakpoint if you no longer need it.\n```\nrestart_debug(rebuild=True)\ncontinue_execution()  # if the debugger stops\n```\nUse the same input. Confirm the formerly failing operation completes and produces the expected result.")],
            "high CPU usage under load" => [VariableArgument,
                ("evaluate_expression(\"query.ToQueryString()\")  # N+1 query?\n```", "```\n\nFor an EF Core query, assign `var sql = query.ToQueryString();` in the app.\nBreak on the next line and read the `sql` local with `get_variables`.\nThis shows the SQL for one query. Count executed commands separately when investigating N+1 queries.")],
            "crash" => [VariableArgument,
                ("\nThis returns exception info + call stack + variables + recent output in ONE call.\n", CorrectedOutput),
                ("### Step 1: Catch everything\n```\nconfigure_exceptions(filters=[\"all\"])\nstart_debug(program=\"...\", build_project=\"...\")\n```\n\n### Step 2: Reproduce the crash\nIf GUI app: interact with UI to trigger crash path.\nIf console: let it run — exception will be caught.", "### Step 1: Start and configure the debug session\n```\nstart_debug(program=\"...\", build_project=\"...\", stop_at_entry=True)\nconfigure_exceptions(filters=[\"all\"])\n```\n\n### Step 2: Reproduce the crash\n```\ncontinue_execution()\n```\nIf the crash needs GUI input, reproduce it after resuming.")],
            "InvalidOperationException" or "TaskCanceledException" => [VariableArgument, InvestigationOutput],
            "Deadlock detected in UI thread" => [],
            _ => [VariableArgument],
        });
    }

    [Fact]
    public async Task GetPrompt_Investigate_DefaultAppType_MatchesDirectPythonBaseline()
    {
        await using var native = await NativePromptsHost.StartAsync();
        var arguments = new Dictionary<string, object?> { ["symptom"] = "ObjectDisposedException" };

        var nativeResult = await native.Client.GetPromptAsync("investigate", arguments);
        var pythonResult = await _python.Server.Client.GetPromptAsync("investigate", arguments);

        AssertResultsEqual(pythonResult, nativeResult, 0, [InvestigationOutput]);
    }

    [Theory]
    [InlineData("button click doesn't save", "gui", "")]
    [InlineData("x", "console", "Foo.cs")]
    [InlineData("crashes on startup", "console", "")]
    [InlineData("grid selection lost", "gui", "MainViewModel.cs")]
    public async Task GetPrompt_DebugScenario_MatchesDirectPythonBaseline(string problem, string appType, string fileHint)
    {
        await using var native = await NativePromptsHost.StartAsync();
        var arguments = new Dictionary<string, object?>
        {
            ["problem"] = problem,
            ["app_type"] = appType,
            ["file_hint"] = fileHint,
        };

        var nativeResult = await native.Client.GetPromptAsync("debug-scenario", arguments);
        var pythonResult = await _python.Server.Client.GetPromptAsync("debug-scenario", arguments);

        AssertResultsEqual(pythonResult, nativeResult, 0, [VariableArgument]);
    }

    [Fact]
    public async Task GetPrompt_DebugScenario_DefaultsOnly_MatchesDirectPythonBaseline()
    {
        await using var native = await NativePromptsHost.StartAsync();
        var arguments = new Dictionary<string, object?> { ["problem"] = "layout looks wrong on resize" };

        var nativeResult = await native.Client.GetPromptAsync("debug-scenario", arguments);
        var pythonResult = await _python.Server.Client.GetPromptAsync("debug-scenario", arguments);

        AssertResultsEqual(pythonResult, nativeResult, 0, [VariableArgument]);
    }

    [Fact]
    public async Task GetPrompt_DebugException_HasThreeMessagesWithAlternatingRoles()
    {
        await using var native = await NativePromptsHost.StartAsync();

        var result = await native.Client.GetPromptAsync("debug-exception");

        Assert.Collection(
            result.Messages,
            m => Assert.Equal(Role.User, m.Role),
            m => Assert.Equal(Role.Assistant, m.Role),
            m => Assert.Equal(Role.User, m.Role));
        Assert.Equal("The debugger stopped on an exception.", ((TextContentBlock)result.Messages[0].Content).Text);
        Assert.Equal("I'll investigate. Let me gather details.", ((TextContentBlock)result.Messages[1].Content).Text);
    }

    private const string CorrectedOutput = "\nReturns exception info + call stack + local variables in one call. Use `get_output_tail(lines=30)` for recent output.\n";
    internal static readonly (string Before, string After) ExceptionOutput = ("\nReturns exception info + call stack + local variables + recent output in ONE call.\n", CorrectedOutput);
    private static readonly (string Before, string After) InvestigationOutput =
        ("\nThis returns exception info + call stack + variables + recent output.\n", CorrectedOutput);
    private static readonly (string Before, string After) GuiFallback = (
        "If FlaUIBridge.exe is available, interactions use FlaUI (UIA3) for reliable\n" +
        "access to WPF patterns (SelectionItem, ExpandCollapse, Value). Without it,\n" +
        "pywinauto is used as fallback — works for most controls.",
        "If FlaUIBridge.exe is available, interactions use FlaUI (UIA3) for reliable\n" +
        "access to WPF patterns (SelectionItem, ExpandCollapse, Value). Without the bridge,\n" +
        "supported operations can use native Windows UI Automation. Tools that need the\n" +
        "bridge refuse the request when it is unavailable.");
    private static readonly (string Before, string After) VariableArgument =
        ("get_variables(ref=", "get_variables(variables_reference=");

    internal static void AssertResultsEqual(GetPromptResult expected, GetPromptResult actual,
        int changedMessage = -1, (string Before, string After)[]? replacements = null)
    {
        Assert.Equal(expected.Description, actual.Description);
        Assert.Equal(expected.Messages.Count, actual.Messages.Count);
        for (var i = 0; i < expected.Messages.Count; i++)
        {
            Assert.Equal(expected.Messages[i].Role, actual.Messages[i].Role);
            var expectedText = Assert.IsType<TextContentBlock>(expected.Messages[i].Content).Text;
            var actualText = Assert.IsType<TextContentBlock>(actual.Messages[i].Content).Text;
            if (i == changedMessage && replacements is not null)
            {
                foreach (var (before, after) in replacements)
                {
                    Assert.Contains(before, expectedText);
                    expectedText = expectedText.Replace(before, after, StringComparison.Ordinal);
                }
            }
            Assert.Equal(expectedText, actualText);
        }
    }
}
