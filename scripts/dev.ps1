# Runs the platform without Docker: embedded PostgreSQL, a FAKE in-memory Redis, all services.
param([int]$Port = 8080)
. "$PSScriptRoot/_common.ps1"

# Take TOMATO_ settings and provider keys from .env when it exists. Values are never printed.
$envFile = Join-Path $Repo '.env'
if (Test-Path $envFile) {
    foreach ($line in Get-Content $envFile) {
        if ($line -match '^\s*(TOMATO_[A-Z_]+|OPENAI_API_KEY|GEMINI_API_KEY)=(.+)$') {
            [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2].Trim(), 'Process')
        }
    }
}
Invoke-Step 'Tomato (native)' $Backend (Get-Uv) @('run', '--frozen', 'python', '-m', 'devtools.native_stack', '--port', "$Port")
