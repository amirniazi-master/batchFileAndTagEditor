using System.Text;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace BatchTagHelper;

internal sealed class RenameEngine
{
    private static readonly HashSet<string> AudioExts =
        new(StringComparer.OrdinalIgnoreCase) { ".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".wma", ".opus" };

    private const string TxtExt = ".txt";
    private const long MaxTxtBytes = 20L * 1024 * 1024;

    private static readonly Regex InvalidChars = new("[<>:\"/\\\\|?*\\x00-\\x1f]", RegexOptions.Compiled);

    private static readonly HashSet<string> Reserved = BuildReserved();

    private static HashSet<string> BuildReserved()
    {
        var s = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { "CON", "PRN", "AUX", "NUL" };
        for (int i = 1; i <= 9; i++) { s.Add("COM" + i); s.Add("LPT" + i); }
        return s;
    }

    private sealed class Entry
    {
        public string Dir = "";
        public string Name = "";
    }

    private List<Entry> _files = new();
    private Dictionary<string, HashSet<string>> _existing = new(StringComparer.OrdinalIgnoreCase);
    private Dictionary<string, (string Text, string Enc)> _txt = new(StringComparer.OrdinalIgnoreCase);

    private sealed class Item
    {
        public string Dir = "";
        public string Name = "";
        public string New = "";
        public string Status = "same";
        public string? NewText;
        public int Count;
    }

    public JsonObject Scan(string folder)
    {
        var entries = new List<string>();
        foreach (var full in Directory.EnumerateFileSystemEntries(folder))
        {
            var n = Path.GetFileName(full);
            if (!string.IsNullOrEmpty(n)) entries.Add(n);
        }
        entries.Sort(StringComparer.OrdinalIgnoreCase);

        var files = new List<string>();
        foreach (var n in entries)
        {
            var ext = SplitExt(n).Ext;
            if ((AudioExts.Contains(ext) || ext.Equals(TxtExt, StringComparison.OrdinalIgnoreCase))
                && System.IO.File.Exists(Path.Combine(folder, n)))
                files.Add(n);
        }

        var arr = new JsonArray();
        if (files.Count == 0)
            return new JsonObject { ["files"] = arr };

        _files = files.Select(n => new Entry { Dir = folder, Name = n }).ToList();
        _existing = new Dictionary<string, HashSet<string>>(StringComparer.OrdinalIgnoreCase)
        {
            [folder] = new HashSet<string>(entries, StringComparer.OrdinalIgnoreCase),
        };
        _txt = new Dictionary<string, (string, string)>(StringComparer.OrdinalIgnoreCase);
        foreach (var n in files)
        {
            arr.Add(n);
            LoadTxt(Path.Combine(folder, n));
        }
        return new JsonObject { ["files"] = arr };
    }

    public JsonObject AddFiles(JsonArray paths)
    {
        var known = new HashSet<string>(_files.Select(f => Path.Combine(f.Dir, f.Name)), StringComparer.OrdinalIgnoreCase);
        int added = 0;
        foreach (var node in paths)
        {
            var p = node?.GetValue<string>();
            if (string.IsNullOrEmpty(p)) continue;
            string full;
            try { full = Path.GetFullPath(p); }
            catch { continue; }
            var ext = Path.GetExtension(full);
            if (!AudioExts.Contains(ext) && !ext.Equals(TxtExt, StringComparison.OrdinalIgnoreCase)) continue;
            if (!System.IO.File.Exists(full) || !known.Add(full)) continue;
            var dir = Path.GetDirectoryName(full)!;
            ExistingIn(dir);
            _files.Add(new Entry { Dir = dir, Name = Path.GetFileName(full) });
            LoadTxt(full);
            added++;
        }
        var arr = new JsonArray();
        foreach (var f in _files) arr.Add(f.Name);
        return new JsonObject { ["files"] = arr, ["added"] = added };
    }

    public JsonObject Remove(JsonArray indices)
    {
        var drop = new HashSet<int>();
        foreach (var node in indices)
            if (node != null) drop.Add(node.GetValue<int>());
        _files = _files.Where((f, i) => !drop.Contains(i)).ToList();
        return FilesJson();
    }

    public JsonObject Clear()
    {
        _files = new List<Entry>();
        return FilesJson();
    }

    private JsonObject FilesJson()
    {
        var arr = new JsonArray();
        foreach (var f in _files) arr.Add(f.Name);
        return new JsonObject { ["files"] = arr };
    }

    private HashSet<string> ExistingIn(string dir)
    {
        if (!_existing.TryGetValue(dir, out var set))
        {
            set = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            try
            {
                foreach (var e in Directory.EnumerateFileSystemEntries(dir))
                {
                    var n = Path.GetFileName(e);
                    if (!string.IsNullOrEmpty(n)) set.Add(n);
                }
            }
            catch { }
            _existing[dir] = set;
        }
        return set;
    }

    private void LoadTxt(string path)
    {
        if (!path.EndsWith(TxtExt, StringComparison.OrdinalIgnoreCase)) return;
        try
        {
            if (new FileInfo(path).Length <= MaxTxtBytes)
                _txt[path] = DecodeText(System.IO.File.ReadAllBytes(path));
        }
        catch { }
    }

    private static (string Prefix, int Width) ParseNumbering(string text)
    {
        int end = text.Length;
        while (end > 0 && text[end - 1] == '0') end--;
        return (text.Substring(0, end), text.Length - end + 1);
    }

    private List<Item> Plan(string find, string repl, bool matchCase, bool doTxt, string numbering)
    {
        bool numbered = numbering.Length > 0;
        var (numPrefix, numWidth) = ParseNumbering(numbering);
        Regex? pat = find.Length > 0
            ? new Regex(Regex.Escape(find),
                (matchCase ? RegexOptions.None : RegexOptions.IgnoreCase) | RegexOptions.CultureInvariant)
            : null;

        var plan = new List<Item>(_files.Count);
        var seen = new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);

        for (int k = 0; k < _files.Count; k++)
        {
            var n = _files[k].Name;
            var (stem, ext) = SplitExt(n);
            var item = new Item { Dir = _files[k].Dir, Name = n, New = n };
            var newStem = stem;
            bool changed = false;
            if (pat != null)
            {
                newStem = pat.Replace(stem, _ => repl);
                changed = newStem != stem;
            }
            if (numbered)
            {
                newStem = numPrefix + (k + 1).ToString().PadLeft(numWidth, '0') + " " + newStem;
                changed = true;
            }
            if (changed)
            {
                item.New = newStem + ext;
                item.Status = "ok";
            }
            if (pat != null)
            {
                if (doTxt && _txt.TryGetValue(Path.Combine(item.Dir, n), out var t))
                {
                    int cnt = 0;
                    var newText = pat.Replace(t.Text, _ => { cnt++; return repl; });
                    if (cnt > 0)
                    {
                        item.NewText = newText;
                        item.Count = cnt;
                    }
                }
            }
            plan.Add(item);
            if (item.Status == "ok")
                seen[Path.Combine(item.Dir, item.New)] = seen.GetValueOrDefault(Path.Combine(item.Dir, item.New)) + 1;
        }

        foreach (var item in plan)
        {
            if (item.Status != "ok") continue;
            if (!ValidName(item.New))
                item.Status = "invalid";
            else if (seen[Path.Combine(item.Dir, item.New)] > 1
                     || (ExistingIn(item.Dir).Contains(item.New)
                         && !item.New.Equals(item.Name, StringComparison.OrdinalIgnoreCase)))
                item.Status = "conflict";
        }
        return plan;
    }

