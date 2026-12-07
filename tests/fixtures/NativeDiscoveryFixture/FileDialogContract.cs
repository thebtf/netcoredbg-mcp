namespace NativeDiscoveryFixture;

public static class FileDialogContract
{
    public const string EnableVariable = "NATIVE_DISCOVERY_FILE_DIALOGS";
    public const string Title = "Discovery File Dialog";
    public const string Open = "open-file-dialog";
    public const string VetoOpen = "veto-open-file-dialog";
    public const string OpenModelessSibling = "open-file-dialog-modeless-sibling";
    public const string OpenAlternate = "open-file-dialog-under-alternate-owner";
    public const string CloseOriginalOwner = "close-file-dialog-original-owner";
    public const string Save = "save-file-dialog";
    public const string Sample = "sample-file-dialog";
    public const string Close = "close-file-dialog";
    public const string InputFile = "dialog-open-input.txt";
    public const string OutputFile = "dialog-save-output.txt";
    public const string InputMarker = "ncd-034-open-input";
    public const string OutputMarker = "ncd-034-save-output";
    public const string DataDirectory = "file-dialog-data";
    public const string InitialFile = "not-the-requested-file.txt";

    public static DiscoveryCommand? TryRead(string directory, bool decoy, long appliedSequence)
    {
        var fileName = decoy ? "file-dialog-decoy-command.json" : "file-dialog-command.json";
        var command = DiscoveryCommands.Read(Path.Combine(directory, fileName), appliedSequence, rejectReparsePoint: true);
        return command?.Action is Open or Save or Sample or Close || !decoy && command?.Action is VetoOpen or OpenModelessSibling or OpenAlternate or CloseOriginalOwner
            ? command : null;
    }

    public static string ObservationFile(bool decoy)
        => decoy ? "file-dialog-decoy-observation.json" : "file-dialog-observation.json";

    public static string? CanonicalMatch(string returnedPath, string expectedPath)
    {
        if (!Path.IsPathFullyQualified(returnedPath))
            return null;
        try
        {
            var canonicalPath = Path.GetFullPath(returnedPath);
            return string.Equals(canonicalPath, expectedPath, StringComparison.Ordinal) ? canonicalPath : null;
        }
        catch (Exception error) when (error is ArgumentException or NotSupportedException or PathTooLongException)
        {
            return null;
        }
    }
}
