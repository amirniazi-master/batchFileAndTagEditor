using Concentus;
using Concentus.Oggfile;
using NAudio.Wave;
using NVorbis;

namespace BatchTagHelper;

internal interface IPcmSource : IDisposable
{
    int SampleRate { get; }
    int Channels { get; }
    int Read(float[] buffer, int offset, int count);

    double Fraction { get; }
}

internal static class AudioSources
{
    public static IPcmSource Open(string path)
    {
        string ext = Path.GetExtension(path).ToLowerInvariant();
        if (ext is ".ogg" or ".oga" or ".opus")
        {
            byte[] head = new byte[512];
            int n;
            using (var fs = System.IO.File.OpenRead(path))
                n = fs.Read(head, 0, head.Length);

            if (n >= 4 && head[0] == 'O' && head[1] == 'g' && head[2] == 'g' && head[3] == 'S')
                return OpusChannels(head, n) > 0 ? new OpusSource(path, OpusChannels(head, n)) : new VorbisSource(path);
        }

        return new MfSource(path);
    }

    private static int OpusChannels(byte[] head, int n)
    {
        ReadOnlySpan<byte> magic = "OpusHead"u8;
        var span = head.AsSpan(0, n);
        int i = span.IndexOf(magic);
        return i >= 0 && i + 10 <= n ? head[i + 9] : 0;
    }
}

internal sealed class MfSource : IPcmSource
{
    private readonly MediaFoundationReader _reader;
    private readonly ISampleProvider _samples;

    public MfSource(string path)
    {
        _reader = new MediaFoundationReader(path);
        _samples = _reader.ToSampleProvider();
    }

    public int SampleRate => _reader.WaveFormat.SampleRate;
    public int Channels => _reader.WaveFormat.Channels;
    public int Read(float[] buffer, int offset, int count) => _samples.Read(buffer, offset, count);
    public double Fraction
    {
        get
        {
            try { return _reader.Length > 0 ? Math.Clamp((double)_reader.Position / _reader.Length, 0, 1) : 0; }
            catch { return 0; }
        }
    }
    public void Dispose() => _reader.Dispose();
}

internal sealed class VorbisSource : IPcmSource
{
    private readonly VorbisReader _reader;

    public VorbisSource(string path) => _reader = new VorbisReader(path);

    public int SampleRate => _reader.SampleRate;
    public int Channels => _reader.Channels;
    public int Read(float[] buffer, int offset, int count) => _reader.ReadSamples(buffer, offset, count);
    public double Fraction
    {
        get
        {
            try
            {
                double total = _reader.TotalTime.TotalSeconds;
                return total > 0 ? Math.Clamp(_reader.TimePosition.TotalSeconds / total, 0, 1) : 0;
            }
            catch { return 0; }
        }
    }
    public void Dispose() => _reader.Dispose();
}

internal sealed class OpusSource : IPcmSource
{
    private readonly FileStream _fs;
    private readonly OpusOggReadStream _stream;
    private short[]? _cur;
    private int _pos;

    public OpusSource(string path, int channels)
    {
        _fs = System.IO.File.OpenRead(path);
        Channels = Math.Clamp(channels, 1, 2);
        var decoder = OpusCodecFactory.CreateDecoder(48000, Channels);
        _stream = new OpusOggReadStream(decoder, _fs);
    }

    public int SampleRate => 48000;
    public int Channels { get; }
    public double Fraction
    {
        get
        {
            try { return _fs.Length > 0 ? Math.Clamp((double)_fs.Position / _fs.Length, 0, 1) : 0; }
            catch { return 0; }
        }
    }

    public int Read(float[] buffer, int offset, int count)
    {
        int written = 0;
        while (written < count)
        {
            if (_cur == null || _pos >= _cur.Length)
            {
                if (!_stream.HasNextPacket) break;
                _cur = _stream.DecodeNextPacket();
                _pos = 0;
                if (_cur == null) continue;
            }
            int n = Math.Min(count - written, _cur.Length - _pos);
            for (int i = 0; i < n; i++)
                buffer[offset + written + i] = _cur[_pos + i] / 32768f;
            _pos += n;
            written += n;
        }
        return written;
    }

    public void Dispose() => _fs.Dispose();
}

internal sealed class PcmSourceProvider : ISampleProvider
{
    private readonly IPcmSource _src;
    private readonly CancellationToken _ct;
    private readonly Action<int>? _onProgress;

    public PcmSourceProvider(IPcmSource src, CancellationToken ct, Action<int>? onProgress = null)
    {
        _src = src;
        _ct = ct;
        _onProgress = onProgress;
        WaveFormat = WaveFormat.CreateIeeeFloatWaveFormat(src.SampleRate, src.Channels);
    }

    public WaveFormat WaveFormat { get; }

    public int Read(float[] buffer, int offset, int count)
    {
        _ct.ThrowIfCancellationRequested();
        int n = Util.Fill(_src, buffer, offset, count);
        if (_onProgress != null)
        {
            _onProgress(Math.Clamp((int)(_src.Fraction * 100), 0, 99));
        }
        return n;
    }
}

internal sealed class ChannelMixer : ISampleProvider
{
    private readonly ISampleProvider _src;
    private readonly int _in, _out;
    private float[] _buf = Array.Empty<float>();

    public ChannelMixer(ISampleProvider src, int outChannels)
    {
        _src = src;
        _in = src.WaveFormat.Channels;
        _out = outChannels;
        WaveFormat = WaveFormat.CreateIeeeFloatWaveFormat(src.WaveFormat.SampleRate, outChannels);
    }

    public WaveFormat WaveFormat { get; }

    public int Read(float[] buffer, int offset, int count)
    {
        int frames = count / _out;
        int need = frames * _in;
        if (_buf.Length < need) _buf = new float[need];
        int got = Util.Fill(_src, _buf, 0, need) / _in;

        for (int f = 0; f < got; f++)
        {
            int ib = f * _in;
            int ob = offset + f * _out;
            if (_out == 1)
            {
                float sum = 0;
                for (int c = 0; c < _in; c++) sum += _buf[ib + c];
                buffer[ob] = sum / _in;
            }
            else
            {
                for (int c = 0; c < _out; c++)
                    buffer[ob + c] = _buf[ib + Math.Min(c, _in - 1)];
            }
        }
        return got * _out;
    }
}

internal static class Util
{
    public static int Fill(IPcmSource src, float[] buf, int offset, int count)
    {
        int total = 0;
        while (total < count)
        {
            int n = src.Read(buf, offset + total, count - total);
            if (n <= 0) break;
            total += n;
        }
        return total;
    }

    public static int Fill(ISampleProvider src, float[] buf, int offset, int count)
    {
        int total = 0;
        while (total < count)
        {
            int n = src.Read(buf, offset + total, count - total);
            if (n <= 0) break;
            total += n;
        }
        return total;
    }

    public static short ToInt16(float x)
    {
        int v = (int)MathF.Round(x * 32767f);
        return (short)Math.Clamp(v, short.MinValue, short.MaxValue);
    }
}
