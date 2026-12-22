# Asks the read-only MCP server "Which team spent the most yesterday?" over stdio, as an MCP
# client would, then shows that it refuses to start with the admin token. Needs a running
# platform (scripts\dev.ps1) whose control API has a metrics reader token. Prints no token.
param([string]$BaseUrl = 'http://127.0.0.1:8080', [string]$Period = 'yesterday')
. "$PSScriptRoot/_common.ps1"

Import-AdminToken
Invoke-Step 'MCP demo' $Backend (Get-Uv) @('run', '--frozen', 'python', '-m', 'devtools.mcp_demo', '--control-url', $BaseUrl, '--period', $Period)
