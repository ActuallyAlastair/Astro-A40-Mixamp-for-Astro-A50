# USB dial (ELFJMZP, VID_BCD0&PID_1100) for the MixAmp app. Started and watched by the app.
# Press: tap = play/pause, hold = next track, double tap = lock PC (unchanged).
# Turn: right = PS5 mode on, left = PS5 mode off. Never changes any volume.
param([Parameter(Mandatory=$true)][string]$Flag,[Parameter(Mandatory=$true)][string]$Ready,[string]$ErrFile)
$ErrorActionPreference='Stop'
try {
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$source = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;
using System.Drawing;

public class KnobGestures : Form {
    const uint Mute = 0xAD, PlayPause = 0xB3;
    const string Target = "VID_BCD0&PID_1100";
    const int WM_INPUT = 0xFF;
    const int WindowMs = 55;
    const int BeforeMs = 45, AfterMs = 30;
    [DllImport("user32.dll")] static extern int GetMessageTime();
    [DllImport("kernel32.dll")] static extern ulong GetTickCount64();
    static long Now() { return (long)GetTickCount64(); }
    static long Stamp(int t) {
        long n=Now();
        return n + unchecked(t - (int)n);
    }
    const uint HID_SUCCESS = 0x00110000;

    [StructLayout(LayoutKind.Sequential)]
    struct Registration {
        public ushort Page, Usage;
        public uint Flags;
        public IntPtr Window;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct RawHeader {
        public uint Type, Size;
        public IntPtr Device, WParam;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct KeyData {
        public uint Vk, Scan, Flags, Time;
        public UIntPtr Extra;
    }
    delegate IntPtr HookProc(int code, IntPtr message, IntPtr data);
    [DllImport("user32.dll", SetLastError=true)]
    static extern bool RegisterRawInputDevices(Registration[] r, uint count, uint size);
    [DllImport("user32.dll", SetLastError=true)]
    static extern uint GetRawInputData(IntPtr h, uint cmd, IntPtr data, ref uint size, uint header);
    [DllImport("user32.dll", ExactSpelling=true, EntryPoint="GetRawInputDeviceInfoW", CharSet=CharSet.Unicode)]
    static extern uint GetRawInputDeviceInfoName(IntPtr h, uint cmd, StringBuilder data, ref uint size);
    [DllImport("user32.dll", ExactSpelling=true, EntryPoint="GetRawInputDeviceInfoW")]
    static extern uint GetRawInputDeviceInfoData(IntPtr h, uint cmd, IntPtr data, ref uint size);
    [DllImport("hid.dll")]
    static extern uint HidP_GetUsages(int reportType, ushort page, ushort collection,
        [Out] ushort[] usages, ref uint count, IntPtr preparsed, byte[] report, uint length);
    [DllImport("user32.dll", SetLastError=true)]
    static extern IntPtr SetWindowsHookEx(int id, HookProc proc, IntPtr module, uint thread);
    [DllImport("user32.dll")]
    static extern bool UnhookWindowsHookEx(IntPtr handle);
    [DllImport("user32.dll")]
    static extern IntPtr CallNextHookEx(IntPtr hook, int code, IntPtr w, IntPtr l);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode)]
    static extern IntPtr GetModuleHandle(string name);
    [DllImport("user32.dll")]
    static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra);


    [DllImport("user32.dll", SetLastError=true)]
    static extern bool LockWorkStation();

    static readonly UIntPtr OurTag=new UIntPtr(0x50413530u);

    readonly Queue<Signal> dial=new Queue<Signal>();
    public static string FlagPath;
    // Turning the dial: right = PS5 mode on, left = PS5 mode off (repeat turns change nothing).
    void SetPs5(bool on){
        try{
            if(on){ if(!System.IO.File.Exists(FlagPath)) System.IO.File.WriteAllText(FlagPath,"on"); ShowState("PS5 mode on"); }
            else { if(System.IO.File.Exists(FlagPath)) System.IO.File.Delete(FlagPath); ShowState("PS5 mode off"); }
        }catch(System.IO.IOException){}catch(UnauthorizedAccessException){}
    }
    const int SkipMs = 226, DoubleMs = 180;
    long deadline;
    bool waiting, second;
    bool pressed, handled;
    long started;
    IntPtr owner;
    string feedback = "Ready";
    void ShowState(string message) {
        feedback = message;
    }
    void ActionFor(int action) {
        if (action == 3) {
            ShowState(LockWorkStation() ? "Lock requested" : "Windows declined the lock request");
        } else {
            SendMedia(action == 1 ? PlayPause : 0xB0u);
            ShowState(action == 1 ? "Play / Pause" : "Next track");
        }
    }
    void Advance(long now) {
        if (waiting && now >= deadline) {
            waiting = false;
            ActionFor(1);
        }
        if (pressed && !handled && now - started >= SkipMs) {
            handled = true;
            ActionFor(2);
        }
    }
    void Button(bool down, long now) {
        if (down == pressed) return;
        Advance(now);
        if (down) lastDown = now; else lastUp = now;
        pressed = down;
        if (down) {
            started = now;
            second = waiting;
            waiting = handled = false;
            ShowState("Button down");
        } else {

            if (handled) ShowState(feedback);
            else if (second) ActionFor(3);
            else {
                waiting = true;
                deadline = now + DoubleMs;
                ShowState("Tap");
            }
        }
    }
    // End gesture logic.
    long lastDown=-10000, lastUp=-10000;
    class Signal {
        public long time;
        public uint key;
        public Signal(long t,uint k) { time=t; key=k; }
    }
    readonly Queue<Signal> pending=new Queue<Signal>();
    readonly List<Signal> raw=new List<Signal>();
    readonly Dictionary<IntPtr,int> lastHid=new Dictionary<IntPtr,int>();

    bool filtering=true;
    void Report(IntPtr device, int bits, long t) {
        int prior;
        lastHid.TryGetValue(device,out prior);
        lastHid[device]=bits;
        int rise=bits & ~prior;
        if((rise&2)!=0){dial.Enqueue(new Signal(t,0xAF));}
        if((rise&4)!=0){dial.Enqueue(new Signal(t,0xAE));}
        if ((rise&1)!=0) raw.Add(new Signal(t,Mute));
        if ((rise&2)!=0) raw.Add(new Signal(t,0xAF));
        if ((rise&4)!=0) raw.Add(new Signal(t,0xAE));
        if (((prior^bits)&1)!=0) {
            if ((rise&1)!=0 && !pressed) owner=device;
            if (owner==device) Button((bits&1)!=0,t);
        }
    }
    readonly Timer timer = new Timer();

    HookProc callback;
    IntPtr hook = IntPtr.Zero;
    bool held;
    bool active;

    public KnobGestures() {
        ShowInTaskbar=false;
        timer.Interval = 15;
        timer.Tick += delegate { Match(); Advance(Now()); };
    }

    void Start() {
        Registration[] regs = {
            new Registration { Page=0x0C, Usage=1, Flags=0x2100, Window=Handle }
        };
        if (!RegisterRawInputDevices(regs, (uint)regs.Length, (uint)Marshal.SizeOf(typeof(Registration)))) {
            throw new Exception("Could not register raw input. No keys changed.");
        }
        callback = OnKey;
        hook = SetWindowsHookEx(13, callback, GetModuleHandle(null), 0);
        if (hook == IntPtr.Zero) {
            throw new Exception("Could not install the temporary key hook. No keys changed.");
        }
        active = true;
        timer.Start();
        ShowState("Ready");
    }

    void Stop() {
        active = false;
        timer.Stop();
        if (hook != IntPtr.Zero) { UnhookWindowsHookEx(hook); hook = IntPtr.Zero; }
    }

    IntPtr OnKey(int code, IntPtr message, IntPtr ptr) {
        if (active && code >= 0) {
            KeyData info = (KeyData)Marshal.PtrToStructure(ptr, typeof(KeyData));
            if (info.Extra.Equals(OurTag)) return CallNextHookEx(hook,code,message,ptr);
            if (info.Vk==0xAE || info.Vk==0xAF) {
                if ((info.Flags & 0x80)==0) {  pending.Enqueue(new Signal(Now(),info.Vk)); }
                return new IntPtr(1);
            }
            if (info.Vk == Mute && (info.Flags & 0x10) == 0) {
                bool up = (info.Flags & 0x80) != 0;
                if (up) held = false;
                else if (!held) {
                    held = true;
                    pending.Enqueue(new Signal(Now(),Mute));
                }
                return new IntPtr(1);
            }
        }
        return CallNextHookEx(hook, code, message, ptr);
    }

    string DeviceName(IntPtr device) {
        if (device == IntPtr.Zero) return "";
        uint n = 0;
        GetRawInputDeviceInfoName(device, 0x20000007, null, ref n);
        if (n == 0 || n > 32768) return "";
        StringBuilder buf = new StringBuilder((int)n + 1);
        if (GetRawInputDeviceInfoName(device, 0x20000007, buf, ref n) == uint.MaxValue) return "";
        return buf.ToString();
    }

    protected override void WndProc(ref Message m) {
        if (active && m.Msg == 0xFE && m.WParam.ToInt32() == 2) {
            lastHid.Remove(m.LParam);
            if (owner == m.LParam) {
                waiting = second = pressed = handled = held = false;
                owner = IntPtr.Zero;
                ShowState("Disconnected");
            }
        }
        if (active && m.Msg == WM_INPUT) {
            try { ReadRaw(m.LParam); }
            catch (Exception ex) { Console.WriteLine("Raw input error: " + ex.Message); }
        }
        base.WndProc(ref m);
    }

    void ReadRaw(IntPtr h) {
        uint size = 0;
        uint hs = (uint)Marshal.SizeOf(typeof(RawHeader));
        GetRawInputData(h, 0x10000003, IntPtr.Zero, ref size, hs);
        if (size < hs || size > 1048576) return;
        IntPtr data = Marshal.AllocHGlobal((int)size);
        try {
            if (GetRawInputData(h, 0x10000003, data, ref size, hs) == uint.MaxValue) return;
            RawHeader head = (RawHeader)Marshal.PtrToStructure(data, typeof(RawHeader));
            if (head.Device == IntPtr.Zero) return;
            string name = DeviceName(head.Device);
            if (name.Length == 0) return;
            if(name.IndexOf(Target+"&MI_01&COL01",StringComparison.OrdinalIgnoreCase)<0)return;
            int offset=(int)hs;
            long stamp=Now();
            if (head.Type != 2 || size < hs + 8) return;
            int length = Marshal.ReadInt32(data, offset);
            int count = Marshal.ReadInt32(data, offset + 4);
            if (length <= 0 || count <= 0 || (long)length * count + hs + 8 > size) return;
            uint ppSize = 0;
            GetRawInputDeviceInfoData(head.Device, 0x20000005, IntPtr.Zero, ref ppSize);
            if (ppSize == 0 || ppSize > 1048576) return;
            IntPtr pp = Marshal.AllocHGlobal((int)ppSize);
            try {
                if (GetRawInputDeviceInfoData(head.Device, 0x20000005, pp, ref ppSize) == uint.MaxValue) return;
                for (int i=0; i<count; i++) {
                    byte[] report = new byte[length];
                    Marshal.Copy(IntPtr.Add(data, offset+8+i*length), report, 0, length);
                    ushort[] usages = new ushort[128];
                    uint usageCount = (uint)usages.Length;
                    uint result = HidP_GetUsages(0, 0x0C, 0, usages, ref usageCount, pp, report, (uint)length);
                    if (result != HID_SUCCESS) continue;
                    int bits=0;
                    for(int j=0;j<(int)usageCount && j<usages.Length;j++){
                        if(usages[j]==0xE2)bits|=1;
                        if(usages[j]==0xE9)bits|=2;
                        if(usages[j]==0xEA)bits|=4;
                    }
                    Report(head.Device,bits,stamp);
                }
            } finally { Marshal.FreeHGlobal(pp); }
        } finally { Marshal.FreeHGlobal(data); }
    }

    void SendMedia(uint key) {
        keybd_event((byte)key, 0, 1, OurTag);
        keybd_event((byte)key, 0, 3, OurTag);
    }

    long previousTurn=-10000;
    uint previousKey=0;
    bool Stray(long t, uint key, bool following) {
        bool near = (t>=lastDown-BeforeMs && (pressed || t<=lastUp+AfterMs))
                 || (t>=lastUp && t<=lastUp+AfterMs);
        bool continuing = key==previousKey && t-previousTurn<=130 && t>=previousTurn;
        previousKey=key;
        previousTurn=t;
        return near && !continuing && !following;
    }
    void Match() {
        long now=Now();
        while(pending.Count>0 && now-pending.Peek().time>=WindowMs) {
            Signal p=pending.Dequeue();
            int best=-1;
            long distance=81;
            for(int i=0;i<raw.Count;i++){
                long d=Math.Abs(raw[i].time-p.time);
                if(raw[i].key==p.key && d<distance){best=i;distance=d;}
            }
            if(best<0){  SendMedia(p.key); continue; }
            raw.RemoveAt(best);
            
        }
        while(dial.Count>0 && now-dial.Peek().time>=WindowMs){
            Signal r=dial.Dequeue();
            bool following=Array.Exists(dial.ToArray(),delegate(Signal q){
                return q.key==r.key && q.time>=r.time && q.time-r.time<=BeforeMs;
            });
            if(!filtering || !Stray(r.time,r.key,following)) { SetPs5(r.key==0xAF); }
        }

        raw.RemoveAll(delegate(Signal q){return now-q.time>250;});
    }
    public static void Run(string ready, string flag) {
        FlagPath = flag;
        bool first;
        using (var mutex = new System.Threading.Mutex(true, @"Local\ELFJMZP_KnobGestures", out first)) {
        if (!first) throw new Exception("Close the previous knob controller first.");

        using(var controller=new KnobGestures()){
            try {
                controller.Start();
                System.IO.File.WriteAllText(ready,Process.GetCurrentProcess().Id.ToString());
                Application.Run();
            } finally {controller.Stop();}
        }
        }
    }
}

'@
Add-Type -TypeDefinition $source -ReferencedAssemblies System.Windows.Forms,System.Drawing
[KnobGestures]::Run($Ready,$Flag)
}catch{
    if($ErrFile){Set-Content -LiteralPath $ErrFile -Value $_.Exception.Message}
    exit 1
}
