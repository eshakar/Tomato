# Plays four conversations with the refund agent and shows its steps: an eligible order confirmed
# twice, a denied order, an unclear request and a hostile order note. Everything is made up and no
# money moves. With real providers it needs -Live, because the model calls cost money.
param([string]$BaseUrl = 'http://127.0.0.1:8080', [switch]$Live)
. "$PSScriptRoot/_common.ps1"

Import-AdminToken
$arguments = @('run', '--frozen', 'python', '-m', 'devtools.refund_demo', '--base-url', $BaseUrl)
if ($Live) { $arguments += '--live' }
Invoke-Step 'Refund demo' $Backend (Get-Uv) $arguments
