# EasyAFK for Windows

This is an unsigned Windows launcher for EasyAFK. Use a 64-bit Windows 11 PC
or Windows 10 22H2 with current WSL 2, .NET Framework 4.8, virtualization
enabled, an internet connection and at least 20 GiB of free disk space.
Plan for several gigabytes of downloads and a first-time Linux build.

1. Copy **EasyAFKSetup.exe** to the PC and double-click it. Select **Install**.
2. If WSL is missing, Windows may ask for administrator approval.
   If Windows requires a restart, restart and open **EasyAFK**
   from your desktop. Windows security policy may block unsigned apps.
3. The launcher builds EasyAFK, runs offline checks and opens the dashboard
   at http://127.0.0.1:8765/. Keep the launcher open.
4. Choose **Add account** and sign in on the Roblox page that opens. This is
   needed once per account. To skip the browser, choose **Paste session** and
   paste the account's .ROBLOSECURITY value instead.
5. For authorized testing, select one or more accounts, enter a numeric place
   ID and choose **Start client**. Each account gets its own Linux terminal.
   Leave those terminals open. With no account selected, the terminal asks for
   a session and does not save it. Never type a password, session value or
   authentication code in the place ID field.

EasyAFK is unofficial. Roblox can block a session or take action against
an account. Successful installation does not establish game compatibility.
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
- The session goes to the client through a pipe in Linux memory. It is not put
  in a command line, an environment variable, a Linux file or the setup log.
- Sign-in uses Microsoft Edge WebView2 in private mode, which current Windows
  includes. The window title shows the page address.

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
- The launcher uses a fixed version. Reopening the shortcut starts the
  existing installation. It does not pull arbitrary changes from main.
- A newer launcher keeps the Linux version you already have. To update that too,
  stop your clients, close EasyAFK, delete `%LOCALAPPDATA%\Tonic\ready-v1` and
  open EasyAFK again. Setup then rebuilds. Saved accounts are kept.
- Idle clients are parked once in the game. WSL's own swap is not encrypted, so
  by default this limits only CPU, not memory. See [Park idle clients](../README.md#park-idle-clients).

## Troubleshooting and removal

**"Virtualization is turned off in this PC's BIOS"** means Windows cannot start
Linux until you change a BIOS setting. Restart, open the BIOS (usually Del or F2)
and turn on **SVM Mode** on AMD or **Intel Virtualization Technology** on Intel.
Save, start Windows and open EasyAFK again. To check it in Windows, open Task
Manager, then Performance and CPU. Virtualization should say Enabled.

**View setup log** opens the local log. Check available disk space,
WSL updates, CPU virtualization and port 8765 before retrying. The log
covers setup only. Client sessions use their own terminal. If Windows
cannot run WSL, see https://learn.microsoft.com/windows/wsl/install.

Closing the launcher stops the dashboard. Stop clients separately with
Ctrl-C in their terminals. To remove EasyAFK, close those windows and read
the exact distribution name from `%LOCALAPPDATA%\Tonic\distro.txt`.
Check it against `wsl --list --verbose` in PowerShell. Only if you intend
to delete that distribution and all of its data, run
`wsl --unregister YOUR_TONIC_DISTRO_NAME` using that exact name.
Remove the EasyAFK shortcut and the Tonic folder in LocalAppData.
Deleting that folder also deletes your saved accounts.
This leaves WSL and other distributions installed.

## Build

From the repository root, with the .NET SDK and NuGet access, run
`dotnet build windows/EasyAFKSetup.csproj -c Release`. The standalone
executable is `windows/bin/Release/net48/EasyAFKSetup.exe`. Linux scripts
and the WebView2 libraries are embedded. The executable uses the Windows .NET Framework runtime.
