using System.Runtime.InteropServices;

namespace FlaUIBridge.Commands;

internal static class SignedKeyboardInput
{
    private const uint InputKeyboard = 1;
    private const uint ExtendedKey = 0x0001, KeyUp = 0x0002, Unicode = 0x0004, ScanCode = 0x0008;

    internal enum Encoding { VirtualKey, KeypadEnter, Unicode, LayoutVirtualKey }
    internal readonly record struct Key(ushort Value, Encoding Encoding = Encoding.VirtualKey);
    internal readonly record struct ScanStroke(ushort Scan, bool Extended);

    internal static ScanStroke CaptureStroke(ushort virtualKey, bool keypadEnter)
    {
        var packet = Packet(new(virtualKey, keypadEnter ? Encoding.KeypadEnter : Encoding.VirtualKey), false).Union.Keyboard;
        return new(packet.Scan, (packet.Flags & ExtendedKey) != 0);
    }

    internal static void SendStroke(ScanStroke stroke, bool up, string name) => Insert(
        [new Input { Type = InputKeyboard, Union = new Payload { Keyboard = new KeyboardPacket {
            Scan = stroke.Scan, Flags = ScanCode | (stroke.Extended ? ExtendedKey : 0) | (up ? KeyUp : 0),
            ExtraInfo = InputSignature.RunnerInputSignatureIntPtr,
        } } }], name + (up ? " up" : " down"));

    [StructLayout(LayoutKind.Sequential)]
    private struct Input
    {
        internal uint Type;
        internal Payload Union;
    }

    [StructLayout(LayoutKind.Explicit)]
    private struct Payload
    {
        [FieldOffset(0)] internal KeyboardPacket Keyboard;
        [FieldOffset(0)] internal MousePacket Mouse;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct KeyboardPacket
    {
        internal ushort VirtualKey, Scan;
        internal uint Flags, Time;
        internal nint ExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MousePacket
    {
        internal int X, Y;
        internal uint Data, Flags, Time;
        internal nint ExtraInfo;
    }

    [DllImport("user32.dll", SetLastError = true)] private static extern uint SendInput(uint count, Input[] inputs, int size);
    [DllImport("user32.dll")] private static extern uint MapVirtualKey(uint code, uint mapType);
    [DllImport("user32.dll")] private static extern short GetAsyncKeyState(int key);

    internal static bool IsDown(Key key) => key.Encoding != Encoding.Unicode && GetAsyncKeyState(key.Value) < 0;

    internal static void Send(Key key, bool up, string? description = null) =>
        Insert([Packet(key, up)], description ?? $"key 0x{key.Value:X4}");

    internal static void SendTextPair(char ch)
    {
        var key = new Key(ch, Encoding.Unicode);
        Insert([Packet(key, false), Packet(key, true)], $"character U+{(int)ch:X4}");
    }

    private static Input Packet(Key key, bool up)
    {
        bool unicode = key.Encoding == Encoding.Unicode;
        bool useLayout = key.Encoding == Encoding.LayoutVirtualKey;
        bool extended = key.Encoding == Encoding.KeypadEnter || !unicode && key.Value is
            0x21 or 0x22 or 0x23 or 0x24 or 0x25 or 0x26 or 0x27 or 0x28 or 0x2D or 0x2E or 0x5B or 0x6F or 0xA3 or 0xA5;
        return new Input { Type = InputKeyboard, Union = new Payload { Keyboard = new KeyboardPacket {
            VirtualKey = useLayout ? key.Value : (ushort)0,
            Scan = unicode ? key.Value : useLayout ? (ushort)0 : (ushort)MapVirtualKey(key.Value, 0),
            Flags = (unicode ? Unicode : useLayout ? 0u : ScanCode) | (extended ? ExtendedKey : 0) | (up ? KeyUp : 0),
            ExtraInfo = InputSignature.RunnerInputSignatureIntPtr,
        } } };
    }

    private static void Insert(Input[] inputs, string description)
    {
        var sent = SendInput((uint)inputs.Length, inputs, Marshal.SizeOf<Input>());
        if (sent != inputs.Length)
            throw new InvalidOperationException($"SendInput failed for {description}: Win32 error {Marshal.GetLastWin32Error()}");
    }
}
