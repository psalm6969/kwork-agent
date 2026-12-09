param([switch]$Local, [switch]$NoAI)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $python)) { throw 'Run install.ps1 first.' }
$cli = @('-m', 'agency.main', 'run')
if ($Local) { $cli += '--local' }
if ($NoAI) { $cli += '--no-ai' }
& $python @cli
exit $LASTEXITCODE
