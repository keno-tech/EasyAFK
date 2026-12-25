using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;

/// <summary>
/// Tests windows/Updater.cs against a local server with a throwaway key, and windows/RobloxLog.cs.
/// "live VERSION" instead downloads the published release and checks it with the real key.
/// </summary>
static class Tests
{
    static readonly RSA Key = RSA.Create(new RSACng2048().Parameters);
    static readonly Dictionary<string, byte[]> Files = new Dictionary<string, byte[]>();
    static int failed;

    /// <summary>A new key, made the same way on both runtimes.</summary>
    sealed class RSACng2048
    {
        public readonly RSAParameters Parameters;
        public RSACng2048() { using (var rsa = RSA.Create()) { rsa.KeySize = 2048; Parameters = rsa.ExportParameters(true); } }
    }

    static int Main(string[] args)
    {
        if (args.FirstOrDefault() == "wait") { Thread.Sleep(20000); return 0; } // Plays the running app.
        if (args.FirstOrDefault() == "live") return Live(args[1]).GetAwaiter().GetResult();
        Run().GetAwaiter().GetResult();
        ReadLogs();
        Console.WriteLine(failed == 0 ? "OK" : failed + " FAILED");
        return failed == 0 ? 0 : 1;
    }

    static void Check(bool ok, string what)
    {
        if (!ok) failed++;
        Console.WriteLine((ok ? "ok   " : "FAIL ") + what);
    }

    static async Task Refused(Func<Task> run, string what)
    {
        try { await run(); Check(false, what); }
        catch (Exception e) when (!(e is NullReferenceException)) { Check(true, what); }
    }

    static string Hash(byte[] data)
    {
        using (var sha = SHA256.Create()) return BitConverter.ToString(sha.ComputeHash(data)).Replace("-", "").ToLowerInvariant();
    }

    static string Sign(string version, string hash, RSA key = null) => version + " " + hash + " " + Convert.ToBase64String((key ?? Key).SignData(
        Encoding.ASCII.GetBytes("EasyAFK for Windows " + version + " " + hash), HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1)) + "\n";

    static void Publish(string version, byte[] app, string update = null)
    {
        Files["/latest/download/update.txt"] = Encoding.ASCII.GetBytes(update ?? Sign(version, Hash(app)));
        Files["/download/v" + version + "-windows.1/EasyAFKSetup.exe"] = app;
    }

    static string Serve()
    {
        var port = new Random().Next(20000, 40000);
        var server = new HttpListener();
        server.Prefixes.Add("http://127.0.0.1:" + port + "/");
        server.Start();
        new Thread(() => {
            while (true) {
                var c = server.GetContext();
                bool found = Files.TryGetValue(c.Request.Url.AbsolutePath, out var data);
                c.Response.StatusCode = found ? 200 : 404;
                if (found) c.Response.OutputStream.Write(data, 0, data.Length);
                c.Response.Close();
            }
        }) { IsBackground = true }.Start();
        return "http://127.0.0.1:" + port + "/";
    }

