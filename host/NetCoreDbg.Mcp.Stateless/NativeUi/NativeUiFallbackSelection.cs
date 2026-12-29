namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// How one strictly read element stands against the released combined-criteria selector.
/// The three values are distinct facts: <see cref="Rejected"/> is an observation that the
/// element is not the wanted one, <see cref="Confirmed"/> an observation that it is, and
/// <see cref="Unconfirmed"/> is no observation at all because a deciding property could
/// not be read.
/// </summary>
internal enum FallbackMatch
{
    Rejected,
    Unconfirmed,
    Confirmed,
}

/// <summary>What one search may report, decided only from observed matches.</summary>
internal enum FallbackSelection
{
    Missing,
    Unique,
    Ambiguous,
    Unobservable,
}

/// <summary>
/// The match decisions of the bridge-less find, kept free of UI Automation calls so the
/// boundary can be checked without a desktop.
///
/// The released combined-criteria find runs with <c>visible_only=True</c>: an offscreen
/// element is not a candidate even when every criterion holds. A property that decides
/// visibility or a criterion is never replaced by its released default here — an unread
/// value is not "equal", and it is not "different" either.
/// </summary>
internal static class NativeUiFallbackSelection
{
    /// <summary>
    /// Reads a property value the provider returned as text.
    ///
    /// The interop answers a property the provider does not implement with an empty
    /// <c>VARIANT</c>, which marshals as <c>null</c>, and a provider may answer with a value
    /// of another type. Neither is text: reporting the released default <c>""</c> for them
    /// would turn "could not answer" into "the value is empty" and decide a match against a
    /// criterion that is not empty. A string the provider really returned, including an
    /// empty one, is a read.
    /// </summary>
    internal static bool TryAsText(object? value, out string text)
    {
        if (value is string observed)
        {
            text = observed;
            return true;
        }

        text = string.Empty;
        return false;
    }

    /// <summary>
    /// Reads a property value the provider returned as a number. A boolean property answers
    /// as 1 and 0. Anything else — including the empty <c>VARIANT</c> of an unimplemented
    /// property — is not a read: mapping it to the released default <c>0</c> and calling it
    /// one would publish an offscreen flag as "visible" and a control type as id zero, a
    /// decision the provider never made.
    /// </summary>
    internal static bool TryAsNumber(object? value, out int number)
    {
        switch (value)
        {
            case int observed:
                number = observed;
                return true;
            case bool flag:
                number = flag ? 1 : 0;
                return true;
            default:
                number = 0;
                return false;
        }
    }

    /// <summary>
    /// One element's strictly read facts. <c>*Known</c> is false when the provider could
    /// not answer that property; the paired value is then meaningless.
    /// </summary>
    internal readonly record struct MatchFacts(
        bool VisibilityKnown,
        bool Visible,
        bool AutomationIdKnown,
        string AutomationId,
        bool NameKnown,
        string Name,
        bool ControlTypeKnown,
        string ControlType);

    /// <summary>
    /// Judges one element against the supplied criteria.
    ///
    /// A readable difference disqualifies: an offscreen element is not a candidate, and a
    /// read criterion whose value differs proves the element is another one — even when
    /// some other property could not be read. Only an element whose every supplied
    /// criterion was read and matched is <see cref="FallbackMatch.Confirmed"/>; an element
    /// with no readable difference but an unread deciding property is
    /// <see cref="FallbackMatch.Unconfirmed"/> and may never be selected or discarded.
    /// </summary>
    internal static FallbackMatch Judge(string? automationId, string? name, string? controlType, MatchFacts facts, bool visibleOnly)
    {
        if (visibleOnly && facts.VisibilityKnown && !facts.Visible)
            return FallbackMatch.Rejected;

        var unconfirmed = visibleOnly && !facts.VisibilityKnown;
        if (automationId is not null)
        {
            if (facts.AutomationIdKnown && !string.Equals(facts.AutomationId, automationId, StringComparison.Ordinal))
                return FallbackMatch.Rejected;
            unconfirmed |= !facts.AutomationIdKnown;
        }

        if (name is not null)
        {
            if (facts.NameKnown && !string.Equals(facts.Name, name, StringComparison.Ordinal))
                return FallbackMatch.Rejected;
            unconfirmed |= !facts.NameKnown;
        }

        if (controlType is not null)
        {
            // A control type id the mapping cannot name — including the provider's zero
            // sentinel for "this property is not supported" — is not evidence. Reading it
            // as the empty name would turn "unknown type" into "another type".
            if (facts.ControlTypeKnown && facts.ControlType.Length != 0 &&
                !string.Equals(facts.ControlType, controlType, StringComparison.OrdinalIgnoreCase))
                return FallbackMatch.Rejected;
            unconfirmed |= !facts.ControlTypeKnown || facts.ControlType.Length == 0;
        }

        return unconfirmed ? FallbackMatch.Unconfirmed : FallbackMatch.Confirmed;
    }

