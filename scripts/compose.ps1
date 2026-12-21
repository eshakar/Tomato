# Docker Compose wrapper. Examples:
#   scripts\compose.ps1 config --quiet
#   scripts\compose.ps1 up --build --wait
#   scripts\compose.ps1 down
. "$PSScriptRoot/_common.ps1"

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw 'Docker is not installed.' }
if (-not (Test-Path (Join-Path $Repo '.env'))) { throw 'Run scripts\init-env.ps1 first.' }
Invoke-Step "docker compose $args" $Repo 'docker' (@('compose', '--env-file', '.env', '-f', 'infra/compose.yaml') + $args)
