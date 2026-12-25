# Prepares a hosted PostgreSQL database for the Vercel demo and writes .local\vercel\project.env,
# the variables to import into the Vercel project. Fill in .local\vercel\database-url and
# .local\vercel\redis-url first. Prints file names, never values. Steps: docs/deployment.md.
. "$PSScriptRoot/_common.ps1"

Invoke-Step 'Prepare the hosted database' $Backend (Get-Uv) @('run', '--frozen', 'python', '-m', 'devtools.vercel_setup')
