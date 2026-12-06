using System.Diagnostics;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.CodeSearch.Core;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

// Calls are serialized by the legacy session gate; output capture uses the buffer's own lock.
internal sealed class LegacyOutputEvidence
{
    private const int MaxCheckpoints = 1024;
    private const int MaxPatterns = 256;
    private const int MaxTextLength = 2 * 1024 * 1024;
    private const int MaxEvidenceMatches = 256;
    private static readonly TimeSpan PatternTimeout = TimeSpan.FromMilliseconds(100);
    private readonly Dictionary<string, DapOutputBuffer.Position> _checkpoints = new(StringComparer.Ordinal);
    private readonly HashSet<string> _incomplete = new(StringComparer.Ordinal);

    internal void Clear()
    {
        _checkpoints.Clear();
        _incomplete.Clear();
    }

    internal string[] CheckpointNames() => _checkpoints.Keys.Order(StringComparer.Ordinal).ToArray();

    internal void InvalidateForUnpublishedStart()
    {
        _incomplete.UnionWith(_checkpoints.Keys);
    }

    internal object Checkpoint(string name, DapOutputBuffer? buffer)
    {
        if (name.Length is < 1 or > 64 || name.Any(static c => !char.IsAsciiLetterOrDigit(c) && c is not ('_' or '.' or '-')))
            return new { status = "FAIL", reason = "invalid output checkpoint name", checkpoint = name };
        if (_checkpoints.ContainsKey(name))
            return new { status = "FAIL", reason = "output checkpoint already exists", checkpoint = name, existing_checkpoint = name };
        if (_checkpoints.Count >= MaxCheckpoints)
            return new { status = "FAIL", reason = "output checkpoint limit reached", checkpoint = name };
        var position = buffer?.CapturePosition() ?? new DapOutputBuffer.Position(0, 0, 0);
        _checkpoints.Add(name, position);
        return new
        {
            status = "PASS",
            reason = "output checkpoint created",
            checkpoint = name,
            entry_count = position.EntryCount,
            byte_offset = position.ByteOffset,
            evidence_refs = new[] { new { kind = "output_checkpoint", @ref = $"output:{name}", summary = "output checkpoint created" } }
        };
    }

    internal object Assert(string checkpoint, string[] required, string[] forbidden, bool regex, long maxMatches, DapOutputBuffer? buffer, CancellationToken cancellationToken)
    {
        var timer = Stopwatch.StartNew();
        CheckBudget(timer, cancellationToken);
        if (!_checkpoints.TryGetValue(checkpoint, out var position))
            return new { status = "FAIL", reason = "output checkpoint not found", checkpoint };
        if (_incomplete.Contains(checkpoint))
            return new { status = "FAIL", reason = "output checkpoint range incomplete after unpublished start", checkpoint };
        var range = buffer?.CaptureSince(position, timer, cancellationToken) ?? new DapOutputBuffer.Range(true, string.Empty, 0, 0, null);
        if (!range.Complete)
            return new { status = "FAIL", reason = "output checkpoint range trimmed", checkpoint };
        if (range.Text.Length > MaxTextLength || required.Length + forbidden.Length > MaxPatterns ||
            required.Concat(forbidden).Any(static pattern => pattern.Length > 4096))
            throw new InvalidOperationException("OUTPUT_ASSERT_TOO_LARGE");
        long evidenceLength = required.Sum(static value => (long)value.Length) + forbidden.Sum(static value => (long)value.Length);
        if (evidenceLength > 256 * 1024) throw new InvalidOperationException("OUTPUT_ASSERT_TOO_LARGE");
        var storedEvidence = Math.Clamp(maxMatches, 0, MaxEvidenceMatches);
        var patternCount = required.Length + forbidden.Length;
        string PatternAt(int index) => index < required.Length ? required[index] : forbidden[index - required.Length];
        PythonRegex[]? compiled = null;
        if (regex)
        {
            compiled = new PythonRegex[patternCount];
            for (var index = 0; index < compiled.Length; index++)
            {
                CheckBudget(timer, cancellationToken);
                var pattern = PatternAt(index);
                try
                {
                    compiled[index] = PythonRegex.Compile(pattern, PythonRegexOptions.None, PatternTimeout);
                }
                catch (PythonRegexException ex)
                {
                    return new
                    {
                        status = "FAIL",
                        reason = "invalid regex",
                        invalid_pattern = pattern,
                        regex_error = ex.Message,
                        skipped_assertions = true,
                        forbidden_matches = Array.Empty<object>()
                    };
                }
                catch (PythonRegexTimeoutException)
                {
                    throw new InvalidOperationException("OUTPUT_ASSERT_TIMEOUT");
                }
            }
        }
        var lines = SplitLines(range.Text, timer, cancellationToken);
        var matches = new List<object>();
        var forbiddenMatches = new List<object>();
        var missing = new List<string>();
        var forbiddenCount = 0;
        var requiredCount = 0;
        try
        {
            for (var i = 0; i < patternCount; i++)
            {
                var isRequired = i < required.Length;
                var pattern = PatternAt(i);
                var expression = compiled?[i];
                var found = false;
                for (var line = 0; line < lines.Count; line++)
                {
                    CheckBudget(timer, cancellationToken);
                    var text = lines[line];
                    if (!(expression?.IsMatch(text, 0, PatternTimeout) ?? text.Contains(pattern, StringComparison.Ordinal))) continue;
                    found = true;
                    if (!isRequired) forbiddenCount++;
                    if (isRequired)
                    {
                        // The caller asked for more stored matches than the cap allows and another real
                        // match exists, so the capped list would be a silent partial success.
                        if (requiredCount == storedEvidence && maxMatches > MaxEvidenceMatches)
                            throw new InvalidOperationException("OUTPUT_ASSERT_TOO_LARGE");
                        requiredCount++;
                    }
                    var evidence = isRequired ? matches : forbiddenMatches;
                    if (evidence.Count < storedEvidence)
                    {
                        evidenceLength += pattern.Length + lines[line].Length;
                        if (evidenceLength > 256 * 1024) throw new InvalidOperationException("OUTPUT_ASSERT_TOO_LARGE");
                        evidence.Add(new { pattern, line = line + 1, text = lines[line] });
                    }
                }
                if (isRequired && !found) missing.Add(pattern);
            }
        }
        catch (PythonRegexTimeoutException) { throw new InvalidOperationException("OUTPUT_ASSERT_TIMEOUT"); }
        CheckBudget(timer, cancellationToken);
        var pass = missing.Count == 0 && forbiddenCount == 0;
        return new
        {
            status = pass ? "PASS" : "FAIL",
            reason = pass ? "output assertions passed" : "output assertions failed",
            checkpoint,
            summary = new { checkpoint, matched_line_count = matches.Count, missing_count = missing.Count, forbidden_count = forbiddenCount },
            searched_range = new
            {
                start_entry = position.EntryCount,
                end_entry = range.EndEntry,
                start_byte = position.ByteOffset,
                end_byte = range.EndByte,
                start_sequence = position.Sequence + 1,
                end_sequence = range.EndSequence,
                line_count = lines.Count
            },
            matches,
            missing_required = missing,
            forbidden_matches = forbiddenMatches,
            evidence_refs = new[] { new { kind = "output_assertion", @ref = $"output:{checkpoint}", summary = $"matched={matches.Count} missing={missing.Count} forbidden={forbiddenCount}" } }
        };
    }

