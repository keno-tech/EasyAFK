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
using static Ui;

internal sealed class Launcher : Form
{
    const string Url = "http://127.0.0.1:8765/";
    const string RequestPrefix = "request ";
    const string ImageBase = "https://cloud-images.ubuntu.com/wsl/releases/24.04/20240423/";
    // A missing Pro resource must fail setup, never silently switch the launcher to community.
#if EASYAFK_PRO
    static readonly bool Pro = true;
#else
    static readonly bool Pro = false;
#endif
    static readonly string AppName = Pro ? "EasyAFK Pro" : "EasyAFK";
    // Folder, distribution and Linux user keep the original name so existing installs still open.
    static readonly string Root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Tonic");
    static readonly string Wsl = Path.Combine(Environment.SystemDirectory, "wsl.exe");
    static readonly string Exe = Path.Combine(Root, Pro ? "EasyAFKProSetup.exe" : "EasyAFKSetup.exe");
    static readonly string Ready = Path.Combine(Root, "ready-v1");
    static readonly string Log = Path.Combine(Root, "setup.log");
    static readonly string Language = Path.Combine(Root, "language.txt");
    static readonly object LogLock = new object();
    readonly Label title = new Label(), info = new Label(), status = new Label(), checks = new Label(), notice = new Label();
    readonly Button action = new Button(), log = new Button(), help = new Button(), language = new Button();
    readonly ProgressBar progress = new ProgressBar();
    readonly AccountsPanel accounts;
    readonly AccountRequests requests;
    static readonly Updater updater = new Updater(Root, Exe, Assembly.GetExecutingAssembly().GetName().Version);
    readonly System.Windows.Forms.Timer updateTimer = new System.Windows.Forms.Timer { Interval = 6 * 60 * 60 * 1000 };
    bool updateChecked;
    enum Stage { Welcome, SettingUp, Restart, Running, Paused }
    Stage stage;
    SetupIssue problem;
    Func<string> currentStep;
    string updateVersion;
    Process server;
    string distro;
    bool busy, ready, closing, swap;

