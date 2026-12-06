using Concentus;
using Concentus.Enums;
using Concentus.Oggfile;
using NAudio.Lame;
using NAudio.MediaFoundation;
using NAudio.Wave;
using NAudio.Wave.SampleProviders;
using OggVorbisEncoder;

namespace BatchTagHelper;

internal static class Encoders
{
    private const int ChunkFrames = 4096;

    public static void Wav(ISampleProvider src, string dst)
    {
        int ch = src.WaveFormat.Channels;
        using var w = new WaveFileWriter(dst, new WaveFormat(src.WaveFormat.SampleRate, 16, ch));
        var f = new float[ChunkFrames * ch];
        var s = new short[f.Length];
        int n;
        while ((n = src.Read(f, 0, f.Length)) > 0)
        {
            for (int i = 0; i < n; i++) s[i] = Util.ToInt16(f[i]);
            w.WriteSamples(s, 0, n);
        }
    }

    public static void Mp3(ISampleProvider src, string dst, int? kbps)
    {
        int ch = src.WaveFormat.Channels;
        var fmt = new WaveFormat(src.WaveFormat.SampleRate, 16, ch);

        using var w = kbps is int b
            ? new LameMP3FileWriter(dst, fmt, b)
            : new LameMP3FileWriter(dst, fmt, LAMEPreset.STANDARD);

        var f = new float[ChunkFrames * ch];
        var bytes = new byte[f.Length * 2];
        int n;
        while ((n = src.Read(f, 0, f.Length)) > 0)
        {
            for (int i = 0; i < n; i++)
            {
                short v = Util.ToInt16(f[i]);
                bytes[2 * i] = (byte)(v & 0xFF);
                bytes[2 * i + 1] = (byte)((v >> 8) & 0xFF);
            }
            w.Write(bytes, 0, n * 2);
        }
    }

    public static void Flac(ISampleProvider src, string dst)
    {
        int ch = src.WaveFormat.Channels;
        using var enc = new FlacNative.Encoder(dst, src.WaveFormat.SampleRate, ch, compressionLevel: 5);
        var f = new float[ChunkFrames * ch];
        var s = new int[f.Length];
        int n;
        while ((n = src.Read(f, 0, f.Length)) > 0)
        {
            for (int i = 0; i < n; i++) s[i] = Util.ToInt16(f[i]);
            enc.Write(s, n / ch);
        }
        enc.Finish();
    }

    public static void Vorbis(ISampleProvider src, string dst, int? kbps)
    {
        int ch = src.WaveFormat.Channels;
        int rate = src.WaveFormat.SampleRate;

        float quality = kbps is int b ? VorbisQuality(b) : 0.5f;
        var info = VorbisInfo.InitVariableBitRate(ch, rate, quality);

        using var output = new FileStream(dst, FileMode.Create, FileAccess.Write);
        var oggStream = new OggStream(new Random().Next());

        var comments = new Comments();
        oggStream.PacketIn(HeaderPacketBuilder.BuildInfoPacket(info));
        oggStream.PacketIn(HeaderPacketBuilder.BuildCommentsPacket(comments));
        oggStream.PacketIn(HeaderPacketBuilder.BuildBooksPacket(info));

        while (oggStream.PageOut(out OggPage page, true))
            WritePage(output, page);

        var state = ProcessingState.Create(info);
        var f = new float[ChunkFrames * ch];
        var planar = new float[ch][];
        for (int c = 0; c < ch; c++) planar[c] = new float[ChunkFrames];

        void Drain()
        {
            while (!oggStream.Finished && state.PacketOut(out OggPacket packet))
            {
                oggStream.PacketIn(packet);
                while (!oggStream.Finished && oggStream.PageOut(out OggPage page, false))
                    WritePage(output, page);
            }
        }

        int n;
        while ((n = src.Read(f, 0, f.Length)) > 0)
        {
            int frames = n / ch;
            for (int i = 0; i < frames; i++)
                for (int c = 0; c < ch; c++)
                    planar[c][i] = f[i * ch + c];
            state.WriteData(planar, frames);
            Drain();
        }
        state.WriteEndOfStream();
        Drain();
    }

    private static void WritePage(Stream s, OggPage page)
    {
        s.Write(page.Header, 0, page.Header.Length);
        s.Write(page.Body, 0, page.Body.Length);
    }

    private static float VorbisQuality(int kbps) => kbps switch
    {
        <= 64 => 0.0f,
        <= 96 => 0.2f,
        <= 128 => 0.4f,
        <= 192 => 0.6f,
        <= 256 => 0.8f,
        _ => 1.0f,
    };

    public static void Opus(ISampleProvider src, string dst, int? kbps)
    {
        int ch = src.WaveFormat.Channels;
        int rate = src.WaveFormat.SampleRate;

        IOpusEncoder encoder = OpusCodecFactory.CreateEncoder(rate, ch, OpusApplication.OPUS_APPLICATION_AUDIO);
        encoder.Bitrate = (kbps ?? 128) * 1000;
        encoder.Complexity = 10;

        using var output = new FileStream(dst, FileMode.Create, FileAccess.Write);
        var writer = new OpusOggWriteStream(encoder, output, new OpusTags(), rate);

        var f = new float[ChunkFrames * ch];
        var s = new short[f.Length];
        int n;
        while ((n = src.Read(f, 0, f.Length)) > 0)
        {
            for (int i = 0; i < n; i++) s[i] = Util.ToInt16(f[i]);
            writer.WriteSamples(s, 0, n);
        }
        writer.Finish();
    }

    public static void Aac(ISampleProvider src, string dst, int? kbps, CancellationToken ct)
    {

        int rate = kbps switch
        {
            null => 192,
            <= 96 => 96,
            <= 128 => 128,
            <= 160 => 160,
            _ => 192,
        };
        var pcm16 = new CancellableWaveProvider(new SampleToWaveProvider16(src), ct);
        MediaFoundationEncoder.EncodeToAac(pcm16, dst, rate * 1000);
    }

    private sealed class CancellableWaveProvider : IWaveProvider
    {
        private readonly IWaveProvider _inner;
        private readonly CancellationToken _ct;

        public CancellableWaveProvider(IWaveProvider inner, CancellationToken ct)
        {
            _inner = inner;
            _ct = ct;
        }

        public WaveFormat WaveFormat => _inner.WaveFormat;

        public int Read(byte[] buffer, int offset, int count)
        {
            _ct.ThrowIfCancellationRequested();
            return _inner.Read(buffer, offset, count);
        }
    }
}
