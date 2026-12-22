# Shared helpers. Dot-source from the other scripts. Works in Windows PowerShell 5.1 and pwsh.
$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
$Backend = Join-Path $Repo 'python-tomato'
$Web = Join-Path $Repo 'web-tomato'
$UvVersion = '0.14.0'
$PnpmVersion = '12.30.1'

function Find-Tool([string]$Name, [string[]]$LocalPaths) {
    foreach ($path in $LocalPaths) {
        $full = Join-Path $Repo $path
        if (Test-Path $full) { return $full }
    }
    $command = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($command) { return $command.Source }
    return $null
}

function Get-Uv { Find-Tool 'uv' @('.tools/py/Scripts/uv.exe', '.tools/py/bin/uv') }
function Get-Pnpm {
    Find-Tool 'pnpm' @('.tools/node/node_modules/.bin/pnpm.cmd', '.tools/node/node_modules/.bin/pnpm')
}

function Invoke-Step([string]$Title, [string]$Directory, [string]$Exe, [string[]]$Arguments) {
    if (-not $Exe) { throw "$Title needs a tool that is not installed. Run scripts\setup.ps1 first." }
    Write-Host "== $Title" -ForegroundColor Cyan
    Push-Location $Directory
    try {
        & $Exe @Arguments
        if ($LASTEXITCODE -ne 0) { throw "$Title failed with exit code $LASTEXITCODE" }
    } finally { Pop-Location }
}

function Import-AdminToken {
    # Order: environment, then .env, then the native runner's file. Never printed.
    if (-not $env:TOMATO_ADMIN_TOKEN) {
        $envFile = Join-Path $Repo '.env'
        $tokenFile = Join-Path $Repo '.local/admin-token'
        if (Test-Path $envFile) {
            $line = Get-Content $envFile | Where-Object { $_ -match '^TOMATO_ADMIN_TOKEN=.+' } | Select-Object -First 1
            if ($line) { $env:TOMATO_ADMIN_TOKEN = $line.Split('=', 2)[1].Trim() }
        }
        if (-not $env:TOMATO_ADMIN_TOKEN -and (Test-Path $tokenFile)) {
            $env:TOMATO_ADMIN_TOKEN = (Get-Content $tokenFile -Raw).Trim()
        }
    }
}

function New-Secret {
    $bytes = New-Object byte[] 24
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return -join ($bytes | ForEach-Object { $_.ToString('x2') })
}

function Read-EnvFile([string]$Path) {
    # NAME=value lines into a hashtable. Comments and blank lines are skipped. Never printed.
    $values = @{}
    foreach ($line in Get-Content $Path) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') { $values[$Matches[1]] = $Matches[2].Trim() }
    }
    return $values
}

# The files infra/compose.yaml mounts under /run/secrets, built from the few values they share.
$SecretNames = @('postgres_password', 'owner_database_url', 'app_db_password', 'app_database_url',
    'redis_password', 'redis_url', 'admin_token', 'refund_api_key', 'openai_api_key', 'gemini_api_key')

function Get-SecretFiles([hashtable]$Values) {
    $pg = $Values['POSTGRES_PASSWORD']; $app = $Values['TOMATO_APP_DB_PASSWORD']; $redis = $Values['REDIS_PASSWORD']
    return [ordered]@{
        postgres_password  = $pg
        owner_database_url = "postgresql+asyncpg://tomato:$pg@postgres:5432/tomato"
        app_db_password    = $app
        app_database_url   = "postgresql+asyncpg://tomato_app:$app@postgres:5432/tomato"
        redis_password     = $redis
        redis_url          = "redis://:$redis@redis:6379/0"
        admin_token        = $Values['TOMATO_ADMIN_TOKEN']
        refund_api_key     = $Values['TOMATO_REFUND_API_KEY']
        openai_api_key     = $Values['OPENAI_API_KEY']
        gemini_api_key     = $Values['GEMINI_API_KEY']
    }
}

function Write-SecretFile([string]$Directory, [string]$Name, [string]$Value) {
    $path = Join-Path $Directory $Name
    # A previous run left it read-only, so replace it rather than write over it.
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    [System.IO.File]::WriteAllText($path, "$Value", (New-Object System.Text.UTF8Encoding $false))
    # Readable inside the containers, which run as other users. The folder itself is private.
    if ($IsLinux -or $IsMacOS) { chmod 444 $path }
}
