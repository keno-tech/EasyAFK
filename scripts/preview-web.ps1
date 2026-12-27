# Run the local trial service on one loopback address shared by Windows and WSL 2.
# This uses the Docker Engine inside the default WSL distro, not a remote host.
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
Push-Location (Join-Path $PSScriptRoot '..')
try {
    if (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) {
        throw 'Port 8000 is busy. Stop the other preview before starting this one.'
    }
    $root = wsl.exe --exec pwd
    if ($LASTEXITCODE -ne 0 -or !$root) { throw 'The default WSL 2 distribution is unavailable.' }
    $source = $root.Trim() + '/web'
    $docker = @('--exec', 'docker', '--host', 'unix:///var/run/docker.sock')
    & wsl.exe @docker build --quiet -t easyafk-saas-release:local web
    if ($LASTEXITCODE -ne 0) { throw 'Could not build the web image in WSL.' }
    Write-Host 'Open http://localhost:8000/ and choose Sign in > Open local demo account.'
    # Mount local development code at a separate path. Keep the image dependencies
    # under /app. Django writes its local DB and dev key beside manage.py.
    & wsl.exe @docker run --rm --init --stop-signal SIGINT --name easyafk-local-preview --network host `
        -e EASYAFK_ENV=development -e EASYAFK_LOCAL_DEMO=1 -e SITE_URL=http://127.0.0.1:8000 `
        -v "${source}:/project" -w /project easyafk-saas-release:local `
        sh -ec 'python manage.py migrate --noinput && exec python -u manage.py runserver 127.0.0.1:8000 --noreload'
    if ($LASTEXITCODE -notin @(0, 130)) { throw 'The EasyAFK preview stopped unexpectedly.' }
} finally {
    Pop-Location
}