    public JsonObject PlanJson(string find, string repl, bool matchCase, bool doTxt, string numbering)
    {
        var items = new JsonArray();
        foreach (var it in Plan(find, repl, matchCase, doTxt, numbering))
        {
            items.Add(new JsonObject
            {
                ["name"] = it.Name,
                ["new"] = it.New,
                ["status"] = it.Status,
                ["count"] = it.Count,
            });
        }
        return new JsonObject { ["items"] = items };
    }

    public JsonObject Apply(string find, string repl, bool matchCase, bool doTxt, string numbering)
    {
        if (find.Length == 0 && numbering.Length == 0) throw new ArgumentException("nothing to find");
        if (_files.Count == 0) throw new InvalidOperationException("no files selected");

        int renamed = 0, textDone = 0, skipped = 0;
        var errors = new JsonArray();

        foreach (var it in Plan(find, repl, matchCase, doTxt, numbering))
        {
            var path = Path.Combine(it.Dir, it.Name);
            if (it.NewText != null)
            {
                try
                {
                    System.IO.File.WriteAllBytes(path, EncodeText(it.NewText, _txt[path].Enc));
                    textDone++;
                }
                catch (Exception e)
                {
                    errors.Add($"{it.Name}: {e.Message}");
                }
            }
            if (it.Status == "ok")
            {
                try
                {

                    System.IO.File.Move(path, Path.Combine(it.Dir, it.New));
                    renamed++;
                }
                catch (Exception e)
                {
                    errors.Add($"{it.Name}: {e.Message}");
                }
            }
            else if (it.Status is "invalid" or "conflict")
            {
                skipped++;
            }
        }

        return new JsonObject
        {
            ["renamed"] = renamed,
            ["text"] = textDone,
            ["skipped"] = skipped,
            ["errors"] = errors,
        };
    }

