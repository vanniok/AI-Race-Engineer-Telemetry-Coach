$ErrorActionPreference = 'Stop'
try {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    Add-Type -AssemblyName System.Speech
    Add-Type -ReferencedAssemblies System.Speech -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Text;
using System.Speech.AudioFormat;
using System.Speech.Synthesis;

// Windows default PCM output. The device signals completion after the buffer has played.
internal static class V2PcmOutput {
    [StructLayout(LayoutKind.Sequential, Pack=2)]
    private struct Format {
        public ushort kind, channels;
        public uint rate, bytesPerSecond;
        public ushort alignment, bits, extra;
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct Header {
        public IntPtr data;
        public uint size, recorded;
        public IntPtr user;
        public int flags, loops;
        public IntPtr next, reserved;
    }
    [DllImport("winmm.dll")] private static extern uint waveOutOpen(out IntPtr device, uint id,
        ref Format format, IntPtr callbackEvent, IntPtr instance, uint options);
    [DllImport("winmm.dll")] private static extern uint waveOutPrepareHeader(IntPtr device, IntPtr header, int bytes);
    [DllImport("winmm.dll")] private static extern uint waveOutWrite(IntPtr device, IntPtr header, int bytes);
    [DllImport("winmm.dll")] private static extern uint waveOutReset(IntPtr device);
    [DllImport("winmm.dll")] private static extern uint waveOutUnprepareHeader(IntPtr device, IntPtr header, int bytes);
    [DllImport("winmm.dll")] private static extern uint waveOutClose(IntPtr device);

    private static void Check(uint result) {
        if (result != 0) throw new IOException("Windows audio error " + result);
    }

    // Same transfer curve and rounding as tools/voice_gain_audio.py in V1.
    internal static short[] GainTable(int db) {
        var table = new short[65536];
        double gain = Math.Pow(10, db / 20.0);
        double knee = 0.80 * 32767, ceiling = Math.Floor(0.98 * 32767);
        double span = ceiling - knee;
        for (int sample = short.MinValue; sample <= short.MaxValue; sample++) {
            double peak = Math.Abs(sample * gain);
            if (peak > knee) peak = knee + span * (1 - Math.Exp(-(peak - knee) / span));
            table[(ushort)sample] = (short)(Math.Sign(sample) * Math.Min(ceiling, Math.Round(peak)));
        }
        return table;
    }

    internal static void ApplyGain(byte[] data, int length, short[] table) {
        if (length == 0 || length % 2 != 0) throw new InvalidDataException("Incomplete PCM");
        for (int i = 0; i < length; i += 2) {
            short value = table[data[i] | (data[i + 1] << 8)];
            data[i] = (byte)value;
            data[i + 1] = (byte)(value >> 8);
        }
    }

    internal static void Play(MemoryStream pcm, short[] table, ManualResetEvent stop, object gate, string id) {
        byte[] data = pcm.GetBuffer();
        int length = checked((int)pcm.Length);
        ApplyGain(data, length, table);
        var format = new Format { kind=1, channels=1, rate=22050, bytesPerSecond=44100, alignment=2, bits=16 };
        using (var signal = new AutoResetEvent(false)) {
            IntPtr device;
            Check(waveOutOpen(out device, UInt32.MaxValue, ref format, signal.SafeWaitHandle.DangerousGetHandle(),
                              IntPtr.Zero, 0x50000));  // WAVE_MAPPER, CALLBACK_EVENT
            var dataPin = GCHandle.Alloc(data, GCHandleType.Pinned);
            var header = new Header[] { new Header { data=dataPin.AddrOfPinnedObject(), size=(uint)length } };
            var headerPin = GCHandle.Alloc(header, GCHandleType.Pinned);
            IntPtr address = headerPin.AddrOfPinnedObject();
            int bytes = Marshal.SizeOf(typeof(Header));
            bool prepared = false, submitted = false;
            try {
                Check(waveOutPrepareHeader(device, address, bytes));
                prepared = true;
                lock (gate) {
                    if (stop.WaitOne(0)) return;
                    Check(waveOutWrite(device, address, bytes));
                    submitted = true;
                    Console.WriteLine("STARTED " + id);
                }
                var handles = new WaitHandle[] { stop, signal };
                while ((Volatile.Read(ref header[0].flags) & 1) == 0) {  // WHDR_DONE
                    if (WaitHandle.WaitAny(handles) == 0) break;
                }
            } finally {
                if (submitted && (Volatile.Read(ref header[0].flags) & 1) == 0) waveOutReset(device);
                if (prepared) waveOutUnprepareHeader(device, address, bytes);
                waveOutClose(device);
                headerPin.Free();
                dataPin.Free();
            }
        }
    }
}

public static class V2RadioSpeaker {
    // SpVoice exposes registry paths. System.Speech generally exposes the
    // token's final component. Only accept a unique installed token match.
    private static string TokenId(string token) {
        return token.Substring(token.LastIndexOf('\\') + 1);
    }

    private static bool CanSpeakChinese(VoiceInfo voice) {
        return (voice.Culture.LCID & 1023) == 4 ||
               voice.Culture.TwoLetterISOLanguageName == "zh" ||
               voice.Culture.TwoLetterISOLanguageName == "yue";
    }

    private static int ChineseRank(VoiceInfo voice) {
        bool natural = TokenId(voice.Id).StartsWith("Local-MicrosoftWindows.Voice.",
                                                   StringComparison.OrdinalIgnoreCase);
        int rank = natural ? 2 : voice.Culture.Name == "zh-CN" ? 0 : 1;
        return 2 * rank + (voice.Gender == VoiceGender.Female ? 0 : 1);
    }

    public static void Run(string requestedId, int gainDb) {
        if (gainDb != 0 && gainDb != 18 && gainDb != 21 && gainDb != 24)
            throw new ArgumentOutOfRangeException("gainDb");
        using (var stop = new ManualResetEvent(false))
        using (var idle = new ManualResetEvent(true))
        using (var pcm = new MemoryStream())
        using (var synth = new SpeechSynthesizer()) {
            VoiceInfo voice = null, chinese = null;
            bool selectById = !String.IsNullOrWhiteSpace(requestedId);
            foreach (var v in synth.GetInstalledVoices()) {
                if (!v.Enabled) continue;
                if (!selectById) {
                    if (v.VoiceInfo.Culture.Name == "zh-CN") { voice = v.VoiceInfo; break; }
                    continue;
                }
                if (CanSpeakChinese(v.VoiceInfo) && (chinese == null ||
                        ChineseRank(v.VoiceInfo) < ChineseRank(chinese))) chinese = v.VoiceInfo;
                if (!String.Equals(TokenId(v.VoiceInfo.Id), TokenId(requestedId),
                                   StringComparison.OrdinalIgnoreCase)) continue;
                if (voice != null) { Console.WriteLine("NO_VOICE"); return; }
                voice = v.VoiceInfo;
            }
            if (voice == null) { Console.WriteLine("NO_VOICE"); return; }
            bool fallback = selectById && !CanSpeakChinese(voice);
            if (fallback) {
                if (chinese == null) { Console.WriteLine("NO_VOICE unsupported_language"); return; }
                voice = chinese;
            }
            synth.SelectVoice(voice.Name);
            if (!String.Equals(synth.Voice.Id, voice.Id, StringComparison.OrdinalIgnoreCase)) {
                Console.WriteLine("NO_VOICE");
                return;
            }
            if (selectById) {
                // Selecting an enumerated token can succeed even if its local
                // model cannot synthesize. Verify it silently before READY.
                using (var sample = new MemoryStream()) {
                    synth.SetOutputToWaveStream(sample);
                    synth.Speak("\u8d5b");
                    synth.SetOutputToNull();
                    if (sample.ToArray().Length <= 44) { Console.WriteLine("NO_VOICE"); return; }
                }
            }
            short[] table = null;
            if (gainDb == 0) synth.SetOutputToDefaultAudioDevice();
            else {
                table = V2PcmOutput.GainTable(gainDb);
                synth.SetOutputToAudioStream(pcm, new SpeechAudioFormatInfo(
                    22050, AudioBitsPerSample.Sixteen, AudioChannel.Mono));
            }
            synth.Rate = 0;
            var gate = new object();
            Prompt current = null;
            bool synthesizing = false;
            string id = "";
            synth.SpeakStarted += (sender, e) => {
                lock (gate) {
                    if (table == null && e.Prompt == current) Console.WriteLine("STARTED " + id);
                }
            };
            synth.SpeakCompleted += (sender, e) => {
                lock (gate) {
                    if (e.Prompt != current) return;
                    synthesizing = false;
                }
                var stage = e.Error != null ? "ERROR " : "ENDED ";
                if (table != null && e.Error == null && !e.Cancelled && !stop.WaitOne(0)) {
                    try { V2PcmOutput.Play(pcm, table, stop, gate, id); }
                    catch { stage = "ERROR "; }
                }
                lock (gate) {
                    Console.WriteLine((stop.WaitOne(0) || e.Cancelled ? "CANCELLED " : stage) + id);
                    current = null;
                    idle.Set();
                }
            };
            Console.WriteLine("GAIN " + gainDb);
            Console.WriteLine((fallback ? "READY_FALLBACK " : "READY ") + voice.Name);
            string line;
            while ((line = Console.ReadLine()) != null) {
                if (line == "QUIT") break;
                if (line == "STOP") {
                    lock (gate) {
                        stop.Set();
                        if (synthesizing) synth.SpeakAsyncCancelAll();
                    }
                    continue;
                }
                var words = line.Split(new[] {' '}, 3);
                if (words.Length != 3 || words[0] != "SAY") continue;
                lock (gate) {
                    id = words[1];
                    try {
                        var text = Encoding.UTF8.GetString(Convert.FromBase64String(words[2]));
                        if (table != null) pcm.SetLength(0);
                        idle.Reset();
                        stop.Reset();
                        synthesizing = true;
                        current = synth.SpeakAsync(text);
                    } catch {
                        synthesizing = false;
                        idle.Set();
                        Console.WriteLine("ERROR " + id);
                    }
                }
            }
            lock (gate) {
                stop.Set();
                if (synthesizing) synth.SpeakAsyncCancelAll();
            }
            idle.WaitOne();
        }
    }
}
'@
    $requestedId = $env:RACING_COACH_V2_VOICE_ID
    if (!$requestedId) { $requestedId = $env:RACING_COACH_V2_TEST_VOICE_ID }
    [V2RadioSpeaker]::Run($requestedId, [int]$env:RACING_COACH_V2_GAIN_DB)
} catch {
    [Console]::WriteLine('NO_VOICE')
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
