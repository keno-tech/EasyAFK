# Sign a staged Pro build or verify a signed release on a separate Windows workstation.
# Windows PowerShell 5.1 provides metadata-only inspection via ReflectionOnlyLoad.
#Requires -Version 5.1
[CmdletBinding(SupportsShouldProcess, DefaultParameterSetName='Sign')]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('\A[0-9a-fA-F]{40}\z')]
    [string] $Thumbprint,
    [Parameter(Mandatory, ParameterSetName='Sign')]
    [uri] $TimestampUrl,
    [string] $ReleaseDir,
    [Parameter(ParameterSetName='Sign')]
    [switch] $MachineStore,
    [Parameter(Mandatory, ParameterSetName='Verify')]
    [switch] $VerifyOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (-not $ReleaseDir) { $ReleaseDir = Join-Path $PSScriptRoot '..\web\downloads' }

if ($PSEdition -ne 'Desktop') { throw 'Run this script with Windows PowerShell 5.1 (powershell.exe).' }
if ($VerifyOnly -and $WhatIfPreference) { throw 'Verification requires a real check. Remove -WhatIf.' }
if (-not $VerifyOnly -and (-not $TimestampUrl.IsAbsoluteUri -or $TimestampUrl.Scheme -notin 'http', 'https' -or
    $TimestampUrl.UserInfo -or -not $TimestampUrl.IsWellFormedOriginalString())) {
    throw 'Supply an HTTP or HTTPS RFC 3161 timestamp server URL without credentials.'
}

function Read-EmbeddedText([Reflection.Assembly] $Assembly, [string] $Name) {
    $resource = $Assembly.GetManifestResourceInfo($Name)
    if (-not $resource -or -not ($resource.ResourceLocation -band [Reflection.ResourceLocation]::Embedded)) {
        throw "Missing embedded resource $Name."
    }
    $reader = [IO.StreamReader]::new($Assembly.GetManifestResourceStream($Name))
    try { return $reader.ReadToEnd().Trim() } finally { $reader.Dispose() }
}

function Get-SigningTool {
    # Resolve the SDK tool from its installation directory, never from the release or current directory.
    $kits = Get-ItemPropertyValue -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows Kits\Installed Roots' -Name KitsRoot10
    $tool = Get-ChildItem -Path (Join-Path $kits 'bin\10.*\x64\signtool.exe') -File |
        Sort-Object { [version]$_.Directory.Parent.Name } -Descending | Select-Object -First 1
    if (-not $tool) { throw 'Install Windows SDK Signing Tools for Desktop Apps.' }
    $toolSignature = Get-AuthenticodeSignature -LiteralPath $tool.FullName
    if ($toolSignature.Status -ne 'Valid' -or $toolSignature.SignerCertificate.Subject -notmatch '(^|, )O=Microsoft Corporation(,|$)') {
        throw 'Cannot verify the Microsoft signature on the Windows SDK signing tool.'
    }
    return $tool.FullName
}

function Get-VerifiedSignature([string] $Path, [string] $ExpectedThumbprint) {
    # Hold the file open for reading through both trust checks and hashing.
    $stream = [IO.File]::Open($Path, 'Open', 'Read', 'Read')
    try {
        $signature = Get-AuthenticodeSignature -LiteralPath $Path
        if ($signature.Status -ne 'Valid' -or $signature.SignatureType -ne 'Authenticode' -or
            $signature.SignerCertificate.Thumbprint -ne $ExpectedThumbprint -or -not $signature.TimeStamperCertificate) {
            throw 'Expected a valid embedded timestamped signature from the selected certificate.'
        }
        $tool = Get-SigningTool
        & $tool verify /pa /all /tw $Path | Out-Host
        if ($LASTEXITCODE -ne 0) { throw 'Signature or timestamp verification failed.' }
        return [ordered]@{
            signer_thumbprint = $signature.SignerCertificate.Thumbprint.ToLowerInvariant()
            timestamp_thumbprint = $signature.TimeStamperCertificate.Thumbprint.ToLowerInvariant()
            installer_sha256 = (Get-FileHash -InputStream $stream -Algorithm SHA256).Hash.ToLowerInvariant()
        }
    } finally { $stream.Dispose() }
}

function Get-ReleaseHash([string] $Path) {
    # Windows PowerShell 5.1's Get-FileHash internally skips reading paths under -WhatIf.
    $stream = [IO.File]::OpenRead($Path)
    try {
        return (Get-FileHash -InputStream $stream -Algorithm SHA256).Hash.ToLowerInvariant()
    } finally { $stream.Dispose() }
}

