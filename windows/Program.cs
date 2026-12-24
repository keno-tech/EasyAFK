using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Management;
using System.Net;
using System.Net.Http;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

internal sealed class Launcher : Form
{
    const string Url = "http://127.0.0.1:8765/";
    const string RequestPrefix = "request ";
    const string ImageBase = "https://cloud-images.ubuntu.com/wsl/releases/24.04/20240423/";
    // Folder, distribution and Linux user keep the original name so existing installs still open.
    static readonly string Root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Tonic");
    static readonly string Wsl = Path.Combine(Environment.SystemDirectory, "wsl.exe");
    static readonly string Exe = Path.Combine(Root, "EasyAFKSetup.exe");
    static readonly string Ready = Path.Combine(Root, "ready-v1");
    static readonly string Log = Path.Combine(Root, "setup.log");
    static readonly object LogLock = new object();
    readonly Label title = new Label(), info = new Label(), status = new Label();
    readonly Button action = new Button(), log = new Button();
    readonly ProgressBar progress = new ProgressBar();
    readonly AccountsPanel accounts;
    readonly AccountRequests requests;
    static readonly Updater updater = new Updater(Root, Exe, Assembly.GetExecutingAssembly().GetName().Version);
    readonly System.Windows.Forms.Timer updateTimer = new System.Windows.Forms.Timer { Interval = 6 * 60 * 60 * 1000 };
    bool updateChecked;
    int accountsHeight, infoHeight;
    Process server;
    string distro;
    bool busy, ready, closing, swap;

    [STAThread]
    static void Main(string[] args)
    {
        EmbeddedBrowser.Register();
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        bool updated = args.Contains(Updater.Updated);
        using (var mutex = new Mutex(false, @"Local\TonicDashboardSetup"))
        {
            bool first;
            // After an update, the previous version needs a moment to close.
            try { first = mutex.WaitOne(updated ? 30000 : 0); }
            catch (AbandonedMutexException) { first = true; }
            if (!first) { MessageBox.Show("EasyAFK is already open. Switch to its window, or open " + Url + " in your browser.", "EasyAFK"); return; }
            try { Directory.CreateDirectory(Root); Application.Run(new Launcher(updated)); }
            catch (Exception e) { if (!Rescue()) MessageBox.Show(e.Message, "EasyAFK setup"); }
        }
    }

    /// <summary>This version cannot open. A newer one may fix that, and nothing else would ever fetch it.</summary>
    static bool Rescue()
    {
        try {
            return Task.Run(async () => {
                var release = await updater.Find();
                if (release != null) await updater.Switch(release);
                return release != null;
            }).GetAwaiter().GetResult();
        }
        catch (Exception) { return false; } // The user sees the first error, which matters more.
    }

