using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private sealed partial class DebugSessionRegistry
    {
        private sealed class LegacySmokeMediaEvaluation(JsonObject probe, string expression)
        {
            private readonly JsonObject? _identity = probe["identity"] as JsonObject;

            internal int? ThreadId => (int?)probe["thread_id"];
            internal string? FrameName => Text(probe["frame_name"]);
            internal string? CompositeExpression => Text(_identity?["composite_expression"]);
            private string? EngineExpression => Text(_identity?["engine_expression"]);
            private string? InstanceExpression => Text(_identity?["instance_expression"]);
            internal bool HasIdentity => _identity is not null;

            internal string? Engine { get; private set; }
            internal string? Instance { get; private set; }
            internal string? Composite { get; private set; }
            internal int? ObservedThread { get; private set; }
            internal int? ObservedFrame { get; private set; }

            internal string[] RemainingExpressions()
            {
                if (CompositeExpression is { } composite)
                    return composite != expression ? [composite] : [];
                if (EngineExpression is not { } engine || InstanceExpression is not { } instance) return [];
                if (engine == expression) return instance != expression ? [instance] : [];
                return instance == expression || instance == engine ? [engine] : [engine, instance];
            }

            internal void Record(string readExpression, string result, int? thread, int? frame)
            {
                if (CompositeExpression is { } composite)
                {
                    if (readExpression != composite) return;
                    Composite = result;
                }
                else
                {
                    bool engine = readExpression == EngineExpression;
                    bool instance = readExpression == InstanceExpression;
                    if (!engine && !instance) return;
                    if (engine) Engine = result;
                    if (instance) Instance = result;
                }
                ObservedThread = thread;
                ObservedFrame = frame;
            }

            internal void Assess(JsonObject observed, string result, bool after)
            {
                observed["status"] = "PASS";
                if (after && probe.TryGetPropertyValue("expected", out var expected) && Text(expected) != result)
                {
                    observed["status"] = "FAIL";
                    observed["reason"] = "expected value did not match";
                }
            }

            private static string? Text(JsonNode? node) => LegacySmokeMediaCorrelation.Text(node);
        }

        private async Task<JsonObject> ObserveLegacySmokeMediaEvaluationAsync(JsonObject probe, long generation,
            string? sessionId, string? owner, LegacyRuntimeSmokeEffect effect, CancellationToken token)
        {
            var expression = probe["expression"]!.GetValue<string>();
            var evaluation = new LegacySmokeMediaEvaluation(probe, expression);
            JsonObject? observed = null;
            try
            {
                observed = await ObserveLegacySmokeEvaluationAsync(expression, (string?)probe["name"], generation,
                    sessionId, owner, effect, token, media: evaluation).ConfigureAwait(false);
                return observed;
            }
            finally
            {
                effect.Media?.ObserveDap(probe, evaluation.Engine, evaluation.Instance, evaluation.Composite,
                    evaluation.ObservedThread, evaluation.ObservedFrame,
                    !token.IsCancellationRequested && (string?)observed?["status"] == "PASS");
            }
        }
    }
}
