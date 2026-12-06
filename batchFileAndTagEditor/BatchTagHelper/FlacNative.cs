using System.Reflection;
using System.Runtime.InteropServices;

namespace BatchTagHelper;

internal static class FlacNative
{
    private const string Lib = "libFLAC";

    static FlacNative()
    {
        NativeLibrary.SetDllImportResolver(typeof(FlacNative).Assembly, Resolve);
    }

    private static IntPtr Resolve(string name, Assembly asm, DllImportSearchPath? path)
    {
        if (name != Lib) return IntPtr.Zero;
        foreach (var candidate in new[] { "libFLAC.dll", "FLAC.dll", "libFLAC_dynamic.dll", "libFLAC-8.dll" })
        {
            var full = Path.Combine(AppContext.BaseDirectory, candidate);
            if (System.IO.File.Exists(full) && NativeLibrary.TryLoad(full, out var h))
                return h;
        }
        return IntPtr.Zero;
    }

    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int WriteCb(IntPtr enc, IntPtr buffer, UIntPtr bytes, uint samples, uint currentFrame, IntPtr client);

    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int SeekCb(IntPtr enc, ulong absoluteByteOffset, IntPtr client);

    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int TellCb(IntPtr enc, out ulong absoluteByteOffset, IntPtr client);

    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern IntPtr FLAC__stream_encoder_new();
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern void FLAC__stream_encoder_delete(IntPtr e);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int FLAC__stream_encoder_set_verify(IntPtr e, int v);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int FLAC__stream_encoder_set_compression_level(IntPtr e, uint v);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int FLAC__stream_encoder_set_channels(IntPtr e, uint v);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int FLAC__stream_encoder_set_bits_per_sample(IntPtr e, uint v);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int FLAC__stream_encoder_set_sample_rate(IntPtr e, uint v);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)]
    private static extern int FLAC__stream_encoder_init_stream(IntPtr e, WriteCb write, SeekCb seek, TellCb tell, IntPtr metadata, IntPtr client);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)]
    private static extern int FLAC__stream_encoder_process_interleaved(IntPtr e, int[] buffer, uint samples);
    [DllImport(Lib, CallingConvention = CallingConvention.Cdecl)] private static extern int FLAC__stream_encoder_finish(IntPtr e);

    internal sealed class Encoder : IDisposable
    {
        private IntPtr _enc;
        private readonly FileStream _fs;
        private readonly WriteCb _write;
        private readonly SeekCb _seek;
        private readonly TellCb _tell;
        private bool _finished;

        public Encoder(string path, int sampleRate, int channels, int compressionLevel)
        {
            try
            {
                _enc = FLAC__stream_encoder_new();
            }
            catch (DllNotFoundException)
            {
                throw new DllNotFoundException(
                    "libFLAC.dll was not found next to BatchTagHelper.exe (needed for FLAC output)");
            }
            if (_enc == IntPtr.Zero) throw new InvalidOperationException("could not create the FLAC encoder");

            _fs = new FileStream(path, FileMode.Create, FileAccess.ReadWrite);
            _write = (IntPtr enc, IntPtr buf, UIntPtr bytes, uint samples, uint frame, IntPtr client) =>
            {
                try
                {
                    var tmp = new byte[(int)bytes];
                    Marshal.Copy(buf, tmp, 0, tmp.Length);
                    _fs.Write(tmp, 0, tmp.Length);
                    return 0;
                }
                catch { return 1; }
            };
            _seek = (IntPtr enc, ulong off, IntPtr client) =>
            {
                try { _fs.Seek((long)off, SeekOrigin.Begin); return 0; }
                catch { return 1; }
            };
            _tell = (IntPtr enc, out ulong off, IntPtr client) =>
            {
                off = (ulong)_fs.Position;
                return 0;
            };

            FLAC__stream_encoder_set_verify(_enc, 0);
            FLAC__stream_encoder_set_compression_level(_enc, (uint)compressionLevel);
            FLAC__stream_encoder_set_channels(_enc, (uint)channels);
            FLAC__stream_encoder_set_bits_per_sample(_enc, 16);
            FLAC__stream_encoder_set_sample_rate(_enc, (uint)sampleRate);

            int status = FLAC__stream_encoder_init_stream(_enc, _write, _seek, _tell, IntPtr.Zero, IntPtr.Zero);
            if (status != 0)
                throw new InvalidOperationException("FLAC encoder init failed (status " + status + ")");
        }

        public void Write(int[] interleaved, int frames)
        {
            if (FLAC__stream_encoder_process_interleaved(_enc, interleaved, (uint)frames) == 0)
                throw new InvalidOperationException("FLAC encoding failed");
        }

        public void Finish()
        {
            if (_finished) return;
            _finished = true;
            FLAC__stream_encoder_finish(_enc);
        }

        public void Dispose()
        {
            if (_enc != IntPtr.Zero)
            {
                if (!_finished) { try { FLAC__stream_encoder_finish(_enc); } catch { } }
                FLAC__stream_encoder_delete(_enc);
                _enc = IntPtr.Zero;
            }
            _fs.Dispose();
            GC.KeepAlive(_write); GC.KeepAlive(_seek); GC.KeepAlive(_tell);
        }
    }
}
