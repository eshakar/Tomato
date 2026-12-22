# Creates .env from .env.example with random passwords and an admin token. If .env exists, it only
# adds the values that are missing, such as ones newer releases need, and changes nothing else.
. "$PSScriptRoot/_common.ps1"

$target = Join-Path $Repo '.env'
$generated = @{
    POSTGRES_PASSWORD      = { New-Secret }
    REDIS_PASSWORD         = { New-Secret }
    TOMATO_APP_DB_PASSWORD = { New-Secret }
    TOMATO_ADMIN_TOKEN     = { New-Secret }
    TOMATO_REFUND_API_KEY  = { 'tmt_' + (New-Secret) }
}

if (Test-Path $target) {
    $have = Read-EnvFile $target
    $missing = @($generated.Keys | Where-Object { -not $have[$_] } | Sort-Object)
    if (-not $missing) { throw '.env already exists and is complete. Edit it, or move it away first.' }
    # Without a trailing line break, the first addition would join the last line.
    $kept = (Get-Content $target | Where-Object { $_ -notmatch ('^(' + ($missing -join '|') + ')=$') }) -join "`n"
    $added = ($missing | ForEach-Object { "$_=$(& $generated[$_])" }) -join "`n"
    [System.IO.File]::WriteAllText($target, "$kept`n$added`n")
    Write-Host "Added to .env: $($missing -join ', ')." -ForegroundColor Green
    return
}

$lines = Get-Content (Join-Path $Repo '.env.example') | ForEach-Object {
    if ($_ -match '^([A-Z_]+)=$' -and $generated.ContainsKey($Matches[1])) { $_ + (& $generated[$Matches[1]]) }
    else { $_ }
}
[System.IO.File]::WriteAllText($target, ($lines -join "`n") + "`n")
Write-Host 'Created .env with new passwords and an admin token.' -ForegroundColor Green
