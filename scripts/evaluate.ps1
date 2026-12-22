# The black-box evaluator: the public address and the contract's own hooks, without an admin session.
# The admin token, if there is one, is used only to read traces, and for a key when hooks are off.
# With real providers it only runs with -Live, and then costs money.
param(
    [string]$BaseUrl = 'http://127.0.0.1:8080',
    [ValidateSet('on', 'off')][string]$Hooks = 'on',
    [switch]$Live
)
. "$PSScriptRoot/_common.ps1"

Import-AdminToken
$arguments = @('run', '--frozen', 'python', '-m', 'devtools.evaluator', '--base-url', $BaseUrl, '--hooks', $Hooks)
if ($Live) { $arguments += '--live' }
Invoke-Step 'Black-box evaluation' $Backend (Get-Uv) $arguments