    internal JsonObject Field(string checkpoint, string source, string reason, string field,
        DapOutputBuffer? buffer, CancellationToken cancellationToken)
    {
        var timer = Stopwatch.StartNew();
        CheckBudget(timer, cancellationToken);
        if (!_checkpoints.TryGetValue(checkpoint, out var position))
            return new JsonObject { ["status"] = "FAIL", ["reason"] = "output checkpoint not found", ["value"] = null };
        if (_incomplete.Contains(checkpoint))
            return new JsonObject { ["status"] = "FAIL", ["reason"] = "output checkpoint range incomplete after unpublished start", ["value"] = null };
        var range = buffer?.CaptureSince(position, timer, cancellationToken) ?? new DapOutputBuffer.Range(true, string.Empty, 0, 0, null);
        if (!range.Complete)
            return new JsonObject { ["status"] = "FAIL", ["reason"] = "output checkpoint range trimmed", ["value"] = null };

        var sourceMarker = "source=" + source;
        var reasonMarker = "reason=" + reason;
        var fieldMarker = field + "=";
        var text = range.Text.AsSpan();
        for (var start = 0; start < text.Length;)
        {
            CheckBudget(timer, cancellationToken);
            var end = start;
            while (end < text.Length && !IsLineBreak(text[end]))
            {
                if ((end & 4095) == 0) CheckBudget(timer, cancellationToken);
                end++;
            }
            var line = text[start..end];
            if (line.Contains(sourceMarker, StringComparison.Ordinal) && line.Contains(reasonMarker, StringComparison.Ordinal))
            {
                var cursor = 0;
                while (cursor <= line.Length - fieldMarker.Length)
                {
                    CheckBudget(timer, cancellationToken);
                    var offset = line[cursor..].IndexOf(fieldMarker, StringComparison.Ordinal);
                    if (offset < 0) break;
                    var index = cursor + offset;
                    if (index == 0 || PythonWhitespace(line[index - 1]))
                    {
                        var valueStart = index + fieldMarker.Length;
                        var valueEnd = valueStart;
                        while (valueEnd < line.Length && !PythonWhitespace(line[valueEnd]))
                        {
                            if ((valueEnd & 4095) == 0) CheckBudget(timer, cancellationToken);
                            valueEnd++;
                        }
                        CheckBudget(timer, cancellationToken);
                        return new JsonObject { ["status"] = "PASS", ["value"] = line[valueStart..valueEnd].ToString() };
                    }
                    cursor = index + 1;
                }
            }
            if (end == text.Length) break;
            start = end + 1;
            if (text[end] == '\r' && start < text.Length && text[start] == '\n') start++;
        }
        return new JsonObject
        {
            ["status"] = "FAIL",
            ["reason"] = "output field not found",
            ["value"] = null,
            ["requested"] = new JsonObject { ["source"] = source, ["reason"] = reason, ["field"] = field }
        };
    }

    private static bool PythonWhitespace(char value) => char.IsWhiteSpace(value) || value is >= '\u001c' and <= '\u001f';
    private static bool IsLineBreak(char value) => value is '\n' or '\r' or '\v' or '\f' or '\u001c' or '\u001d' or '\u001e' or '\u0085' or '\u2028' or '\u2029';

    internal static void CheckBudget(Stopwatch timer, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        if (timer.Elapsed > TimeSpan.FromSeconds(2)) throw new InvalidOperationException("OUTPUT_ASSERT_TIMEOUT");
    }

    private static List<string> SplitLines(string text, Stopwatch timer, CancellationToken cancellationToken)
    {
        var lines = new List<string>();
        var start = 0;
        for (var i = 0; i < text.Length; i++)
        {
            if ((i & 4095) == 0) CheckBudget(timer, cancellationToken);
            if (!IsLineBreak(text[i])) continue;
            lines.Add(text[start..i]);
            if (text[i] == '\r' && i + 1 < text.Length && text[i + 1] == '\n') i++;
            start = i + 1;
        }
        CheckBudget(timer, cancellationToken);
        if (start < text.Length) lines.Add(text[start..]);
        return lines;
    }
}
