# Measures personal-detail redaction on made-up Hindi and mixed-script examples: precision and
# recall on the held-out set, which is never used to tune the patterns, and on the development set.
# -Show lists the cases it gets wrong. Offline: no service or provider is needed.
param([switch]$Show)
. "$PSScriptRoot/_common.ps1"

$arguments = @('run', '--frozen', 'python', '-m', 'devtools.redaction_eval')
if ($Show) { $arguments += '--show' }
Invoke-Step 'Redaction precision and recall' $Backend (Get-Uv) $arguments
