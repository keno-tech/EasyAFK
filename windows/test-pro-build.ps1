# Run on Windows. Inspect each build in memory without opening the installer.
param([string]$Dotnet = 'dotnet')

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false  # Handle the expected validation failures below.
Add-Type -AssemblyName System.Windows.Forms
$project = Join-Path $PSScriptRoot 'EasyAFKSetup.csproj'
$out = Join-Path $PSScriptRoot 'bin\ProTest'
$intermediate = '-p:IntermediateOutputPath=obj/ProTest/'

function Assert-NativeWindowsUi([Reflection.Assembly]$Assembly) {
    # The form is never shown. This means no Shown callback, shortcut, WSL, downloads or sign-in.
    $ui = $Assembly.GetType('Ui', $true)
    $launcher = $Assembly.GetType('Launcher', $true)
    $checks = $Assembly.GetType('SetupChecks', $true).GetConstructors()[0]
    $state = $Assembly.GetType('Launcher+Stage', $true)
    $flags = [Reflection.BindingFlags]'Instance,NonPublic'
    $preference = [IO.Path]::GetTempFileName()
    $form = $null
    try {
        [IO.File]::WriteAllText($preference, 'en')
        $ui::LoadLanguage($preference)
        $low = $checks.Invoke(@(22631, 'AMD64', $true, (20GB - 1), $false))
        if ($low.Problem.Explanation -notlike '*20 GiB*') { throw 'Low disk space was not detected.' }
        if ($checks.Invoke(@(19045, 'AMD64', $true, 20GB, $false)).Problem) { throw 'A supported install was blocked.' }
        if ($checks.Invoke(@(22631, 'AMD64', $true, 8GB, $true)).Problem) { throw 'An existing installation was blocked.' }
        if (!$checks.Invoke(@(22631, 'AMD64', $false, 20GB, $true)).Problem) { throw 'Missing WSL was ignored.' }
        if (!$checks.Invoke(@(19044, 'AMD64', $true, 20GB, $false)).Problem) { throw 'An old Windows build was accepted.' }
        if (!$checks.Invoke(@(22631, 'x86', $true, 20GB, $false)).Problem) { throw '32-bit Windows was accepted.' }

        $store = $Assembly.GetType('AccountStore', $true).GetConstructors()[0].Invoke(@($preference + '.none'))
        $form = $launcher.GetConstructors($flags)[0].Invoke(@($false, $store))
        foreach ($locale in @('en','th')) {
            foreach ($stage in @('Welcome','SettingUp','Running','Restart','Paused')) {
                $launcher.GetField('stage',$flags).SetValue($form, [Enum]::Parse($state,$stage))
                $launcher.GetField('problem',$flags).SetValue($form, $low.Problem)
                $launcher.GetMethod('Render',$flags).Invoke($form,@())
                foreach ($part in @('title','info','status','action','help','log','notice','checks')) {
                    $control = $launcher.GetField($part,$flags).GetValue($form)
                    if ([string]::IsNullOrWhiteSpace($control.Text)) { throw "Missing $locale $stage $part." }
                    if (($control.Text -match '[\u0e00-\u0e7f]') -ne ($locale -eq 'th')) { throw "Wrong language for $locale $stage $part." }
                    $needed = $control.GetPreferredSize([Drawing.Size]::new($control.Width, 0))
                    if ($needed.Height -gt $control.Height) { throw "Clipped $locale $stage $part." }
                }
                $accounts = $launcher.GetField('accounts',$flags).GetValue($form)
                foreach ($button in $accounts.Controls | Where-Object { $_ -is [Windows.Forms.Button] }) {
                    if (($button.Text -match '[\u0e00-\u0e7f]') -ne ($locale -eq 'th')) { throw 'Wrong account button language.' }
                }
            }
            $ui::SwitchLanguage($preference)
            if ([IO.File]::ReadAllText($preference) -ne $ui::T('en','th')) { throw 'Language was not saved.' }
        }
    } finally {
        if ($null -ne $form) { $form.Dispose() }
        [IO.File]::Delete($preference)
    }
}

function Assert-LauncherEdition([string]$Origin) {
    # Reuse the same output and intermediate directories to catch stale resources.
    & $Dotnet build $project -c Release --nologo -v quiet -o $out $intermediate "-p:EasyAfkServiceUrl=$Origin"
    if ($LASTEXITCODE -ne 0) { throw 'Launcher build failed.' }
    $exe = Join-Path $out 'EasyAFKSetup.exe'
    $assembly = [Reflection.Assembly]::Load([IO.File]::ReadAllBytes($exe))
    $pro = $assembly.GetType('Launcher', $true).GetField('Pro', 'Static,NonPublic').GetValue($null)
    if ($pro -ne [bool]$Origin) { throw "Incorrect Pro build flag for '$Origin'." }
    $resources = $assembly.GetManifestResourceNames()
    foreach ($name in @('dashboard/subscription.py', 'dashboard/subscription.js', 'dashboard/locale.js', 'dashboard/index.html', 'dashboard/server.py')) {
        if ($resources -cnotcontains $name) { throw "Missing launcher resource $name." }
    }
    $resource = 'dashboard/service-url.txt'
    if (($resources -ccontains $resource) -ne $pro) { throw "Unexpected service resource for '$Origin'." }
    $version = Join-Path $PSScriptRoot '..\dashboard\version.txt'
    if (($resources -ccontains 'dashboard/version.txt') -ne ($pro -and [IO.File]::Exists($version))) {
        throw "Unexpected version resource for '$Origin'."
    }
    if ($pro) {
        $reader = [IO.StreamReader]::new($assembly.GetManifestResourceStream($resource))
        try {
            if ($reader.ReadLine() -cne $Origin -or $null -ne $reader.ReadLine()) {
                throw "The launcher did not embed the exact origin '$Origin'."
            }
        } finally {
            $reader.Dispose()
        }
    }
    Assert-NativeWindowsUi $assembly
    Write-Host "Verified Pro=$pro '$Origin' and English/Thai Windows controls"
}

foreach ($invalid in @('http://app.example.test', 'https://app.example.test/path', 'https://app.example.test:65536')) {
    $result = & $Dotnet msbuild $project -nologo -t:EmbedProService $intermediate "-p:EasyAfkServiceUrl=$invalid"
    if ($LASTEXITCODE -eq 0 -or ($result -join ' ') -notmatch 'EasyAfkServiceUrl must be') {
        throw "Expected origin validation to reject '$invalid'."
    }
}

Assert-LauncherEdition 'https://app.example.test'
Assert-LauncherEdition ''
Assert-LauncherEdition 'http://127.0.0.1:8000'
Assert-LauncherEdition 'https://app.example.test:8443'
