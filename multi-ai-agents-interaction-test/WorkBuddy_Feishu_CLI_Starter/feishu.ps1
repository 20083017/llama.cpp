[CmdletBinding()]
param([ValidateSet('Configure','Probe','Run')][string]$Mode='Run')
$ErrorActionPreference='Stop'
$root=Join-Path $env:LOCALAPPDATA 'WorkBuddyPilot'
$vault=Join-Path $root 'feishu-credential.xml'
if ($Mode -eq 'Configure') {
    [void][IO.Directory]::CreateDirectory($root)
    $app=Read-Host 'Feishu App ID'
    if ($app -notmatch '^cli_[A-Za-z0-9]+$') { throw 'Check the Feishu App ID.' }
    $sec=Read-Host 'Feishu App Secret (hidden; enter in your own terminal)' -AsSecureString
    $credential=[PSCredential]::new($app,$sec)
    $temp=Join-Path $root ([guid]::NewGuid().ToString()+'.tmp')
    try {
        $credential | Export-Clixml -LiteralPath $temp
        Move-Item -LiteralPath $temp -Destination $vault -Force
    } finally { if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp } }
    Write-Host 'Stored under your Windows user profile.'
    return
}
$python=Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (!(Test-Path $python)) { throw 'Run bootstrap.ps1 first.' }
if (!(Test-Path $vault)) { throw 'Run feishu.ps1 -Mode Configure in your own terminal first.' }
$credential=Import-Clixml -LiteralPath $vault
$env:WB_FEISHU_APP_ID=$credential.UserName
$env:WB_FEISHU_APP_SECRET=$credential.GetNetworkCredential().Password
try {
    if ($Mode -eq 'Probe') { & $python (Join-Path $PSScriptRoot 'feishu_bot.py') --probe }
    else { & $python (Join-Path $PSScriptRoot 'feishu_bot.py') }
    $rc=$LASTEXITCODE
} finally {
    Remove-Item Env:WB_FEISHU_APP_SECRET -ErrorAction SilentlyContinue
    Remove-Item Env:WB_FEISHU_APP_ID -ErrorAction SilentlyContinue
}
exit $rc
