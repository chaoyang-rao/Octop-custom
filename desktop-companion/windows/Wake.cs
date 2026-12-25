using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

class Wake {
    const int SampleRate = 16000;
    const int BufferCount = 4;
    const int BufferBytes = 3200;
    const int WaveMapper = -1;
    const int CallbackEvent = 0x00050000;
    const int WhdrDone = 0x00000001;

    static readonly JavaScriptSerializer Json = new JavaScriptSerializer();
    static readonly object Gate = new object();
    static string Session = "";
    static volatile bool Running;
    static IntPtr Wave;
    static IntPtr Model;
    static IntPtr Recognizer;
    static IntPtr EventHandle;
    static IntPtr[] HeaderPtrs;
    static GCHandle[] Pins;
    static Thread Worker;
    static string LastPartial = "";

    [StructLayout(LayoutKind.Sequential, Pack = 1)]
    struct WAVEFORMATEX {
        public ushort wFormatTag, nChannels;
        public uint nSamplesPerSec, nAvgBytesPerSec;
        public ushort nBlockAlign, wBitsPerSample, cbSize;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct WAVEHDR {
        public IntPtr lpData;
        public uint dwBufferLength, dwBytesRecorded;
        public IntPtr dwUser;
        public uint dwFlags, dwLoops;
        public IntPtr lpNext, reserved;
    }

