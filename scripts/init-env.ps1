# Creates .env from .env.example with random passwords and an admin token. Refuses to overwrite.
. "$PSScriptRoot/_common.ps1"

$target = Join-Path $Repo '.env'
if (Test-Path $target) { throw '.env already exists. Edit it, or move it away first.' }

function New-Password {
    $bytes = New-Object byte[] 24
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return -join ($bytes | ForEach-Object { $_.ToString('x2') })
}

$lines = Get-Content (Join-Path $Repo '.env.example') | ForEach-Object {
    if ($_ -match '^(POSTGRES_PASSWORD|REDIS_PASSWORD|TOMATO_ADMIN_TOKEN)=$') { $_ + (New-Password) } else { $_ }
}
[System.IO.File]::WriteAllText($target, ($lines -join "`n") + "`n")
Write-Host 'Created .env with new passwords and an admin token.' -ForegroundColor Green
