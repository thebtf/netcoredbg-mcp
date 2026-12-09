using System.Linq.Expressions;
using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativeTextKeysTests
{
    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;
    private static readonly Type Contract = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless")).GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeTextKeys", true)!;

    [Fact]
    public void Batch_PreservesUnicodeAndEnterEncodingsWithDelayOnlyBetweenNonemptyEntries()
    {
        var plan = Parse("ui_send_keys_batch", true, """{"keys":["雪𐍈","","{ENTER}","{NUMPADENTER}"]}""");
        var events = new List<string>();
        Execute(plan, () => { }, (_, _) => false, (encoding, key, up) => events.Add(Packet(encoding, key, up)),
            ms => events.Add($"wait:{ms}"));
        Assert.Equal(new[] { "Unicode:96EA:down", "Unicode:96EA:up", "Unicode:D800:down", "Unicode:D800:up",
            "Unicode:DF48:down", "Unicode:DF48:up", "wait:50", "VirtualKey:000D:down", "VirtualKey:000D:up",
            "wait:50", "KeypadEnter:000D:down", "KeypadEnter:000D:up" }, events);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"sent":true,"count":3,"delay_ms":50,"method":"bridge_batch"}"""), Reply(plan)));
    }

    [Theory]
    [InlineData(42, 100L, "ScopedKeysEditor", "Confirmed", "Ambiguous", "root,selector,exact", true)]
    [InlineData(42, 200L, "ScopedKeysEditor", "Rejected", "Unique", "root", false)]
    [InlineData(42, 0L, "ScopedKeysEditor", "Rejected", "Unique", "root,selector,exact", true)]
    [InlineData(42, 0L, "ScopedKeysEditor", "Unconfirmed", "Unobservable", "root,selector,exact", true)]
    [InlineData(42, 100L, "ScopedKeysEditor", "Unconfirmed", "Unobservable", "root,selector,exact", true)]
    [InlineData(42, 0L, "ScopedKeysNext", "Unconfirmed", "Unique", "root,selector", true)]
    [InlineData(99, 0L, "ScopedKeysEditor", "Unconfirmed", "Unique", "", false)]
    [InlineData(0, 0L, "ScopedKeysEditor", "Unconfirmed", "Unobservable", "", false)]
    public void Batch_RequiresExactlyOneSelectorMatchInThePinnedNativeWindow(int otherPid, long otherNativeRoot,
        string otherId, string otherExactRoot, string expected, string otherReads, bool mayDescend)
    {
        const int selectedPid = 42;
        const long selectedRoot = 100;
        const string editorId = "ScopedKeysEditor";
        const string original = "original editor";
        const string other = "other control";
        var selection = Contract.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeUiFallbackSelection", true)!;
        var factsType = selection.GetNestedType("MatchFacts", BindingFlags.NonPublic)!;
        var judge = selection.GetMethod("Judge", Static)!;
        var observe = selection.GetMethod("ObserveBatchCandidate", Static)!.MakeGenericMethod(typeof(string));
        var decide = selection.GetMethod("Decide", Static)!;
        List<string> reads = [];
        List<string> confirmed = [];
        var unconfirmed = 0;

        int ReadPid(string element) => element == original ? selectedPid : otherPid;
        long ReadNativeRoot(string element) => element == original ? 0 : ReadOther("root", otherNativeRoot);
        object ReadSelector(string element)
        {
            var id = element == original ? editorId : ReadOther("selector", otherId);
            var facts = Activator.CreateInstance(factsType, true, true, true, id, false, "", false, "")!;
            return judge.Invoke(null, [editorId, null, null, facts, false])!;
        }
        object ReadExactRoot(string element) => Enum.Parse(judge.ReturnType,
            element == original ? "Confirmed" : ReadOther("exact", otherExactRoot));
        T ReadOther<T>(string field, T value)
        {
            reads.Add(field);
            return value;
        }
        Delegate MatchReader(Func<string, object> read)
        {
            var element = Expression.Parameter(typeof(string));
            var match = Expression.Convert(Expression.Invoke(Expression.Constant(read), element), judge.ReturnType);
            return Expression.Lambda(typeof(Func<,>).MakeGenericType(typeof(string), judge.ReturnType), match, element).Compile();
        }

        var selectorReader = MatchReader(ReadSelector);
        var rootReader = MatchReader(ReadExactRoot);
        foreach (var element in new[] { other, original })
        {
            var observed = (System.Runtime.CompilerServices.ITuple)observe.Invoke(null,
                [element, selectedPid, selectedRoot, (Func<string, int>)ReadPid, (Func<string, long>)ReadNativeRoot,
                    selectorReader, rootReader])!;
            Assert.Equal(element == original || mayDescend, (bool)observed[1]!);
            switch (observed[0]!.ToString())
            {
                case "Confirmed": confirmed.Add(element); break;
                case "Unconfirmed": unconfirmed++; break;
            }
        }
        var outcome = decide.Invoke(null, [confirmed.Count, unconfirmed])!.ToString();
        Assert.Equal((expected, expected == "Unique" ? original : null, otherReads),
            (outcome, outcome == "Unique" ? Assert.Single(confirmed) : null, string.Join(",", reads)));
    }

    [Theory]
    [InlineData("""{"keys":["","a","","b",""]}""", 50L)]
    [InlineData("""{"keys":["a","","\u0020","b"],"delay_ms":8000}""", 16000L)]
    [InlineData("""{"keys":["",""],"delay_ms":2147483647}""", 0L)]
    [InlineData("""{"keys":["","a",""],"delay_ms":2147483647}""", 0L)]
    [InlineData("""{"keys":["a","b"],"delay_ms":0}""", 0L)]
    [InlineData("""{"keys":["{DOWN}{DOWN}","","雪","{ENTER}"],"delay_ms":0}""", 60L)]
    [InlineData("""{"keys":["{DOWN}","{ENTER}"],"delay_ms":5}""", 30L)]
    [InlineData("""{"keys":["{DOWN}","{ENTER}"],"delay_ms":40}""", 40L)]
    [InlineData("""{"keys":["{DOWN}{DOWN}","b","c"],"delay_ms":2147476147}""", null)]
    [InlineData("""{"keys":["a","b"],"delay_ms":-2147483648}""", 0L)]
    [InlineData("""{"keys":["a","b","c"],"delay_ms":2147476147}""", 4294952294L)]
    [InlineData("""{"keys":["a","b","c"],"delay_ms":2147476148}""", null)]
    [InlineData("""{"keys":["a","b","c","d"],"delay_ms":2147483647}""", null)]
    public void BatchWait_BudgetsOnlyActualIntervalsWithinTimerRange(string json, long? waitMs)
    {
        var plan = Parse("ui_send_keys_batch", true, json);
        Assert.Equal(waitMs, ScheduledWait(plan));
        if (waitMs is { } expected)
        {
            long actual = 0;
            Execute(plan, () => { }, (_, _) => false, (_, _, _) => { }, ms => actual += ms);
            Assert.Equal(expected, actual);
        }
    }

    [Theory]
    [InlineData("ui_send_keys_batch", 334, 9990)]
    [InlineData("ui_send_keys_batch", 335, 10020)]
    [InlineData("ui_send_keys", 501, 15000)]
    [InlineData("ui_send_keys_focused", 501, 15000)]
    public void NamedKeys_BudgetEveryWaitBeforeTheNextPacket(string tool, int count, int expectedMs)
    {
        var keys = string.Concat(Enumerable.Repeat("{DOWN}", count));
        var json = tool == "ui_send_keys_batch"
            ? JsonSerializer.Serialize(new { keys = new[] { keys }, delay_ms = 0 })
            : JsonSerializer.Serialize(new { keys });
        var plan = Parse(tool, true, json);
        Assert.Equal((long?)expectedMs, ScheduledWait(plan));
        var packets = 0;
        var waits = 0;
        Execute(plan, () => { }, (_, _) => false, (encoding, key, up) =>
        {
            Assert.Equal(("VirtualKey", (ushort)0x28, packets % 2 != 0), (encoding, key, up));
            Assert.Equal(packets / 2, waits);
            packets++;
        }, ms =>
        {
            Assert.Equal(30, ms);
            Assert.Equal(2 * (waits + 1), packets);
            waits++;
        });
        Assert.Equal(count * 2, packets);
        Assert.Equal(count - 1, waits);
    }

    [Theory]
    [InlineData(true, "^+s雪", "11+ 2B+ 2B- 11- 73+ 73- 96EA+ 96EA-", 0)]
    [InlineData(false, "^+s雪", "11+ 10+ 53+ 53- 10- 11- wait:30 96EA+ 96EA-", 30)]
    [InlineData(false, "^(Ss)雪", "11+ 10+ 53+ 53- 10- wait:30 53+ 53- 11- wait:30 96EA+ 96EA-", 60)]
    [InlineData(false, "^(s)", "11+ 53+ 53- 11-", 0)]
    public void Shortcut_WaitsOnTheResolvedEncodingBeforeMoreInput(bool primary, string keys, string expected, int expectedMs)
    {
        var plan = Parse("ui_send_keys", primary, JsonSerializer.Serialize(new { keys }));
        var events = new List<string>();
        Execute(plan, () => { }, (_, _) => false, (_, key, up) => events.Add($"{key:X2}{(up ? '-' : '+')}"),
            ms => events.Add($"wait:{ms}"), ShortcutLayout);
        Assert.Equal(expected.Split(' '), events);
        Assert.Equal((long?)expectedMs, ScheduledWait(plan));
    }

    [Fact]
    public void Batch_DoesNotWaitAfterTheLastDeliverablePacket()
    {
        var plan = Parse("ui_send_keys_batch", false, """{"keys":["{DOWN}","^",""],"delay_ms":8000}""");
        var events = new List<string>();
        Execute(plan, () => { }, (_, _) => false, (encoding, key, up) => events.Add(Packet(encoding, key, up)),
            ms => events.Add($"wait:{ms}"));
        Assert.Equal(new[] { "VirtualKey:0028:down", "VirtualKey:0028:up" }, events);
        Assert.Equal(0L, ScheduledWait(plan));
    }

    private static long? ScheduledWait(object plan)
    {
        object?[] parameters = [TimeSpan.FromSeconds(15), null];
        var accepted = (bool)plan.GetType().GetMethod("TryGetScheduledWait", BindingFlags.Instance | BindingFlags.NonPublic)!
            .Invoke(plan, parameters)!;
        return accepted ? ((TimeSpan)parameters[1]!).Ticks / TimeSpan.TicksPerMillisecond : null;
    }

    [Theory]
    [InlineData(true, "VirtualKey:0011:down Unicode:002B:down Unicode:002B:up VirtualKey:0011:up Unicode:0073:down Unicode:0073:up")]
    [InlineData(false, "VirtualKey:0011:down VirtualKey:0010:down LayoutVirtualKey:0053:down LayoutVirtualKey:0053:up VirtualKey:0010:up VirtualKey:0011:up")]
    public void Shortcut_AppliesReleasedProfileGrammar(bool primary, string expected)
    {
        var plan = Parse("ui_send_keys", primary, """{"keys":"^+s"}""");
        var events = new List<string>();
        Execute(plan, () => { }, (_, _) => false, (encoding, key, up) => events.Add(Packet(encoding, key, up)), _ => { }, ShortcutLayout);
        Assert.Equal(expected.Split(' '), events);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(primary ? """{"sent":true,"keys":"Ctrl++s","method":"bridge"}""" :
            """{"sent":"^+s","method":"element_search"}"""), Reply(plan)));
    }

    [Theory]
    [InlineData("^s", "11+ 53+ 53- 11-")]
    [InlineData("^S", "11+ 10+ 53+ 53- 10- 11-")]
    [InlineData("^^+S", "11+ 10+ 53+ 53- 10- 11-")]
    [InlineData("^(Ss)", "11+ 10+ 53+ 53- 10- 53+ 53- 11-")]
    [InlineData("^%€", "11+ 12+ 45+ 45- 12- 11-")]
    [InlineData("%€", "12+ 11+ 45+ 45- 11- 12-")]
    [InlineData("^{}}", "11+ 10+ DD+ DD- 10- 11-")]
    public void FallbackShortcut_ReleasesOnlyItsOwnModifiersAndPreservesCharacterCase(string keys, string expected)
    {
        var plan = Parse("ui_send_keys", false, JsonSerializer.Serialize(new { keys }));
        var events = new List<string>();
        Execute(plan, () => { }, (_, _) => false, (encoding, key, up) =>
        {
            Assert.NotEqual("Unicode", encoding);
            events.Add($"{key:X2}{(up ? '-' : '+')}");
        }, _ => { }, ShortcutLayout);
        Assert.Equal(expected.Split(' '), events);
    }

    [Theory]
    [InlineData(-1)]
    [InlineData(0x00FF)]
    [InlineData(0)]
    [InlineData(0x0841)]
    public void FallbackShortcut_InvalidLaterMappingRefusesTheWholeBatchBeforeInput(int mapping)
    {
        var plan = Parse("ui_send_keys_batch", false, """{"keys":["^s","^雪"]}""");
        var events = new List<string>();
        Assert.Throws<InvalidOperationException>(() => Execute(plan, () => { }, (_, _) => false,
            (encoding, key, up) => events.Add(Packet(encoding, key, up)), _ => { },
            ch => ch == '雪' ? (short)mapping : ShortcutLayout(ch)));
        Assert.Empty(events);
    }

    [Fact]
    public void FallbackShortcut_FocusLossReleasesDerivedAndExplicitKeysWithoutDeliveringTheShortcut()
    {
        var plan = Parse("ui_send_keys_focused", false, """{"keys":"^S"}""");
        var events = new List<string>();
        var admitted = 0;
        Assert.Throws<InvalidOperationException>(() => Execute(plan, () =>
        {
            if (++admitted == 3) throw new InvalidOperationException("focus changed");
        }, (_, _) => false, (encoding, key, up) => events.Add(Packet(encoding, key, up)), _ => { }, ShortcutLayout));
        Assert.Equal(new[] { "VirtualKey:0011:down", "VirtualKey:0010:down", "VirtualKey:0010:up", "VirtualKey:0011:up" }, events);
    }

    private static short ShortcutLayout(char ch) => ch switch
    {
        's' => 0x0053, 'S' => 0x0153, '€' => 0x0645, '}' => 0x01DD, _ => -1,
    };

    [Fact]
    public void FocusLostAfterOneChord_ReleasesOnlyOwnedKeysAndDoesNotReplay()
    {
        var plan = Parse("ui_send_keys_batch", true, """{"keys":["^{TAB}","x"]}""");
        var events = new List<string>();
        var admitted = 0;
        Assert.Throws<InvalidOperationException>(() => Execute(plan, () =>
        {
            if (++admitted == 3) throw new InvalidOperationException("focus changed");
        }, (_, _) => false, (encoding, key, up) => events.Add(Packet(encoding, key, up)), _ => { }));
        Assert.Equal(new[] { "VirtualKey:0011:down", "VirtualKey:0009:down", "VirtualKey:0009:up", "VirtualKey:0011:up" }, events);
        events.Clear();
        Assert.Throws<InvalidOperationException>(() => Execute(plan, () => { }, (_, key) => key == 0x11,
            (encoding, key, up) => events.Add(Packet(encoding, key, up)), _ => { }));
        Assert.Empty(events);
    }

    [Fact]
    public void FailedKeyUp_ReleasesTheAcceptedDownAndSkipsTheRemainingText()
    {
        var plan = Parse("ui_send_keys_focused", true, """{"keys":"^ax"}""");
        var packets = new List<string>();
        var oneFailure = true;
        Assert.Throws<InvalidOperationException>(() => Execute(plan, () => { }, (_, _) => false, (encoding, key, up) =>
        {
            if (key == 0x41 && up && oneFailure)
            {
                oneFailure = false;
                throw new InvalidOperationException("up was rejected");
            }
            packets.Add(Packet(encoding, key, up));
        }, _ => { }));
        Assert.Equal(new[] { "VirtualKey:0011:down", "VirtualKey:0041:down", "VirtualKey:0041:up", "VirtualKey:0011:up" }, packets);
    }

    [Fact]
    public void InvalidLaterEntry_RefusesBeforeAnExecutablePlanExists()
    {
        var error = Assert.Throws<TargetInvocationException>(() =>
            Parse("ui_send_keys_batch", true, """{"keys":["first","{NotAKey}"]}"""));
        Assert.IsType<ArgumentException>(error.InnerException);
    }

    private static object Parse(string tool, bool primary, string json)
    {
        var arguments = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(json)!;
        Assert.True((bool)Contract.GetMethod("HasPublicShape", Static)!.Invoke(null, [tool, arguments])!);
        var input = Contract.GetMethod("Arguments", Static)!.Invoke(null, [tool, arguments, false]);
        return Contract.GetMethod("Parse", Static)!.Invoke(null, [tool, primary, input])!;
    }

    private static JsonObject Reply(object plan) => (JsonObject)plan.GetType().GetMethod("Reply", BindingFlags.Instance | BindingFlags.NonPublic)!
        .Invoke(plan, [0L])!;

    private static string Packet(string encoding, ushort key, bool up) => $"{encoding}:{key:X4}:{(up ? "up" : "down")}";

    private static void Execute(object plan, Action admit, Func<string, ushort, bool> alreadyDown, Action<string, ushort, bool> send, Action<int> wait,
        Func<char, short>? mapShortcut = null)
    {
        var method = Contract.GetMethod("Execute", Static)!;
        var types = method.GetParameters();
        Delegate Adapt(Delegate callback, Type type)
        {
            var raw = type.GetGenericArguments();
            var key = Expression.Parameter(raw[0], "key");
            var encoding = Expression.Call(Expression.Convert(Expression.Property(key, "Encoding"), typeof(object)), nameof(ToString), Type.EmptyTypes);
            var code = Expression.Property(key, "Value");
            return type.GetGenericTypeDefinition() == typeof(Func<,>) ? Expression.Lambda(type, Expression.Invoke(Expression.Constant(callback), encoding, code), key).Compile() :
                Expression.Lambda(type, Expression.Invoke(Expression.Constant(callback), encoding, code, Up), key, Up).Compile();
        }
        try
        {
            method.Invoke(null, [plan, admit, Adapt(alreadyDown, types[2].ParameterType), Adapt(send, types[3].ParameterType), wait, mapShortcut]);
        }
        catch (TargetInvocationException error) when (error.InnerException is not null)
        {
            System.Runtime.ExceptionServices.ExceptionDispatchInfo.Throw(error.InnerException);
        }
    }

    private static readonly ParameterExpression Up = Expression.Parameter(typeof(bool), "up");
}