    Launcher(bool updated)
    {
        updateChecked = updated; // Never twice in a row, whatever the release says.
        Text = "EasyAFK for Windows " + Updater.Short(Assembly.GetExecutingAssembly().GetName().Version);
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.FixedSingle;
        MaximizeBox = false;
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(530, 326);
        BackColor = Color.FromArgb(17, 24, 39);
        ForeColor = Color.White;
        Font = new Font("Segoe UI", 10);
        Add(title, 26, 18, 484, 42, "Install EasyAFK");
        title.Font = new Font("Segoe UI", 19, FontStyle.Bold);
        Add(info, 28, 68, 474, 86, "Install a private Ubuntu environment with WSL 2, Docker Engine and EasyAFK. Allow 20 GB of free space and an internet connection. Windows may request administrator approval or a restart.");
        Add(status, 28, 162, 474, 51, "Setup never requests your Roblox login.");
        status.ForeColor = Color.FromArgb(174, 203, 232);
        Add(progress, 28, 221, 474, 7, "");
        Add(action, 28, 254, 168, 43, "Install");
        Add(log, 340, 254, 162, 43, "View setup log");
        var store = new AccountStore(Path.Combine(Root, "accounts.dat"));
        accounts = new AccountsPanel(store, Path.Combine(Root, "browser"), text => Report(text, 100)) {
            Location = new Point(28, 100), Visible = false
        };
        Controls.Add(accounts);
        requests = new AccountRequests(this, store, Path.Combine(Root, "browser"));
        store.Changed += () => Send("{\"changed\":true}");
        action.BackColor = Color.FromArgb(81, 224, 194);
        action.ForeColor = BackColor;
        action.Click += async (s, e) => { if (ready) Open(Url); else await Install(); };
        log.Click += (s, e) => {
            if (File.Exists(Log)) Process.Start(Path.Combine(Environment.SystemDirectory, "notepad.exe"), "\"" + Log + "\"");
        };
        log.Enabled = File.Exists(Log);
        updateTimer.Tick += async (s, e) => await AnnounceUpdate();
        Shown += (s, e) => {
            if (store.SetAside != null)
                MessageBox.Show(this, "Windows could not decrypt your saved accounts, so the list is empty. This happens if the file came from another PC or Windows user.\n\nThe old file was kept at " + store.SetAside, Text);
        };
        Shown += async (s, e) => { if (File.Exists(Ready) || (File.Exists(Exe) && Application.ExecutablePath.Equals(Exe, StringComparison.OrdinalIgnoreCase))) await Install(); };
        FormClosing += (s, e) => {
            if (busy && e.CloseReason == CloseReason.UserClosing) {
                e.Cancel = true;
                MessageBox.Show("Please let the current installation step finish.", Text);
                return;
            }
            if (ready && e.CloseReason == CloseReason.UserClosing && ClientsRunning() &&
                MessageBox.Show(this, "Closing EasyAFK also shuts down your running clients. Minimize it to keep them running.\n\nClose anyway?", Text,
                    MessageBoxButtons.OKCancel, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.OK) {
                e.Cancel = true;
                return;
            }
            closing = true;
            if (server != null && !server.HasExited) server.StandardInput.Close();
        };
    }

    void Add(Control c, int x, int y, int w, int h, string text)
    {
        c.SetBounds(x, y, w, h);
        c.Text = text;
        if (c is Button b) {
            b.FlatStyle = FlatStyle.Flat; b.FlatAppearance.BorderSize = 0;
            b.BackColor = Color.FromArgb(42, 57, 78); b.Cursor = Cursors.Hand;
        }
        Controls.Add(c);
    }

    static void Open(string path) => Process.Start(new ProcessStartInfo(path) { UseShellExecute = true });
    static void Record(string text)
    {
        lock (LogLock) File.AppendAllText(Log, text + Environment.NewLine);
    }

    void Report(string text, int percent)
    {
        if (closing) return;
        if (InvokeRequired) { BeginInvoke(new Action(() => Report(text, percent))); return; }
        status.Text = text;
        progress.Value = percent;
    }

    static string Resource(string name)
    {
        using (var f = Assembly.GetExecutingAssembly().GetManifestResourceStream(name))
        using (var r = new StreamReader(f)) return r.ReadToEnd().Replace("\r\n", "\n");
    }

    static ProcessStartInfo Quiet(string args) => new ProcessStartInfo(Wsl, args) {
        UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true,
        RedirectStandardOutput = true, RedirectStandardError = true, WorkingDirectory = Root
    };

    static int Run(string args, string script = null, bool record = true)
    {
        var start = Quiet(args);
        if (script != null) start.StandardOutputEncoding = start.StandardErrorEncoding = Encoding.UTF8;
        using (var p = new Process { StartInfo = start }) {
            DataReceivedEventHandler write = (s, e) => {
                if (record && !string.IsNullOrEmpty(e.Data)) Record(e.Data.Replace("\0", ""));
            };
            p.OutputDataReceived += write; p.ErrorDataReceived += write;
            p.Start(); p.BeginOutputReadLine(); p.BeginErrorReadLine();
            if (script != null) {
                var bytes = Encoding.UTF8.GetBytes(script);
                p.StandardInput.BaseStream.Write(bytes, 0, bytes.Length);
            }
            p.StandardInput.Close();
            p.WaitForExit();
            return p.ExitCode;
        }
    }

    string Linux(string user, string command) =>
        "-d " + distro + " -u " + user + " --cd / --exec " + command;

    void Shortcut()
    {
        if (!String.Equals(Application.ExecutablePath, Exe, StringComparison.OrdinalIgnoreCase) && !updater.InstalledIsNewer())
            File.Copy(Application.ExecutablePath, Exe, true);
        var desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        File.Delete(Path.Combine(desktop, "Tonic Dashboard.lnk")); // Shortcut from before the rename.
        dynamic link = shell.CreateShortcut(Path.Combine(desktop, "EasyAFK.lnk"));
        link.TargetPath = Exe;
        link.WorkingDirectory = Root;
        link.Description = "Open EasyAFK and manage local clients";
        link.Save();
    }

    static object Wmi(string query, string property)
    {
        using (var search = new ManagementObjectSearcher(query))
        using (var found = search.Get())
            return found.Cast<ManagementBaseObject>().Select(o => o[property]).FirstOrDefault();
    }

    /// <summary>Whether Windows can start WSL 2 now. "wsl --status" succeeds even when it cannot.</summary>
    static bool VirtualMachinesReady()
    {
        bool running = Equals(Wmi("SELECT HypervisorPresent FROM Win32_ComputerSystem", "HypervisorPresent"), true);
        // Windows reports the firmware setting only while its hypervisor is not running.
        if (!running && Environment.GetEnvironmentVariable("PROCESSOR_ARCHITECTURE") == "AMD64" &&
            Equals(Wmi("SELECT VirtualizationFirmwareEnabled FROM Win32_Processor", "VirtualizationFirmwareEnabled"), false))
            throw new Exception("Virtualization is turned off in this PC's BIOS, so Linux cannot start. Restart into the BIOS, turn on SVM Mode (AMD) or Intel Virtualization Technology, save, then open EasyAFK again.");
        return running && Equals(Wmi("SELECT InstallState FROM Win32_OptionalFeature WHERE Name='VirtualMachinePlatform'", "InstallState"), 1u);
    }

    bool WslReady()
    {
        if (!File.Exists(Wsl)) throw new Exception("WSL is missing. Update Windows and install WSL 2 first.");
        bool virtualMachines = VirtualMachinesReady();
        if (virtualMachines && Run("--status", null, false) == 0) return true;
        Report("Approve Windows Subsystem for Linux setup in the Windows prompt.", 7);
        using (var p = Process.Start(new ProcessStartInfo(Wsl, "--install --no-distribution") {
            UseShellExecute = true, Verb = "runas"
        })) {
            p.WaitForExit();
            if (p.ExitCode == 3010) return false;
            if (p.ExitCode != 0)
                throw new Exception("WSL installation failed. Check virtualization and Windows Update.");
        }
        // Turning on virtual machines takes effect after a restart.
        return virtualMachines && Run("--status", null, false) == 0;
    }

    void Import()
    {
        string name = Path.Combine(Root, "distro.txt");
        if (!File.Exists(name)) File.WriteAllText(name, "Tonic-" + Guid.NewGuid().ToString("N").Substring(0, 12));
        distro = File.ReadAllText(name).Trim();
        if (!Regex.IsMatch(distro, @"^Tonic-[0-9a-f]{12}$")) throw new Exception("Invalid distribution record.");
        string data = Path.Combine(Root, distro);
        if (File.Exists(Path.Combine(data, "ext4.vhdx"))) return;
        if (new DriveInfo(Path.GetPathRoot(Root)).AvailableFreeSpace < 20L * 1024 * 1024 * 1024)
            throw new Exception("Free at least 20 GiB on the Windows installation drive.");
        string arch = Environment.GetEnvironmentVariable("PROCESSOR_ARCHITECTURE");
        if (arch != "AMD64" && arch != "ARM64") throw new Exception("64-bit Windows is required.");
        string hash = arch == "AMD64" ? "2a790896740b14d637dbdc583cce1ba081ac53b9e9cdb46dc09a2f73abbd9934"
                                      : "e113b8c49af3ab49b992b8e29550fc921e689f211abc338176f8243786173a32";
        string archive = Path.Combine(Root, "ubuntu.tar.gz");
        string url = ImageBase + "ubuntu-noble-wsl-" + arch.ToLowerInvariant() + "-24.04lts.rootfs.tar.gz";
        Report("Downloading Ubuntu 24.04 from Canonical…", 10);
        using (var client = new HttpClient { Timeout = TimeSpan.FromMinutes(25) })
        using (var response = client.GetAsync(url, HttpCompletionOption.ResponseHeadersRead).GetAwaiter().GetResult())
        using (var input = response.EnsureSuccessStatusCode().Content.ReadAsStreamAsync().GetAwaiter().GetResult())
        using (var output = File.Create(archive)) {
            var buffer = new byte[131072]; int count, last = 0;
            while ((count = input.Read(buffer, 0, buffer.Length)) > 0) {
                output.Write(buffer, 0, count);
                int mb = (int)(output.Length >> 20);
                if (mb != last) { last = mb; Report("Downloading Ubuntu · " + mb + " MiB", Math.Min(32, 10 + mb / 15)); }
            }
        }
        using (var sha = SHA256.Create())
        using (var file = File.OpenRead(archive))
            if (BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "").ToLowerInvariant() != hash)
                throw new Exception("Ubuntu checksum mismatch. Installation stopped before import.");
        Report("Creating your private WSL 2 distribution…", 35);
        Directory.CreateDirectory(data);
        if (Run("--import " + distro + " \"" + data + "\" \"" + archive + "\" --version 2") != 0)
            throw new Exception("Ubuntu import failed. Restart Windows if WSL was just installed, then retry.");
        File.Delete(archive);
    }

