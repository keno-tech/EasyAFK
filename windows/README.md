# EasyAFK for Windows

This is an unsigned Windows launcher for EasyAFK. Use a 64-bit Windows 11 PC
or Windows 10 22H2 with current WSL 2, .NET Framework 4.8, virtualization
enabled, an internet connection and at least 20 GiB of free disk space.
Plan for several gigabytes of downloads and a first-time Linux build.

Use **ไทย** or **English** in the upper right to change the setup, startup,
help and account windows. The launcher starts in the language of Windows
when supported, then remembers your selection in
`%LOCALAPPDATA%\Tonic\language.txt`. The browser dashboard has its own
language switch. Technical logs and operating system prompts keep their
original language.

เลือก **ไทย** หรือ **English** ที่มุมขวาบนเพื่อเปลี่ยนภาษาของตัวติดตั้ง
หน้าต่างจัดการบัญชี และคำแนะนำ โปรแกรมจะจำภาษาที่เลือกไว้
แดชบอร์ดในเบราว์เซอร์มีปุ่มเปลี่ยนภาษาแยกกัน หากมีปัญหาให้เลือก
**วิธีแก้ปัญหา** หรือ **บันทึกการติดตั้ง** อย่าส่งรหัสผ่าน คุกกี้
หรือคีย์เปิดใช้งานให้ฝ่ายช่วยเหลือ

1. Download **EasyAFKSetup.exe** from your EasyAFK account for Pro or from
   the community release for the free edition. Double-click it and review
   Windows, disk space and WSL availability. Choose **Install** to continue.
   Setup checks virtualization and WSL 2 before importing Ubuntu.
2. If WSL is missing, Windows may ask for administrator approval.
   If Windows requires a restart, restart and open **EasyAFK Pro** or **EasyAFK**
   from your desktop. Windows security policy may block unsigned apps.
3. The launcher builds EasyAFK, runs offline checks and opens the dashboard
   at http://127.0.0.1:8765/. Keep the launcher open. For Pro, copy the
   activation key from your EasyAFK account and enter it in **Activate Pro**
   on that dashboard. English and Thai activation instructions are available.
   A trial or active subscription and an internet connection are required.
4. Choose **Add account** and sign in on the Roblox page that opens. This is
   needed once per account. To skip the browser, choose **Paste session** and
   paste the account's .ROBLOSECURITY value instead. You can also add accounts
   from the dashboard, which opens the same sign-in window.
5. For authorized testing, pick a game for each account in the dashboard and
   choose **Start**. Clients run in the background, without terminals. Keep the
   launcher open or minimized while they run.

