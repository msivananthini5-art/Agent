$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $python = (Get-Command python).Source
}
$tests = @(
    "tests\test_ai_agent_framework.py",
    "tests\test_excel_upload.py",
    "tests\test_email_notifications.py",
    "tests\test_dashboard_api.py"
)
& $python -m pytest -q $tests
exit $LASTEXITCODE