    void StartDashboard()
    {
        Report("Starting the local dashboard…", 96);
        var started = new TaskCompletionSource<bool>();
        var start = Quiet("-d " + distro + " -u tonic --cd /home/tonic/Tonic --exec python3 -u /home/tonic/dashboard-host.py");
        start.StandardOutputEncoding = start.StandardErrorEncoding = Encoding.UTF8;
        server = new Process { StartInfo = start, EnableRaisingEvents = true };
        server.OutputDataReceived += (s, e) => {
            if (e.Data != null && e.Data.StartsWith("Dashboard ready at " + Url.TrimEnd('/'))) started.TrySetResult(true);
            else if (e.Data != null && e.Data.StartsWith(RequestPrefix) && !closing && IsHandleCreated)
                BeginInvoke(new Action(async () => Send(await requests.Answer(e.Data.Substring(RequestPrefix.Length)))));
        };
        server.ErrorDataReceived += (s, e) => { if (!string.IsNullOrEmpty(e.Data)) Record(e.Data); };
        server.Exited += (s, e) => {
            started.TrySetResult(false);
            if (!closing && IsHandleCreated) BeginInvoke(new Action(() => {
                if (ready && s == server) Failed("Dashboard stopped. Click Retry to start it again.");
            }));
        };
        server.Start(); server.BeginOutputReadLine(); server.BeginErrorReadLine();
        if (!started.Task.Wait(45000) || !started.Task.Result)
            throw new Exception("Dashboard failed to start. Check port 8765 and the setup log.");
        using (var client = new HttpClient(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false }) {
            Timeout = TimeSpan.FromSeconds(2)
        }) {
            for (int i = 0; i < 20; i++) {
                try {
                    string page = client.GetStringAsync(Url).GetAwaiter().GetResult();
                    // The pinned build can predate the rename.
                    if (page.Contains("<title>EasyAFK clients</title>") || page.Contains("<title>Tonic clients</title>")) return;
                }
                catch (HttpRequestException) { }
                catch (TaskCanceledException) { }
                Thread.Sleep(500);
            }
        }
        throw new Exception("Windows could not reach the dashboard. Check WSL localhost forwarding.");
    }

    /// <summary>Send one line to the Linux side. It carries sessions, so it is never logged.</summary>
    void Send(string line)
    {
        if (server == null || server.HasExited) return;
        var bytes = Encoding.UTF8.GetBytes(line + "\n");
        try {
            server.StandardInput.BaseStream.Write(bytes, 0, bytes.Length);
            server.StandardInput.BaseStream.Flush();
        }
        catch (Exception e) when (e is IOException || e is InvalidOperationException) { } // The dashboard just stopped.
    }

    bool ClientsRunning() =>
        Run(Linux("tonic", "/bin/bash -s"), "[ -n \"$(docker ps -q --filter label=tonic.dashboard=local)\" ]\n", false) == 0;

    /// <summary>Let Saver move idle clients out of memory. Clients still run without it.</summary>
    bool StartSwap()
    {
        long free = (new DriveInfo(Path.GetPathRoot(Root)).AvailableFreeSpace >> 30) - 15;
        if (free < 4) { Record("Encrypted swap is off. It needs at least 19 GiB of free disk space."); return false; }
        return Run(Linux("root", "/bin/bash -s on " + Math.Min(free, 24)), Resource("host-swap")) == 0 &&
            Run(Linux("root", "/bin/bash -s"), Resource("swap.sh")) == 0;
    }

    /// <summary>
    /// A script that writes the embedded files into the tonic user's home folder. Python reads them from
    /// the rest of the input, because bash reads a piped script one byte at a time.
    /// </summary>
    static string WriteFiles(IDictionary<string, string> files) => @"set -e
