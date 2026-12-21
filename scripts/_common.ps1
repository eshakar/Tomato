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
