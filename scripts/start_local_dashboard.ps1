param(
    [int]$GatewayPort = 8090,
    [int]$GuardrailsPort = 8091,
    [int]$PrimaryPort = 8001,
    [int]$SecondaryPort = 8002
)

$ErrorActionPreference = "Stop"
$py = Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    throw "Virtual environment not found at $py. Run 'uv sync --extra dev' first."
}

$procs = @()
try {
    $env1 = @{ SIMULATOR_MODEL_NAME = "meta-llama/Meta-Llama-3.1-8B-Instruct" }
    $procs += Start-Process -FilePath $py -ArgumentList "-m uvicorn services.simulator.app:app --host 127.0.0.1 --port $PrimaryPort" -PassThru -NoNewWindow -Environment $env1

    $env2 = @{ SIMULATOR_MODEL_NAME = "mistralai/Mistral-7B-Instruct-v0.3" }
    $procs += Start-Process -FilePath $py -ArgumentList "-m uvicorn services.simulator.app:app --host 127.0.0.1 --port $SecondaryPort" -PassThru -NoNewWindow -Environment $env2

    $env3 = @{ GUARDRAILS_BACKEND = "hybrid" }
    $procs += Start-Process -FilePath $py -ArgumentList "-m uvicorn services.guardrails.app:app --host 127.0.0.1 --port $GuardrailsPort" -PassThru -NoNewWindow -Environment $env3

    $env4 = @{
        BUDGET_STORE_BACKEND = "memory"
        GUARDRAILS_URL       = "http://127.0.0.1:$GuardrailsPort"
        PRIMARY_VLLM_URL     = "http://127.0.0.1:$PrimaryPort/v1"
        SECONDARY_VLLM_URL   = "http://127.0.0.1:$SecondaryPort/v1"
        FALLBACK_API_URL     = "http://127.0.0.1:$SecondaryPort/v1"
    }
    $procs += Start-Process -FilePath $py -ArgumentList "-m uvicorn services.gateway.app:app --host 127.0.0.1 --port $GatewayPort" -PassThru -NoNewWindow -Environment $env4

    & $py scripts/smoke_local.py `
        --gateway-url "http://127.0.0.1:$GatewayPort" `
        --guardrails-url "http://127.0.0.1:$GuardrailsPort" `
        --primary-url "http://127.0.0.1:$PrimaryPort" `
        --secondary-url "http://127.0.0.1:$SecondaryPort"

    Write-Host ""
    Write-Host "Live LLMOps Dashboard : http://127.0.0.1:$GatewayPort/dashboard" -ForegroundColor Green
    Write-Host "AI Gateway Swagger    : http://127.0.0.1:$GatewayPort/docs" -ForegroundColor Cyan
    Write-Host "NeMo Guardrails Docs  : http://127.0.0.1:$GuardrailsPort/docs" -ForegroundColor Cyan
    Write-Host "vLLM Primary Docs     : http://127.0.0.1:$PrimaryPort/docs" -ForegroundColor Cyan
    Write-Host "vLLM Secondary Docs   : http://127.0.0.1:$SecondaryPort/docs" -ForegroundColor Cyan
    Write-Host "Press Ctrl+C to stop all local servers..." -ForegroundColor Yellow

    while ($true) {
        Start-Sleep -Seconds 2
    }
} finally {
    foreach ($p in $procs) {
        if ($p -and -not $p.HasExited) {
            Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        }
    }
}

