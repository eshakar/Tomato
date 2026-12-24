# Runs one deployment, production or evaluator, on its own server. Needs Docker with Compose 2.24
# or newer, Git, and PowerShell 7 (pwsh). Run from the repository root. Steps: docs/deployment.md.
#
#   pwsh scripts/deploy.ps1 -EnvFile /etc/tomato/evaluator/deploy.env -Action secrets
#   pwsh scripts/deploy.ps1 -EnvFile /etc/tomato/evaluator/deploy.env -Action check
#   pwsh scripts/deploy.ps1 -EnvFile /etc/tomato/evaluator/deploy.env -Action up
#   pwsh scripts/deploy.ps1 -EnvFile ... -Action backup
#   pwsh scripts/deploy.ps1 -EnvFile ... -Action rollback -To <image tag printed by an earlier up>
#   pwsh scripts/deploy.ps1 -EnvFile ... -Action downgrade -Revision <alembic revision>
#   pwsh scripts/deploy.ps1 -EnvFile ... -Action cleanup     (daily, from cron: retires expired evaluator teams)
#   pwsh scripts/deploy.ps1 -EnvFile ... -Action status | logs | down
#
# Secret values are never printed. Only file names are.
param(
    [Parameter(Mandatory)][string]$EnvFile,
    [Parameter(Mandatory)]
    [ValidateSet('secrets', 'check', 'up', 'status', 'logs', 'cleanup', 'backup', 'rollback', 'downgrade', 'down')]
    [string]$Action,
    [string]$To,
    [string]$Revision,
    [string]$BackupDir = '/var/backups/tomato'
)
. "$PSScriptRoot/_common.ps1"

if (-not (Test-Path $EnvFile)) { throw "No env file at $EnvFile. Copy one from infra/deploy/." }
$settings = Read-EnvFile $EnvFile
$secretDir = $settings['TOMATO_SECRETS_DIR']
if (-not $secretDir) { throw 'TOMATO_SECRETS_DIR is not set in the env file.' }
$project = $settings['COMPOSE_PROJECT_NAME']

function Invoke-Compose([string[]]$Arguments) {
    $files = @('--env-file', $EnvFile, '-f', 'infra/compose.yaml', '-f', 'infra/compose.deploy.yaml')
    # The web app runs on Vercel: this server serves only the API (infra/compose.api-only.yaml).
    if ($settings['TOMATO_WEB_ORIGIN']) { $files += @('-f', 'infra/compose.api-only.yaml') }
    Invoke-Step "docker compose $($Arguments -join ' ')" $Repo 'docker' (@('compose') + $files + $Arguments)
}

function Test-Deployment {
    $problems = @()
    $kind = $settings['TOMATO_ENV']
    if ($kind -notin 'production', 'evaluator') { $problems += 'TOMATO_ENV must be production or evaluator' }
    if ($settings['TOMATO_PROVIDER_MODE'] -ne 'real') { $problems += 'TOMATO_PROVIDER_MODE must be real' }
    $hooks = $settings['TOMATO_EVAL_ENABLED']
    if ($kind -eq 'production' -and $hooks -ne 'false') { $problems += 'production must have TOMATO_EVAL_ENABLED=false' }
    if ($kind -eq 'evaluator' -and $hooks -ne 'true') { $problems += 'evaluator must have TOMATO_EVAL_ENABLED=true' }
    foreach ($name in 'TOMATO_DOMAIN', 'TOMATO_ACME_EMAIL', 'COMPOSE_PROJECT_NAME') {
        if (-not $settings[$name]) { $problems += "$name is empty" }
    }
    $web = $settings['TOMATO_WEB_ORIGIN']
    if ($web -and $web -notmatch '^https://[a-z0-9.-]+$') {
        $problems += 'TOMATO_WEB_ORIGIN must be https://<host> with no path or trailing slash'
    }
    if ($web -and $web -eq "https://$($settings['TOMATO_DOMAIN'])") {
        $problems += 'TOMATO_WEB_ORIGIN must be the Vercel domain, not TOMATO_DOMAIN'
    }
    foreach ($name in $SecretNames) {
        $path = Join-Path $secretDir $name
        if (-not (Test-Path $path)) { $problems += "secret file $name is missing; run -Action secrets" }
        elseif ((Get-Item $path).Length -eq 0) { $problems += "secret file $name is empty" }
    }
    foreach ($name in 'GROQ_API_KEY', 'GEMINI_API_KEY') {
        if ($settings.ContainsKey($name)) { $problems += "$name must be a secret file, not in the env file" }
    }
    if ($problems) { throw ("Not ready:`n  " + ($problems -join "`n  ")) }
    $where = if ($web) { "the API at $($settings['TOMATO_DOMAIN']), web app at $web" } else { $settings['TOMATO_DOMAIN'] }
    Write-Host "Ready: $kind deployment $project for $where" -ForegroundColor Green
}

