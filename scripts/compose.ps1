# Docker Compose wrapper. Examples:
#   scripts\compose.ps1 config --quiet
#   scripts\compose.ps1 up --build --wait
#   scripts\compose.ps1 down
. "$PSScriptRoot/_common.ps1"

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw 'Docker is not installed.' }
if (-not (Test-Path (Join-Path $Repo '.env'))) { throw 'Run scripts\init-env.ps1 first.' }
# The secret files Compose mounts, written from .env each time, so .env stays the one source.
$values = Read-EnvFile (Join-Path $Repo '.env')
foreach ($name in 'POSTGRES_PASSWORD', 'REDIS_PASSWORD', 'TOMATO_APP_DB_PASSWORD', 'TOMATO_ADMIN_TOKEN', 'TOMATO_REFUND_API_KEY') {
    if (-not $values[$name]) { throw "$name is empty in .env. Run scripts\init-env.ps1, which adds what is missing." }
}
$secretDir = Join-Path $Repo '.local/compose-secrets'
New-Item -ItemType Directory -Force $secretDir | Out-Null
$files = Get-SecretFiles $values
foreach ($name in $files.Keys) { Write-SecretFile $secretDir $name $files[$name] }

Invoke-Step "docker compose $args" $Repo 'docker' (@('compose', '--env-file', '.env', '-f', 'infra/compose.yaml') + $args)
