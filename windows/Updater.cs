using System;
using System.Diagnostics;
using System.IO;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;

/// <summary>
/// Finds, checks and installs newer versions from GitHub releases. A release counts only if it is signed
/// with the key that stays with the maintainer, so access to the GitHub account alone cannot update anyone.
/// </summary>
internal sealed class Updater
{
    public const string Releases = "https://github.com/keno-tech/EasyAFK/releases/";
    /// <summary>Passed to the new version, which then waits for this one to close and does not check again.</summary>
    public const string Updated = "--updated";
    const int MaxSize = 64 << 20;
    // The public half of the update key. Its exponent is 65537. scripts/release-windows holds the other half.
    const string Modulus = "0DIuknQEqZ+ehyUfEaqc/PkxTM8tjCzTpTSq/KlBcrca7pQoEZvZ+n3dhqzjm+x/Kmm0FeOvQNPGfQFVH3iEPswuXlhfyyUU6szeoTrQeu1Ar9AAOJOPGG+pC3ABN+6cXMUfsJI7XkLV7V5XR9xgzjZ+2NeSBSHTkoZQUwUHOQ6A50KMHyexOTjiEQw2hC6vzYXshupslfuQW3XaDXs/w8UkQg755ScLX2XyO6PMKXpsjnFXLUBMwBsgbTUPhTmEjGFVDBMomvsAxfyTdrfh1qNvM/rD6MfsQuPSiWxxmDvQDzMGR3ABntiF/ovFc6OtwoM3FYNGHtuI1e0iA3L0dkSQrfWd00Ek3CPQGJ0WLByns7lSEBjp5b+7hu9WvR/ygsKq+2U5HcLcykktvRegwOh+0cu21TwrOI9+q6+6JE6ZXwwLmAVoHRLEOenLBJPduzdVQ9Fd0ikqNAzUdlD951PGTvIqA4vBtre06QgcNDbpc6dGPChoFuHfotPPoG9x";

    readonly string root, exe, releases, modulus;
    readonly Version current;

    public Updater(string root, string exe, Version current, string releases = Releases, string modulus = Modulus)
    {
        this.root = root;
        this.exe = exe;
        this.current = Short(current);
        this.releases = releases;
        this.modulus = modulus;
    }

    string Old => exe + ".old";
    string New => exe + ".new";

    /// <summary>People can turn updates off by creating this file.</summary>
    public bool Enabled => !File.Exists(Path.Combine(root, "no-updates.txt"));

    public sealed class Release
    {
        public Version Version;
        public string Hash;
    }

    public static Version Short(Version v) => new Version(v.Major, v.Minor, Math.Max(v.Build, 0));

    /// <summary>The text that is signed. It names the version, so an old release cannot be passed off as a new one.</summary>
    static string Statement(string version, string hash) => "EasyAFK for Windows " + version + " " + hash;

    /// <summary>Read "VERSION SHA256 SIGNATURE". Returns null unless the signature is right.</summary>
    public Release Read(string text)
    {
        var m = Regex.Match(text.Trim(), @"\A([0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}) ([0-9a-f]{64}) ([A-Za-z0-9+/=]{100,2000})\z");
        if (!m.Success) return null;
        byte[] signature;
        try { signature = Convert.FromBase64String(m.Groups[3].Value); }
        catch (FormatException) { return null; }
        var key = new RSAParameters { Modulus = Convert.FromBase64String(modulus), Exponent = new byte[] { 1, 0, 1 } };
        using (var rsa = RSA.Create(key))
            if (!rsa.VerifyData(Encoding.ASCII.GetBytes(Statement(m.Groups[1].Value, m.Groups[2].Value)), signature,
                HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1)) return null;
        return new Release { Version = new Version(m.Groups[1].Value), Hash = m.Groups[2].Value };
    }

    /// <summary>The newest release, or null if this version is up to date.</summary>
    public async Task<Release> Find()
    {
        if (!Enabled) return null;
        using (var client = new HttpClient { Timeout = TimeSpan.FromSeconds(10), MaxResponseContentBufferSize = 4096 }) {
            var release = Read(await client.GetStringAsync(releases + "latest/download/update.txt").ConfigureAwait(false));
            if (release == null) throw new InvalidDataException("The update information is not signed correctly.");
            return release.Version > current ? release : null;
        }
    }

    /// <summary>Download a release and put it in place. The running version is only moved aside.</summary>
    public async Task Install(Release release)
    {
        byte[] data;
        using (var client = new HttpClient { Timeout = TimeSpan.FromMinutes(3), MaxResponseContentBufferSize = MaxSize })
            data = await client.GetByteArrayAsync(releases + "download/v" + release.Version + "-windows.1/EasyAFKSetup.exe").ConfigureAwait(false);
        using (var sha = SHA256.Create())
            if (BitConverter.ToString(sha.ComputeHash(data)).Replace("-", "").ToLowerInvariant() != release.Hash)
                throw new InvalidDataException("The downloaded update does not match its signature.");
        using (var file = File.Create(New)) {
            file.Write(data, 0, data.Length);
            file.Flush(true); // On the disk before the old version moves, in case the power goes.
        }
        File.Delete(Old);
        // Windows allows renaming a program while it runs, but not replacing it.
        if (File.Exists(exe)) File.Move(exe, Old);
        try { File.Move(New, exe); }
        catch { Undo(); throw; }
    }

    /// <summary>Install a release and start it. The caller then has to close.</summary>
    public async Task Switch(Release release)
    {
        await Install(release).ConfigureAwait(false);
        try { Process.Start(new ProcessStartInfo(exe, Updated) { UseShellExecute = false, WorkingDirectory = root }).Dispose(); }
        catch { Undo(); throw; }
    }

    /// <summary>Whether the installed copy is newer than this one, which can be an old download.</summary>
    public bool InstalledIsNewer() => File.Exists(exe)
        && Version.TryParse(FileVersionInfo.GetVersionInfo(exe).FileVersion, out var installed) && Short(installed) > current;

    /// <summary>Bring back the version that was there before.</summary>
    public void Undo()
    {
        if (!File.Exists(Old)) return;
        File.Delete(exe);
        File.Move(Old, exe);
    }

    /// <summary>Remove what the last update left behind.</summary>
    public void Clean()
    {
        foreach (var file in new[] { Old, New })
            try { File.Delete(file); }
            catch (Exception e) when (e is IOException || e is UnauthorizedAccessException) { } // Still closing. The next start removes it.
    }
}
