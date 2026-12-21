# Describes the control and refund APIs and generates the console's TypeScript types from them.
# Run it after changing a route or a response. No service has to be running.
. "$PSScriptRoot/_common.ps1"

Invoke-Step 'API descriptions' $Backend (Get-Uv) @('run', '--frozen', 'python', '-m', 'devtools.export_openapi')
Invoke-Step 'TypeScript types' $Web (Get-Pnpm) @('types')
