# Run after npm run build and backend dependency setup. Uses local Chrome and playwright-core.
$ErrorActionPreference = 'Stop'
if (!$env:PLAYWRIGHT_MODULE -and !$env:CHROME_PATH) {
    Write-Output 'Using Playwright defaults; configure PLAYWRIGHT_MODULE and CHROME_PATH for system Chrome.'
}
$root = Join-Path ([System.IO.Path]::GetTempPath()) ('neorouter-ui-' + [guid]::NewGuid())
New-Item -ItemType Directory $root | Out-Null
$config = @{
    NEOROUTER_ENV = 'development'
    NEOROUTER_DATA_DIR = $root
    NEOROUTER_DATABASE_URL = 'sqlite:///' + (Join-Path $root 'neorouter.db').Replace('\', '/')
    NEOROUTER_SECURE_COOKIES = 'false'
    NEOROUTER_ALLOW_PRIVATE_UPSTREAMS = 'true'
    NEOROUTER_ADMIN_PASSWORD = [guid]::NewGuid().ToString()
    NEOROUTER_ADMIN_USERNAME = 'admin'
    CONSOLE_BASE_URL = 'http://127.0.0.1:18281'
    CONSOLE_SIMULATOR_URL = 'http://127.0.0.1:18280'
}
$previous = @{}
foreach ($key in $config.Keys) {
    $previous[$key] = [Environment]::GetEnvironmentVariable($key)
    [Environment]::SetEnvironmentVariable($key, $config[$key])
}
$children = @()

function Await-ConsoleUrl($url) {
    for ($i = 0; $i -lt 50; $i++) {
        try { Invoke-RestMethod $url -TimeoutSec 1 | Out-Null; return } catch { Start-Sleep -Milliseconds 250 }
    }
    throw "Not ready: $url"
}

function Start-ConsoleProcess($name, $argv) {
    Start-Process $python -ArgumentList $argv -NoNewWindow -PassThru `
        -RedirectStandardOutput (Join-Path $root "$name.out") -RedirectStandardError (Join-Path $root "$name.err")
}

Push-Location (Join-Path $PSScriptRoot '../../backend')
try {
    foreach ($port in (18280, 18281)) {
        if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) { throw "Port $port occupied" }
    }
    if (!(Test-Path ../frontend/dist/index.html)) { throw 'Build the console first: npm run build' }
    $python = (Resolve-Path .venv/Scripts/python.exe).Path
    & $python -m alembic upgrade head
    if ($LASTEXITCODE) { throw 'Migration failed' }
    $children += Start-ConsoleProcess 'simulator' @('-m', 'uvicorn', 'app.simulator:app', '--host', '127.0.0.1', '--port', '18280', '--no-access-log')
    $children += Start-ConsoleProcess 'api' @('-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '18281', '--no-access-log')
    Await-ConsoleUrl "$env:CONSOLE_SIMULATOR_URL/health"
    Await-ConsoleUrl "$env:CONSOLE_BASE_URL/health/ready"
    $children += Start-ConsoleProcess 'worker' @('-m', 'app.worker')
    Await-ConsoleUrl "$env:CONSOLE_BASE_URL/health/worker"
    node (Join-Path $PSScriptRoot 'console-e2e.cjs')
    if ($LASTEXITCODE) { throw 'Chrome E2E failed' }
} finally {
    foreach ($child in $children) {
        if (!$child.HasExited) { Stop-Process -Id $child.Id -ErrorAction SilentlyContinue; $child.WaitForExit(3000) | Out-Null }
    }
    foreach ($key in $previous.Keys) { [Environment]::SetEnvironmentVariable($key, $previous[$key]) }
    Pop-Location
    Write-Output "Isolated console smoke data and logs: $root"
}
