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
4. For authorized testing, enter a numeric place ID in the launcher
   and choose **Start client**. The session prompt is in the new Linux
   terminal. Use a separate test account and leave its terminal open.
   Never type a password, session value or authentication code in the
   place ID field. Repeat with a different test account for each client.

EasyAFK is unofficial. Roblox can block a session or take action against
an account. Successful installation does not establish game compatibility.
Stop if Roblox declines the session. See the main README for account risks.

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

## Troubleshooting and removal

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
This leaves WSL and other distributions installed.

## Build

From the repository root, with the .NET SDK and NuGet access, run
`dotnet build windows/EasyAFKSetup.csproj -c Release`. The standalone
executable is `windows/bin/Release/net48/EasyAFKSetup.exe`. Linux scripts
are embedded. The executable uses the Windows .NET Framework runtime.
