# Drives the console in a real browser against a running platform (scripts\dev.ps1 or Compose).
# The platform needs TOMATO_EVAL_ENABLED=true, because the fallback test uses X-Tomato-Chaos.
# Uses Microsoft Edge, which comes with Windows, so there is no browser to download. For another
# one, set TOMATO_BROWSER, for example to chrome.
param([string]$BaseUrl = 'http://127.0.0.1:8080', [string]$Only = '')
. "$PSScriptRoot/_common.ps1"

Import-AdminToken
if (-not $env:TOMATO_ADMIN_TOKEN) { throw 'Set TOMATO_ADMIN_TOKEN, or start the platform once so that it makes one.' }
$env:TOMATO_URL = $BaseUrl
if (-not $env:TOMATO_BROWSER -and -not $env:CI) { $env:TOMATO_BROWSER = 'msedge' }
$arguments = @('exec', 'playwright', 'test')
if ($Only) { $arguments += $Only }  # part of a file name in web-tomato/e2e, such as refunds
Invoke-Step 'Console in a browser' $Web (Get-Pnpm) $arguments