    [DllImport("kernel32", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool SetDllDirectory(string lpPathName);
    [DllImport("kernel32", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr LoadLibrary(string lpFileName);
    [DllImport("kernel32", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateEvent(IntPtr lpEventAttributes, bool bManualReset, bool bInitialState, string lpName);
    [DllImport("kernel32", SetLastError = true)]
    static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);
    [DllImport("kernel32", SetLastError = true)]
    static extern bool CloseHandle(IntPtr hObject);
    [DllImport("winmm.dll")]
    static extern int waveInOpen(out IntPtr phwi, int uDeviceID, ref WAVEFORMATEX pwfx, IntPtr dwCallback, IntPtr dwInstance, int fdwOpen);
    [DllImport("winmm.dll")]
    static extern int waveInPrepareHeader(IntPtr hwi, IntPtr pwh, int cbwh);
    [DllImport("winmm.dll")]
    static extern int waveInUnprepareHeader(IntPtr hwi, IntPtr pwh, int cbwh);
    [DllImport("winmm.dll")]
    static extern int waveInAddBuffer(IntPtr hwi, IntPtr pwh, int cbwh);
    [DllImport("winmm.dll")]
    static extern int waveInStart(IntPtr hwi);
    [DllImport("winmm.dll")]
    static extern int waveInStop(IntPtr hwi);
    [DllImport("winmm.dll")]
    static extern int waveInReset(IntPtr hwi);
    [DllImport("winmm.dll")]
    static extern int waveInClose(IntPtr hwi);

    [DllImport("libvosk", CallingConvention = CallingConvention.Cdecl)]
    static extern void vosk_set_log_level(int log_level);
    [DllImport("libvosk", CallingConvention = CallingConvention.Cdecl)]
    static extern IntPtr vosk_model_new(byte[] model_path);
    [DllImport("libvosk", CallingConvention = CallingConvention.Cdecl)]
    static extern void vosk_model_free(IntPtr model);
    [DllImport("libvosk", CallingConvention = CallingConvention.Cdecl)]
    static extern IntPtr vosk_recognizer_new(IntPtr model, float sample_rate);
    [DllImport("libvosk", CallingConvention = CallingConvention.Cdecl)]
    static extern int vosk_recognizer_accept_waveform(IntPtr recognizer, byte[] data, int length);
    [DllImport("libvosk", CallingConvention = CallingConvention.Cdecl)]
    static extern IntPtr vosk_recognizer_result(IntPtr recognizer);
    [DllImport("libvosk", CallingConvention = CallingConvention.Cdecl)]
    static extern IntPtr vosk_recognizer_partial_result(IntPtr recognizer);
    [DllImport("libvosk", CallingConvention = CallingConvention.Cdecl)]
    static extern IntPtr vosk_recognizer_final_result(IntPtr recognizer);
    [DllImport("libvosk", CallingConvention = CallingConvention.Cdecl)]
    static extern void vosk_recognizer_free(IntPtr recognizer);

    static void Emit(object value) {
        lock (Gate) Console.WriteLine(Json.Serialize(value));
    }
    static void Fail(string session, string error) {
        Emit(new { type = "wakeError", session = session ?? "", error = error });
    }
    static string Utf8(IntPtr pointer) {
        if (pointer == IntPtr.Zero) return "";
        int length = 0;
        while (Marshal.ReadByte(pointer, length) != 0) length++;
        if (length == 0) return "";
        byte[] bytes = new byte[length];
        Marshal.Copy(pointer, bytes, 0, length);
        return Encoding.UTF8.GetString(bytes);
    }
    static string Field(string json, string key) {
        if (string.IsNullOrEmpty(json)) return "";
        try {
            var value = Json.Deserialize<Dictionary<string, object>>(json);
            if (value != null && value.ContainsKey(key) && value[key] != null)
                return Convert.ToString(value[key]) ?? "";
        } catch {}
        return "";
    }
    static byte[] Utf8z(string value) {
        byte[] raw = Encoding.UTF8.GetBytes(value ?? "");
        byte[] text = new byte[raw.Length + 1];
        Buffer.BlockCopy(raw, 0, text, 0, raw.Length);
        return text;
    }
    static WAVEHDR ReadHeader(IntPtr pointer) {
        return (WAVEHDR)Marshal.PtrToStructure(pointer, typeof(WAVEHDR));
    }
    static void WriteHeader(IntPtr pointer, WAVEHDR header) {
        Marshal.StructureToPtr(header, pointer, false);
    }
    static void Capture() {
        int headerSize = Marshal.SizeOf(typeof(WAVEHDR));
        while (Running) {
            WaitForSingleObject(EventHandle, 50);
            if (!Running || HeaderPtrs == null) break;
            for (int i = 0; i < HeaderPtrs.Length; i++) {
                WAVEHDR header = ReadHeader(HeaderPtrs[i]);
                if ((header.dwFlags & WhdrDone) == 0) continue;
                int recorded = (int)header.dwBytesRecorded;
                if (recorded > 0 && Recognizer != IntPtr.Zero) {
                    byte[] pcm = new byte[recorded];
                    Marshal.Copy(header.lpData, pcm, 0, recorded);
                    int ready = vosk_recognizer_accept_waveform(Recognizer, pcm, recorded);
                    if (ready != 0) {
                        string text = Field(Utf8(vosk_recognizer_result(Recognizer)), "text").Trim();
                        LastPartial = "";
                        if (text.Length > 0)
                            Emit(new { type = "wakeFinal", session = Session, text = text });
                    } else {
                        string partial = Field(Utf8(vosk_recognizer_partial_result(Recognizer)), "partial").Trim();
                        if (partial.Length > 0 && partial != LastPartial) {
                            LastPartial = partial;
                            Emit(new { type = "wakePartial", session = Session, text = partial });
                        }
                    }
                }
                header.dwBytesRecorded = 0;
                WriteHeader(HeaderPtrs[i], header);
                waveInAddBuffer(Wave, HeaderPtrs[i], headerSize);
            }
        }
    }
    static void ReleaseCapture() {
        Running = false;
        if (Wave != IntPtr.Zero) {
            waveInStop(Wave);
            waveInReset(Wave);
        }
        if (Worker != null) {
            Worker.Join(1000);
            Worker = null;
        }
        if (Wave != IntPtr.Zero && HeaderPtrs != null) {
            int headerSize = Marshal.SizeOf(typeof(WAVEHDR));
            for (int i = 0; i < HeaderPtrs.Length; i++) {
                if (HeaderPtrs[i] != IntPtr.Zero) {
                    waveInUnprepareHeader(Wave, HeaderPtrs[i], headerSize);
                    Marshal.FreeHGlobal(HeaderPtrs[i]);
                }
                if (Pins != null && Pins[i].IsAllocated) Pins[i].Free();
            }
        }
        if (Wave != IntPtr.Zero) {
            waveInClose(Wave);
            Wave = IntPtr.Zero;
        }
        if (EventHandle != IntPtr.Zero) {
            CloseHandle(EventHandle);
            EventHandle = IntPtr.Zero;
        }
        HeaderPtrs = null;
        Pins = null;
    }
    static void ReleaseRecognizer(bool emitFinal) {
        if (Recognizer != IntPtr.Zero) {
            if (emitFinal) {
                string text = Field(Utf8(vosk_recognizer_final_result(Recognizer)), "text").Trim();
                if (text.Length > 0)
                    Emit(new { type = "wakeFinal", session = Session, text = text });
            }
            vosk_recognizer_free(Recognizer);
            Recognizer = IntPtr.Zero;
        }
        if (Model != IntPtr.Zero) {
            vosk_model_free(Model);
            Model = IntPtr.Zero;
        }
        LastPartial = "";
    }
    static void Stop(string session, bool emitFinal) {
        if (Session.Length == 0 && Wave == IntPtr.Zero && Recognizer == IntPtr.Zero) return;
        if (!string.IsNullOrEmpty(session) && Session.Length > 0 && session != Session) return;
        ReleaseCapture();
        ReleaseRecognizer(emitFinal);
        Session = "";
    }
    static void Start(string session, string voice) {
        if (string.IsNullOrEmpty(session)) throw new InvalidOperationException("监听会话无效。");
        if (Session == session && Running) {
            Emit(new { type = "wakeStarted", session = session });
            return;
        }
        Stop(Session, false);
        if (string.IsNullOrEmpty(voice) || !Directory.Exists(voice))
            throw new InvalidOperationException("离线语音组件缺失，无法开始监听。");
        string library = Path.Combine(voice, "libvosk.dll");
        string model = Path.Combine(voice, "model");
        if (!File.Exists(library) || !Directory.Exists(model))
            throw new InvalidOperationException("离线语音组件缺失，无法开始监听。");
        SetDllDirectory(voice);
        if (LoadLibrary(library) == IntPtr.Zero)
            throw new InvalidOperationException("无法加载离线语音识别库。");
        vosk_set_log_level(-1);
        Model = vosk_model_new(Utf8z(model));
        if (Model == IntPtr.Zero)
            throw new InvalidOperationException("无法加载中文离线语音模型。");
        Recognizer = vosk_recognizer_new(Model, SampleRate);
        if (Recognizer == IntPtr.Zero) {
            vosk_model_free(Model);
            Model = IntPtr.Zero;
            throw new InvalidOperationException("无法创建离线语音识别器。");
        }
        WAVEFORMATEX format = new WAVEFORMATEX {
            wFormatTag = 1,
            nChannels = 1,
            nSamplesPerSec = SampleRate,
            wBitsPerSample = 16,
            nBlockAlign = 2,
            nAvgBytesPerSec = SampleRate * 2,
            cbSize = 0
        };
        EventHandle = CreateEvent(IntPtr.Zero, false, false, null);
        if (EventHandle == IntPtr.Zero)
            throw new InvalidOperationException("无法初始化麦克风监听。");
        if (waveInOpen(out Wave, WaveMapper, ref format, EventHandle, IntPtr.Zero, CallbackEvent) != 0) {
            Wave = IntPtr.Zero;
            throw new InvalidOperationException("麦克风无法启动，请检查是否被占用或未授权。");
        }
        HeaderPtrs = new IntPtr[BufferCount];
        Pins = new GCHandle[BufferCount];
        int headerSize = Marshal.SizeOf(typeof(WAVEHDR));
        for (int i = 0; i < BufferCount; i++) {
            byte[] buffer = new byte[BufferBytes];
            Pins[i] = GCHandle.Alloc(buffer, GCHandleType.Pinned);
            HeaderPtrs[i] = Marshal.AllocHGlobal(headerSize);
            WriteHeader(HeaderPtrs[i], new WAVEHDR {
                lpData = Pins[i].AddrOfPinnedObject(),
                dwBufferLength = BufferBytes
            });
            if (waveInPrepareHeader(Wave, HeaderPtrs[i], headerSize) != 0 || waveInAddBuffer(Wave, HeaderPtrs[i], headerSize) != 0)
                throw new InvalidOperationException("麦克风缓冲区无法准备。");
        }
        if (waveInStart(Wave) != 0)
            throw new InvalidOperationException("麦克风无法启动，请检查是否被占用或未授权。");
        Session = session;
        LastPartial = "";
        Running = true;
        Worker = new Thread(Capture) { IsBackground = true };
        Worker.Start();
        Emit(new { type = "wakeStarted", session = session });
    }
    static void Main() {
        Console.InputEncoding = new UTF8Encoding(false);
        Console.OutputEncoding = new UTF8Encoding(false);
        string line;
        while ((line = Console.ReadLine()) != null) {
            string session = Session;
            try {
                var value = Json.Deserialize<Dictionary<string, object>>(line);
                string op = value != null && value.ContainsKey("op") ? Convert.ToString(value["op"]) : "";
                session = value != null && value.ContainsKey("session") ? Convert.ToString(value["session"]) : Session;
                if (op == "start")
                    Start(session, value.ContainsKey("voice") ? Convert.ToString(value["voice"]) : "");
                else if (op == "stop")
                    Stop(session, true);
            } catch (Exception e) {
                try { Stop(session, false); } catch {}
                Fail(session, e.Message);
            }
        }
        Stop(Session, false);
    }
}
