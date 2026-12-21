# Compares both example refund prompts on two models and prints four results.
# With real providers it first shows the highest possible cost, and only runs with -Live and
# -BudgetInr. Results are saved in .local/evals, with "fixture" or "real" in the file name.
param(
    [string]$BaseUrl = 'http://127.0.0.1:8080',
    [string]$TeamId,
    [switch]$Live,
    [Nullable[decimal]]$BudgetInr
)
. "$PSScriptRoot/_common.ps1"

Import-AdminToken
$arguments = @('run', '--frozen', 'python', '-m', 'devtools.eval_compare', '--base-url', $BaseUrl, '--out', "$Repo/.local/evals")
if ($TeamId) { $arguments += @('--team-id', $TeamId) }
if ($Live) { $arguments += '--live' }
if ($null -ne $BudgetInr) { $arguments += @('--budget-inr', $BudgetInr.ToString([cultureinfo]::InvariantCulture)) }
Invoke-Step 'Prompt and model comparison' $Backend (Get-Uv) $arguments