    internal static (T Scope, T Target)? FindScoped<T, TChildren>(T window, Func<T, TChildren> children,
        Func<TChildren, IEnumerable<T>> admitted, Func<T, FallbackMatch>? matchScope,
        Func<T, FallbackMatch> matchTarget, Func<T, IReadOnlyList<T>>? projectXPath,
        Func<T, T, bool> sameElement, Func<T, bool> stillMatchesXPath) where T : class
    {
        var frontier = new Queue<(T Parent, bool Inside)>();
        var next = new Queue<(T Parent, bool Inside)>();
        frontier.Enqueue((window, matchScope is null));
        T? scope = matchScope is null ? window : null;
        T? target = null;
        Task<IReadOnlyList<T>>? projection = null;
        void StartProjection(T root)
        {
            if (projectXPath is not null) projection = Task.Run(() => projectXPath(root));
        }

        // The control view can expose different descendants. Start it only on an admitted
        // scope and join even when the ordinary search refuses or the provider fails.
        IReadOnlyList<T>? exact = null;
        try
        {
            if (scope is not null) StartProjection(scope);
            while (frontier.Count != 0)
            {
                // A competing scope can be nested in the first scope. Inspect the whole level
                // before asking any node for children, including those outside the scope.
                foreach (var (group, inside) in FlaUIBridge.Commands.OwnedChildBatch.Read(frontier,
                    branch => (children(branch.Parent), branch.Inside)))
                {
                    foreach (var child in admitted(group))
                    {
                        var root = matchScope?.Invoke(child) ?? FallbackMatch.Rejected;
                        if (root == FallbackMatch.Unconfirmed || root == FallbackMatch.Confirmed && scope is not null) return null;
                        if (root == FallbackMatch.Confirmed)
                        {
                            scope = child;
                            StartProjection(child);
                        }
                        if (inside)
                        {
                            var match = matchTarget(child);
                            if (match == FallbackMatch.Unconfirmed || match == FallbackMatch.Confirmed && target is not null) return null;
                            if (match == FallbackMatch.Confirmed) target = child;
                        }
                        next.Enqueue((child, inside || root == FallbackMatch.Confirmed));
                    }
                }
                (frontier, next) = (next, frontier);
            }
        }
        finally
        {
            if (projection is not null) exact = projection.GetAwaiter().GetResult();
        }
        if (scope is null || target is null || projectXPath is not null &&
            (exact is not { Count: 1 } || !sameElement(target, exact[0]))) return null;
        if (matchScope is not null && matchScope(scope) != FallbackMatch.Confirmed) return null;
        if (matchTarget(target) != FallbackMatch.Confirmed || projectXPath is not null && !stillMatchesXPath(target)) return null;
        return (scope, target);
    }

    private enum BatchTraversal
    {
        Foreign,
        SameProcess,
        UnknownProcess,
    }

    internal static (FallbackMatch Match, bool Descend) ObserveBatchCandidate<T>(T element, int selectedPid, long selectedRoot,
        Func<T, int> readPid, Func<T, long> readNativeRoot, Func<T, FallbackMatch> readSelector,
        Func<T, FallbackMatch> observeExactRoot)
    {
        var traversal = ClassifyBatchTraversal(element, selectedPid, selectedRoot, readPid, readNativeRoot);
        if (traversal == BatchTraversal.Foreign)
            return (FallbackMatch.Rejected, false);
        if (traversal == BatchTraversal.UnknownProcess)
            return (FallbackMatch.Unconfirmed, false);

        var selector = readSelector(element);
        if (selector == FallbackMatch.Rejected)
            return (selector, true);
        var root = observeExactRoot(element);
        return (root == FallbackMatch.Confirmed ? selector : root, true);
    }

    private static BatchTraversal ClassifyBatchTraversal<T>(T element, int selectedPid, long selectedRoot,
        Func<T, int> readPid, Func<T, long> readNativeRoot)
    {
        var pid = readPid(element);
        if (pid == 0)
            return BatchTraversal.UnknownProcess;
        if (pid != selectedPid)
            return BatchTraversal.Foreign;
        var root = readNativeRoot(element);
        return root != 0 && root != selectedRoot ? BatchTraversal.Foreign : BatchTraversal.SameProcess;
    }

    /// <summary>
    /// Decides what a completed traversal of the selected root may report.
    ///
    /// Only observations can prove a statement: two confirmed matches prove ambiguity, and
    /// a single confirmed match with no unconfirmed element in scope is unique. Anything
    /// else that leaves an element unread is <see cref="FallbackSelection.Unobservable"/>,
    /// so a find never publishes "not found" or a single element while a candidate it could
    /// not read is still in scope.
    /// </summary>
    internal static FallbackSelection Decide(int confirmed, int unconfirmed)
    {
        if (confirmed < 0)
            throw new ArgumentOutOfRangeException(nameof(confirmed), confirmed, "A confirmed match count cannot be negative.");
        if (unconfirmed < 0)
            throw new ArgumentOutOfRangeException(nameof(unconfirmed), unconfirmed, "An unconfirmed match count cannot be negative.");
        if (confirmed >= 2)
            return FallbackSelection.Ambiguous;
        if (unconfirmed != 0)
            return FallbackSelection.Unobservable;
        return confirmed == 1 ? FallbackSelection.Unique : FallbackSelection.Missing;
    }
}
