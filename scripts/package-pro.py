"""Build the real Windows launcher and its source from one isolated desktop-only snapshot."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZipFile, ZIP_DEFLATED


ROOT = Path(__file__).resolve().parent.parent
EXE = "EasyAFKSetup.exe"
SOURCE = "EasyAFK-Pro-Source.zip"
PROJECT = "windows/EasyAFKSetup.csproj"
# Only build from known desktop inputs. An ignored .env, web secrets or game data
# must never make it into an MSBuild wildcard or the corresponding source ZIP.
FILES = {
    "windows": """AccountRequests.cs Accounts.cs AccountsPanel.cs EasyAFKSetup.csproj Play.cs
        Program.cs RobloxLog.cs SignIn.cs Ui.cs Updater.cs accounts.py app.manifest host.py linux.sh
        setup.sh swap.sh README.md""",
    "dashboard": """app.js bridge.py budget.py checks.py index.html lane.py launch.py locale.js modes.js
        cloud_preferences.py preferences.js pro_updates.js pro_updates.py
        pixels.py profile_lock.py raidlooks.py raids.js raids.py raidscreen.py rejoin.py saved_accounts.py
        server.py split.js style.css subscription.js subscription.py supervisor.py watch.py""",
    "scripts": "host-swap",
    "": "LICENSE THIRD-PARTY-NOTICES.md",
}


def validate(value):
    try:
        site = urlsplit(value)
        if not re.fullmatch(r"(https://[a-zA-Z0-9.-]+|http://127\.0\.0\.1)(:[1-9][0-9]{0,4})?", value):
            raise ValueError
        if site.port == 0 or not site.hostname:
            raise ValueError
    except ValueError as exc:
        raise ValueError("Use an HTTPS origin with no path, or http://127.0.0.1:8000 for local testing") from exc
    return value


def check_installer(path, origin, version):
    # Read managed resources without starting setup or touching the user's WSL environment.
    command = r"""