    [STAThread]
    static void Main(string[] args)
    {
        LoadLanguage(Language);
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
            if (!first) { MessageBox.Show(T("EasyAFK is already open. Switch to its window, or open " + Url + " in your browser.",
                "EasyAFK เปิดอยู่แล้ว ให้สลับไปที่หน้าต่างเดิม หรือเปิด " + Url + " ในเบราว์เซอร์"), AppName); return; }
            try {
                Directory.CreateDirectory(Root);
                Application.Run(new Launcher(updated, new AccountStore(Path.Combine(Root, "accounts.dat"))));
            }
            catch (Exception e) {
                if (!Rescue()) MessageBox.Show(T("EasyAFK could not start. ", "ไม่สามารถเริ่ม EasyAFK ได้ ") + e.Message, AppName);
            }
        }
    }

    /// <summary>This version cannot open. A newer one may fix that, and nothing else would ever fetch it.</summary>
    static bool Rescue()
    {
        if (Pro) return false; // The public update feed only distributes the community edition.
        try {
            return Task.Run(async () => {
                var release = await updater.Find();
                if (release != null) await updater.Switch(release);
                return release != null;
            }).GetAwaiter().GetResult();
        }
        catch (Exception) { return false; } // The user sees the first error, which matters more.
    }

    Launcher(bool updated, AccountStore store)
    {
        updateChecked = updated; // Never twice in a row, whatever the release says.
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.FixedSingle;
        MaximizeBox = false;
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        ClientSize = new Size(610, 452);
        AutoScroll = true;
        BackColor = Color.FromArgb(17, 24, 39);
        ForeColor = Color.White;
        Font = new Font("Leelawadee UI", 10);
        Add(title, 26, 14, 440, 46);
        title.Font = new Font("Leelawadee UI", 19, FontStyle.Bold);
        Add(language, 478, 18, 104, 35);
        Add(info, 28, 65, 554, 81);
        Add(checks, 28, 150, 554, 80);
        checks.BackColor = Color.FromArgb(24, 33, 51);
        checks.Padding = new Padding(12, 6, 12, 4);
        checks.ForeColor = Color.FromArgb(212, 229, 242);
        Add(notice, 28, 240, 554, 64);
        notice.ForeColor = Color.FromArgb(255, 215, 155);
        Add(status, 28, 308, 554, 50);
        status.AutoEllipsis = true;
        status.ForeColor = Color.FromArgb(174, 203, 232);
        Add(progress, 28, 364, 554, 7);
        Add(action, 28, 386, 202, 42);
        Add(help, 244, 386, 152, 42);
        Add(log, 410, 386, 172, 42);
        accounts = new AccountsPanel(store, Path.Combine(Root, "browser"), text => Report(text, 100)) {
            Location = new Point(28, 113), Visible = false
        };
        Controls.Add(accounts);
        requests = new AccountRequests(this, store, Path.Combine(Root, "browser"));
        store.Changed += () => Send("{\"changed\":true}");
        action.BackColor = Color.FromArgb(81, 224, 194);
        action.ForeColor = BackColor;
        action.Click += async (s, e) => { if (ready) OpenDashboard(); else await Install(); };
        language.Click += (s, e) => {
            SwitchLanguage(Language);
            Render();
        };
        help.Click += (s, e) => ShowHelp();
        log.Click += (s, e) => {
            try {
                if (File.Exists(Log)) Process.Start(Path.Combine(Environment.SystemDirectory, "notepad.exe"), "\"" + Log + "\"");
            } catch (System.ComponentModel.Win32Exception) { MessageBox.Show(this, Log, Text); }
        };
        Render();
        updateTimer.Tick += async (s, e) => await AnnounceUpdate();
        Shown += (s, e) => {
            if (store.SetAside != null)
                MessageBox.Show(this, T("Windows could not decrypt your saved accounts. This can happen when the file came from another PC or Windows user.\n\nThe original file is at ",
                    "Windows ถอดรหัสบัญชีที่บันทึกไว้ไม่ได้ ไฟล์อาจมาจากคอมพิวเตอร์หรือผู้ใช้ Windows รายอื่น\n\nไฟล์เดิมอยู่ที่ ") + store.SetAside, Text);
        };
        Shown += async (s, e) => { if (File.Exists(Ready) || (File.Exists(Exe) && Application.ExecutablePath.Equals(Exe, StringComparison.OrdinalIgnoreCase))) await Install(); };
        FormClosing += (s, e) => {
            if (busy && e.CloseReason == CloseReason.UserClosing) {
                e.Cancel = true;
                MessageBox.Show(this, T("Please let the current installation step finish.", "โปรดรอให้ขั้นตอนการติดตั้งนี้เสร็จก่อน"), Text);
                return;
            }
            if (ready && e.CloseReason == CloseReason.UserClosing && ClientsRunning() &&
                MessageBox.Show(this, T("Closing EasyAFK also shuts down your running clients. Minimize it to keep them running.\n\nClose anyway?",
                    "เมื่อปิด EasyAFK เกมที่เปิดอยู่ทั้งหมดจะหยุดทำงาน หากต้องการให้เกมทำงานต่อ ให้ย่อหน้าต่างนี้\n\nต้องการปิดหรือไม่"), Text,
                    MessageBoxButtons.OKCancel, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.OK) {
                e.Cancel = true;
                return;
            }
            closing = true;
            if (server != null && !server.HasExited) server.StandardInput.Close();
        };
    }

    void Add(Control c, int x, int y, int w, int h)
    {
        c.SetBounds(x, y, w, h);
        if (c is Label label) label.UseMnemonic = false;
        if (c is Button b) {
            b.FlatStyle = FlatStyle.Flat; b.FlatAppearance.BorderSize = 0;
            b.BackColor = Color.FromArgb(42, 57, 78); b.Cursor = Cursors.Hand;
        }
        Controls.Add(c);
    }

    static void Open(string path) => Process.Start(new ProcessStartInfo(path) { UseShellExecute = true });

    void OpenDashboard()
    {
        try { Open(Url); }
        catch (Exception e) when (e is System.ComponentModel.Win32Exception || e is InvalidOperationException) {
            Report(T("Open " + Url + " in your browser.", "เปิด " + Url + " ในเบราว์เซอร์"), 100);
        }
    }

    void ShowHelp()
    {
        string instructions = T(
            "1. Connect to the internet and allow 20 GiB on your Windows installation drive. In Task Manager → Performance → CPU, check that virtualization is enabled.\n\n" +
            "2. If WSL setup fails, install Windows updates, restart your PC and retry. Keep EasyAFK open while the dashboard is running.\n\n" +
            "3. If setup still fails, open the setup log and share only the relevant error and the version below with support. Never send your activation key, passwords or session cookies.",
            "1. เชื่อมต่ออินเทอร์เน็ตและเตรียมพื้นที่ว่าง 20 GiB ในไดรฟ์ติดตั้ง เปิดตัวจัดการงาน → ประสิทธิภาพ → CPU เพื่อตรวจสอบว่าเปิดใช้ระบบจำลองเสมือนแล้ว\n\n" +
            "2. หากติดตั้ง WSL ไม่สำเร็จ ให้อัปเดต Windows รีสตาร์ตเครื่อง แล้วลองอีกครั้ง เปิด EasyAFK ไว้ขณะใช้แดชบอร์ด\n\n" +
            "3. หากยังติดตั้งไม่ได้ ให้เปิดบันทึกการติดตั้ง ส่งเฉพาะข้อความข้อผิดพลาดและเวอร์ชันด้านล่างให้ฝ่ายช่วยเหลือ อย่าส่งคีย์เปิดใช้งาน รหัสผ่าน หรือคุกกี้เซสชัน");
        if (Pro)
            instructions += T("\n\nFind your key, support contact and Pro downloads in your EasyAFK account.",
                              "\n\nดูคีย์ ช่องทางติดต่อ และดาวน์โหลด Pro ได้จากบัญชี EasyAFK");
        MessageBox.Show(this, instructions + "\n\n" + Text, help.Text, MessageBoxButtons.OK, MessageBoxIcon.Information);
    }

    static string ExistingDistribution()
    {
        string file = Path.Combine(Root, "distro.txt");
        if (!File.Exists(file)) return null;
        string name = File.ReadAllText(file).Trim();
        if (!Regex.IsMatch(name, @"\ATonic-[0-9a-f]{12}\z"))
            throw new SetupIssue("The saved WSL distribution name is invalid. Contact support before changing any files.",
                "ชื่อระบบ WSL ที่บันทึกไว้ไม่ถูกต้อง กรุณาติดต่อฝ่ายช่วยเหลือก่อนแก้ไขไฟล์");
        return name;
    }

    static SetupChecks Inspect()
    {
        int.TryParse((string)Registry.GetValue(@"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows NT\CurrentVersion", "CurrentBuildNumber", ""), out int build);
        string name = ExistingDistribution();
        bool existing = name != null && File.Exists(Path.Combine(Root, name, "ext4.vhdx"));
        return new SetupChecks(build, Environment.GetEnvironmentVariable("PROCESSOR_ARCHITECTURE"),
            File.Exists(Wsl), new DriveInfo(Path.GetPathRoot(Root)).AvailableFreeSpace, existing);
    }

    // Redraw native controls without changing the app's current task or its saved account selection.
    void Render()
    {
        Text = AppName + T(" for Windows ", " สำหรับ Windows ") + Updater.Short(Assembly.GetExecutingAssembly().GetName().Version);
        language.Text = T("ไทย", "English");
        language.AccessibleName = T("เปลี่ยนเป็นภาษาไทย", "Switch to English");
        help.Text = T("Get help", "วิธีแก้ปัญหา");
        log.Text = T("View setup log", "บันทึกการติดตั้ง");
        log.Enabled = File.Exists(Log);
        progress.AccessibleName = T("Setup progress", "ความคืบหน้าการติดตั้ง");
        action.Text = stage == Stage.Running ? T("Open dashboard", "เปิดแดชบอร์ด") :
            stage == Stage.Welcome ? T("Install", "ติดตั้ง") : stage == Stage.SettingUp ? T("Please wait…", "โปรดรอ…") : T("Retry", "ลองอีกครั้ง");
        accounts.Visible = stage == Stage.Running;
        info.Height = (stage == Stage.Running ? accounts.Top : checks.Top) - info.Top - 4;
        accounts.Localize();
        notice.Visible = checks.Visible = stage != Stage.Running;
        if (stage != Stage.Running) {
            notice.Text = T("Setup can change swap for all WSL distributions until WSL restarts. Roblox prohibits multiple clients on one device and automated play. Your account may be suspended.",
                "ตัวติดตั้งอาจเปลี่ยนการตั้งค่า swap ของทุกระบบ WSL จนกว่าจะเริ่ม WSL ใหม่ Roblox ห้ามเปิดหลายไคลเอนต์ในเครื่องเดียวหรือเล่นอัตโนมัติ บัญชีอาจถูกระงับได้");
            try {
                var inspect = Inspect();
                checks.Text = inspect.Description(Path.GetPathRoot(Root));
                if (stage == Stage.Welcome) problem = inspect.Problem;
            }
            catch (Exception e) when (e is SetupIssue || e is IOException || e is UnauthorizedAccessException || e is System.Security.SecurityException) {
                checks.Text = T("Could not read system details. Retry to check again.", "อ่านข้อมูลระบบไม่ได้ กดลองอีกครั้งเพื่อตรวจสอบ");
                if (stage == Stage.Welcome) problem = e as SetupIssue;
            }
        }
        switch (stage) {
            case Stage.Welcome:
                title.Text = T("Install ", "ติดตั้ง ") + AppName;
                info.Text = T("EasyAFK downloads several gigabytes and sets up Ubuntu with Docker in a dedicated WSL 2 environment. Connect to the internet. Windows may ask for administrator approval or a restart.",
                    "EasyAFK จะดาวน์โหลดข้อมูลหลายกิกะไบต์และติดตั้ง Ubuntu กับ Docker ใน WSL 2 แยกต่างหาก กรุณาเชื่อมต่ออินเทอร์เน็ต Windows อาจขอสิทธิ์ผู้ดูแลระบบหรือขอให้รีสตาร์ต");
                status.Text = problem?.Explanation ?? (Pro ?
                    T("After setup, paste the key from your EasyAFK account into the dashboard.", "เมื่อติดตั้งเสร็จ ให้วางคีย์จากบัญชี EasyAFK ในแดชบอร์ด") :
                    T("Setup never requests your Roblox login.", "ตัวติดตั้งจะไม่ขอข้อมูลเข้าสู่ระบบ Roblox"));
                break;
            case Stage.SettingUp:
                title.Text = (File.Exists(Ready) ? T("Opening ", "กำลังเปิด ") : T("Setting up ", "กำลังติดตั้ง ")) + AppName;
                info.Text = T("Keep this window open while EasyAFK starts. The first installation takes several minutes. You can follow each step in the setup log.",
                    "โปรดเปิดหน้าต่างนี้ไว้ขณะเริ่ม EasyAFK การติดตั้งครั้งแรกอาจใช้เวลาหลายนาที ตรวจสอบความคืบหน้าได้ในบันทึกการติดตั้ง");
                if (currentStep == null) Report(T("Checking system requirements…", "กำลังตรวจสอบข้อกำหนดของระบบ…"), 0);
                else Report(currentStep(), progress.Value);
                break;
            case Stage.Restart:
                title.Text = T("Restart Windows", "รีสตาร์ต Windows");
                info.Text = T("After restarting, open " + AppName + " on your desktop to continue.",
                    "หลังรีสตาร์ต ให้เปิด " + AppName + " จากเดสก์ท็อปเพื่อดำเนินการต่อ");
                Report(T("Windows needs to finish enabling WSL 2.", "Windows ต้องเปิดใช้งาน WSL 2 ให้เสร็จก่อน"), 8);
                break;
            case Stage.Running:
                title.Text = AppName + T(" is running", " กำลังทำงาน");
                info.Text = updateVersion != null ?
                    T("EasyAFK " + updateVersion + " is ready. To update, close and reopen EasyAFK.",
                      "EasyAFK " + updateVersion + " พร้อมแล้ว ปิดและเปิด EasyAFK อีกครั้งเพื่ออัปเดต") :
                    Pro ? T("Keep this window open. Get Pro updates from your EasyAFK account.",
                            "เปิดหน้าต่างนี้ไว้ ดาวน์โหลดอัปเดต Pro ได้จากบัญชี EasyAFK") :
                          T("Keep this window open or minimized while your accounts run.", "เปิดหรือย่อหน้าต่างนี้ไว้ขณะใช้งานบัญชี");
                Report(swap ? T("Saved accounts are encrypted for your Windows user.", "บัญชีที่บันทึกไว้เข้ารหัสเฉพาะผู้ใช้ Windows ของคุณ") :
                    T("Encrypted swap is off. Each account uses more memory. See the setup log.",
                      "ปิดการใช้ swap แบบเข้ารหัสอยู่ แต่ละบัญชีจะใช้หน่วยความจำมากขึ้น ดูบันทึกการติดตั้ง"), 100);
                break;
            case Stage.Paused:
                title.Text = T("Setup paused", "การติดตั้งหยุดชั่วคราว");
                info.Text = problem.Explanation;
                Report(T("Review the setup log, then retry. Windows will not restart automatically.",
                    "ตรวจสอบบันทึกการติดตั้งแล้วลองอีกครั้ง Windows จะไม่รีสตาร์ตเอง"), 0);
                break;
        }
    }
    static void Record(string text)
    {
        lock (LogLock) File.AppendAllText(Log, text + Environment.NewLine);
    }

    void Report(string text, int percent)
    {
        if (closing) return;
        if (InvokeRequired) { BeginInvoke(new Action(() => Report(text, percent))); return; }
        if (!log.Enabled && File.Exists(Log)) log.Enabled = true;
        status.Text = text;
        progress.Value = percent;
    }

    // A language change during a long download must not reset the step or the progress bar.
    void Step(Func<string> label, int percent)
    {
        if (closing) return;
        if (InvokeRequired) { BeginInvoke(new Action(() => Step(label, percent))); return; }
        if (stage != Stage.SettingUp) return;
        currentStep = label;
        Report(label(), percent);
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
        if (!Pro) File.Delete(Path.Combine(desktop, "Tonic Dashboard.lnk")); // Shortcut from before the rename.
        dynamic link = shell.CreateShortcut(Path.Combine(desktop, AppName + ".lnk"));
        link.TargetPath = Exe;
        link.WorkingDirectory = Root;
        link.Description = T("Open " + AppName + " and manage local clients", "เปิด " + AppName + " และจัดการไคลเอนต์บนเครื่อง");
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
            throw new SetupIssue("Virtualization is off. Restart into the BIOS, enable SVM Mode (AMD) or Intel Virtualization Technology, save and reopen EasyAFK.",
                "ระบบจำลองเสมือนปิดอยู่ รีสตาร์ตเข้า BIOS เปิด SVM Mode (AMD) หรือ Intel Virtualization Technology บันทึกแล้วเปิด EasyAFK อีกครั้ง");
        return running && Equals(Wmi("SELECT InstallState FROM Win32_OptionalFeature WHERE Name='VirtualMachinePlatform'", "InstallState"), 1u);
    }

    bool WslReady()
    {
        bool virtualMachines = VirtualMachinesReady();
        if (virtualMachines && Run("--status", null, false) == 0) return true;
        Step(() => T("Approve Windows Subsystem for Linux setup in the Windows prompt.", "อนุญาตให้ติดตั้ง Windows Subsystem for Linux ในหน้าต่างที่ Windows เปิดขึ้น"), 7);
        using (var p = Process.Start(new ProcessStartInfo(Wsl, "--install --no-distribution") {
            UseShellExecute = true, Verb = "runas"
        })) {
            p.WaitForExit();
            if (p.ExitCode == 3010) return false;
            if (p.ExitCode != 0)
                throw new SetupIssue("WSL installation failed. Check virtualization and Windows Update.",
                    "ติดตั้ง WSL ไม่สำเร็จ ตรวจสอบการเปิดใช้ระบบจำลองเสมือนและ Windows Update");
        }
        // Turning on virtual machines takes effect after a restart.
        return virtualMachines && Run("--status", null, false) == 0;
    }

    void Import()
    {
        distro = ExistingDistribution();
        if (distro == null) {
            distro = "Tonic-" + Guid.NewGuid().ToString("N").Substring(0, 12);
            File.WriteAllText(Path.Combine(Root, "distro.txt"), distro);
        }
        string data = Path.Combine(Root, distro);
        if (File.Exists(Path.Combine(data, "ext4.vhdx"))) return;
        // System changes may have consumed space since the initial check.
        var issue = Inspect().Problem;
        if (issue != null) throw issue;
        string arch = Environment.GetEnvironmentVariable("PROCESSOR_ARCHITECTURE");
        string hash = arch == "AMD64" ? "2a790896740b14d637dbdc583cce1ba081ac53b9e9cdb46dc09a2f73abbd9934"
                                      : "e113b8c49af3ab49b992b8e29550fc921e689f211abc338176f8243786173a32";
        string archive = Path.Combine(Root, "ubuntu.tar.gz");
        string url = ImageBase + "ubuntu-noble-wsl-" + arch.ToLowerInvariant() + "-24.04lts.rootfs.tar.gz";
        Step(() => T("Downloading Ubuntu 24.04 from Canonical…", "กำลังดาวน์โหลด Ubuntu 24.04 จาก Canonical…"), 10);
        using (var client = new HttpClient { Timeout = TimeSpan.FromMinutes(25) })
        using (var response = client.GetAsync(url, HttpCompletionOption.ResponseHeadersRead).GetAwaiter().GetResult())
        using (var input = response.EnsureSuccessStatusCode().Content.ReadAsStreamAsync().GetAwaiter().GetResult())
        using (var output = File.Create(archive)) {
            var buffer = new byte[131072]; int count, last = 0;
            while ((count = input.Read(buffer, 0, buffer.Length)) > 0) {
                output.Write(buffer, 0, count);
                int mb = (int)(output.Length >> 20);
                if (mb != last) { last = mb; Step(() => T("Downloading Ubuntu · ", "กำลังดาวน์โหลด Ubuntu · ") + mb + " MiB", Math.Min(32, 10 + mb / 15)); }
            }
        }
        using (var sha = SHA256.Create())
        using (var file = File.OpenRead(archive))
            if (BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "").ToLowerInvariant() != hash)
                throw new SetupIssue("Ubuntu failed the integrity check. Installation stopped before import. Download it again with Retry.",
                    "ไฟล์ Ubuntu ไม่ผ่านการตรวจสอบ จึงหยุดก่อนนำเข้า กดลองอีกครั้งเพื่อดาวน์โหลดใหม่");
        Step(() => T("Creating your private WSL 2 distribution…", "กำลังสร้างระบบ WSL 2 สำหรับ EasyAFK…"), 35);
        Directory.CreateDirectory(data);
        if (Run("--import " + distro + " \"" + data + "\" \"" + archive + "\" --version 2") != 0)
            throw new SetupIssue("Ubuntu import failed. If you just installed WSL, restart Windows and retry.",
                "นำเข้า Ubuntu ไม่สำเร็จ หากเพิ่งติดตั้ง WSL ให้รีสตาร์ต Windows แล้วลองอีกครั้ง");
        File.Delete(archive);
    }

    void StartDashboard()
    {
        Step(() => T("Starting the local dashboard…", "กำลังเปิดแดชบอร์ดในเครื่อง…"), 96);
        var started = new TaskCompletionSource<bool>();
        // Pin the public service for every process in the Pro launcher, even if the file in WSL disappears.
        string service = Pro ? "/usr/bin/env EASYAFK_SERVICE_URL=" + Resource("dashboard/service-url.txt").Trim() + " " : "";
        var start = Quiet("-d " + distro + " -u tonic --cd /home/tonic/Tonic --exec " + service + "python3 -u /home/tonic/dashboard-host.py");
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
                if (ready && s == server) Failed(new SetupIssue("Dashboard stopped. Click Retry to start it again.",
                    "แดชบอร์ดหยุดทำงาน กดลองอีกครั้งเพื่อเริ่มใหม่"));
            }));
        };
        server.Start(); server.BeginOutputReadLine(); server.BeginErrorReadLine();
        if (!started.Task.Wait(45000) || !started.Task.Result)
            throw new SetupIssue("Dashboard failed to start. Check port 8765 and the setup log.",
                "เริ่มแดชบอร์ดไม่ได้ ตรวจสอบพอร์ต 8765 และบันทึกการติดตั้ง");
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
        throw new SetupIssue("Windows could not reach the dashboard. Check WSL localhost forwarding.",
            "Windows เชื่อมต่อแดชบอร์ดไม่ได้ ตรวจสอบการส่งต่อ localhost ของ WSL");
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
rm -f client.sh session.py Tonic/dashboard/service-url.txt Tonic/dashboard/version.txt
python3 -c 'import json, sys
for name, text in json.load(sys.stdin.buffer).items():
    open(name, ""w"", encoding=""utf-8"", newline=""\n"").write(text)
