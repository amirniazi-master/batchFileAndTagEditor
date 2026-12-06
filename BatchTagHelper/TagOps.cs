using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using TFile = TagLib.File;

namespace BatchTagHelper;

internal static class TagOps
{
    static TagOps()
    {

        TagLib.Id3v2.Tag.DefaultVersion = 3;
        TagLib.Id3v2.Tag.ForceDefaultVersion = true;
        TagLib.Id3v2.Tag.DefaultEncoding = TagLib.StringType.UTF16;
    }

    private static readonly Regex TrackRx = new(@"^\s*(\d+)\s*(?:/\s*(\d+))?\s*$", RegexOptions.Compiled);
    private static readonly Regex YearRx = new(@"^\s*(\d{1,4})", RegexOptions.Compiled);

    public static JsonObject Read(string path)
    {
        using var f = TFile.Create(path);
        var t = f.Tag;
        string track = "";
        if (t.Track > 0)
            track = t.TrackCount > 0 ? $"{t.Track}/{t.TrackCount}" : t.Track.ToString();

        return new JsonObject
        {
            ["tags"] = new JsonObject
            {
                ["title"] = t.Title ?? "",
                ["artist"] = string.Join("; ", t.Performers ?? Array.Empty<string>()),
                ["album"] = t.Album ?? "",
                ["genre"] = string.Join("; ", t.Genres ?? Array.Empty<string>()),
                ["year"] = t.Year > 0 ? t.Year.ToString() : "",
                ["track"] = track,
                ["comment"] = t.Comment ?? "",
            },
        };
    }

    public static void Write(string path, JsonObject changes)
    {
        var edits = new List<(string Key, string? Value)>();
        foreach (var kv in changes)
            edits.Add((kv.Key, kv.Value?.GetValue<string>()));

        foreach (var (key, value) in edits)
        {
            if (value == null) continue;
            if (key == "track" && !TrackRx.IsMatch(value))
                throw new FormatException("track number must look like 3 or 3/12");
            if (key == "year" && !YearRx.IsMatch(value))
                throw new FormatException("year must start with a 4 digit number");
        }

        using var f = TFile.Create(path);
        EnsureTag(f);
        var t = f.Tag;

        foreach (var (key, value) in edits)
        {
            switch (key)
            {
                case "title": t.Title = value; break;
                case "artist": t.Performers = value == null ? Array.Empty<string>() : new[] { value }; break;
                case "album": t.Album = value; break;
                case "genre": t.Genres = value == null ? Array.Empty<string>() : new[] { value }; break;
                case "comment": t.Comment = value; break;
                case "year":
                    t.Year = value == null ? 0u : uint.Parse(YearRx.Match(value).Groups[1].Value);
                    break;
                case "track":
                    if (value == null)
                    {
                        t.Track = 0;
                        t.TrackCount = 0;
                    }
                    else
                    {
                        var m = TrackRx.Match(value);
                        t.Track = uint.Parse(m.Groups[1].Value);
                        t.TrackCount = m.Groups[2].Success ? uint.Parse(m.Groups[2].Value) : 0u;
                    }
                    break;
                default:
                    throw new ArgumentException("unknown tag field: " + key);
            }
        }
        f.Save();
    }

    public static void DeleteAll(string path)
    {
        using var f = TFile.Create(path);
        if (f.TagTypes == TagLib.TagTypes.None) return;
        f.RemoveTags(f.TagTypes);
        f.Save();
    }

    public static void EnsureTag(TFile f)
    {
        TagLib.TagTypes? type = f switch
        {
            TagLib.Mpeg.AudioFile => TagLib.TagTypes.Id3v2,
            TagLib.Flac.File => TagLib.TagTypes.Xiph,
            TagLib.Ogg.File => TagLib.TagTypes.Xiph,
            TagLib.Mpeg4.File => TagLib.TagTypes.Apple,
            TagLib.Riff.File => TagLib.TagTypes.Id3v2,
            TagLib.Aiff.File => TagLib.TagTypes.Id3v2,
            TagLib.Asf.File => TagLib.TagTypes.Asf,
            TagLib.Aac.File => TagLib.TagTypes.Id3v2,
            _ => null,
        };
        if (type != null) f.GetTag(type.Value, true);
    }

    public static void CopyTags(string srcPath, string dstPath)
    {
        using var s = TFile.Create(srcPath);
        if (s.TagTypes == TagLib.TagTypes.None) return;
        using var d = TFile.Create(dstPath);
        EnsureTag(d);
        var a = s.Tag;
        var b = d.Tag;
        b.Title = a.Title;
        b.Performers = a.Performers;
        b.AlbumArtists = a.AlbumArtists;
        b.Composers = a.Composers;
        b.Album = a.Album;
        b.Genres = a.Genres;
        b.Year = a.Year;
        b.Track = a.Track;
        b.TrackCount = a.TrackCount;
        b.Disc = a.Disc;
        b.DiscCount = a.DiscCount;
        b.Comment = a.Comment;
        b.Copyright = a.Copyright;
        b.Lyrics = a.Lyrics;
        d.Save();
    }

