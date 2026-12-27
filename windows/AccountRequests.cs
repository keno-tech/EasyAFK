using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using static Ui;

/// <summary>
/// Answers saved-account requests from the dashboard. host.py describes the messages.
/// The commands and exit codes match the Mac app's helper.
/// </summary>
internal sealed class AccountRequests
{
    const int Failed = 1, Rejected = 3, Cancelled = 130;
    readonly Form window;
    readonly AccountStore store;
    readonly string browserFolder;
    RobloxLog played; // Since Play was last pressed.

    public AccountRequests(Form window, AccountStore store, string browserFolder)
    {
        this.window = window;
        this.store = store;
        this.browserFolder = browserFolder;
    }

    sealed class Request
    {
        public int id { get; set; }
        public string[] args { get; set; }
    }

    /// <summary>Run on the window's thread, which also protects the store.</summary>
    public async Task<string> Answer(string line)
    {
        var json = new JavaScriptSerializer();
        var request = json.Deserialize<Request>(line);
        int code = 0;
        string output = "", error = "";
        try { output = await Run(request.args); }
        catch (OperationCanceledException e) when (!(e is TaskCanceledException)) { code = Cancelled; }
        catch (Exception e)
        {
            code = e is SessionRejectedException ? Rejected : Failed;
            error = AccountsPanel.Explain(e);
        }
        return json.Serialize(new Dictionary<string, object> { ["id"] = request.id, ["code"] = code, ["out"] = output, ["err"] = error });
    }

    async Task<string> Run(string[] args)
    {
        long id = args.Length > 1 ? long.Parse(args[1]) : 0;
        switch (args[0])
        {
            case "list":
                return new JavaScriptSerializer().Serialize(store.Items.OrderBy(a => a.Username, StringComparer.OrdinalIgnoreCase).Select(Summary));
            case "add":
                return new JavaScriptSerializer().Serialize(Summary(SignIn()));
            case "session":
                return (await Current(id)).Session;
            case "play":
                await Play(await Current(id), long.Parse(args[2]));
                return "";
            case "joined":
                return played != null && played.Joined(id) ? "yes" : "";
            case "remove":
                store.Remove(new[] { id });
                return "";
            default:
                throw new InvalidOperationException(T("Use EasyAFK to manage saved accounts.", "จัดการบัญชีที่บันทึกไว้ใน EasyAFK"));
        }
    }

    // IDs are text, because JavaScript numbers cannot hold every 64-bit value.
    static Dictionary<string, object> Summary(Account account) => new Dictionary<string, object> {
        ["id"] = account.UserId.ToString(), ["name"] = account.Username, ["expired"] = account.Expired
    };

    /// <summary>One window at a time, and the launcher has to be visible to show it.</summary>
    void MakeRoom()
    {
        if (Application.OpenForms.Count > 1) throw new InvalidOperationException(T("Close the open EasyAFK dialog first.", "ปิดกล่องโต้ตอบ EasyAFK ที่เปิดอยู่ก่อน"));
        if (window.WindowState == FormWindowState.Minimized) window.WindowState = FormWindowState.Normal;
    }

    Account SignIn()
    {
        MakeRoom();
        using (var form = new SignInForm(browserFolder))
        {
            form.ShowDialog(window);
            if (form.Error != null) throw form.Error;
            if (form.Account == null) throw new OperationCanceledException();
            store.Put(form.Account);
            return form.Account;
        }
    }

    /// <summary>Open a game's page signed in as the account. Its Play button starts the Roblox app.</summary>
    async Task Play(Account account, long place)
    {
        MakeRoom();
        PlayForm.RequireRoblox();
        using (var form = new PlayForm(browserFolder, account, PlayForm.Game(place), link => {
            played = new RobloxLog(RobloxLog.Folder);
            PlayForm.StartRoblox(link);
        }))
        {
            form.ShowDialog(window);
            if (form.Error != null) throw form.Error;
            if (!form.Played) throw new OperationCanceledException();
            await Keep(form.Session, account);
        }
    }

    /// <summary>Keep a session that Roblox replaced while the page was open, or the saved one stops working.</summary>
    async Task Keep(string session, Account account)
    {
        if (string.IsNullOrEmpty(session) || session == account.Session) return;
        try
        {
            var current = await RobloxSession.Identify(session);
            if (current.UserId == account.UserId) store.Refresh(account, current);
        }
        catch (Exception e) when (e is SessionRejectedException || e is System.Net.Http.HttpRequestException || e is TaskCanceledException) { }
    }

    /// <summary>A saved account, checked with Roblox.</summary>
    async Task<Account> Current(long id)
    {
        var saved = store.Items.FirstOrDefault(a => a.UserId == id) ?? throw new SessionRejectedException();
        try
        {
            var current = await RobloxSession.Identify(saved.Session);
            if (current.UserId != id) throw new InvalidOperationException(T("Roblox returned a different account.", "บัญชีที่ Roblox ส่งกลับมาไม่ตรงกัน"));
            store.Refresh(saved, current);
            return current;
        }
        catch (SessionRejectedException)
        {
            store.Refresh(saved, new Account {
                UserId = id, Username = saved.Username, Session = saved.Session, LastUsed = saved.LastUsed, Expired = true
            });
            throw;
        }
    }
}