import os; os.chmod(""easyafk-accounts"", 0o755)'
".Replace("\r\n", "\n") + new JavaScriptSerializer { MaxJsonLength = int.MaxValue }.Serialize(files);

    bool Setup()
    {
        Record(DateTime.Now + " EasyAFK setup");
        Step(() => T("Checking Windows Subsystem for Linux…", "กำลังตรวจสอบ Windows Subsystem for Linux…"), 4);
        Shortcut();
        if (!WslReady()) return false;
        Import();
        Step(() => T("Starting Docker Engine. First setup installs Ubuntu packages.", "กำลังเริ่ม Docker Engine การติดตั้งครั้งแรกจะติดตั้งแพ็กเกจ Ubuntu"), 48);
        if (Run(Linux("root", "/bin/bash -s"), Resource("linux.sh")) != 0)
            throw new SetupIssue("Linux setup failed. Check your connection and the setup log, then retry.",
                "เตรียมระบบ Linux ไม่สำเร็จ ตรวจสอบอินเทอร์เน็ตและบันทึกการติดตั้ง แล้วลองอีกครั้ง");
        string revision = Regex.Match(Resource("setup.sh"), "revision=([0-9a-f]{40})").Groups[1].Value;
        if (!File.Exists(Ready) || Run(Linux("tonic", "/bin/bash -s"), "[ \"$(git -C ~/Tonic rev-parse HEAD)\" = " + revision + " ]\n", false) != 0 ||
            Run(Linux("tonic", "/usr/bin/docker image inspect tonic-local:dev"), null, false) != 0) {
            Step(() => T("Building EasyAFK and testing offline. This can take several minutes.", "กำลังสร้าง EasyAFK และทดสอบแบบออฟไลน์ อาจใช้เวลาหลายนาที"), 68);
            File.Delete(Ready); // An interrupted update has to run again.
            if (Run(Linux("tonic", "/bin/bash -s"), Resource("setup.sh")) != 0)
                throw new SetupIssue("EasyAFK build or offline test failed. Check the log and retry.",
                    "สร้าง EasyAFK หรือทดสอบแบบออฟไลน์ไม่สำเร็จ ตรวจสอบบันทึกแล้วลองอีกครั้ง");
        }
        // Written on every start, so the dashboard always matches this launcher.
        var files = Assembly.GetExecutingAssembly().GetManifestResourceNames()
            .Where(name => name.StartsWith("dashboard/")).ToDictionary(name => "Tonic/" + name, Resource);
        files["dashboard-host.py"] = Resource("host.py");
        files["easyafk-accounts"] = Resource("accounts.py");
        if (Run(Linux("tonic", "/bin/bash -s"), WriteFiles(files)) != 0)
            throw new SetupIssue("Could not update the EasyAFK helper scripts. Check the log and retry.",
                "อัปเดตสคริปต์ช่วยทำงานของ EasyAFK ไม่ได้ ตรวจสอบบันทึกแล้วลองอีกครั้ง");
        Step(() => T("Turning on encrypted swap for idle clients…", "กำลังเปิด swap แบบเข้ารหัสสำหรับไคลเอนต์ที่พักอยู่…"), 92);
        swap = StartSwap();
        StartDashboard();
        File.WriteAllText(Ready, distro);
        return true;
    }

    /// <summary>Move to the newest version before anything starts. Returns true if it is taking over.</summary>
    async Task<bool> UpdateSelf()
    {
        if (Pro || updateChecked) return false;
        updateChecked = true;
        try {
            updater.Clean();
            Step(() => T("Checking for a new version…", "กำลังตรวจสอบเวอร์ชันใหม่…"), 1);
            var release = await updater.Find();
            if (release == null) return false;
            Step(() => T("Updating to EasyAFK ", "กำลังอัปเดตเป็น EasyAFK ") + release.Version + "…", 2);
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
            if (release != null && ready) { updateVersion = release.Version.ToString(); Render(); }
        }
        catch (Exception e) { Record("Update check failed: " + e.Message); }
    }

    async Task Install()
    {
        busy = true; action.Enabled = false;
        currentStep = null;
        stage = Stage.SettingUp;
        Render();
        try {
            var issue = Inspect().Problem;
            if (issue != null) throw issue;
            if (await UpdateSelf()) { busy = false; closing = true; Close(); return; }
            if (!await Task.Run(() => Setup())) {
                stage = Stage.Restart;
                Render();
                return;
            }
            ready = true;
            stage = Stage.Running;
            Render();
            if (!Pro) updateTimer.Start();
            OpenDashboard();
        }
        catch (Exception ex) {
            if (server != null) { try { server.StandardInput.Close(); } catch (InvalidOperationException) { } }
            try { Record(ex.ToString()); }
            catch (Exception e) when (e is IOException || e is UnauthorizedAccessException) { }
            Failed(ExplainSetup(ex));
        }
        finally { busy = false; action.Enabled = true; }
    }

    static SetupIssue ExplainSetup(Exception ex)
    {
        if (ex is SetupIssue issue) return issue;
        if (ex is System.ComponentModel.Win32Exception error && error.NativeErrorCode == 1223)
            return new SetupIssue("Windows setup was cancelled. Approve the Windows prompt when you are ready to install WSL 2.",
                "ยกเลิกการติดตั้งแล้ว เมื่อพร้อมติดตั้ง WSL 2 ให้ลองอีกครั้งและกดอนุญาตเมื่อ Windows ถาม");
        if (ex is HttpRequestException || ex is TaskCanceledException)
            return new SetupIssue("The download failed. Check your internet connection and retry.",
                "ดาวน์โหลดไม่สำเร็จ ตรวจสอบการเชื่อมต่ออินเทอร์เน็ตแล้วลองอีกครั้ง");
        if (ex is UnauthorizedAccessException || ex is IOException)
            return new SetupIssue("Setup could not read or write a required file. Check disk space and access to the installation folder.",
                "ตัวติดตั้งอ่านหรือเขียนไฟล์ที่จำเป็นไม่ได้ ตรวจสอบพื้นที่ว่างและสิทธิ์เข้าถึงโฟลเดอร์ติดตั้ง");
        return new SetupIssue("Setup stopped unexpectedly. If the error persists, contact support with the version and error shown in the log.",
            "การติดตั้งหยุดโดยไม่คาดคิด หากยังพบปัญหา โปรดแจ้งเวอร์ชันและข้อความข้อผิดพลาดจากบันทึกแก่ฝ่ายช่วยเหลือ");
    }

    void Failed(SetupIssue issue)
    {
        ready = false;
        problem = issue;
        stage = Stage.Paused;
        Render();
    }
}
