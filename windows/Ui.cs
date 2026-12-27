using System;
using System.Globalization;
using System.IO;

/// <summary>Native window language. Never change process culture, command output or protocol values.</summary>
internal static class Ui
{
    static volatile bool thai = CultureInfo.CurrentUICulture.TwoLetterISOLanguageName == "th";
    public static bool Thai => thai;
    public static string T(string english, string thaiText) => thai ? thaiText : english;
    public static CultureInfo DisplayCulture => CultureInfo.GetCultureInfo(T("en-US", "th-TH"));

    public static void LoadLanguage(string file)
    {
        // A missing or damaged preference must never prevent opening the launcher.
        try {
            string value = File.ReadAllText(file).Trim();
            if (value == "th" || value == "en") thai = value == "th";
        }
        catch (Exception e) when (e is IOException || e is UnauthorizedAccessException) { }
    }

    public static void SwitchLanguage(string file)
    {
        thai = !thai;
        try { File.WriteAllText(file, T("en", "th")); }
        catch (Exception e) when (e is IOException || e is UnauthorizedAccessException) { }
    }
}

/// <summary>Keep both explanations so a user can switch languages after an error.</summary>
internal sealed class SetupIssue : Exception
{
    readonly string thai;
    internal SetupIssue(string english, string thai) : base(english) { this.thai = thai; }
    public string Explanation => Ui.T(Message, thai);
}

/// <summary>Read-only checks. WSL capability and virtualization are checked separately at installation.</summary>
internal sealed class SetupChecks
{
    internal const long FreeSpace = 20L << 30;
    readonly int build;
    readonly string arch;
    readonly bool wsl, installed;
    readonly long free;

    public SetupChecks(int build, string arch, bool wsl, long free, bool installed)
    {
        this.build = build;
        this.arch = arch;
        this.wsl = wsl;
        this.free = free;
        this.installed = installed;
    }

    public SetupIssue Problem
    {
        get {
            if (build < 19045)
                return new SetupIssue("Update to Windows 11 or Windows 10 version 22H2, then retry.",
                    "อัปเดตเป็น Windows 11 หรือ Windows 10 รุ่น 22H2 แล้วลองอีกครั้ง");
            if (arch != "AMD64" && arch != "ARM64")
                return new SetupIssue("EasyAFK requires 64-bit Windows.", "EasyAFK ต้องใช้ Windows แบบ 64 บิต");
            if (!wsl)
                return new SetupIssue("Windows could not find wsl.exe. Update Windows and install WSL 2, then retry.",
                    "ไม่พบ wsl.exe โปรดอัปเดต Windows และติดตั้ง WSL 2 แล้วลองอีกครั้ง");
            if (!installed && free < FreeSpace)
                return new SetupIssue("Free at least 20 GiB on the installation drive, then retry.",
                    "เพิ่มพื้นที่ว่างในไดรฟ์ติดตั้งให้เหลืออย่างน้อย 20 GiB แล้วลองอีกครั้ง");
            return null;
        }
    }

    public string Description(string drive)
    {
        string system = build == 0 ? Ui.T("Windows version unavailable", "ไม่พบเวอร์ชัน Windows")
            : "Windows " + (build >= 22000 ? "11" : "10") + " · " + build + " · " + (arch == "AMD64" ? "x64" : arch);
        string storage = drive + "   " + (free >> 30) + Ui.T(" GiB available", " GiB ว่าง")
            + (installed ? Ui.T(" · Existing installation", " · มีการติดตั้งอยู่แล้ว")
                         : Ui.T(" · 20 GiB required", " · ต้องการ 20 GiB"));
        string linux = wsl ? Ui.T("WSL found · Setup will check virtualization and WSL 2",
                                 "พบ WSL · ตัวติดตั้งจะตรวจสอบระบบจำลองเสมือนและ WSL 2")
                           : Ui.T("WSL unavailable", "ไม่พบ WSL");
        return system + "\n" + storage + "\n" + linux;
    }
}
