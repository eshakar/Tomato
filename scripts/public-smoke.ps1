# Smoke checks for a deployment through its public base URL: TLS and certificate, HSTS, the
# HTTP to HTTPS redirect, health, routes, and whether the evaluator hooks are on or off.
# -Stream adds one streamed request through a new evaluator team (needs -Hooks on). In real mode
# that is one small paid provider call, charged to the evaluator pool.
#
#   powershell -ExecutionPolicy Bypass -File scripts\public-smoke.ps1 -BaseUrl https://<domain> -Hooks off
param(
    [Parameter(Mandatory)][string]$BaseUrl,
    [Parameter(Mandatory)][ValidateSet('on', 'off', 'any')][string]$Hooks,
    [switch]$Stream
)
. "$PSScriptRoot/_common.ps1"

$arguments = @('run', '--frozen', 'python', '-m', 'devtools.public_check', '--base-url', $BaseUrl, '--hooks', $Hooks)
if ($Stream) { $arguments += '--stream' }
Invoke-Step "Public smoke for $BaseUrl" $Backend (Get-Uv) $arguments
