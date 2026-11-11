$ErrorActionPreference = "Stop"

function Invoke-Gate([string]$Name, [scriptblock]$Command) {
    Write-Host "=== $Name ===" -ForegroundColor Cyan
    & $Command
    if ($LASTEXITCODE -ne 0) {
        Write-Error "$Name failed with exit code $LASTEXITCODE"
        exit $LASTEXITCODE
    }
}

Invoke-Gate "Ruff Format Check" { .venv\Scripts\ruff.exe format --check services tests benchmarks scripts }
Invoke-Gate "Ruff Lint Check" { .venv\Scripts\ruff.exe check services tests benchmarks scripts }
Invoke-Gate "Mypy Strict Check" { .venv\Scripts\mypy.exe services }
Invoke-Gate "Pytest Suite (>=85% Coverage)" { .venv\Scripts\pytest.exe --cov-fail-under=85 }
Invoke-Gate "OWASP LLM01 Red-Team Eval" { .venv\Scripts\python.exe benchmarks/redteam/run_eval.py }

Write-Host "All verification gates passed." -ForegroundColor Green
