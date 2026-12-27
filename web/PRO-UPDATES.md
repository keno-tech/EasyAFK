# Pro updates for Windows

An active trial or paid subscription can receive a dismissible English or
Thai notice in the dashboard. **Open downloads** opens `/download/` on the
configured EasyAFK service. Sign in there, download the installer and run it
when ready. **Later** hides the notice for that version until the dashboard
page is reloaded. Session controls stay available while the notice is visible.

The dashboard checks after the first confirmed grant and then at most once
per 24 hours per service. A background thread posts `{}` to
`/api/v1/updates/` with the same device authorization header used for
verification. The browser only receives a newer version string. Neither the
installed version nor any game data is sent. The local
`pro-updates.sqlite3` file beside `device.json` stores the service origin,
attempt time and remote version. A failed check leaves activation intact.
Community builds skip this check. Pro never uses the community update feed.

## Prepare a new build

Increase `<Version>` in `windows/EasyAFKSetup.csproj` using three numeric
components, for example `1.10.0`. Build from a full checkout in a private
staging directory. From the repository root on Windows run

```powershell
python scripts/package-pro.py --origin https://app.example.com --out C:\Releases\EasyAFK
```

Use the exact deployed site origin. Every fresh package, including a
rebuild in the same directory, starts with `"authenticode": null` in
`release.json`. Local development can use an unsigned loopback build made
with `--origin http://127.0.0.1:8000`. Keep this build private. The signing
script refuses to sign loopback builds.

## Sign and verify a production release

Use **Windows PowerShell 5.1** (`powershell.exe`) on a trusted Windows
release workstation with the x64 Windows SDK Signing Tools and an
installed code-signing certificate. Obtain the 40-character
certificate thumbprint and RFC 3161 timestamp URL from your signing provider.
The default certificate store is `CurrentUser\My`. Add `-MachineStore` for
`LocalMachine\My`. The script never exports a private key.

Run this offline check to verify both file hashes, product, version,
embedded service origin and runtime revision. It skips certificate lookup
and signing. Successful output only confirms the inputs are consistent.

```powershell
./scripts/sign-pro.ps1 -ReleaseDir C:\Releases\EasyAFK -WhatIf `
    -Thumbprint ('0' * 40) -TimestampUrl https://timestamp.example.invalid/
```

Review the trusted build source, release version and exact public service
origin before signing. Use the publisher thumbprint from your certificate
inventory and your provider's timestamp URL. Keep signing keys off the web
host and outside the repository.

```powershell
./scripts/sign-pro.ps1 -ReleaseDir C:\Releases\EasyAFK `
    -Thumbprint $env:CODE_SIGNING_THUMBPRINT -TimestampUrl $env:TIMESTAMP_URL
```

The script uses [Microsoft SignTool](https://learn.microsoft.com/en-us/windows/win32/seccrypto/signtool)
to sign a temporary copy and request a SHA-256 timestamp. It checks
Windows trust using `Get-AuthenticodeSignature` and `signtool verify /pa /all /tw`.
Warnings, an unexpected signer, catalog-only signatures and missing
timestamps stop publication. After verification it replaces the installer
and refreshes its SHA-256 digest in `release.json`. The source ZIP stays
unchanged. If a command fails, stop distribution and inspect the staged
files before retrying.

Before copying the package to production, run the following on a trusted
Windows verifier with the SDK signing tools. It needs no private key.
Supply the approved publisher thumbprint independently of the manifest.
This also works on a copy retrieved from the distribution host.

```powershell
./scripts/sign-pro.ps1 -VerifyOnly -ReleaseDir C:\Releases\EasyAFK `
    -Thumbprint $env:CODE_SIGNING_THUMBPRINT
```

Only publish on success. Windows must trust the installer, and both
package hashes and the following lowercase fields under `authenticode`
must match the verification result.

| Field | Expected value |
| --- | --- |
| `signer_thumbprint` | The approved publisher certificate thumbprint, 40 hex characters |
| `timestamp_thumbprint` | The timestamp certificate thumbprint, 40 hex characters |
| `installer_sha256` | The signed installer digest, also stored in `sha256["EasyAFKSetup.exe"]` |

The manifest records a Windows verification result. Someone who can
replace both the files and the JSON can forge that record. The Linux web
host can check consistency and pin the publisher, but the independent
Windows verification above establishes trust in the executable. Keep the
release directory read-only to the web process and transfer it over a
trusted channel. When renewing the publisher certificate, coordinate the
new approved thumbprint with the web release.

Follow [the deployment instructions](DEPLOY.md) to transfer a tested build,
with the manifest last. Signing does not publish anything. Archive the
matching source and installer for each release.

## Offline regression tests

Run `python -B scripts/test-sign-pro.py -v` on Windows from a full checkout
with the .NET 8 SDK, Git and Python 3.12 or later. Tests package into
temporary directories, check changes to the source, installer and metadata,
and confirm a fabricated record cannot pass Windows verification. A test
with an authorized production signing certificate is still required before
distribution.
