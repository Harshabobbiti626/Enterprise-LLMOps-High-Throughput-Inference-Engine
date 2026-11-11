param(
    [int]$GatewayPort = 8090,
    [int]$GuardrailsPort = 8091,
    [int]$PrimaryPort = 8001,
    [int]$SecondaryPort = 8002,
    [switch]$ExitAfterSmoke
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$py = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    throw "Virtual environment not found at $py. Run 'uv sync --extra dev' first."
}

function Start-ServiceProcess {
    param(
        [string]$ExePath,
        [string]$Arguments,
        [hashtable]$EnvVars
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $ExePath
    $psi.Arguments = $Arguments
    $psi.WorkingDirectory = $repoRoot
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    foreach ($entry in $EnvVars.GetEnumerator()) {
        $psi.EnvironmentVariables[$entry.Key] = [string]$entry.Value
    }
    return [System.Diagnostics.Process]::Start($psi)
}

$procs = @()
try {
    $procs += Start-ServiceProcess -ExePath $py `
        -Arguments "-m uvicorn services.simulator.app:app --host 127.0.0.1 --port $PrimaryPort" `
        -EnvVars @{ SIMULATOR_MODEL_NAME = "meta-llama/Meta-Llama-3.1-8B-Instruct" }

    $procs += Start-ServiceProcess -ExePath $py `
        -Arguments "-m uvicorn services.simulator.app:app --host 127.0.0.1 --port $SecondaryPort" `
        -EnvVars @{ SIMULATOR_MODEL_NAME = "mistralai/Mistral-7B-Instruct-v0.3" }

    $procs += Start-ServiceProcess -ExePath $py `
        -Arguments "-m uvicorn services.guardrails.app:app --host 127.0.0.1 --port $GuardrailsPort" `
        -EnvVars @{ GUARDRAILS_BACKEND = "hybrid" }

    $procs += Start-ServiceProcess -ExePath $py `
        -Arguments "-m uvicorn services.gateway.app:app --host 127.0.0.1 --port $GatewayPort" `
        -EnvVars @{
            BUDGET_STORE_BACKEND = "memory"
            GUARDRAILS_URL       = "http://127.0.0.1:$GuardrailsPort"
            PRIMARY_VLLM_URL     = "http://127.0.0.1:$PrimaryPort/v1"
            SECONDARY_VLLM_URL   = "http://127.0.0.1:$SecondaryPort/v1"
            FALLBACK_API_URL     = "http://127.0.0.1:$SecondaryPort/v1"
        }

    & $py (Join-Path $repoRoot "scripts\smoke_local.py") `
        --gateway-url "http://127.0.0.1:$GatewayPort" `
        --guardrails-url "http://127.0.0.1:$GuardrailsPort" `
        --primary-url "http://127.0.0.1:$PrimaryPort" `
        --secondary-url "http://127.0.0.1:$SecondaryPort"
    if ($LASTEXITCODE -ne 0) {
        throw "Smoke verification failed with exit code $LASTEXITCODE"
    }

    Write-Host ""
    Write-Host "Live LLMOps Dashboard : http://127.0.0.1:$GatewayPort/dashboard" -ForegroundColor Green
    Write-Host "AI Gateway Swagger    : http://127.0.0.1:$GatewayPort/docs" -ForegroundColor Cyan
    Write-Host "NeMo Guardrails Docs  : http://127.0.0.1:$GuardrailsPort/docs" -ForegroundColor Cyan
    Write-Host "vLLM Primary Docs     : http://127.0.0.1:$PrimaryPort/docs" -ForegroundColor Cyan
    Write-Host "vLLM Secondary Docs   : http://127.0.0.1:$SecondaryPort/docs" -ForegroundColor Cyan

    if (-not $ExitAfterSmoke) {
        Write-Host "Press Ctrl+C to stop all local servers..." -ForegroundColor Yellow
        while ($true) {
            Start-Sleep -Seconds 2
        }
    }
} finally {
    foreach ($p in $procs) {
        if ($p -and -not $p.HasExited) {
            Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        }
    }
}
