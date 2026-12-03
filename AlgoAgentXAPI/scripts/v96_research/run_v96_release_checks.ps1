[CmdletBinding()]
param(
    [string]$DeploymentId = ""
)

$ErrorActionPreference = "Stop"
$ApiRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$PythonVenv = Join-Path $ApiRoot ".venv\Scripts\python.exe"
if (Test-Path $PythonVenv) {
    $Python = $PythonVenv
} else {
    $PythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if (-not $PythonCommand) { throw "Python was not found. Create AlgoAgentXAPI\.venv or install Python." }
    $Python = $PythonCommand.Source
}

Push-Location $ApiRoot
try {
    Write-Host "[1/4] Compile V9.6 runtime, loader, tests and verifier..."
    $CompileFiles = @(
        "strategies\v96_native_runtime.py",
        "strategies\v96_batch_reference.py",
        "app\services\dynamic_strategy_loader.py",
        "scripts\v96_research\verify_v96_research_status.py"
    )
    & $Python -m py_compile @CompileFiles
    if ($LASTEXITCODE -ne 0) { throw "Python compilation failed (exit $LASTEXITCODE)." }

    Write-Host "[2/4] Run V9.6 and BOS regression tests..."
    $TestFiles = @(
        Get-ChildItem -Path "tests" -Filter "test_v96_*.py" -File |
            Sort-Object Name |
            ForEach-Object { "tests\$($_.Name)" }
    )
    $TestFiles += "tests\test_v95_historical_allowlist_gate.py"
    & $Python -m pytest -q @TestFiles
    if ($LASTEXITCODE -ne 0) { throw "V9.6 regression tests failed (exit $LASTEXITCODE)." }

    Write-Host "[3/4] Verify fail-closed research guard..."
    & $Python "scripts\v96_research\verify_v96_research_status.py"
    if ($LASTEXITCODE -ne 0) { throw "V9.6 research guard verification failed (exit $LASTEXITCODE)." }

    Write-Host "[4/4] Optional read-only database diagnostic..."
    if (-not [string]::IsNullOrWhiteSpace($DeploymentId)) {
        & $Python -m app.tools.diagnose_xauusd_v96_incremental --deployment-id $DeploymentId
        if ($LASTEXITCODE -ne 0) { throw "Database diagnostic failed (exit $LASTEXITCODE)." }
    } else {
        Write-Host "Skipped. Re-run with -DeploymentId '<your deployment UUID>' to inspect the saved DB source and runner logs."
    }

    Write-Host ""
    Write-Host "CHECK RESULT: PROTECTIVE GUARD + TARGETED TESTS PASSED."
    Write-Host "RELEASE RESULT: V9.6 IS STILL NOT NATIVE-INCREMENTAL-APPROVED."
    Write-Host "Do not enable LIVE/Auto Trade from this result."
}
finally {
    Pop-Location
}
