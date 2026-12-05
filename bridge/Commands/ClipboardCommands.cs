using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using System.Threading;
using FlaUI.Core.AutomationElements;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

/// <summary>
/// Clipboard read/write commands using System.Windows.Clipboard.
/// System.Windows.Clipboard requires an STA (Single-Threaded Apartment) thread.
/// All clipboard calls are wrapped in RunSta to satisfy this requirement.
/// Clipboard access is retried up to 3 times with 25 ms delays to handle
/// transient "Clipboard open by another process" COMExceptions.
/// </summary>
public static class ClipboardCommands
{
    private const int ClipboardRetryCount = 3;
    private const int ClipboardRetryDelayMs = 25;

    /// <summary>
    /// The HRESULT returned by Windows when the clipboard is open by another
    /// process: 0x800401D0 (CLIPBRD_E_CANT_OPEN).
    /// </summary>
    private const int ClipboardOpenError = unchecked((int)0x800401D0);

    /// <summary>
    /// Execute an action on an STA thread and return its result.
    /// Exceptions from the action are re-thrown on the calling thread.
    /// </summary>
    private static JsonObject RunSta(Func<JsonObject> action)
    {
        JsonObject? result = null;
        Exception? capturedException = null;

        var thread = new Thread(() =>
        {
            try
            {
                result = action();
            }
            catch (Exception ex)
            {
                capturedException = ex;
            }
        });

        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        thread.Join();

        if (capturedException is not null)
        {
            System.Runtime.ExceptionServices.ExceptionDispatchInfo
                .Capture(capturedException)
                .Throw();
        }

        return result!;
    }

    /// <summary>
    /// Run <paramref name="action"/> on an STA thread, retrying up to
    /// <see cref="ClipboardRetryCount"/> times on clipboard-busy COMExceptions.
    /// Returns <c>{success: false, reason: "clipboard busy"}</c> after exhaustion.
    /// </summary>
    private static JsonObject RunStaWithRetry(Func<JsonObject> action)
    {
        return RunSta(() =>
        {
            JsonObject? result = null;
            return TryClipboardOpen(() => result = action()) ? result! :
                new JsonObject { ["success"] = false, ["reason"] = "clipboard busy" };
        });
    }

    private static bool TryClipboardOpen(Action action)
    {
        for (var attempt = 1; ; ++attempt)
        {
            try { action(); return true; }
            catch (COMException error) when (error.HResult == ClipboardOpenError)
            {
                if (attempt == ClipboardRetryCount) return false;
                Thread.Sleep(ClipboardRetryDelayMs);
            }
        }
    }

    private static JsonObject PublishOwnedText(int length, Action publish, Action flush)
    {
        if (!TryClipboardOpen(publish)) return new JsonObject { ["written"] = false, ["reason"] = "clipboard busy" };
        // A flush can fail after the clipboard changed. Let the owned wire report an unknown outcome.
        flush();
        return new JsonObject { ["written"] = true, ["length"] = length };
    }

    private static JsonObject WriteOwnedText(string text, Action checkTarget) => RunSta(() =>
    {
        var data = new System.Windows.DataObject();
        data.SetData(System.Windows.DataFormats.UnicodeText, text, autoConvert: false);
        return PublishOwnedText(text.Length, () =>
        {
            checkTarget();
            System.Windows.Clipboard.SetDataObject(data, copy: false);
        }, () =>
        {
            if (!System.Windows.Clipboard.IsCurrent(data))
                throw new InvalidOperationException("The published clipboard object is no longer current.");
            System.Windows.Clipboard.Flush();
        });
    });

    internal static JsonObject OnOwnedTarget(int pid, long birth, string? value)
    {
        Microsoft.Win32.SafeHandles.SafeProcessHandle process;
        try { process = NativeProviderTextSession.OpenBoundProcess(pid, checked((ulong)birth)); }
        catch (ProviderTextRefusal) { throw new OwnedClipboardTargetLostException(); }
        using (process)
        {
            void CheckTarget()
            {
                if (!NativeProviderTextSession.IsProcessCurrent(process, pid, checked((ulong)birth)))
                    throw new OwnedClipboardTargetLostException();
            }
            return value is null ? ReadText(CheckTarget) : WriteOwnedText(value, CheckTarget);
        }
    }

    public static JsonNode ReadClipboard(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow) => ReadText(null);

    private static JsonObject ReadText(Action? checkTarget)
    {
        var resultObj = RunStaWithRetry(() =>
        {
            checkTarget?.Invoke();
            var hasText = System.Windows.Clipboard.ContainsText();
            var text = hasText ? System.Windows.Clipboard.GetText() : string.Empty;
            return new JsonObject
            {
                ["text"] = text,
                ["has_text"] = hasText
            };
        });

        if (resultObj["success"] is { } s && (bool?)s == false)
        {
            Program.Log($"clipboard_read: {resultObj["reason"]}");
            return resultObj;
        }

        Program.Log($"clipboard_read: has_text={resultObj["has_text"]}, length={((string?)resultObj["text"] ?? "").Length}");
        return resultObj;
    }

    public static JsonNode WriteClipboard(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        var text = @params?["text"]?.GetValue<string>()
            ?? throw new ArgumentException("Missing required parameter: text");
        return WriteText(text);
    }

    private static JsonObject WriteText(string text)
    {
        var writeResult = RunStaWithRetry(() =>
        {
            System.Windows.Clipboard.SetText(text);
            return new JsonObject { ["ok"] = true };
        });

        if (writeResult["success"] is { } s && (bool?)s == false)
        {
            Program.Log($"clipboard_write: {writeResult["reason"]}");
            return new JsonObject
            {
                ["written"] = false,
                ["reason"] = (string?)writeResult["reason"] ?? "clipboard busy"
            };
        }

        Program.Log($"clipboard_write: wrote {text.Length} chars");

        return new JsonObject
        {
            ["written"] = true,
            ["length"] = text.Length
        };
    }
}
