$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
& .\.venv\Scripts\python.exe -B work/remediation_offline.py -q -p no:cacheprovider tests audit_tests
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$null = New-Item -ItemType Directory -Force -Path state
[DateTimeOffset]::UtcNow.ToString('o') | Set-Content -LiteralPath state/tests.passed
