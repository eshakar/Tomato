# Black-box checks through the public origin only. Works against Compose and the native runner.
param([string]$BaseUrl = 'http://127.0.0.1:8080')
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Net.Http

$handler = New-Object System.Net.Http.HttpClientHandler
$handler.UseProxy = $false
$client = New-Object System.Net.Http.HttpClient($handler)
$client.Timeout = [TimeSpan]::FromSeconds(15)
$script:failures = 0

function Get-Reply([string]$Path) {
    $reply = $client.GetAsync($BaseUrl.TrimEnd('/') + $Path).GetAwaiter().GetResult()
    $service = ''
    if ($reply.Headers.Contains('X-Tomato-Service')) {
        $service = $reply.Headers.GetValues('X-Tomato-Service') -join ','
    }
    return @{
        Status = [int]$reply.StatusCode
        Service = $service
        Body = $reply.Content.ReadAsStringAsync().GetAwaiter().GetResult()
    }
}

function Assert-That([string]$Name, [bool]$Passed, [string]$Seen) {
    if ($Passed) { Write-Host "PASS  $Name" -ForegroundColor Green; return }
    Write-Host "FAIL  $Name (saw $Seen)" -ForegroundColor Red
    $script:failures++
}

function Assert-Route([string]$Path, [int]$Status, [string]$Service) {
    $r = Get-Reply $Path
    $who = if ($Service) { $Service } else { 'the proxy itself' }
    $passed = $r.Status -eq $Status -and $r.Service -eq $Service
    Assert-That "$Path answers $Status from $who" $passed "$($r.Status) from '$($r.Service)'"
}

$health = Get-Reply '/api/health'
$body = $health.Body | ConvertFrom-Json
Assert-That 'Health is 200 and ok' ($health.Status -eq 200 -and $body.status -eq 'ok') "$($health.Status) $($body.status)"
foreach ($item in @($body.dependencies) + @($body.services)) {
    Assert-That "$($item.name) is ok" ($item.state -eq 'ok') "$($item.state): $($item.detail)"
}
Assert-That 'All five services are reported' (@($body.services).Count -eq 5) "$(@($body.services).Count)"
Assert-That 'No feature is still unbuilt' (@($body.not_implemented).Count -eq 0) "$(@($body.not_implemented).Count)"

$page = Get-Reply '/'
Assert-That 'Console loads' ($page.Status -eq 200 -and $page.Body.Contains('Checking your session')) "$($page.Status)"
$page = Get-Reply '/status'
Assert-That 'Status page loads' ($page.Status -eq 200 -and $page.Body.Contains('Tomato status')) "$($page.Status)"

# Status and header together prove which service answered. No credentials are sent.
Assert-Route '/healthz' 200 'web'
Assert-Route '/v1/chat/completions' 405 'gateway'
Assert-Route '/v1/tomato/probe' 401 'gateway'
Assert-Route '/api/admin/teams' 401 'control'
$hooks = Get-Reply '/api/eval/providers'
Assert-That '/api/eval/providers answers 200 or 404 from control' ($hooks.Status -in 200, 404 -and $hooks.Service -eq 'control') "$($hooks.Status) from '$($hooks.Service)'"
Assert-Route '/api/refunds/orders' 401 'refund-agent'
Assert-Route '/api/unknown' 404 ''

if ($script:failures -gt 0) {
    Write-Host "$($script:failures) smoke check(s) failed" -ForegroundColor Red
    exit 1
}
Write-Host 'Smoke checks passed' -ForegroundColor Green
exit 0
