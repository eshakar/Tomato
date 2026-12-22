# The five-minute demo, one step at a time, through the public address (docs/demo.md).
# Steps: team, outage, policy, prompts, refund, spend. "outage" needs the evaluator hooks.
# In real mode every step but "spend" makes paid provider calls.
param(
    [Parameter(Mandatory)][ValidateSet('team', 'outage', 'policy', 'prompts', 'refund', 'spend')][string]$Step,
    [string]$BaseUrl = 'http://127.0.0.1:8080',
    [int]$Version  # prompts: promote this version instead of the best scorer
)
. "$PSScriptRoot/_common.ps1"

Import-AdminToken
$arguments = @('run', '--frozen', 'python', '-m', 'devtools.demo', '--base-url', $BaseUrl, $Step)
if ($Version) { $arguments += @('--version', $Version) }
Invoke-Step "Demo: $Step" $Backend (Get-Uv) $arguments
