using System;
using System.Collections.Concurrent;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using static Ui;

/// <summary>Load WebView2 from inside the executable, so EasyAFK stays a single file.</summary>
internal static class EmbeddedBrowser
{
    static readonly ConcurrentDictionary<string, Lazy<Assembly>> Loaded = new ConcurrentDictionary<string, Lazy<Assembly>>();
    static bool ready;

    // Load each library once. A second copy would have its own, incompatible types.
    public static void Register() => AppDomain.CurrentDomain.AssemblyResolve += (s, e) =>
        Loaded.GetOrAdd(new AssemblyName(e.Name).Name + ".dll", name => new Lazy<Assembly>(() =>
        {
            byte[] data = Read(name);
            return data == null ? null : Assembly.Load(data);
        })).Value;

    static byte[] Read(string name)
    {
        using (var from = Assembly.GetExecutingAssembly().GetManifestResourceStream(name))
        using (var to = new MemoryStream())
        {
            if (from == null) return null;
            from.CopyTo(to);
            return to.ToArray();
        }
    }

    /// <summary>The native loader has to be a file. Write it once per run, before it is loaded.</summary>
    public static void Prepare(string folder)
    {
        if (ready) return;
        string arch = RuntimeInformation.ProcessArchitecture.ToString().ToLowerInvariant();
        byte[] loader = Read("WebView2Loader." + arch + ".dll") ?? throw new PlatformNotSupportedException(T("Browser sign-in needs 64-bit Windows.", "การเข้าสู่ระบบในเบราว์เซอร์ต้องใช้ Windows แบบ 64 บิต"));
        Directory.CreateDirectory(folder);
        File.WriteAllBytes(Path.Combine(folder, "WebView2Loader.dll"), loader);
        CoreWebView2Environment.SetLoaderDllFolderPath(folder);
        ready = true;
    }
}

/// <summary>Roblox's own sign-in page. EasyAFK only reads the session it ends with, not the password.</summary>
internal sealed class SignInForm : Form
{
    readonly WebView2 view = new WebView2 { Dock = DockStyle.Fill };
    readonly Timer timer = new Timer { Interval = 1000 };
    readonly string folder;
    string rejected;

    public Account Account { get; private set; }
    public Exception Error { get; private set; }

    public SignInForm(string folder)
    {
        this.folder = folder;
        Text = T("Sign in to Roblox", "เข้าสู่ระบบ Roblox");
        StartPosition = FormStartPosition.CenterParent;
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(880, 740);
        ShowInTaskbar = MinimizeBox = false;
        Controls.Add(view);
        Shown += async (s, e) => {
            // The browser is in front when the dashboard asks for this window.
            TopMost = true; Activate(); TopMost = false;
            await Open();
        };
        timer.Tick += async (s, e) => await Check();
        FormClosed += (s, e) => { timer.Dispose(); view.Dispose(); };
    }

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
            // Show the address, so a page that is not Roblox can be recognized.
            core.SourceChanged += (s, e) => Text = T("Sign in to Roblox · ", "เข้าสู่ระบบ Roblox · ") + new Uri(core.Source).GetLeftPart(UriPartial.Path);
            // A browser from the previous sign-in may still be closing with its account signed in.
            core.CookieManager.DeleteAllCookies();
            core.Navigate("https://www.roblox.com/login");
            timer.Start();
        }
        catch (Exception e) { Fail(e); }
    }

    async Task Check()
    {
        timer.Stop();
        try
        {
            var cookies = await view.CoreWebView2.CookieManager.GetCookiesAsync("https://www.roblox.com/");
            string session = cookies.FirstOrDefault(c => c.Name == ".ROBLOSECURITY")?.Value;
            if (!string.IsNullOrEmpty(session) && session != rejected)
            {
                try
                {
                    Account = await RobloxSession.Identify(session);
                    if (!IsDisposed) DialogResult = DialogResult.OK;
                    return;
                }
                // Not signed in yet, for example while a verification step is open.
                catch (SessionRejectedException) { rejected = session; }
            }
            if (!IsDisposed) timer.Start();
        }
        catch (Exception e) { Fail(e); }
    }

    void Fail(Exception e)
    {
        if (IsDisposed) return; // Closing the window interrupts whatever was running.
        Error = e is WebView2RuntimeNotFoundException
            ? new InvalidOperationException(T("Install Microsoft Edge WebView2 Runtime to sign in here.", "ติดตั้ง Microsoft Edge WebView2 Runtime เพื่อเข้าสู่ระบบที่นี่"), e)
            : e is TaskCanceledException ? new HttpRequestException(T("Roblox did not answer in time. Try again.", "Roblox ไม่ตอบสนองภายในเวลาที่กำหนด ลองอีกครั้ง"), e) : e;
        DialogResult = DialogResult.Abort;
    }
}
