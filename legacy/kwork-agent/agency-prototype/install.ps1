param([switch]$Dev)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (!(Test-Path -LiteralPath '.venv/Scripts/python.exe')) {
    $installed = Join-Path $env:LOCALAPPDATA 'Programs/Python/Python314/python.exe'
    if (Test-Path -LiteralPath $installed) { & $installed -m venv .venv }
    else { py -3 -m venv .venv }
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
$requirements = if ($Dev) { 'requirements-dev.txt' } else { 'requirements.txt' }
& .\.venv\Scripts\python.exe -m pip --disable-pip-version-check install --only-binary=:all: -r $requirements
if ($LASTEXITCODE) { exit $LASTEXITCODE }
& .\.venv\Scripts\python.exe -m pip check
if ($LASTEXITCODE) { exit $LASTEXITCODE }
& .\.venv\Scripts\python.exe -m playwright install chromium --no-shell
if ($LASTEXITCODE) { exit $LASTEXITCODE }
Get-ChildItem -LiteralPath skills -Directory | ForEach-Object {
    $destination = Join-Path '.agents/skills' $_.Name
    $null = New-Item -ItemType Directory -Force -Path $destination
    Copy-Item -LiteralPath (Join-Path $_.FullName 'SKILL.md') -Destination $destination
}
