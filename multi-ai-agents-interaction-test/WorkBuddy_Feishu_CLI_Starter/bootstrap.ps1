[CmdletBinding()]
param([switch]$WithFeishu)
$ErrorActionPreference='Stop'
Push-Location $PSScriptRoot
try {
    if (!(Test-Path '.venv\Scripts\python.exe')) {
        if (Get-Command py -ErrorAction SilentlyContinue) { & py -3 -m venv .venv }
        else { & python -m venv .venv }
        if ($LASTEXITCODE -ne 0) { throw 'Python 3 with venv is required.' }
    }
    $pyexe=Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
    if ($WithFeishu) {
        & $pyexe -m pip install 'lark-oapi==1.9.0'
        if ($LASTEXITCODE -ne 0) { throw 'Feishu SDK installation failed. Check your approved package source.' }
        & $pyexe -c "import lark_oapi as l; assert hasattr(l.ws,'Client'); assert hasattr(l.EventDispatcherHandler.builder('',''),'register_p2_im_message_receive_v1')"
        if ($LASTEXITCODE -ne 0) { throw 'Feishu SDK interface check failed.' }
    }
    & $pyexe -m unittest -v test_pilot
    if ($LASTEXITCODE -ne 0) { throw 'Offline checks failed.' }
    & $pyexe pilot.py doctor
    if ($LASTEXITCODE -ne 0) { throw 'Preflight failed.' }
} finally { Pop-Location }