function Get-ImageTag {
    $commit = (& git -C $Repo rev-parse --short=12 HEAD).Trim()
    if (& git -C $Repo status --porcelain --untracked-files=no) { throw 'Commit or discard local changes first, so the image tag names exactly what runs.' }
    return $commit
}

switch ($Action) {
    'secrets' {
        # Makes what is missing and keeps what exists, so it is safe to run again.
        New-Item -ItemType Directory -Force $secretDir | Out-Null
        if ($IsLinux -or $IsMacOS) { chmod 700 $secretDir }
        $read = { param($n) $p = Join-Path $secretDir $n; if (Test-Path $p) { (Get-Content $p -Raw).Trim() } }
        $values = @{
            POSTGRES_PASSWORD      = (& $read 'postgres_password')
            REDIS_PASSWORD         = (& $read 'redis_password')
            TOMATO_APP_DB_PASSWORD = (& $read 'app_db_password')
            TOMATO_ADMIN_TOKEN     = (& $read 'admin_token')
            TOMATO_REFUND_API_KEY  = (& $read 'refund_api_key')
        }
        foreach ($name in @($values.Keys)) { if (-not $values[$name]) { $values[$name] = New-Secret } }
        if (-not $values['TOMATO_REFUND_API_KEY'].StartsWith('tmt_')) { $values['TOMATO_REFUND_API_KEY'] = 'tmt_' + $values['TOMATO_REFUND_API_KEY'] }
        $files = Get-SecretFiles $values
        foreach ($name in $files.Keys) {
            if (Test-Path (Join-Path $secretDir $name)) { Write-Host "kept  $name"; continue }
            $value = if ($name -in 'groq_api_key', 'gemini_api_key') { '' } else { $files[$name] }
            Write-SecretFile $secretDir $name $value
            Write-Host "made  $name"
        }
        Write-Host "Put the provider keys in $secretDir/groq_api_key and gemini_api_key, without a line break or echoing them, for example:" -ForegroundColor Yellow
        Write-Host "  sudo install -m 444 /dev/stdin $secretDir/groq_api_key   (paste, then Ctrl+D)"
    }
    'check' { Test-Deployment; Invoke-Compose @('config', '--quiet') }
    'up' {
        Test-Deployment
        $env:TOMATO_IMAGE_TAG = Get-ImageTag
        Invoke-Compose @('up', '--build', '--detach', '--wait', '--wait-timeout', '600')
        Write-Host "Running image tag $env:TOMATO_IMAGE_TAG. Keep it for a rollback." -ForegroundColor Green
    }
    'status' { Invoke-Compose @('ps') }
    'logs' { Invoke-Compose @('logs', '--no-color', '--tail', '200') }
    'cleanup' { Invoke-Compose @('exec', '-T', 'control', 'python', '-m', 'apps.control.cleanup') }
    'backup' {
        New-Item -ItemType Directory -Force $BackupDir | Out-Null
        $file = "$project-$(Get-Date -Format 'yyyyMMdd-HHmmss').dump"
        Invoke-Compose @('exec', '-T', 'postgres', 'pg_dump', '-U', 'tomato', '-d', 'tomato', '-Fc', '-f', "/tmp/$file")
        Invoke-Compose @('cp', "postgres:/tmp/$file", (Join-Path $BackupDir $file))
        Invoke-Compose @('exec', '-T', 'postgres', 'rm', "/tmp/$file")
        Write-Host "Backup: $(Join-Path $BackupDir $file)" -ForegroundColor Green
    }
    'rollback' {
        # Older images run on the newer schema: migrations stay compatible with the previous
        # release, and shared/migrate.py leaves a schema it does not know alone.
        if (-not $To) { throw '-To needs the image tag of the release to go back to.' }
        foreach ($image in "tomato-python:$To", "tomato-web:$To") {
            & docker image inspect $image *> $null
            if ($LASTEXITCODE -ne 0) { throw "Image $image is not on this server. Check out that commit and run -Action up instead." }
        }
        Test-Deployment
        $env:TOMATO_IMAGE_TAG = $To
        Invoke-Compose @('up', '--no-build', '--detach', '--wait', '--wait-timeout', '600')
        Write-Host "Rolled back to image tag $To." -ForegroundColor Green
    }
    'downgrade' {
        # Only when a migration itself must be undone. Takes a backup first.
        if (-not $Revision) { throw '-Revision needs the Alembic revision to go down to.' }
        & $PSCommandPath -EnvFile $EnvFile -Action backup -BackupDir $BackupDir
        Invoke-Compose @('run', '--rm', '--no-deps', 'migrate', 'python', '-m', 'alembic', 'downgrade', $Revision)
    }
    'down' { Invoke-Compose @('down') }
}
