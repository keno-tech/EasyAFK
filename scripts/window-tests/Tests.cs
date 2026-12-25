using System;
using System.IO;
using System.Net;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

/// <summary>Opens windows/Play.cs on a fake Roblox page. Windows only. Never contacts Roblox or starts its app.</summary>
static class Tests
{
    const string Protocol = @"Software\Classes\roblox-player";
    static int failed;

    static void Check(bool ok, string what)
    {
        if (!ok) failed++;
        Console.WriteLine((ok ? "ok   " : "FAIL ") + what);
    }

    [STAThread]
    static int Main()
    {
        EmbeddedBrowser.Register();
        // Edge only reports links that Windows has an app for, and remembers which those are. Never runs it.
        bool added = Registry.ClassesRoot.OpenSubKey("roblox-player") == null;
        try {
            if (added) {
                try { PlayForm.RequireRoblox(); Check(false, "a missing app is noticed"); }
                catch (InvalidOperationException) { Check(true, "a missing app is noticed"); }
                using (var key = Registry.CurrentUser.CreateSubKey(Protocol)) {
                    key.SetValue("URL Protocol", "");
                    using (var command = key.CreateSubKey(@"shell\open\command")) command.SetValue("", "cmd.exe /c exit");
                }
            }
            Run();
        }
        finally { if (added) Registry.CurrentUser.DeleteSubKeyTree(Protocol); }
        Console.WriteLine(failed == 0 ? "OK" : failed + " FAILED");
        return failed == 0 ? 0 : 1;
    }

    /// <summary>Show the window until it closes itself, or for the given time.</summary>
    static void Show(PlayForm form, int limit = 60000)
    {
        using (var timer = new System.Windows.Forms.Timer { Interval = limit, Enabled = true }) {
            timer.Tick += (s, e) => { timer.Stop(); form.Close(); };
            form.ShowDialog();
        }
    }

    static void Run()
    {
        PlayForm.RequireRoblox();
        string sent = null, link = null;
        var page = new Uri("http://127.0.0.1:" + new Random().Next(20000, 40000) + "/games/777");
        var server = new HttpListener();
        server.Prefixes.Add(page.GetLeftPart(UriPartial.Authority) + "/");
        server.Start();
        new Thread(() => {
            while (true) {
                var c = server.GetContext();
                if (c.Request.Url.AbsolutePath == page.AbsolutePath) {
                    sent = c.Request.Headers["Cookie"];
                    c.Response.Headers.Add("Set-Cookie", ".ROBLOSECURITY=replaced; Path=/; HttpOnly");
                }
                // Leaving Roblox is refused, so the page is still there to press Play. Leaving waits for the page to
                // load, or that alone would stop it.
                byte[] body = Encoding.UTF8.GetBytes("<title>game</title><body><script>onload=()=>setTimeout(()=>{location='http://localhost:1/away';"
                    + "setTimeout(()=>{let f=document.createElement('iframe');f.src='roblox-player:1+cookie:'+document.cookie.includes('ROBLOSECURITY');"
                    + "document.body.append(f)},1500)},300)</script>");
                c.Response.ContentType = "text/html";
                c.Response.OutputStream.Write(body, 0, body.Length);
                c.Response.Close();
            }
        }) { IsBackground = true }.Start();

        string folder = Path.Combine(Path.GetTempPath(), "easyafk-window-" + Guid.NewGuid().ToString("N"));
        var account = new Account { UserId = 11, Username = "Alice", Session = "saved" };
        using (var form = new PlayForm(folder, account, page, value => link = value)) {
            Show(form);
            Check(form.Error == null, "the page opens" + (form.Error == null ? "" : ": " + form.Error));
            Check(sent != null && sent.Contains(".ROBLOSECURITY=saved"), "it is signed in as the account");
            Check(link == "roblox-player:1+cookie:false", "Play opens the app, and scripts cannot read the session: " + link);
            Check(form.Played, "the window closes after Play");
            Check(form.Session == "replaced", "a new session is noticed");
        }
        using (var form = new PlayForm(folder, account, page, value => throw new InvalidOperationException("no app"))) {
            Show(form);
            Check(!form.Played && form.Error?.Message == "no app", "an app that does not open is reported");
        }
        link = null;
        using (var form = new PlayForm(folder, account, page, value => link = value)) {
            Show(form, 50);
            Check(!form.Played && form.Error == null && link == null, "closing it while it loads only cancels: " + form.Error?.Message);
        }
    }
}