cd
rm -f client.sh session.py
python3 -c 'import json, sys
for name, text in json.load(sys.stdin.buffer).items():
    open(name, ""w"", encoding=""utf-8"", newline=""\n"").write(text)
import os; os.chmod(""easyafk-accounts"", 0o755)'
".Replace("\r\n", "\n") + new JavaScriptSerializer { MaxJsonLength = int.MaxValue }.Serialize(files);

    bool Setup()
    {
        int build;
        if (!int.TryParse((string)Registry.GetValue(@"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows NT\CurrentVersion", "CurrentBuildNumber", ""), out build) || build < 19045)
            throw new Exception("Use Windows 11 or Windows 10 version 22H2 with current WSL 2.");
        Record(DateTime.Now + " EasyAFK setup");
        Shortcut();
        Report("Checking Windows Subsystem for Linux…", 4);
        if (!WslReady()) return false;
        Import();
        Report("Starting Docker Engine. First setup installs Ubuntu packages.", 48);
        if (Run(Linux("root", "/bin/bash -s"), Resource("linux.sh")) != 0)
            throw new Exception("Linux prerequisites failed. See the setup log for details.");
        string revision = Regex.Match(Resource("setup.sh"), "revision=([0-9a-f]{40})").Groups[1].Value;
        if (!File.Exists(Ready) || Run(Linux("tonic", "/bin/bash -s"), "[ \"$(git -C ~/Tonic rev-parse HEAD)\" = " + revision + " ]\n", false) != 0 ||
            Run(Linux("tonic", "/usr/bin/docker image inspect tonic-local:dev"), null, false) != 0) {
            Report("Building EasyAFK and testing offline. This can take several minutes.", 68);
            File.Delete(Ready); // An interrupted update has to run again.
            if (Run(Linux("tonic", "/bin/bash -s"), Resource("setup.sh")) != 0)
                throw new Exception("EasyAFK build or offline test failed. Check the log and retry.");
        }
        // Written on every start, so the dashboard always matches this launcher.
        var files = Assembly.GetExecutingAssembly().GetManifestResourceNames()
            .Where(name => name.StartsWith("dashboard/")).ToDictionary(name => "Tonic/" + name, Resource);
        files["dashboard-host.py"] = Resource("host.py");
        files["easyafk-accounts"] = Resource("accounts.py");
        if (Run(Linux("tonic", "/bin/bash -s"), WriteFiles(files)) != 0)
            throw new Exception("Could not update the EasyAFK helper scripts. Check the log and retry.");
        Report("Turning on encrypted swap for idle clients…", 92);
        swap = StartSwap();
        StartDashboard();
        File.WriteAllText(Ready, distro);
        return true;
    }

    /// <summary>Move to the newest version before anything starts. Returns true if it is taking over.</summary>
    async Task<bool> UpdateSelf()
    {
        if (updateChecked) return false;
        updateChecked = true;
        try {
            updater.Clean();
            Report("Checking for a new version…", 1);
            var release = await updater.Find();
            if (release == null) return false;
            Report("Updating to EasyAFK " + release.Version + "…", 2);
            Record(DateTime.Now + " Updating to " + release.Version);
            await updater.Switch(release);
            return true;
        }
        catch (Exception e) { // Offline, for example. This version still works.
            Record("Update skipped: " + e.Message);
            return false;
        }
    }

    /// <summary>Tell people who leave EasyAFK open. Updating closes their clients, so they choose when.</summary>
    async Task AnnounceUpdate()
    {
        if (busy || !ready) return;
        try {
            var release = await updater.Find();
            if (release != null && ready) info.Text = "EasyAFK " + release.Version + " is ready. To get it, close and open EasyAFK.";
        }
        catch (Exception e) { Record("Update check failed: " + e.Message); }
    }

    async Task Install()
    {
        busy = true; action.Enabled = false; log.Enabled = true;
        if (await UpdateSelf()) { busy = false; closing = true; Close(); return; }
        title.Text = File.Exists(Ready) ? "Opening EasyAFK" : "Setting up EasyAFK";
        info.Text = "The first setup downloads Ubuntu, Docker and EasyAFK. Keep this window open while setup runs. You can check progress in the log.";
        try {
            if (!await Task.Run(() => Setup())) {
                title.Text = "Restart Windows";
                info.Text = "After restarting, open EasyAFK on your desktop to continue.";
                Report("Windows needs to finish enabling WSL 2.", 8);
                action.Text = "Retry";
                return;
            }
            ready = true;
            title.Text = "EasyAFK is running";
            info.Text = "Keep this window open or minimized while your accounts run.";
            ShowAccounts(true);
            Report(swap ? "Saved accounts are encrypted for your Windows user."
                : "Encrypted swap is off, so each account uses more memory. See the setup log.", 100);
            action.Text = "Open dashboard";
            updateTimer.Start();
            try { Open(Url); } catch { Report("Open " + Url + " in your browser.", 100); }
        }
        catch (Exception ex) {
            if (server != null) { try { server.StandardInput.Close(); } catch (InvalidOperationException) { } }
            Record(ex.ToString());
            Failed(ex.Message);
        }
        finally { busy = false; action.Enabled = true; }
    }

    void Failed(string message)
    {
        ready = false;
        ShowAccounts(false);
        title.Text = "Setup paused";
        info.Text = message;
        Report("Review the setup log, then retry. No PC restart happens automatically.", 0);
        action.Text = "Retry";
    }

    /// <summary>Make room for the account list. Uses its actual height, which depends on display scaling.</summary>
    void ShowAccounts(bool show)
    {
        if (accounts.Visible == show) return;
        if (show) { accountsHeight = accounts.Bottom + 8 - status.Top; infoHeight = info.Height; }
        int shift = show ? accountsHeight : -accountsHeight;
        ClientSize = new Size(ClientSize.Width, ClientSize.Height + shift);
        foreach (Control c in new Control[] { status, progress, action, log }) c.Top += shift;
        info.Height = show ? accounts.Top - info.Top : infoHeight;
        accounts.Visible = show;
    }
}