    private static readonly Regex NameSeparators = new(@"(\s*)([:/\\|])(\s*)", RegexOptions.Compiled);
    private static readonly Regex NameForbidden = new("[<>\"?*\\x00-\\x1f]", RegexOptions.Compiled);
    private static readonly Regex Spaces = new(@"\s+", RegexOptions.Compiled);

    public static string? SanitizeFileStem(string title)
    {

        string s = NameSeparators.Replace(title, m => m.Groups[1].Length > 0 || m.Groups[3].Length > 0 ? " - " : "-");
        s = NameForbidden.Replace(s, "");
        s = Spaces.Replace(s, " ").Trim().TrimEnd('.', ' ');
        if (s.Length > 180) s = s[..180].TrimEnd('.', ' ');
        if (s.Length == 0) return null;
        if (RenameEngine.IsReservedStem(s)) s = "_" + s;
        return s;
    }

    public static JsonObject RenameFromTags(JsonArray paths)
    {
        var items = new JsonArray();
        foreach (var node in paths)
        {
            string path = node!.GetValue<string>();
            var item = new JsonObject { ["path"] = path };
            try
            {
                string? title;
                using (var f = TFile.Create(path))
                    title = f.Tag.Title;

                string? stem = SanitizeFileStem(title ?? "");
                if (stem == null)
                {
                    item["status"] = "noTitle";
                }
                else
                {
                    string dir = Path.GetDirectoryName(path)!;
                    string target = Path.Combine(dir, stem + Path.GetExtension(path));
                    if (Path.GetFileName(target) == Path.GetFileName(path))
                    {
                        item["status"] = "same";
                    }
                    else if (System.IO.File.Exists(target)
                             && !string.Equals(Path.GetFullPath(target), Path.GetFullPath(path), StringComparison.OrdinalIgnoreCase))
                    {
                        item["status"] = "exists";
                        item["name"] = Path.GetFileName(target);
                    }
                    else
                    {
                        System.IO.File.Move(path, target);
                        item["status"] = "renamed";
                        item["newPath"] = target;
                    }
                }
            }
            catch (Exception e)
            {
                item["status"] = "error";
                item["error"] = e.Message;
            }
            items.Add(item);
        }
        return new JsonObject { ["items"] = items };
    }

    public static JsonObject Describe(string path)
    {
        var o = new JsonObject();
        try
        {
            using var f = TFile.Create(path);
            var p = f.Properties;
            string codecs = string.Concat((p?.Codecs ?? Array.Empty<TagLib.ICodec>()).Select(c => c.Description + " "));

            string label;
            bool lossless = false;
            switch (f)
            {
                case TagLib.Mpeg.AudioFile: label = "MP3"; break;
                case TagLib.Flac.File: label = "FLAC"; lossless = true; break;
                case TagLib.Ogg.File:
                    if (codecs.Contains("Opus", StringComparison.OrdinalIgnoreCase)) label = "OPUS";
                    else if (codecs.Contains("FLAC", StringComparison.OrdinalIgnoreCase)) { label = "OGG FLAC"; lossless = true; }
                    else label = "OGG";
                    break;
                case TagLib.Mpeg4.File:
                    label = "M4A";
                    lossless = codecs.Contains("ALAC", StringComparison.OrdinalIgnoreCase)
                               || codecs.Contains("Lossless", StringComparison.OrdinalIgnoreCase);
                    break;
                case TagLib.Riff.File: label = "WAV"; lossless = true; break;
                case TagLib.Asf.File: label = "WMA"; break;
                case TagLib.Aac.File: label = "AAC"; break;
                case TagLib.Aiff.File: label = "AIFF"; lossless = true; break;
                default: label = Path.GetExtension(path).TrimStart('.').ToUpperInvariant(); break;
            }
            o["label"] = label;
            o["lossless"] = lossless;

            if (p != null)
            {
                double secs = p.Duration.TotalSeconds;
                int kbps = p.AudioBitrate;
                if (!lossless && kbps <= 0 && secs > 0)
                    kbps = (int)Math.Round(new FileInfo(path).Length * 8 / secs / 1000.0);
                if (!lossless && kbps > 0) o["bitrate"] = kbps;
                if (p.AudioSampleRate > 0) o["rate"] = p.AudioSampleRate;
                if (p.AudioChannels > 0) o["channels"] = p.AudioChannels;
                o["seconds"] = secs;
            }
        }
        catch
        {

        }
        return o;
    }
}
