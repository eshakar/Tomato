# Breaks one thing at a time under load: a slow provider, a provider that answers 429, no trace
# worker, and a locked budget row. SYNTHETIC provider, own ports, temporary database, no cost.
param([ValidateSet('slow', '429', 'traces', 'database')][string[]]$Only)
. "$PSScriptRoot/_common.ps1"

$arguments = @('run', '--frozen', 'python', '-m', 'devtools.outage_drills')
if ($Only) { $arguments += @('--only') + $Only }
Invoke-Step 'Outage drills' $Backend (Get-Uv) $arguments
