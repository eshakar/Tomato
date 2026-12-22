# Runs shadow traffic end to end against a running platform (scripts\dev.ps1): a demo team,
# production latency with shadow traffic off and on, the paired report, the shadow budget limit,
# then stop. Prints no token. The demo team is deactivated at the end.
param([string]$BaseUrl = 'http://127.0.0.1:8080', [int]$Requests = 30, [double]$SampleRate = 1.0)
. "$PSScriptRoot/_common.ps1"

Import-AdminToken
Invoke-Step 'Shadow demo' $Backend (Get-Uv) @('run', '--frozen', 'python', '-m', 'devtools.shadow_demo', '--base-url', $BaseUrl, '--requests', $Requests, '--sample-rate', $SampleRate)
