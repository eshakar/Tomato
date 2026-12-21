# Installs pinned uv and pnpm into .tools (only when missing), locked dependencies, then builds the UI.
. "$PSScriptRoot/_common.ps1"

$tools = Join-Path $Repo '.tools'
if (-not (Get-Uv)) {
    Invoke-Step 'Create tool environment' $Repo 'python' @('-m', 'venv', (Join-Path $tools 'py'))
    $toolPython = Find-Tool 'none' @('.tools/py/Scripts/python.exe', '.tools/py/bin/python')
    Invoke-Step 'Install uv' $Repo $toolPython @('-m', 'pip', 'install', '--quiet', "uv==$UvVersion")
}
if (-not (Get-Pnpm)) {
    $npm = if ($env:OS -eq 'Windows_NT') { 'npm.cmd' } else { 'npm' }
    Invoke-Step 'Install pnpm' $Repo $npm @('install', '--prefix', (Join-Path $tools 'node'), "pnpm@$PnpmVersion", '--no-audit', '--no-fund')
}
Invoke-Step 'Backend dependencies' $Backend (Get-Uv) @('sync', '--locked')
Invoke-Step 'Sentence encoder (91 MB, once)' $Backend (Get-Uv) @('run', '--frozen', 'python', '-m', 'apps.gateway.encoder_files')
Invoke-Step 'Frontend dependencies' $Web (Get-Pnpm) @('install', '--frozen-lockfile')
Invoke-Step 'Frontend build' $Web (Get-Pnpm) @('build')
Write-Host 'Ready. Start the platform with scripts\dev.ps1' -ForegroundColor Green
