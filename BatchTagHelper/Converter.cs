using System.Text.Json.Nodes;
using NAudio.MediaFoundation;
using NAudio.Wave;
using NAudio.Wave.SampleProviders;

namespace BatchTagHelper;

internal static class Converter
{
    public static void Initialize()
    {
        try { MediaFoundationApi.Startup(); }
        catch {  }
    }

    public static JsonObject Run(long id, JsonObject req, CancellationToken ct, Action<JsonObject> send)
    {
        var files = req["files"]!.AsArray().Select(n => n!.GetValue<string>()).ToList();
        string outDir = Req.Str(req, "outDir");
        string ext = Req.Str(req, "ext").ToLowerInvariant();
        var opt = new Options(ext, Req.IntOrNull(req, "bitrate"), Req.IntOrNull(req, "channels"),
            Req.IntOrNull(req, "rate"), Req.Bool(req, "meta"));
        bool overwrite = Req.Bool(req, "overwrite");

        int ok = 0, failed = 0, skipped = 0;
        var errors = new JsonArray();

        try { Directory.CreateDirectory(outDir); }
        catch (Exception e)
        {
            return Result(0, files.Count, 0, new[] { e.Message }, false);
        }

        var used = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var jobs = new List<(string Src, string Dst)>();
        var names = req["names"] as JsonArray;
        for (int k = 0; k < files.Count; k++)
        {
            string src = files[k];
            string stem = CleanStem(names != null && k < names.Count ? names[k]?.GetValue<string>() : null)
                          ?? Path.GetFileNameWithoutExtension(src);
            string dst = Path.Combine(outDir, stem + ext);
            int n = 2;
            string candidate = dst;
            while (!used.Add(candidate))
                candidate = Path.Combine(outDir, $"{stem} ({n++}){ext}");
            jobs.Add((src, candidate));
        }

        var errList = new List<string>();
        for (int i = 0; i < jobs.Count; i++)
        {
            if (ct.IsCancellationRequested) break;
            var (src, dst) = jobs[i];
            string name = Path.GetFileName(src);
            int idx = i + 1;
            send(new JsonObject { ["event"] = "progress", ["id"] = id, ["i"] = idx, ["total"] = jobs.Count });
            int lastSent = -1;
            Action<int> onPct = pct =>
            {
                if (pct == lastSent) return;
                lastSent = pct;
                send(new JsonObject
                {
                    ["event"] = "filePercent", ["id"] = id, ["i"] = idx, ["total"] = jobs.Count, ["pct"] = pct,
                });
            };

            bool sameFile = Path.GetFullPath(src).Equals(Path.GetFullPath(dst), StringComparison.OrdinalIgnoreCase);
            if ((sameFile || System.IO.File.Exists(dst)) && !overwrite)
            {
                skipped++;
            }
            else
            {

                bool replacing = System.IO.File.Exists(dst);
                string target = replacing
                    ? Path.Combine(Path.GetDirectoryName(Path.GetFullPath(dst))!, "~conv-" + Guid.NewGuid().ToString("N") + ext)
                    : dst;
                try
                {
                    ConvertWatched(src, target, opt, ct, onPct);
                    if (ct.IsCancellationRequested)
                    {
                        TryDelete(target);
                    }
                    else
                    {
                        if (opt.Meta)
                        {
                            try { TagOps.CopyTags(src, target); }
                            catch (Exception e) { errList.Add($"{name}: tags not copied: {e.Message}"); }
                        }
                        if (replacing) System.IO.File.Move(target, dst, true);
                        ok++;
                    }
                }
                catch (OperationCanceledException)
                {
                    TryDelete(target);
                }
                catch (Exception e)
                {
                    TryDelete(target);
                    failed++;
                    errList.Add($"{name}: {e.Message}");
                }
            }
            send(new JsonObject { ["event"] = "fileDone", ["id"] = id, ["i"] = i + 1 });
        }

        return Result(ok, failed, skipped, errList, ct.IsCancellationRequested);
    }

    private const long StallMs = 90_000;
    private const long CancelGraceMs = 8_000;

