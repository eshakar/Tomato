# Measures how much time the gateway adds with many streams open at once.
# The model provider is a SYNTHETIC local process, so this is free and says nothing about real ones.
# Uses its own ports and a temporary database. Close other heavy programs first.
# Results are printed, and saved in .local/load.
param(
    [int]$Concurrency = 50,
    [int]$Gateways = 1,
    [int]$Trials = 3,
    [ValidateSet('rolling', 'burst')][string[]]$Patterns = @('rolling', 'burst'),
    [switch]$Check
)
. "$PSScriptRoot/_common.ps1"

$file = "$Repo/.local/load/streams-$Concurrency-gateways-$Gateways.json"
$arguments = @('run', '--frozen', 'python', '-m', 'devtools.load_test', '--concurrency', $Concurrency, '--gateways', $Gateways, '--trials', $Trials, '--out', $file, '--patterns') + $Patterns
if ($Check) { $arguments += '--check' }
Invoke-Step 'Gateway overhead' $Backend (Get-Uv) $arguments
