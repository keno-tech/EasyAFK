using System;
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
using System.Windows.Forms;
using Microsoft.Win32;

internal sealed class Launcher : Form
{
    const string Url = "http://127.0.0.1:8765/";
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
    int accountsHeight, infoHeight;
    Process server;
    string distro;
    bool busy, ready, closing;

    [STAThread]
    static void Main()
    {
        EmbeddedBrowser.Register();
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        using (var mutex = new Mutex(true, @"Local\TonicDashboardSetup", out bool first))
        {
            if (!first) { MessageBox.Show("EasyAFK is already open. Switch to its window to start a client.", "EasyAFK"); return; }
            try { Directory.CreateDirectory(Root); Application.Run(new Launcher()); }
            catch (Exception e) { MessageBox.Show(e.Message, "EasyAFK setup"); }
        }
    }

    Launcher()
    {
        Text = "EasyAFK for Windows";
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
        accounts = new AccountsPanel(store, Path.Combine(Root, "browser"), text => Report(text, 100), StartClient) {
            Location = new Point(28, 100), Visible = false
        };
        Controls.Add(accounts);
        action.BackColor = Color.FromArgb(81, 224, 194);
        action.ForeColor = BackColor;
        action.Click += async (s, e) => { if (ready) Open(Url); else await Install(); };
        log.Click += (s, e) => {
            if (File.Exists(Log)) Process.Start(Path.Combine(Environment.SystemDirectory, "notepad.exe"), "\"" + Log + "\"");
        };
        log.Enabled = File.Exists(Log);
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
        if (!String.Equals(Application.ExecutablePath, Exe, StringComparison.OrdinalIgnoreCase))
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

    static string Helper(string target, string resource) =>
        "cat > /home/tonic/" + target + " <<'END_HELPER'\n" + Resource(resource) + "\nEND_HELPER\n";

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
        if (!File.Exists(Ready) || Run(Linux("tonic", "/usr/bin/test -x /home/tonic/Tonic/scripts/dashboard"), null, false) != 0 ||
            Run(Linux("tonic", "/usr/bin/docker image inspect tonic-local:dev"), null, false) != 0) {
            Report("Building EasyAFK and testing offline. This can take several minutes.", 68);
            if (Run(Linux("tonic", "/bin/bash -s"), Resource("setup.sh")) != 0)
                throw new Exception("EasyAFK build or offline test failed. Check the log and retry.");
        }
        // Written on every start, so installs from an older launcher get the current helpers.
        string helpers = "set -e\n" + Helper("client.sh", "client.sh") + Helper("dashboard-host.py", "host.py") + Helper("session.py", "session.py");
        if (Run(Linux("tonic", "/bin/bash -s"), helpers) != 0)
            throw new Exception("Could not update the EasyAFK helper scripts. Check the log and retry.");
        StartDashboard();
        File.WriteAllText(Ready, distro);
        return true;
    }

    async Task Install()
    {
        busy = true; action.Enabled = false; log.Enabled = true;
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
            info.Text = "Select accounts, then enter a place ID below the list.";
            ShowAccounts(true);
            Report("Saved accounts are encrypted for your Windows user. With none selected, the client asks for a session instead.", 100);
            action.Text = "Open dashboard";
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

    async Task StartClient(string place, Account account)
    {
        string command = "-d " + distro + " -u tonic --cd /home/tonic/Tonic --exec /bin/bash /home/tonic/client.sh " + place;
        Process offer = null;
        if (account != null) {
            string handoff = Guid.NewGuid().ToString("N");
            offer = await Offer(handoff, account.Session);
            command += " " + handoff;
        }
        try {
            var terminal = Process.Start(new ProcessStartInfo(Wsl, command) { UseShellExecute = true, WindowStyle = ProcessWindowStyle.Normal });
            if (offer == null || terminal == null) return;
            terminal.EnableRaisingEvents = true;
            terminal.Exited += (s, e) => Withdraw(offer);
        }
        catch { Withdraw(offer); throw; }
    }

    /// <summary>Queue a session inside Linux for one terminal to collect. It waits until its input closes.</summary>
    async Task<Process> Offer(string handoff, string session)
    {
        var offer = new Process { StartInfo = Quiet("-d " + distro +
            " -u tonic --cd / --exec python3 -u /home/tonic/session.py offer " + handoff) };
        offer.ErrorDataReceived += (s, e) => { if (!string.IsNullOrEmpty(e.Data)) Record(e.Data.Replace("\0", "")); };
        offer.Start();
        try {
            offer.BeginErrorReadLine();
            var bytes = Encoding.ASCII.GetBytes(session + "\n");
            await offer.StandardInput.BaseStream.WriteAsync(bytes, 0, bytes.Length);
            await offer.StandardInput.BaseStream.FlushAsync();
            var reply = offer.StandardOutput.ReadLineAsync();
            if (await Task.WhenAny(reply, Task.Delay(20000)) == reply && await reply == "ready") return offer;
            throw new Exception("Could not pass the saved session to Linux. See the setup log.");
        }
        catch { Withdraw(offer); throw; }
    }

    static void Withdraw(Process offer)
    {
        if (offer == null) return;
        try { offer.StandardInput.Close(); }
        catch (Exception e) when (e is IOException || e is InvalidOperationException) { } // Already gone.
    }
}
