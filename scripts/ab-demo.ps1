# Runs one A/B experiment end to end against a running platform (scripts\dev.ps1): a demo team,
# a 50/50 split of a prompt, made-up sessions and made-up outcomes, the report, then a rollback.
# Prints no token. The demo team is deactivated at the end.
param([string]$BaseUrl = 'http://127.0.0.1:8080', [int]$Sessions = 40)
. "$PSScriptRoot/_common.ps1"

Import-AdminToken
Invoke-Step 'A/B demo' $Backend (Get-Uv) @('run', '--frozen', 'python', '-m', 'devtools.ab_demo', '--base-url', $BaseUrl, '--sessions', $Sessions)
