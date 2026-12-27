using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Linq;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using Microsoft.Win32;
using static Ui;

/// <summary>
/// One game's page on roblox.com, signed in as a saved account. Its Play button starts Roblox's own app,
/// where the user can complete a security check. Nothing here sees or answers a check.
/// </summary>
internal sealed class PlayForm : Form
{
    const string Link = "roblox-player:", Cookie = ".ROBLOSECURITY";
    readonly WebView2 view = new WebView2 { Dock = DockStyle.Fill };
    readonly string folder;
    readonly Account account;
    readonly Uri page;
    readonly Action<string> start;
    bool finished, closing;

    /// <summary>Whether Play was pressed and the Roblox app opened.</summary>
    public bool Played { get; private set; }
    /// <summary>The session the page ended with. Roblox can replace it while the page is open.</summary>
    public string Session { get; private set; }
    public Exception Error { get; private set; }

    /// <param name="start">Opens the Roblox app with a link that signs it in once. Never log the link.</param>
    public PlayForm(string folder, Account account, Uri page, Action<string> start)
    {
        this.folder = folder;
        this.account = account;
        this.page = page;
        this.start = start;
        Text = Title(T("opening Roblox", "กำลังเปิด Roblox"));
        StartPosition = FormStartPosition.CenterParent;
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(980, 740);
        ShowInTaskbar = MinimizeBox = false;
        Controls.Add(view);
        Controls.Add(new Label {
            Text = T("Press Play, then complete the check in the Roblox app. " + account.Username + " joins in EasyAFK by itself.",
                "กด Play แล้วทำขั้นตอนตรวจสอบในแอป Roblox ให้เสร็จ จากนั้น " + account.Username + " จะเข้าเกมใน EasyAFK โดยอัตโนมัติ"),
            Font = new Font("Leelawadee UI", 10), Dock = DockStyle.Bottom, Height = 48, Padding = new Padding(10, 0, 10, 0),
            TextAlign = ContentAlignment.MiddleLeft, AutoEllipsis = true
        });
        Shown += async (s, e) => {
            // The browser is in front when the dashboard asks for this window.
            TopMost = true; Activate(); TopMost = false;
            await Open();
        };
        FormClosing += (s, e) => closing = true;
        FormClosed += (s, e) => view.Dispose();
    }

    public static Uri Game(long place) => new Uri("https://www.roblox.com/games/" + place);

    /// <summary>Without the app, Play would do nothing at all: Edge only reports links that Windows knows.</summary>
    public static void RequireRoblox()
    {
        using (var app = Registry.ClassesRoot.OpenSubKey(Link.TrimEnd(':') + @"\shell\open\command"))
            if (app == null) throw new InvalidOperationException(T("Install the Roblox app from roblox.com first.", "โปรดติดตั้งแอป Roblox จาก roblox.com ก่อน"));
    }

    /// <summary>Start the installed Roblox app.</summary>
    public static void StartRoblox(string link)
    {
        try { using (Process.Start(new ProcessStartInfo(link) { UseShellExecute = true })) { } }
        catch (Win32Exception e) { throw new InvalidOperationException(T("Could not open the Roblox app. Install it again from roblox.com.",
            "เปิดแอป Roblox ไม่ได้ โปรดติดตั้งอีกครั้งจาก roblox.com"), e); }
    }

    string Title(string where) => T("Security check for ", "ตรวจสอบความปลอดภัยของ ") + account.Username + " · " + where;

    // This window is signed in, so it stays on Roblox.
    bool IsRoblox(string address) => Uri.TryCreate(address, UriKind.Absolute, out var uri) && uri.Scheme == page.Scheme
        && (uri.Host == page.Host || uri.Host == "roblox.com" || uri.Host.EndsWith(".roblox.com", StringComparison.Ordinal));

    async Task Open()
    {
        try
        {
            EmbeddedBrowser.Prepare(folder);
            var environment = await CoreWebView2Environment.CreateAsync(null, folder);
            var options = environment.CreateCoreWebView2ControllerOptions();
            options.IsInPrivateModeEnabled = true;
            await view.EnsureCoreWebView2Async(environment, options);
            var core = view.CoreWebView2;
            core.Settings.IsPasswordAutosaveEnabled = core.Settings.IsGeneralAutofillEnabled = false;
            core.SourceChanged += (s, e) => Text = Title(new Uri(core.Source).Host);
            core.NavigationStarting += (s, e) => e.Cancel = !IsRoblox(e.Uri) && !e.Uri.StartsWith(Link, StringComparison.OrdinalIgnoreCase);
            core.NewWindowRequested += (s, e) => e.Handled = true;
            core.LaunchingExternalUriScheme += async (s, e) => {
                e.Cancel = true; // Without this, Edge asks before opening the app.
                if (e.Uri.StartsWith(Link, StringComparison.OrdinalIgnoreCase) && IsRoblox(e.InitiatingOrigin)) await Play(e.Uri);
            };
            // A browser from the last window may still be closing with its account signed in.
            core.CookieManager.DeleteAllCookies();
            var cookie = core.CookieManager.CreateCookie(Cookie, account.Session, page.Host == "www.roblox.com" ? ".roblox.com" : page.Host, "/");
            cookie.IsHttpOnly = true;
            cookie.IsSecure = page.Scheme == "https";
            core.CookieManager.AddOrUpdateCookie(cookie);
            core.Navigate(page.AbsoluteUri);
        }
        catch (Exception e) { Fail(e); }
    }

    async Task Play(string link)
    {
        if (finished) return;
        finished = true;
        try
        {
            start(link);
            var cookies = await view.CoreWebView2.CookieManager.GetCookiesAsync(page.AbsoluteUri);
            Session = cookies.FirstOrDefault(c => c.Name == Cookie)?.Value;
            Played = true;
            if (!closing) DialogResult = DialogResult.OK;
        }
        catch (Exception e) { Fail(e); }
    }

    void Fail(Exception e)
    {
        if (closing || IsDisposed) return; // Closing the window interrupts whatever was running.
        Error = e is WebView2RuntimeNotFoundException
            ? new InvalidOperationException(T("Install Microsoft Edge WebView2 Runtime to open Roblox here.",
                "ติดตั้ง Microsoft Edge WebView2 Runtime เพื่อเปิด Roblox ที่นี่"), e) : e;
        DialogResult = DialogResult.Abort;
    }
}