    private static void ConvertWatched(string src, string dst, Options o, CancellationToken ct, Action<int> onPct)
    {
        var beat = new long[] { Environment.TickCount64 };
        Exception? err = null;
        var th = new Thread(() =>
        {
            try
            {
                ConvertOne(src, dst, o, ct, pct => { Volatile.Write(ref beat[0], Environment.TickCount64); onPct(pct); });
            }
            catch (Exception e) { err = e; }
        }) { IsBackground = true };
        th.Start();

        long cancelAt = 0;
        while (!th.Join(500))
        {
            long now = Environment.TickCount64;
            if (ct.IsCancellationRequested)
            {
                if (cancelAt == 0) cancelAt = now;
                else if (now - cancelAt > CancelGraceMs) throw new OperationCanceledException();
            }
            else if (now - Volatile.Read(ref beat[0]) > StallMs)
            {
                throw new TimeoutException("stalled (no progress for 90 seconds), skipped");
            }
        }
        if (err != null) System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(err).Throw();
    }

    private static string? CleanStem(string? raw)
    {
        if (string.IsNullOrWhiteSpace(raw)) return null;
        var sb = new System.Text.StringBuilder();
        var bad = Path.GetInvalidFileNameChars();
        foreach (char ch in raw) sb.Append(Array.IndexOf(bad, ch) >= 0 ? '_' : ch);
        string s = sb.ToString().Trim().TrimEnd('.', ' ');
        return s.Length == 0 ? null : s;
    }

    private static JsonObject Result(int ok, int failed, int skipped, IEnumerable<string> errors, bool cancelled)
    {
        var arr = new JsonArray();
        foreach (var e in errors) arr.Add(e);
        return new JsonObject
        {
            ["converted"] = ok,
            ["failed"] = failed,
            ["skipped"] = skipped,
            ["errors"] = arr,
            ["cancelled"] = cancelled,
        };
    }

    private static void TryDelete(string path)
    {
        try { if (System.IO.File.Exists(path)) System.IO.File.Delete(path); } catch {  }
    }

    internal sealed record Options(string Ext, int? BitrateKbps, int? Channels, int? Rate, bool Meta);

    private static void ConvertOne(string src, string dst, Options o, CancellationToken ct, Action<int>? onPct = null)
    {
        using var source = AudioSources.Open(src);
        int outCh = ResolveChannels(o.Ext, source.Channels, o.Channels);
        int outRate = ResolveRate(o.Ext, source.SampleRate, o.Rate);

        ISampleProvider chain = new PcmSourceProvider(source, ct, onPct);
        if (outCh != source.Channels) chain = new ChannelMixer(chain, outCh);
        if (outRate != source.SampleRate) chain = new WdlResamplingSampleProvider(chain, outRate);

        switch (o.Ext)
        {
            case ".wav": Encoders.Wav(chain, dst); break;
            case ".mp3": Encoders.Mp3(chain, dst, o.BitrateKbps); break;
            case ".flac": Encoders.Flac(chain, dst); break;
            case ".ogg": Encoders.Vorbis(chain, dst, o.BitrateKbps); break;
            case ".opus": Encoders.Opus(chain, dst, o.BitrateKbps); break;
            case ".m4a": Encoders.Aac(chain, dst, o.BitrateKbps, ct); break;
            default: throw new NotSupportedException("unsupported output format " + o.Ext);
        }
    }

    private static int ResolveChannels(string ext, int srcChannels, int? wanted)
    {
        int c = wanted ?? srcChannels;
        if (ext is ".wav" or ".flac") return Math.Clamp(c, 1, 8);
        return Math.Clamp(c, 1, 2);
    }

    private static int ResolveRate(string ext, int srcRate, int? wanted)
    {
        int r = wanted ?? srcRate;
        switch (ext)
        {
            case ".opus":
                if (wanted == null)
                    return srcRate is 8000 or 12000 or 16000 or 24000 or 48000 ? srcRate : 48000;
                return r switch { 8000 => 8000, 16000 => 16000, 22050 => 24000, 44100 => 48000, 48000 => 48000, _ => 48000 };
            case ".mp3":
                return r > 48000 ? 48000 : r;
            case ".m4a":

                return r == 48000 ? 48000 : 44100;
            default:
                return r;
        }
    }
}
