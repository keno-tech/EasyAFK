using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using static Ui;

internal sealed class Account
{
    public long UserId { get; set; }
    public string Username { get; set; }
    public string Session { get; set; }
    public DateTime LastUsed { get; set; }
    /// <summary>Roblox rejected the session, so the account needs a new sign-in.</summary>
    public bool Expired { get; set; }
}

/// <summary>Saved accounts, encrypted by Windows so only this Windows user can read them.</summary>
internal sealed class AccountStore
{
    static readonly byte[] Purpose = Encoding.UTF8.GetBytes("EasyAFK saved accounts v1");
    readonly string path;

    public IReadOnlyList<Account> Items { get; private set; } = new List<Account>();

    /// <summary>Raised after every saved change.</summary>
    public event Action Changed;

    /// <summary>Where an unreadable file was moved, or null if loading went well.</summary>
    public string SetAside { get; private set; }

    public AccountStore(string path)
    {
        this.path = path;
        if (!File.Exists(path)) return;
        byte[] data = File.ReadAllBytes(path);
        try
        {
            string json = Encoding.UTF8.GetString(ProtectedData.Unprotect(data, Purpose, DataProtectionScope.CurrentUser));
            Items = new JavaScriptSerializer().Deserialize<List<Account>>(json) ?? new List<Account>();
        }
        catch (Exception e) when (e is CryptographicException || e is ArgumentException || e is InvalidOperationException)
        {
            // Keep the file. Saving over it would destroy accounts that might be recoverable.
            SetAside = path + ".unreadable-" + DateTime.Now.ToString("yyyyMMdd-HHmmss");
            File.Move(path, SetAside);
        }
    }

    /// <summary>Add an account, or update the saved one with the same user ID.</summary>
    public void Put(Account account)
    {
        var next = Items.ToList();
        int index = next.FindIndex(a => a.UserId == account.UserId);
        if (index < 0) next.Add(account); else next[index] = account;
        Save(next);
    }

    /// <summary>Update an entry after a check, unless it was removed or signed in again meanwhile.</summary>
    public void Refresh(Account before, Account after)
    {
        if (Items.Contains(before)) Save(Items.Select(a => a == before ? after : a).ToList());
    }

    public void Remove(IEnumerable<long> userIds)
    {
        var gone = new HashSet<long>(userIds);
        Save(Items.Where(a => !gone.Contains(a.UserId)).ToList());
    }

    // The list in memory changes only after the file does. No backup is kept, because
    // it would still hold the session of an account that was removed.
    void Save(List<Account> next)
    {
        byte[] data = ProtectedData.Protect(Encoding.UTF8.GetBytes(new JavaScriptSerializer().Serialize(next)),
            Purpose, DataProtectionScope.CurrentUser);
        string temp = path + ".tmp";
        using (var file = File.Create(temp))
        {
            file.Write(data, 0, data.Length);
            file.Flush(true);
        }
        if (File.Exists(path)) File.Replace(temp, path, null); else File.Move(temp, path);
        Items = next;
        Changed?.Invoke();
    }
}

internal sealed class SessionRejectedException : Exception
{
    public SessionRejectedException() : base(T("Roblox did not accept this session. Sign in to the account again.",
        "Roblox ปฏิเสธเซสชันนี้ กรุณาเข้าสู่ระบบบัญชีอีกครั้ง")) { }
}

internal static class RobloxSession
{
    const string CookieName = ".ROBLOSECURITY";
    static string lookup = "https://users.roblox.com/v1/users/authenticated";
    static readonly HttpClient Client = new HttpClient(new HttpClientHandler { UseCookies = false, AllowAutoRedirect = false })
    {
        Timeout = TimeSpan.FromSeconds(20)
    };

    /// <summary>The bare session value from pasted text, or null if it cannot be one.</summary>
    public static string Clean(string text)
    {
        text = text.Trim();
        if (text.StartsWith(CookieName + "=", StringComparison.OrdinalIgnoreCase)) text = text.Substring(CookieName.Length + 1);
        text = text.TrimEnd(';');
        // The same characters the Linux launcher accepts.
        return text.Length < 16384 && Regex.IsMatch(text, @"\A[\x21-\x7e]+\z") && text.IndexOfAny(new[] { ';', ',' }) < 0 ? text : null;
    }

    /// <summary>Ask Roblox whose session this is.</summary>
    public static async Task<Account> Identify(string session)
    {
        using (var request = new HttpRequestMessage(HttpMethod.Get, lookup))
        {
            request.Headers.TryAddWithoutValidation("Cookie", CookieName + "=" + session);
            using (var response = await Client.SendAsync(request))
            {
                if (response.StatusCode == HttpStatusCode.Unauthorized) throw new SessionRejectedException();
                if (!response.IsSuccessStatusCode)
                    throw new HttpRequestException(T("Roblox could not check the account (HTTP " + (int)response.StatusCode + "). Try again later.",
                        "Roblox ตรวจสอบบัญชีไม่ได้ (HTTP " + (int)response.StatusCode + ") โปรดลองอีกครั้งภายหลัง"));
                var user = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(await response.Content.ReadAsStringAsync());
                return new Account
                {
                    UserId = Convert.ToInt64(user["id"]),
                    Username = (string)user["name"],
                    Session = Replacement(response) ?? session,
                    LastUsed = DateTime.UtcNow
                };
            }
        }
    }

    // Roblox can replace a session in any response. The old value may then stop working.
    static string Replacement(HttpResponseMessage response)
    {
        if (!response.Headers.TryGetValues("Set-Cookie", out var cookies)) return null;
        string prefix = CookieName + "=";
        string cookie = cookies.FirstOrDefault(c => c.StartsWith(prefix, StringComparison.OrdinalIgnoreCase));
        return cookie == null ? null : Clean(cookie.Substring(prefix.Length).Split(';')[0]);
    }
}
