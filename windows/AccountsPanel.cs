using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Threading.Tasks;
using System.Windows.Forms;
using static Ui;

/// <summary>The saved account list, with controls to add and remove accounts. The dashboard starts them.</summary>
internal sealed class AccountsPanel : Panel
{
    readonly AccountStore store;
    readonly string browserFolder;
    readonly Action<string> report;
    readonly ListView list = new ListView();
    readonly Button[] buttons;

    public AccountsPanel(AccountStore store, string browserFolder, Action<string> report)
    {
        this.store = store;
        this.browserFolder = browserFolder;
        this.report = report;
        Size = new Size(554, 184);
        list.SetBounds(0, 0, 554, 136);
        list.View = View.Details;
        list.FullRowSelect = true;
        list.HideSelection = false;
        list.HeaderStyle = ColumnHeaderStyle.Nonclickable;
        list.BorderStyle = BorderStyle.FixedSingle;
        list.BackColor = Color.FromArgb(24, 33, 51);
        list.ForeColor = Color.White;
        list.Columns.Add("", 278);
        list.Columns.Add("", 240);
        list.Resize += (s, e) => {
            list.Columns[0].Width = list.ClientSize.Width / 2;
            list.Columns[1].Width = Math.Max(0, list.ClientSize.Width / 2 - SystemInformation.VerticalScrollBarWidth);
        };
        Controls.Add(list);
        buttons = new[] {
            Command(0, SignIn),
            Command(189, Paste),
            Command(378, Remove)
        };
        Localize();
        store.Changed += () => Fill(Selected.Select(a => a.UserId).ToList());
    }

    public void Localize()
    {
        list.AccessibleName = T("Saved accounts", "บัญชีที่บันทึกไว้");
        list.Columns[0].Text = T("Account", "บัญชี");
        list.Columns[1].Text = T("Last used", "ใช้ล่าสุด");
        buttons[0].Text = T("Add account", "เพิ่มบัญชี");
        buttons[1].Text = T("Paste session", "วางค่าเซสชัน");
        buttons[2].Text = T("Remove", "ลบออก");
        Fill(Selected.Select(a => a.UserId).ToList());
    }

    Button Command(int x, Func<Task> run)
    {
        var button = new Button {
            FlatStyle = FlatStyle.Flat, BackColor = Color.FromArgb(42, 57, 78), Cursor = Cursors.Hand
        };
        button.SetBounds(x, 145, 176, 39);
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

    internal static string Explain(Exception e) =>
        e is TaskCanceledException ? T("Roblox did not answer in time. Try again.", "Roblox ไม่ตอบสนองภายในเวลาที่กำหนด ลองอีกครั้ง")
        : e is HttpRequestException && e.InnerException != null ? T("Could not reach Roblox. Check your connection.", "เชื่อมต่อ Roblox ไม่ได้ ตรวจสอบการเชื่อมต่ออินเทอร์เน็ต")
        : e.Message;

    void Fill(ICollection<long> selected)
    {
        list.BeginUpdate();
        list.Items.Clear();
        foreach (var account in store.Items)
            list.Items.Add(new ListViewItem(new[] { account.Username, account.Expired ? T("Sign in again", "เข้าสู่ระบบอีกครั้ง") : account.LastUsed.ToLocalTime().ToString("g", DisplayCulture) }) {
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
        if (session == null) { report(T("That is not a session value.", "ค่าเซสชันไม่ถูกต้อง")); return; }
        report(T("Checking the session with Roblox…", "กำลังตรวจสอบเซสชันกับ Roblox…"));
        Save(await RobloxSession.Identify(session));
    }

    void Save(Account account)
    {
        store.Put(account);
        Fill(new[] { account.UserId });
        report(T("Saved " + account.Username + ".", "บันทึก " + account.Username + " แล้ว"));
    }

    Task Remove()
    {
        var accounts = Selected;
        if (accounts.Count == 0) { report(T("Select an account to remove.", "เลือกบัญชีที่ต้องการลบออก")); return Task.CompletedTask; }
        string names = string.Join(", ", accounts.Select(a => a.Username));
        if (MessageBox.Show(this, T("Remove " + names + " from this PC?\n\nThis does not sign the account out of Roblox. To end its session, log out of other devices in Roblox settings.",
                "ต้องการลบ " + names + " ออกจากเครื่องนี้หรือไม่\n\nบัญชียังคงเข้าสู่ระบบ Roblox อยู่ หากต้องการสิ้นสุดเซสชัน ให้ออกจากระบบบนอุปกรณ์อื่นในการตั้งค่า Roblox"),
                T("Remove saved account", "ลบบัญชีที่บันทึกไว้"), MessageBoxButtons.OKCancel, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.OK) {
            store.Remove(accounts.Select(a => a.UserId));
            Fill(new long[0]);
            report(T("Removed " + names + ".", "ลบ " + names + " ออกแล้ว"));
        }
        return Task.CompletedTask;
    }

    string AskSession()
    {
        using (var form = new Form {
            Text = T("Paste session", "วางค่าเซสชัน"), StartPosition = FormStartPosition.CenterParent, FormBorderStyle = FormBorderStyle.FixedDialog,
            MinimizeBox = false, MaximizeBox = false, ShowInTaskbar = false, Font = Font,
            AutoScaleDimensions = new SizeF(96, 96), AutoScaleMode = AutoScaleMode.Dpi, ClientSize = new Size(470, 188)
        }) {
            var label = new Label { Text = T("Paste the account's .ROBLOSECURITY value. Anyone who has it can use the account, so never share it.",
                "วางค่า .ROBLOSECURITY ของบัญชี ผู้ที่มีค่านี้สามารถใช้บัญชีของคุณได้ อย่าเปิดเผยค่านี้แก่ผู้อื่น") };
            var box = new TextBox { UseSystemPasswordChar = true, AccessibleName = T("Session value", "ค่าเซสชัน") };
            var save = new Button { Text = T("Save account", "บันทึกบัญชี"), DialogResult = DialogResult.OK };
            var cancel = new Button { Text = T("Cancel", "ยกเลิก"), DialogResult = DialogResult.Cancel };
            label.SetBounds(16, 14, 438, 66);
            box.SetBounds(16, 86, 438, 28);
            save.SetBounds(202, 132, 138, 39);
            cancel.SetBounds(350, 132, 104, 39);
            form.Controls.AddRange(new Control[] { box, save, cancel, label });
            form.AcceptButton = save;
            form.CancelButton = cancel;
            return form.ShowDialog(this) == DialogResult.OK ? box.Text : null;
        }
    }
}
