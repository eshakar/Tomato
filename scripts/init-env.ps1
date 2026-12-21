# Creates .env from .env.example with random passwords and an admin token. If .env exists, it only
# adds the refund agent's key when that is missing, and changes nothing else.
. "$PSScriptRoot/_common.ps1"

$target = Join-Path $Repo '.env'
function New-Password {
    $bytes = New-Object byte[] 24
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return -join ($bytes | ForEach-Object { $_.ToString('x2') })
}

if (Test-Path $target) {
    if (Select-String -Path $target -Pattern '^TOMATO_REFUND_API_KEY=.+' -Quiet) {
        throw '.env already exists and is complete. Edit it, or move it away first.'
    }
    [System.IO.File]::AppendAllText($target, "`nTOMATO_REFUND_API_KEY=tmt_$(New-Password)`n")
    Write-Host 'Added a key for the refund agent to .env.' -ForegroundColor Green
    return
}

$lines = Get-Content (Join-Path $Repo '.env.example') | ForEach-Object {
    if ($_ -match '^(POSTGRES_PASSWORD|REDIS_PASSWORD|TOMATO_ADMIN_TOKEN)=$') { $_ + (New-Password) }
    elseif ($_ -eq 'TOMATO_REFUND_API_KEY=') { $_ + 'tmt_' + (New-Password) }
    else { $_ }
}
[System.IO.File]::WriteAllText($target, ($lines -join "`n") + "`n")
Write-Host 'Created .env with new passwords and an admin token.' -ForegroundColor Green