$ErrorActionPreference = 'Stop'
$assembly = [Reflection.Assembly]::ReflectionOnlyLoad([IO.File]::ReadAllBytes($env:EASYAFK_BUILD_FILE))
$resources = $assembly.GetManifestResourceNames()
foreach ($file in 'dashboard/service-url.txt','dashboard/server.py','dashboard/locale.js','dashboard/subscription.py',
                  'dashboard/preferences.js','dashboard/cloud_preferences.py','dashboard/version.txt',
                  'dashboard/pro_updates.js','dashboard/pro_updates.py',
                  'dashboard/subscription.js','dashboard/index.html','setup.sh','host.py','accounts.py') {
    if ($resources -notcontains $file) { throw "Missing resource $file" }
}
function Read-Resource([string] $Name) {
    $reader = [IO.StreamReader]::new($assembly.GetManifestResourceStream($Name))
    try { return $reader.ReadToEnd().Trim() } finally { $reader.Dispose() }
}
$product = [Diagnostics.FileVersionInfo]::GetVersionInfo($env:EASYAFK_BUILD_FILE)
if ($product.ProductName -cne 'EasyAFK Pro for Windows' -or
    $product.ProductVersion.Split('+')[0] -cne $env:EASYAFK_BUILD_VERSION -or
    (Read-Resource 'dashboard/service-url.txt') -cne $env:EASYAFK_BUILD_ORIGIN -or
    (Read-Resource 'dashboard/version.txt') -cne $env:EASYAFK_BUILD_VERSION) {
    throw 'Pro launcher metadata does not match the requested version and service origin.'
}
if ((Get-AuthenticodeSignature -LiteralPath $env:EASYAFK_BUILD_FILE).Status -ne 'NotSigned') {
    throw 'Expected a fresh unsigned installer before signing.'
}
"""
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", command],
                   env=dict(os.environ, EASYAFK_BUILD_FILE=str(path), EASYAFK_BUILD_ORIGIN=origin,
                            EASYAFK_BUILD_VERSION=version), check=True)


def build(origin, out):
    validate(origin)
    if os.name != "nt":
        raise ValueError("Run on Windows with the .NET SDK installed")
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out) as tmp:
        folder = Path(tmp)
        tree = folder / "EasyAFK-Pro"
        with ZipFile(folder / SOURCE, "w", compression=ZIP_DEFLATED) as archive:
            for directory, filenames in FILES.items():
                for name in filenames.split():
                    relative = Path(directory) / name
                    target = tree / relative
                    target.parent.mkdir(exist_ok=True, parents=True)
                    shutil.copyfile(ROOT / relative, target)
                    archive.write(target, target.relative_to(folder))
            project = (tree / PROJECT).read_text(encoding="utf-8")
            version = re.search(r"<Version>([0-9]+\.[0-9]+\.[0-9]+)</Version>", project)[1]
            version_file = tree / "dashboard/version.txt"
            version_file.write_text(version + "\n", encoding="utf-8")
            archive.write(version_file, version_file.relative_to(folder))
            setup = (tree / "windows/setup.sh").read_text(encoding="utf-8")
            revision = re.search(r"local revision=([0-9a-f]{40})", setup)[1]
            # The launcher obtains the pinned runtime separately. Include the
            # corresponding first-party runtime code, not a copy of the SaaS.
            runtime = folder / "linux-runtime.zip"
            subprocess.run(["git", "archive", "--format=zip", "-o", str(runtime), revision, "--",
                            "Cargo.toml", "Cargo.lock", "crates", "native", "patches", "scripts",
                            ".gitmodules", "Dockerfile", "LICENSE", "THIRD-PARTY-NOTICES.md"],
                           cwd=ROOT, check=True)
            archive.write(runtime, "EasyAFK-Pro/linux-runtime.zip")
            modules = subprocess.check_output(["git", "ls-tree", "-r", revision, "third_party"],
                                              cwd=ROOT, text=True)
            archive.writestr("EasyAFK-Pro/BUILD.txt", (
                "EasyAFK Pro for Windows. See LICENSE and THIRD-PARTY-NOTICES.md.\n"
                "Install the .NET 8 SDK on Windows. From this folder run:\n"
                f"dotnet build {PROJECT} -c Release -p:EasyAfkServiceUrl={origin}\n"
                f"The installer is windows/bin/Release/net48/{EXE}.\n\n"
                "The launcher fetches the separate Linux runtime via windows/setup.sh.\n"
                f"git clone https://github.com/keno-tech/EasyAFK.git runtime\n"
                f"git -C runtime checkout --detach {revision}\n"
                "git -C runtime submodule update --init --recursive\n"
                "The included runtime archive records the build sources for that revision.\n"
                "Pinned external submodules (URLs in .gitmodules):\n" + modules))
        subprocess.run(["dotnet", "build", PROJECT, "-c", "Release", "-nologo",
                        f"-p:EasyAfkServiceUrl={origin}"], cwd=tree, check=True)
        exe = tree / "windows/bin/Release/net48" / EXE
        check_installer(exe, origin, version)
        shutil.copyfile(exe, folder / EXE)
        hashes = {}
        for name in [EXE, SOURCE]:
            with (folder / name).open("rb") as file:
                hashes[name] = hashlib.file_digest(file, "sha256").hexdigest()
        # Never inherit signing metadata when rebuilding into an existing release directory.
        release = {"origin": origin, "version": version, "runtime": revision,
                   "sha256": hashes, "authenticode": None}
        (folder / "release.json").write_text(json.dumps(release, indent=2) + "\n", encoding="utf-8")
        # A missing or inconsistent manifest disables distribution during replacement.
        for name in (SOURCE, EXE, "release.json"):
            (folder / name).replace(out / name)
            print(out / name)
        print("Unsigned build. For production, sign and verify with scripts/sign-pro.ps1 before publishing.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="Public URL of your EasyAFK subscription service")
    parser.add_argument("--out", type=Path, default=ROOT / "web/downloads")
    args = parser.parse_args()
    try:
        build(args.origin, args.out.resolve())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
