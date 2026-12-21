# Black-box contract checks for teams, keys and evaluator hooks, through the public origin only.
# Creates real teams on the target. -Hooks says which way TOMATO_EVAL_ENABLED is set there.
param(
    [string]$BaseUrl = 'http://127.0.0.1:8080',
    [Parameter(Mandatory)][ValidateSet('on', 'off')][string]$Hooks
)
. "$PSScriptRoot/_common.ps1"

# Token order: environment, then .env, then the native runner's file. Never printed.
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
Invoke-Step 'Public contract' $Backend (Get-Uv) @('run', '--frozen', 'python', '-m', 'devtools.contract_check', '--base-url', $BaseUrl, '--hooks', $Hooks)