EasyAFK is unofficial. [Roblox's third-party program rules](https://en.help.roblox.com/hc/en-us/articles/56300668614548-Third-Party-Programs-and-Your-Roblox-Account)
prohibit running multiple clients on one device and automated play. Roblox
can block a session or take action against an account. Successful installation
does not establish game compatibility.
Stop if Roblox declines the session. See the main README for account risks.

## Saved accounts

- Accounts are saved in `%LOCALAPPDATA%\Tonic\accounts.dat`: username, user ID,
  session and last use. Windows encrypts the file for your Windows user, so
  other users and other PCs cannot read it. Programs you run as yourself can
  still decrypt it. Passwords are never saved.
- The launcher asks Roblox who the session belongs to when you add an account
  and each time you start it. If Roblox rejects a session, add the account
  again. The saved entry is updated, not duplicated.
- **Remove** deletes the saved session from this PC. It does not sign the
  account out. Do that in Roblox settings.
- The dashboard sees usernames and user IDs, never a session. The session goes
  from the launcher to the client through pipes. It is not put in a command
  line, an environment variable, a Linux file or the setup log.
- If Roblox rejects a session, the list says **Sign in again** and **Start** in
  the dashboard opens the sign-in window.
- Sign-in uses Microsoft Edge WebView2 in private mode, which current Windows
  includes. The window title shows the page address.

## Security checks

When Roblox wants a security check, the dashboard names the account at the top. Choose
**Open Roblox** there. A window opens the game's page signed in as that account. Press
**Play** and complete the check yourself in the Roblox app, which has to be installed.
EasyAFK reads the Roblox app's log to see that the account got into the game, then the
waiting client joins by itself. Close the Roblox app then. It stays signed in as that account.

## What setup changes

- A shortcut opens the copy in `%LOCALAPPDATA%\Tonic`. The setup log,
  distro name and Ubuntu virtual disk live in that directory. The launcher
  checks the Ubuntu root filesystem against a pinned SHA-256 before import.
- A dedicated WSL 2 distribution gets Ubuntu 24.04, Docker Engine, Git,
  Python and a non-root user named tonic with Docker access. Docker access
  confers administrative control over that Linux environment. No Docker
  Desktop installation or existing Ubuntu login is needed.
- The bootstrapper fetches the public Tonic revision pinned in setup.sh
  and its Git submodules. Installing the app requires no Roblox account.
  The first live launch downloads and verifies the game package separately.
- **EasyAFK Pro** installs as `EasyAFKProSetup.exe` with its own
  **EasyAFK Pro** shortcut. To update, close the launcher and run the latest
  installer from your EasyAFK account. Pro never checks the public release
  feed. Both editions share saved accounts and the WSL installation. Close
  one edition before opening the other. Each start restores that edition's
  dashboard. Unlinking an installation in your account frees a device slot.
- From version 1.4.0 the **community edition updates itself**. Each time it opens, it asks
  GitHub for the newest release, installs it and carries on. It never updates while
  it is open, because that would close your clients. It says so in its window if a
  new version is out, and you get it the next time you open it. Saved accounts are kept.
- An automatic update is installed only if it is signed with the maintainer's update key, which
  is not on GitHub. It never goes back to an older version. The check sends
  nothing about you or your accounts, only a normal web request to GitHub.
- To turn automatic updates off in the community edition, create an empty file named `no-updates.txt` in
  `%LOCALAPPDATA%\Tonic`. You can then update by hand: close EasyAFK and run
  the newer installer.
- Some updates change the Linux side too, which can take several minutes. The launcher
  uses the fixed Tonic revision in setup.sh and does not pull arbitrary changes from main.
- Idle clients are parked once in the game. On every start the launcher creates
  encrypted swap in its own distribution, up to 24 GiB, and leaves at least 15 GiB
  of the drive free. It also turns off WSL's own unencrypted swap, for all your WSL
  distributions, until WSL restarts. With less than 19 GiB free, clients still run
  but parking limits only CPU. See [Park idle clients](../README.md#park-idle-clients).

- Clients draw on the graphics card through WSL when Windows offers one, and in
  software otherwise. Each client keeps some graphics memory until it closes,
  also in Saver.

## Troubleshooting and removal

**Disk space drops after a client crashes.** Older EasyAFK builds could leave
large memory dumps in `%TEMP%\wsl-crashes`. [WSL keeps 10 dumps by default](https://learn.microsoft.com/en-us/windows/wsl/wsl-config#main-wsl-settings),
and each can be several gigabytes. This build blocks those dumps for newly
started clients without changing other WSL apps or requiring a WSL restart.
It does not prevent the client from crashing or remove existing files.

To recover space, open `%TEMP%\wsl-crashes` in File Explorer. Look for files
like `wsl-crash-…-_shared_runtime-11.dmp` from the time of the crash. Delete
only the dumps you recognize and no longer need. If they went to the Recycle
Bin, remove those same files there to reclaim the space. Leave the Tonic
virtual disk in place. Dumps can contain sign-in data. When reporting a
crash, share the time, EasyAFK version and what happened just before it
instead of sending the dump.

**"Virtualization is turned off in this PC's BIOS"** means Windows cannot start
Linux until you change a BIOS setting. Restart, open the BIOS (usually Del or F2)
and turn on **SVM Mode** on AMD or **Intel Virtualization Technology** on Intel.
Save, start Windows and open EasyAFK again. To check it in Windows, open Task
Manager, then Performance and CPU. Virtualization should say Enabled.

**View setup log** opens the local log. Check available disk space,
WSL updates, CPU virtualization and port 8765 before retrying. The log
covers setup and dashboard errors. If Windows cannot run WSL, see https://learn.microsoft.com/windows/wsl/install.

Closing the launcher also stops the dashboard and every running client. It asks
first if any are running. To remove EasyAFK, close it and read
the exact distribution name from `%LOCALAPPDATA%\Tonic\distro.txt`.
Check it against `wsl --list --verbose` in PowerShell. Only if you intend
to delete that distribution and all of its data, run
`wsl --unregister YOUR_TONIC_DISTRO_NAME` using that exact name.
Remove the EasyAFK and EasyAFK Pro shortcuts and the Tonic folder in LocalAppData.
Deleting that folder also deletes your saved accounts.
This leaves WSL and other distributions installed. If you have Pro, unlink
the computer first. Uninstalling does not cancel a subscription. Cancel
through **Manage billing** in your account.

## Build

From the repository root, with the .NET SDK and NuGet access, run
`dotnet build windows/EasyAFKSetup.csproj -c Release`. The standalone
executable is `windows/bin/Release/net48/EasyAFKSetup.exe`. Linux scripts,
the dashboard and the WebView2 libraries are embedded. The executable uses the Windows .NET Framework runtime.
On Linux, `python3 -B scripts/test-windows.py` tests the Linux side with a fake launcher.
`dotnet run --project scripts/update-tests` tests the updater and the Roblox log.
On Windows, `dotnet run --project scripts/window-tests` tests the security check window.

### Pro build

Use the same launcher project with your public billing origin. For example,

```powershell
dotnet build windows/EasyAFKSetup.csproj -c Release -p:EasyAfkServiceUrl=https://app.example.com
```

Use an HTTPS origin with an optional port, without a trailing slash, path,
credentials or query. Only the public origin belongs in the binary. Never
supply any API secret or a customer key. MSBuild generates the embedded
`dashboard/service-url.txt` resource in the intermediate build directory.
It ignores any local `dashboard/service-url.txt` in the checkout. Omitting
`EasyAfkServiceUrl` builds the community edition. Both builds output
`EasyAFKSetup.exe`. Keep each edition's artifacts separate and provide
the corresponding GPL source with the download.

For local tests, `-p:EasyAfkServiceUrl=http://127.0.0.1:8000` is accepted.
The licensing request originates inside the dedicated WSL distribution.
With default NAT networking, its loopback address belongs to Linux. Use
a reachable HTTPS testing origin or ensure the server is available on
loopback in both the guest and the Windows browser.

On Windows, run `./windows/test-pro-build.ps1` from PowerShell to check
origin validation, the compiled edition flag, the embedded dashboard,
setup prerequisites and both languages across consecutive Pro and
community builds. The test uses hidden controls with a temporary language
preference and no saved accounts. It writes to
`windows/bin/ProTest` and `windows/obj/ProTest` and never starts setup.

## Community release

1. Raise `<Version>` in `EasyAFKSetup.csproj`. If anything outside `dashboard/` and
   `windows/` changed that clients need, also set `revision` in `setup.sh` to that commit
   and add the old one to `previous`.
2. Commit and push to main. Wait for the **windows** test on GitHub to pass.
3. Run `scripts/release-windows NOTES.md --publish`. It tests, builds, signs and publishes,
   then downloads the release the way an installed copy does.

It needs the private update key, by default `~/.config/easyafk-release/update-key.pem`. Keep a
backup. Without it, installed copies cannot be updated and everyone has to install by hand once.
Anyone who has it can run code on every user's PC. Never commit it.

Installed copies read the release that GitHub marks as latest. If you ever publish something
other than a Windows version there, add `--latest=false`, or updates stop.
