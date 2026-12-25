using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;

/// <summary>Which accounts got into a game in the Roblox app since this was created. Keeps nothing else.</summary>
internal sealed class RobloxLog
{
    static readonly Regex Entered = new Regex(@"game_join_loadtime:[^\n]*\buserid:([0-9]+)");
    readonly string folder;
    readonly Dictionary<string, long> read;
    readonly HashSet<long> joined = new HashSet<long>();

    public static string Folder => Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Roblox", "logs");

    public RobloxLog(string folder)
    {
        this.folder = folder;
        read = Files().ToDictionary(f => f, Length);
    }

    IEnumerable<string> Files() => Directory.Exists(folder) ? Directory.GetFiles(folder, "*_Player_*.log") : new string[0];

    // Opened rather than listed, because Windows updates the listed size of an open file late.
    static FileStream Open(string path) => new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);

    static long Length(string path)
    {
        try { using (var file = Open(path)) return file.Length; }
        catch (Exception e) when (e is IOException || e is UnauthorizedAccessException) { return 0; }
    }

    public bool Joined(long userId)
    {
        foreach (string path in Files())
        {
            try { Read(path); }
            catch (Exception e) when (e is IOException || e is UnauthorizedAccessException) { } // Roblox deletes old logs.
        }
        return joined.Contains(userId);
    }

    void Read(string path)
    {
        read.TryGetValue(path, out long start);
        using (var file = Open(path))
        using (var data = new MemoryStream())
        {
            if (file.Length <= start) return;
            file.Seek(start, SeekOrigin.Begin);
            file.CopyTo(data);
            byte[] text = data.ToArray();
            int whole = Array.LastIndexOf(text, (byte)'\n') + 1; // The last line may still be growing.
            read[path] = start + whole;
            foreach (Match match in Entered.Matches(Encoding.ASCII.GetString(text, 0, whole)))
                if (long.TryParse(match.Groups[1].Value, out long user)) joined.Add(user);
        }
    }
}
