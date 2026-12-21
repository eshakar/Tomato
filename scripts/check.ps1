# Every offline check. Use -Only python or -Only web for one half.
param([ValidateSet('all', 'python', 'web')][string]$Only = 'all')
. "$PSScriptRoot/_common.ps1"

if ($Only -ne 'web') {
    $uv = Get-Uv
    Invoke-Step 'Backend lockfile' $Backend $uv @('lock', '--check')
    Invoke-Step 'Backend format' $Backend $uv @('run', '--frozen', 'ruff', 'format', '--check', '.')
    Invoke-Step 'Backend lint' $Backend $uv @('run', '--frozen', 'ruff', 'check', '.')
    foreach ($platform in 'win32', 'linux') {
        Invoke-Step "Backend types ($platform)" $Backend $uv @('run', '--frozen', 'mypy', '--platform', $platform)
    }
    Invoke-Step 'Backend tests' $Backend $uv @('run', '--frozen', 'pytest')
}
if ($Only -ne 'python') {
    $pnpm = Get-Pnpm
    Invoke-Step 'Frontend lint' $Web $pnpm @('lint')
    Invoke-Step 'Frontend API types are current' $Web $pnpm @('types:check')
    Invoke-Step 'Frontend types' $Web $pnpm @('typecheck')
    Invoke-Step 'Frontend build' $Web $pnpm @('build')
}
Write-Host 'All checks passed' -ForegroundColor Green