    private static (string Stem, string Ext) SplitExt(string name)
    {
        int i = name.LastIndexOf('.');
        return i <= 0 ? (name, "") : (name[..i], name[i..]);
    }

    internal static bool IsReservedStem(string stem) => Reserved.Contains(stem);

    private static bool ValidName(string name)
    {
        if (name.Length == 0 || name != name.Trim() || name.EndsWith('.')) return false;
        if (InvalidChars.IsMatch(name)) return false;
        return !Reserved.Contains(SplitExt(name).Stem);
    }

    private static readonly UTF8Encoding Utf8Strict = new(false, true);
    private static readonly UTF8Encoding Utf8Plain = new(false);

    private static Encoding Strict(int codePage) =>
        Encoding.GetEncoding(codePage, EncoderFallback.ExceptionFallback, DecoderFallback.ExceptionFallback);

    private static (string Text, string Enc) DecodeText(byte[] d)
    {
        if (d.Length >= 3 && d[0] == 0xEF && d[1] == 0xBB && d[2] == 0xBF)
            return (Utf8Plain.GetString(d, 3, d.Length - 3), "utf-8-sig");
        if (d.Length >= 2 && d[0] == 0xFF && d[1] == 0xFE)
            return (Encoding.Unicode.GetString(d, 2, d.Length - 2), "utf-16le");
        if (d.Length >= 2 && d[0] == 0xFE && d[1] == 0xFF)
            return (Encoding.BigEndianUnicode.GetString(d, 2, d.Length - 2), "utf-16be");
        try { return (Utf8Strict.GetString(d), "utf-8"); }
        catch (DecoderFallbackException) { }
        try { return (Strict(1252).GetString(d), "cp1252"); }
        catch (DecoderFallbackException) { }
        return (Encoding.Latin1.GetString(d), "latin-1");
    }

    private static byte[] WithBom(byte[] bom, byte[] body)
    {
        var r = new byte[bom.Length + body.Length];
        bom.CopyTo(r, 0);
        body.CopyTo(r, bom.Length);
        return r;
    }

    private static byte[] EncodeText(string text, string enc) => enc switch
    {
        "utf-8-sig" => WithBom(new byte[] { 0xEF, 0xBB, 0xBF }, Utf8Plain.GetBytes(text)),
        "utf-16le" => WithBom(new byte[] { 0xFF, 0xFE }, Encoding.Unicode.GetBytes(text)),
        "utf-16be" => WithBom(new byte[] { 0xFE, 0xFF }, Encoding.BigEndianUnicode.GetBytes(text)),
        "utf-8" => Utf8Plain.GetBytes(text),
        "cp1252" => Strict(1252).GetBytes(text),
        _ => Strict(28591).GetBytes(text),
    };
}
