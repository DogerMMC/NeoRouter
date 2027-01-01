# Runs the migrated application, built console, simulator, and worker on loopback ports.
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path $PSScriptRoot -Parent)
$children = @()
$configNames = @('NEOROUTER_DATA_DIR', 'NEOROUTER_ADMIN_PASSWORD', 'NEOROUTER_ALLOW_PRIVATE_UPSTREAMS', 'NEOROUTER_DATABASE_URL', 'NEOROUTER_ADMIN_USERNAME', 'NEOROUTER_ENV', 'NEOROUTER_SECURE_COOKIES', 'NEOROUTER_ENCRYPTION_KEY', 'NEOROUTER_WORKER_POLL_SECONDS', 'SMOKE_KEY')
$original = @{}
foreach ($name in $configNames) { $original[$name] = [Environment]::GetEnvironmentVariable($name) }
function Start-Local($name, $argv) {
    $outFile = Join-Path $env:NEOROUTER_DATA_DIR "$name.out"
    $errFile = Join-Path $env:NEOROUTER_DATA_DIR "$name.err"
    Start-Process -FilePath $py -ArgumentList $argv -PassThru -NoNewWindow -RedirectStandardOutput $outFile -RedirectStandardError $errFile
}
function Await-Url($url) {
    for ($i=0; $i -lt 40; $i++) {
        try { return Invoke-RestMethod $url -TimeoutSec 2 } catch { Start-Sleep -Milliseconds 250 }
    }
    throw "Not ready: $url"
}
try {
    foreach ($port in (18180, 18181)) {
        if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) { throw "Port $port occupied" }
    }
    $env:NEOROUTER_DATA_DIR = Join-Path $env:TEMP ('neorouter-smoke-' + [guid]::NewGuid())
    New-Item -ItemType Directory $env:NEOROUTER_DATA_DIR | Out-Null
    $env:NEOROUTER_ADMIN_PASSWORD = [guid]::NewGuid().ToString()
    $env:NEOROUTER_DATABASE_URL = 'sqlite:///' + (Join-Path $env:NEOROUTER_DATA_DIR 'neorouter.db').Replace('\','/')
    $env:NEOROUTER_ENV = 'development'
    $env:NEOROUTER_ADMIN_USERNAME = 'admin'
    $env:NEOROUTER_SECURE_COOKIES = 'false'
    $env:NEOROUTER_WORKER_POLL_SECONDS = '0.2'
    $env:NEOROUTER_ALLOW_PRIVATE_UPSTREAMS = 'true'
    $py = (Resolve-Path .venv\Scripts\python.exe).Path
    $env:NEOROUTER_ENCRYPTION_KEY = & $py -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
    & $py -m alembic upgrade head
    if ($LASTEXITCODE) { throw 'Migration failed' }
    & $py -m alembic check
    if ($LASTEXITCODE) { throw 'Schema drift' }
    $children += Start-Local 'sim' @('-m','uvicorn','app.simulator:app','--port','18180','--no-access-log')
    $children += Start-Local 'api' @('-m','uvicorn','app.main:app','--port','18181','--no-access-log')
    Await-Url 'http://127.0.0.1:18180/health' | Out-Null
    Await-Url 'http://127.0.0.1:18181/health/ready' | Out-Null
    $children += Start-Local 'worker' @('-m','app.worker')
    Await-Url 'http://127.0.0.1:18181/health/worker' | Out-Null
    $demo = & $py -m app.demo --gateway-port 18181 --simulator-port 18180
    if ($LASTEXITCODE) { throw 'Demo setup failed' }
    $key = [regex]::Match(($demo -join "`n"), 'nr_[A-Za-z0-9_-]+')
    if (!$key.Success) { throw 'Demo Key missing' }
    $headers = @{ Authorization = "Bearer $($key.Value)" }
    $base = 'http://127.0.0.1:18181'
    $models = Invoke-RestMethod "$base/v1/models" -Headers $headers
    if ($models.data.Count -ne 2) { throw 'Incorrect model count' }
    $indexPage = Invoke-WebRequest "$base/"
    if ($indexPage.Content -notmatch '<div id="root">') { throw 'Missing frontend mount' }
    $asset = [regex]::Match($indexPage.Content, '/assets/[^" ]+\.js').Value
    if (!$asset -or (Invoke-WebRequest "$base$asset").StatusCode -ne 200) { throw 'Asset not served' }
    $body = '{"model":"demo-chat","stream":true,"messages":[{"role":"user","content":"smoke"}]}'
    $result = Invoke-WebRequest "$base/v1/chat/completions" -Method Post -Headers $headers -ContentType 'application/json' -Body $body
    if ($result.Content -notmatch '\[DONE\]') { throw 'Stream did not complete' }
    $credentials = @{ username='admin'; password=$env:NEOROUTER_ADMIN_PASSWORD } | ConvertTo-Json
    Invoke-RestMethod "$base/admin/api/auth/login" -Method Post -ContentType 'application/json' -Body $credentials -SessionVariable adminSession | Out-Null
    $system = Invoke-RestMethod "$base/admin/api/system" -WebSession $adminSession
    if (!$system.worker_online) { throw 'Worker heartbeat missing' }
    $env:SMOKE_KEY = $key.Value
    & $py -m tests.e2e_local
    if ($LASTEXITCODE) { throw 'HTTP acceptance failed' }
    'PASS: migrated API, seeded models, built HTML/assets, real HTTP SSE, independent Worker heartbeat'
} finally {
    foreach ($child in $children) {
        if (!$child.HasExited) { $child.Kill($true); $child.WaitForExit() }
    }
    if ($env:NEOROUTER_DATA_DIR -and (Split-Path $env:NEOROUTER_DATA_DIR -Leaf) -match '^neorouter-smoke-[0-9a-f-]{36}$' -and (Split-Path $env:NEOROUTER_DATA_DIR -Parent) -eq $env:TEMP -and $env:NEOROUTER_DATA_DIR -ne $original['NEOROUTER_DATA_DIR']) {
        Remove-Item -LiteralPath $env:NEOROUTER_DATA_DIR -Recurse -Force -ErrorAction SilentlyContinue
    }
    foreach ($name in $configNames) { [Environment]::SetEnvironmentVariable($name, $original[$name]) }
    Pop-Location
}
