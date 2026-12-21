# Checks /v1/chat/completions with the official OpenAI Python SDK, through the public origin.
#
#   scripts\sdk.ps1                                 fixture mode: free, offline
#   scripts\sdk.ps1 -Live -Provider openai          real mode: about 10 small PAID requests
#
# -Live runs only when asked for, and only against a platform started in real mode.
param(
    [string]$BaseUrl = 'http://127.0.0.1:8080',
    [switch]$Live,
    [ValidateSet('openai', 'gemini')][string[]]$Provider = @('openai', 'gemini')
)
. "$PSScriptRoot/_common.ps1"
Import-AdminToken

$arguments = @('run', '--frozen', 'python', '-m', 'devtools.sdk_check', '--base-url', $BaseUrl)
foreach ($name in $Provider) { $arguments += @('--provider', $name) }
if ($Live) { $arguments += '--live' }
Invoke-Step 'OpenAI SDK' $Backend (Get-Uv) $arguments
