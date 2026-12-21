# Black-box contract checks for teams, keys and evaluator hooks, through the public origin only.
# Creates real teams on the target. -Hooks says which way TOMATO_EVAL_ENABLED is set there.
param(
    [string]$BaseUrl = 'http://127.0.0.1:8080',
    [Parameter(Mandatory)][ValidateSet('on', 'off')][string]$Hooks
)
. "$PSScriptRoot/_common.ps1"

Import-AdminToken
Invoke-Step 'Public contract' $Backend (Get-Uv) @('run', '--frozen', 'python', '-m', 'devtools.contract_check', '--base-url', $BaseUrl, '--hooks', $Hooks)
