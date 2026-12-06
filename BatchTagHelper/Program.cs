using System.Collections.Concurrent;
using System.Text;
using System.Text.Json.Nodes;

namespace BatchTagHelper;

internal static class Program
{
    private static readonly object WriteLock = new();
    private static TextWriter _out = null!;
    private static readonly ConcurrentDictionary<long, CancellationTokenSource> Jobs = new();
    private static readonly RenameEngine Rename = new();

    public static int Main()
    {
        Encoding.RegisterProvider(CodePagesEncodingProvider.Instance);
        var utf8 = new UTF8Encoding(false);
        var input = new StreamReader(Console.OpenStandardInput(), utf8);
        _out = new StreamWriter(Console.OpenStandardOutput(), utf8) { AutoFlush = true, NewLine = "\n" };

        Converter.Initialize();
        Send(new JsonObject { ["event"] = "ready" });

        string? line;
        while ((line = input.ReadLine()) != null)
        {
            if (line.Length == 0) continue;

            JsonObject req;
            try { req = JsonNode.Parse(line)!.AsObject(); }
            catch { continue; }

            long id = req["id"]?.GetValue<long>() ?? 0;
            string cmd = req["cmd"]?.GetValue<string>() ?? "";

            if (cmd == "convert")
            {
                var cts = new CancellationTokenSource();
                Jobs[id] = cts;
                _ = Task.Run(() =>
                {
                    try
                    {
                        var res = Converter.Run(id, req, cts.Token, Send);
                        res["id"] = id;
                        res["ok"] = true;
                        Send(res);
                    }
                    catch (Exception e)
                    {
                        SendError(id, e);
                    }
                    finally
                    {
                        Jobs.TryRemove(id, out _);
                    }
                });
                continue;
            }

            try
            {
                var res = Handle(cmd, req) ?? new JsonObject();
                res["id"] = id;
                res["ok"] = true;
                Send(res);
            }
            catch (Exception e)
            {
                SendError(id, e);
            }
        }

        foreach (var cts in Jobs.Values)
        {
            try { cts.Cancel(); } catch {  }
        }
        return 0;
    }

    private static JsonObject? Handle(string cmd, JsonObject req)
    {
        switch (cmd)
        {
            case "ping":
                return new JsonObject { ["pong"] = true };

            case "scanFolder":
                return Rename.Scan(Req.Str(req, "folder"));
            case "removeFiles":
                return Rename.Remove(req["indices"]!.AsArray());
            case "clearFiles":
                return Rename.Clear();
            case "addFiles":
                return Rename.AddFiles(req["paths"]!.AsArray());
            case "plan":
                return Rename.PlanJson(Req.Str(req, "find"), Req.Str(req, "repl"),
                    Req.Bool(req, "matchCase"), Req.Bool(req, "doTxt"), Req.StrOr(req, "numbering"));
            case "applyPlan":
                return Rename.Apply(Req.Str(req, "find"), Req.Str(req, "repl"),
                    Req.Bool(req, "matchCase"), Req.Bool(req, "doTxt"), Req.StrOr(req, "numbering"));

            case "readTags":
                return TagOps.Read(Req.Str(req, "path"));
            case "writeTags":
                TagOps.Write(Req.Str(req, "path"), req["changes"]!.AsObject());
                return null;
            case "deleteAllTags":
                TagOps.DeleteAll(Req.Str(req, "path"));
                return null;
            case "describe":
                return TagOps.Describe(Req.Str(req, "path"));
            case "renameFromTags":
                return TagOps.RenameFromTags(req["paths"]!.AsArray());

            case "cancel":
                long target = req["target"]?.GetValue<long>() ?? 0;
                if (Jobs.TryGetValue(target, out var cts))
                {
                    try { cts.Cancel(); } catch {  }
                }
                return null;

            default:
                throw new InvalidOperationException("unknown command: " + cmd);
        }
    }

    public static void Send(JsonObject msg)
    {
        string text = msg.ToJsonString();
        lock (WriteLock)
        {
            _out.WriteLine(text);
        }
    }

    private static void SendError(long id, Exception e)
    {
        Send(new JsonObject { ["id"] = id, ["ok"] = false, ["error"] = e.Message });
    }
}

internal static class Req
{
    public static string Str(JsonObject o, string key) =>
        o[key]?.GetValue<string>() ?? throw new ArgumentException("missing field: " + key);

    public static string StrOr(JsonObject o, string key) => o[key]?.GetValue<string>() ?? "";

    public static bool Bool(JsonObject o, string key) => o[key]?.GetValue<bool>() ?? false;

    public static int? IntOrNull(JsonObject o, string key) =>
        o[key] is JsonValue v ? v.GetValue<int>() : null;
}
