using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;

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
        long id = args.Length == 2 ? long.Parse(args[1]) : 0;
        switch (args[0])
        {
            case "list":
                return new JavaScriptSerializer().Serialize(store.Items.OrderBy(a => a.Username, StringComparer.OrdinalIgnoreCase).Select(Summary));
            case "add":
                return new JavaScriptSerializer().Serialize(Summary(SignIn()));
            case "session":
                return await Session(id);
            case "remove":
                store.Remove(new[] { id });
                return "";
            default:
                throw new InvalidOperationException("Use EasyAFK to manage saved accounts.");
        }
    }

    // IDs are text, because JavaScript numbers cannot hold every 64-bit value.
    static Dictionary<string, object> Summary(Account account) => new Dictionary<string, object> {
        ["id"] = account.UserId.ToString(), ["name"] = account.Username, ["expired"] = account.Expired
    };

    Account SignIn()
    {
        if (Application.OpenForms.Count > 1) throw new InvalidOperationException("Close the open EasyAFK window first.");
        if (window.WindowState == FormWindowState.Minimized) window.WindowState = FormWindowState.Normal;
        using (var form = new SignInForm(browserFolder))
        {
            form.ShowDialog(window);
            if (form.Error != null) throw form.Error;
            if (form.Account == null) throw new OperationCanceledException();
            store.Put(form.Account);
            return form.Account;
        }
    }

    /// <summary>The current session of a saved account, checked with Roblox.</summary>
    async Task<string> Session(long id)
    {
        var saved = store.Items.FirstOrDefault(a => a.UserId == id) ?? throw new SessionRejectedException();
        try
        {
            var current = await RobloxSession.Identify(saved.Session);
            if (current.UserId != id) throw new InvalidOperationException("Roblox returned a different account.");
            store.Refresh(saved, current);
            return current.Session;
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