    static async Task Run()
    {
        string url = Serve(), modulus = Convert.ToBase64String(Key.ExportParameters(false).Modulus);
        string root = Path.Combine(Path.GetTempPath(), "easyafk-update-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        string exe = Path.Combine(root, "EasyAFKSetup.exe");
        Func<string, Updater> at = version => new Updater(root, exe, new Version(version), url, modulus);
        byte[] first = Encoding.ASCII.GetBytes("first"), second = Encoding.ASCII.GetBytes("second");
        try {
            await Refused(() => at("1.0.0").Find(), "a release without update information is skipped");
            Publish("1.10.0", second);
            Check((await at("1.9.0.0").Find())?.Version.ToString() == "1.10.0", "a newer version is found");
            Check(await at("1.10.0.0").Find() == null, "the same version is not an update");
            Check(await at("2.0.0").Find() == null, "an older release is never installed");

            File.WriteAllBytes(exe, first);
            await at("1.9.0").Install(await at("1.9.0").Find());
            Check(File.ReadAllBytes(exe).SequenceEqual(second) && File.ReadAllBytes(exe + ".old").SequenceEqual(first), "the update takes the place of the old version");
            at("1.10.0").Undo();
            Check(File.ReadAllBytes(exe).SequenceEqual(first), "it can be undone");
            await at("1.9.0").Install(await at("1.9.0").Find());
            at("1.10.0").Clean();
            Check(Directory.GetFiles(root).Length == 1, "nothing is left behind");
            File.Delete(exe);
            await at("1.9.0").Install(await at("1.9.0").Find());
            Check(File.Exists(exe), "a first installation works too");
            Check(!at("1.9.0").InstalledIsNewer(), "a file without a version is not newer");

            var good = await at("1.9.0").Find();
            Files["/download/v1.10.0-windows.1/EasyAFKSetup.exe"] = Encoding.ASCII.GetBytes("changed");
            File.WriteAllBytes(exe, first);
            await Refused(() => at("1.9.0").Install(good), "a changed download is refused");
            Check(File.ReadAllBytes(exe).SequenceEqual(first), "and the installed version is untouched");
            using (var other = RSA.Create(new RSACng2048().Parameters)) Publish("1.11.0", second, Sign("1.11.0", Hash(second), other));
            await Refused(() => at("1.9.0").Find(), "another key is refused");
            Publish("1.11.0", second, Sign("1.10.0", Hash(second)).Replace("1.10.0", "1.11.0"));
            await Refused(() => at("1.9.0").Find(), "an old signature on a new version is refused");
            foreach (var bad in new[] { "", "<html>", "1.11.0 " + Hash(second), "1.11.0 " + Hash(second) + " " + new string('A', 101), new string('x', 10000) }) {
                Publish("1.11.0", second, bad);
                await Refused(() => at("1.9.0").Find(), "nonsense is refused (" + bad.Length + ")");
            }
            await Refused(() => new Updater(root, exe, new Version(1, 0), "http://127.0.0.1:1/", modulus).Find(), "being offline is an error the app can skip");
            Publish("1.12.0", second);
            File.WriteAllText(Path.Combine(root, "no-updates.txt"), "");
            Check(await at("1.9.0").Find() == null, "updates can be turned off");
            File.Delete(Path.Combine(root, "no-updates.txt"));
            if (Path.DirectorySeparatorChar == '\\') await WhileRunning(at, exe, second);
        }
        finally { Directory.Delete(root, true); }
    }

    static void ReadLogs()
    {
        string folder = Path.Combine(Path.GetTempPath(), "easyafk-log-" + Guid.NewGuid().ToString("N"));
        Check(!new RobloxLog(folder).Joined(1), "no Roblox app means no joins");
        Directory.CreateDirectory(folder);
        try {
            string first = Path.Combine(folder, "0.1_Player_a_last.log");
            Func<long, string> line = user => "x [FLog::GameJoinLoadTime] Report game_join_loadtime: placeid:7, userid:" + user + ", universeid:9, \n";
            File.WriteAllText(first, line(11));
            var log = new RobloxLog(folder);
            Check(!log.Joined(11), "earlier joins do not count");
            using (var app = new StreamWriter(new FileStream(first, FileMode.Append, FileAccess.Write, FileShare.Read)) { AutoFlush = true }) {
                app.Write("userid:33\n" + line(22));
                Check(log.Joined(22) && !log.Joined(33), "a join is seen while the app has its log open");
                string growing = line(1234);
                int cut = growing.IndexOf("1234") + 2;
                app.Write(growing.Substring(0, cut));
                Check(!log.Joined(12), "half a line is not another account");
                app.Write(growing.Substring(cut));
                Check(log.Joined(1234) && log.Joined(22), "the whole line counts, and earlier ones still do");
            }
            File.WriteAllText(Path.Combine(folder, "0.1_Player_b_last.log"), line(44));
            Check(log.Joined(44), "a new log is read too");
        }
        finally { Directory.Delete(folder, true); }
    }

    /// <summary>Windows only: replace a program that is running, as the app does with itself.</summary>
    static async Task WhileRunning(Func<string, Updater> at, string exe, byte[] second)
    {
        File.Delete(exe);
        File.Copy(typeof(Tests).Assembly.Location, exe);
        using (var app = Process.Start(new ProcessStartInfo(exe, "wait") { UseShellExecute = false })) {
            await Task.Delay(700);
            Check(!app.HasExited, "the old version is running");
            Check(at("0.9.0").InstalledIsNewer() && !at("1.0.0").InstalledIsNewer(), "an old download knows that a newer version is installed");
            await at("1.9.0").Install(await at("1.9.0").Find());
            Check(!app.HasExited && File.ReadAllBytes(exe).SequenceEqual(second), "a running version is replaced");
            at("1.12.0").Clean();
            Check(File.Exists(exe + ".old"), "it stays until it has closed");
            app.Kill();
            app.WaitForExit();
            await Task.Delay(300);
            at("1.12.0").Clean();
            Check(!File.Exists(exe + ".old"), "and is removed afterwards");
        }
    }

    static async Task<int> Live(string version)
    {
        string root = Path.Combine(Path.GetTempPath(), "easyafk-live-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(root);
        try {
            var updater = new Updater(root, Path.Combine(root, "EasyAFKSetup.exe"), new Version(0, 0, 1));
            var release = await updater.Find();
            await updater.Install(release);
            Console.WriteLine("Published version " + release.Version + ", signature and download are right.");
            return release.Version.ToString() == version ? 0 : 1;
        }
        finally { Directory.Delete(root, true); }
    }
}
