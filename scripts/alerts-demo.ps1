# Runs spend alerts end to end against a running local platform (scripts\dev.ps1): a webhook
# receiver on this machine, the time from each crossing to its alert, and many requests at once
# across a budget giving one alert. Prints no token, key or secret. Demo teams are deactivated.
param([string]$BaseUrl = 'http://127.0.0.1:8090', [int]$Runs = 5, [int]$Burst = 50)
. "$PSScriptRoot/_common.ps1"

Import-AdminToken
Invoke-Step 'Spend alerts demo' $Backend (Get-Uv) @('run', '--frozen', 'python', '-m', 'devtools.alerts_demo', '--base-url', $BaseUrl, '--runs', $Runs, '--burst', $Burst)
