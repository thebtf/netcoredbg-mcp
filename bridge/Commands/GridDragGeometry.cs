using System.Drawing;

namespace FlaUIBridge.Commands;

internal static class GridDragGeometry
{
    internal const int ThresholdPixels = 6;
    internal const int PointerDownSettleMs = 100;
    internal const int ThresholdMoveSettleMs = 60;
    internal const int FinalDropSettleMs = 180;
    internal const int EdgeHoldPulseMs = 120;
    internal const int MinimumEdgeHoldMs = 300;

    internal static Point Edge(Point origin, int width, int height, bool down) =>
        new(origin.X + width / 2, origin.Y + (int)Math.Round((height - 1) * (down ? 0.96 : 0.25)));

    internal static Point Neutral(Point origin, int width, int height) =>
        new(origin.X + width / 2, origin.Y + height / 2);

    internal static Point Threshold(Point source, int top, long bottom)
    {
        var y = (int)Math.Min(bottom - 1L, (long)source.Y + ThresholdPixels);
        if (y == source.Y && source.Y > top) y = (int)Math.Max(top, (long)source.Y - ThresholdPixels);
        return new(source.X, y);
    }
}
