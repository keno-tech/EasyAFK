using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Threading.Tasks;
using System.Windows.Forms;

/// <summary>The saved account list, with controls to add, remove and start accounts.</summary>
internal sealed class AccountsPanel : Panel
{
    readonly AccountStore store;
    readonly string browserFolder;
    readonly Action<string> report;
    readonly Func<string, Account, Task> start;
    readonly ListView list = new ListView();
    readonly TextBox place = new TextBox();
    readonly Button[] buttons;

    /// <param name="start">Starts a client in a place ID. The account is null when none is selected.</param>
    public AccountsPanel(AccountStore store, string browserFolder, Action<string> report, Func<string, Account, Task> start)
    {
        this.store = store;
        this.browserFolder = browserFolder;
        this.report = report;
        this.start = start;
        Size = new Size(474, 256);
        list.SetBounds(0, 0, 474, 160);
        list.View = View.Details;
        list.FullRowSelect = true;
        list.HideSelection = false;
        list.HeaderStyle = ColumnHeaderStyle.Nonclickable;
        list.BorderStyle = BorderStyle.FixedSingle;
        list.BackColor = Color.FromArgb(24, 33, 51);
        list.ForeColor = Color.White;
        list.AccessibleName = "Saved accounts";
        list.Columns.Add("Account", 230);
        list.Columns.Add("Last used", 200);
        Controls.Add(list);
        place.SetBounds(0, 217, 266, 32);
        place.AccessibleName = "Place ID";
        Controls.Add(place);
        buttons = new[] {
            Command("Add account", 0, 170, SignIn),
            Command("Paste session", 162, 170, Paste),
            Command("Remove", 324, 170, Remove),
            Command("Start client", 280, 213, Start, 194)
        };
        Fill(new long[0]);
    }

    Button Command(string text, int x, int y, Func<Task> run, int width = 150)
    {
        var button = new Button {
            Text = text, FlatStyle = FlatStyle.Flat, BackColor = Color.FromArgb(42, 57, 78), Cursor = Cursors.Hand
        };
        button.SetBounds(x, y, width, 35);
        button.FlatAppearance.BorderSize = 0;
        button.Click += async (s, e) => {
            SetEnabled(false);
            try { await run(); }
            catch (Exception ex) { report(Explain(ex)); }
            finally { SetEnabled(true); }
        };
        Controls.Add(button);
        return button;
    }

    void SetEnabled(bool enabled)
    {
        foreach (var button in buttons) button.Enabled = enabled;
    }

    static string Explain(Exception e) =>
        e is TaskCanceledException ? "Roblox did not answer in time. Try again."
        : e is HttpRequestException && e.InnerException != null ? "Could not reach Roblox. Check your connection."
        : e.Message;

    void Fill(ICollection<long> selected)
    {
        list.BeginUpdate();
        list.Items.Clear();
        foreach (var account in store.Items)
            list.Items.Add(new ListViewItem(new[] { account.Username, account.LastUsed.ToLocalTime().ToString("g") }) {
                Tag = account, Selected = selected.Contains(account.UserId)
            });
        list.EndUpdate();
    }

    List<Account> Selected => list.SelectedItems.Cast<ListViewItem>().Select(i => (Account)i.Tag).ToList();

    Task SignIn()
    {
        using (var form = new SignInForm(browserFolder)) {
            form.ShowDialog(this);
            if (form.Account != null) Save(form.Account);
            else if (form.Error != null) report(Explain(form.Error));
        }
        return Task.CompletedTask;
    }

    async Task Paste()
    {
        string text = AskSession();
        if (text == null) return;
        string session = RobloxSession.Clean(text);
        if (session == null) { report("That is not a session value."); return; }
        report("Checking the session with Roblox…");
        Save(await RobloxSession.Identify(session));
    }

    void Save(Account account)
    {
        store.Put(account);
        Fill(new[] { account.UserId });
        report("Saved " + account.Username + ".");
    }

    Task Remove()
    {
        var accounts = Selected;
        if (accounts.Count == 0) { report("Select an account to remove."); return Task.CompletedTask; }
        string names = string.Join(", ", accounts.Select(a => a.Username));
        if (MessageBox.Show(this, "Remove " + names + " from this PC?\n\nThis does not sign the account out of Roblox. To end its session, log out of other devices in Roblox settings.",
                "Remove saved account", MessageBoxButtons.OKCancel, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.OK) {
            store.Remove(accounts.Select(a => a.UserId));
            Fill(new long[0]);
            report("Removed " + names + ".");
        }
        return Task.CompletedTask;
    }

    async Task Start()
    {
        string id = place.Text.Trim();
        if (!System.Text.RegularExpressions.Regex.IsMatch(id, @"\A[1-9][0-9]{0,18}\z")) { report("Enter a numeric place ID."); return; }
        var accounts = Selected;
        if (accounts.Count == 0) {
            await start(id, null);
            report("Enter a session in the new terminal. It will not be saved.");
            return;
        }
        var problems = new List<string>();
        foreach (var account in accounts) {
            report("Starting " + account.Username + "…");
            try {
                // Checks the session first and keeps it current if Roblox replaced it.
                var current = await RobloxSession.Identify(account.Session);
                store.Put(current);
                await start(id, current);
            }
            catch (Exception e) { problems.Add(account.Username + ": " + Explain(e)); }
        }
        Fill(accounts.Select(a => a.UserId).ToList());
        report(problems.Count > 0 ? string.Join("\n", problems)
            : "Opened a terminal for each account. Keep them open. Closing this window stops the dashboard only.");
    }

    string AskSession()
    {
        using (var form = new Form {
            Text = "Paste session", StartPosition = FormStartPosition.CenterParent, FormBorderStyle = FormBorderStyle.FixedDialog,
            MinimizeBox = false, MaximizeBox = false, ShowInTaskbar = false, Font = Font,
            AutoScaleDimensions = new SizeF(96, 96), AutoScaleMode = AutoScaleMode.Dpi, ClientSize = new Size(430, 150)
        }) {
            var label = new Label { Text = "Paste the account's .ROBLOSECURITY value. Anyone who has it can use the account, so never share it." };
            var box = new TextBox { UseSystemPasswordChar = true, AccessibleName = "Session value" };
            var save = new Button { Text = "Save account", DialogResult = DialogResult.OK };
            var cancel = new Button { Text = "Cancel", DialogResult = DialogResult.Cancel };
            label.SetBounds(16, 12, 398, 44);
            box.SetBounds(16, 60, 398, 28);
            save.SetBounds(180, 104, 130, 32);
            cancel.SetBounds(320, 104, 94, 32);
            form.Controls.AddRange(new Control[] { box, save, cancel, label });
            form.AcceptButton = save;
            form.CancelButton = cancel;
            return form.ShowDialog(this) == DialogResult.OK ? box.Text : null;
        }
    }
}