$folder = (Get-Item -LiteralPath $ReleaseDir).FullName
$installer = Join-Path $folder 'EasyAFKSetup.exe'
$source = Join-Path $folder 'EasyAFK-Pro-Source.zip'
$manifest = Join-Path $folder 'release.json'
$original = [IO.File]::ReadAllText($manifest)
$release = $original | ConvertFrom-Json
$product = [Diagnostics.FileVersionInfo]::GetVersionInfo($installer)
if ($product.ProductName -cne 'EasyAFK Pro for Windows' -or
    $release.version -cnotmatch '\A[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}\z' -or
    $product.ProductVersion.Split('+')[0] -cne $release.version) {
    throw 'Expected a Pro installer matching the release version.'
}
if ((Get-ReleaseHash $installer) -cne $release.sha256.'EasyAFKSetup.exe' -or
    (Get-ReleaseHash $source) -cne $release.sha256.'EasyAFK-Pro-Source.zip') {
    throw 'Package hashes differ from release.json. Rebuild before signing.'
}
$assembly = [Reflection.Assembly]::ReflectionOnlyLoad([IO.File]::ReadAllBytes($installer))
if ((Read-EmbeddedText $assembly 'dashboard/service-url.txt') -cne $release.origin -or
    (Read-EmbeddedText $assembly 'dashboard/version.txt') -cne $release.version -or
    $release.runtime -cnotmatch '\A[0-9a-f]{40}\z' -or
    (Read-EmbeddedText $assembly 'setup.sh') -cnotmatch ("local revision=" + $release.runtime + "\b")) {
    throw 'The embedded service origin, version or runtime does not match release.json.'
}
if ($release.PSObject.Properties.Name -cnotcontains 'authenticode') {
    throw 'Signing state missing. Rebuild with package-pro.py before signing.'
}
if (-not $WhatIfPreference -and ($release.origin -cnotmatch '\Ahttps://' -or ([uri]$release.origin).IsLoopback)) {
    throw 'Signing and verification require a public HTTPS service origin.'
}
if ($VerifyOnly) {
    if ($null -eq $release.authenticode) { throw 'Unsigned build. Sign it before verification.' }
    $verified = Get-VerifiedSignature $installer $Thumbprint
    if ($verified.signer_thumbprint -cne $release.authenticode.signer_thumbprint -or
        $verified.timestamp_thumbprint -cne $release.authenticode.timestamp_thumbprint -or
        $verified.installer_sha256 -cne $release.authenticode.installer_sha256 -or
        $verified.installer_sha256 -cne $release.sha256.'EasyAFKSetup.exe' -or
        (Get-ReleaseHash $source) -cne $release.sha256.'EasyAFK-Pro-Source.zip' -or
        [IO.File]::ReadAllText($manifest) -cne $original) {
        throw 'The verified release and the recorded signing metadata differ.'
    }
    Write-Output "Verified $installer SHA256 $($verified.installer_sha256)"
    return
}
if ($null -ne $release.authenticode) { throw 'Already marked as signed. Use -VerifyOnly or rebuild.' }
if (-not $PSCmdlet.ShouldProcess($installer, 'Sign, timestamp, verify and update release.json')) { return }
if ((Get-AuthenticodeSignature -LiteralPath $installer).Status -ne 'NotSigned') {
    throw 'Expected an unsigned installer. Rebuild before signing.'
}
$tool = Get-SigningTool
$store = if ($MachineStore) { 'LocalMachine' } else { 'CurrentUser' }
$certificate = Get-Item -LiteralPath "Cert:\$store\My\$Thumbprint"
if (-not $certificate.HasPrivateKey) { throw 'The installed certificate has no associated private key.' }

$prefix = Join-Path $folder ([Guid]::NewGuid().ToString('N'))
$signed = "$prefix.exe"
$draft = "$prefix.json"
$backup = "$prefix.original"
try {
    [IO.File]::Copy($installer, $signed)
    if ((Get-ReleaseHash $signed) -cne $release.sha256.'EasyAFKSetup.exe') { throw 'Installer changed.' }
    $options = @('sign', '/s', 'My', '/sha1', $Thumbprint, '/fd', 'SHA256', '/tr', $TimestampUrl.AbsoluteUri, '/td', 'SHA256')
    if ($MachineStore) { $options += '/sm' }
    & $tool @options $signed
    if ($LASTEXITCODE -ne 0) { throw 'Signing or timestamping failed.' }
    $verified = Get-VerifiedSignature $signed $Thumbprint

    if ([IO.File]::ReadAllText($manifest) -cne $original -or
        (Get-ReleaseHash $installer) -cne $release.sha256.'EasyAFKSetup.exe' -or
        (Get-ReleaseHash $signed) -cne $verified.installer_sha256 -or
        (Get-ReleaseHash $source) -cne $release.sha256.'EasyAFK-Pro-Source.zip') {
        throw 'The release changed during signing. Start again with a stable build.'
    }
    $release.sha256.'EasyAFKSetup.exe' = $verified.installer_sha256
    $release.authenticode = $verified
    [IO.File]::WriteAllText($draft, ($release | ConvertTo-Json -Depth 10), [Text.UTF8Encoding]::new($false))
    [IO.File]::Replace($signed, $installer, $backup)
    try {
        [IO.File]::Replace($draft, $manifest, "$prefix.previous")
    } catch {
        # Keep the backup for recovery if rollback itself fails.
        [IO.File]::Replace($backup, $installer, $signed)
        throw
    }
    [IO.File]::Delete($backup)
    [IO.File]::Delete("$prefix.previous")
    Write-Output "Verified $installer SHA256 $($release.sha256.'EasyAFKSetup.exe')"
} finally {
    [IO.File]::Delete($signed)
    [IO.File]::Delete($draft)
}
