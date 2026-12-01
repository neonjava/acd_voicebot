# Start Jarvis (live mode) on Windows: local model server + backend + Electron companion.
#   .\jarvis.ps1             start everything
#   .\jarvis.ps1 -Browser    open the UI in a normal browser tab instead of Electron (debugging)
#   .\jarvis.ps1 -NoUI       model + backend only (for checks)
# Model runtime, in order of preference:
#   1. $env:JARVIS_LLAMA_SERVER = path to llama-server.exe (llama.cpp CUDA build) -> port 11435
#   2. Ollama, reading the SSD's ollama-data in place (OLLAMA_MODELS)              -> port 11434
# Screen agent on another monitor: $env:JARVIS_MONITOR = 'secondary' (or '1', '2', ... left to right).
param([switch]$Browser, [switch]$NoUI)
$ErrorActionPreference = 'Stop'
$Here = $PSScriptRoot

function Say($m) { Write-Host "[jarvis] $m" -ForegroundColor Cyan }
function Die($m) { Write-Host "[jarvis] $m" -ForegroundColor Red; exit 1 }
function Test-Health($url) {
  try { (Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 $url).StatusCode -eq 200 } catch { $false }
}

# The SSD: the drive that holds jarvis-models (its letter can change between plugs).
$Ssd = $env:JARVIS_SSD
if (-not $Ssd) {
  $Ssd = (Get-PSDrive -PSProvider FileSystem | Where-Object { Test-Path (Join-Path $_.Root 'jarvis-models') } |
          Select-Object -First 1).Root
}
if (-not $Ssd) { Die "Plug in the SSD (it holds jarvis-models and ollama-data)." }
if (-not $env:JARVIS_MODELS_DIR)    { $env:JARVIS_MODELS_DIR = Join-Path $Ssd 'jarvis-models' }
if (-not $env:JARVIS_WHISPER_MODEL) { $env:JARVIS_WHISPER_MODEL = 'small.en' }
if (-not $env:JARVIS_NOTES_DIRS)    { $env:JARVIS_NOTES_DIRS = Join-Path $Here 'notes' }
$DataDir = Join-Path $env:LOCALAPPDATA 'jarvis'
$LogDir = Join-Path $DataDir 'logs'
New-Item -ItemType Directory -Force $LogDir | Out-Null
$OllamaModels = Join-Path $Ssd 'ollama-data\models'

# 1. Local model --------------------------------------------------------------------------
# Default: Qwen3.5-9B (chat + routing + vision in one model) from <SSD>\jarvis-models\llm, served by
# the newest llama-server under <SSD>\tools\llama.cpp. Fallbacks: the Fedora qwen2.5vl:7b Ollama blob,
# then Ollama itself. Override with JARVIS_GGUF / JARVIS_MMPROJ / JARVIS_LLAMA_SERVER.
$LlmDir = Join-Path $env:JARVIS_MODELS_DIR 'llm'
if (-not $env:JARVIS_LLAMA_SERVER) {
  $env:JARVIS_LLAMA_SERVER = (Get-ChildItem (Join-Path $Ssd 'tools\llama.cpp') -Recurse -Filter 'llama-server.exe' -ErrorAction SilentlyContinue |
                              Sort-Object LastWriteTime -Descending | Select-Object -First 1).FullName
}
if (-not $env:JARVIS_GGUF -and (Test-Path (Join-Path $LlmDir 'Qwen3.5-9B-Q4_K_M.gguf'))) {
  $env:JARVIS_GGUF = Join-Path $LlmDir 'Qwen3.5-9B-Q4_K_M.gguf'
  if (-not $env:JARVIS_MMPROJ) { $env:JARVIS_MMPROJ = Join-Path $LlmDir 'mmproj-Qwen3.5-9B-F16.gguf' }
  if (-not $env:JARVIS_LLM_MODEL) { $env:JARVIS_LLM_MODEL = 'qwen3.5-9b' }
  if (-not $env:JARVIS_VLM_COORDS) { $env:JARVIS_VLM_COORDS = 'norm1000' }  # Qwen3.x clicks on a 0-1000 grid
}
if (-not $env:JARVIS_LLM_MODEL) { $env:JARVIS_LLM_MODEL = 'qwen2.5vl:7b' }

if ($env:JARVIS_LLAMA_SERVER) {
  if (-not $env:JARVIS_GGUF) {
    # The Fedora setup: Ollama's qwen2.5vl blob (weights + vision projector in one file).
    $name, $tag = $env:JARVIS_LLM_MODEL.Split(':')
    $Manifest = Join-Path $OllamaModels "manifests\registry.ollama.ai\library\$name\$tag"
    if (-not (Test-Path $Manifest)) { Die "No model: put a GGUF in $LlmDir or set JARVIS_GGUF." }
    $digest = ((Get-Content $Manifest -Raw | ConvertFrom-Json).layers |
               Where-Object { $_.mediaType -like '*.model' } | Select-Object -First 1).digest
    $env:JARVIS_GGUF = Join-Path $OllamaModels ("blobs\" + $digest.Replace(':', '-'))
    if (-not $env:JARVIS_MMPROJ) { $env:JARVIS_MMPROJ = $env:JARVIS_GGUF }
    if (-not $env:JARVIS_VLM_COORDS) { $env:JARVIS_VLM_COORDS = 'pixel' }
  }
  # Chat template from the model itself, not from which branch above ran: a second run in the same
  # PowerShell window keeps JARVIS_GGUF set, and must still turn Qwen3.x's thinking off.
  if ("$($env:JARVIS_GGUF) $($env:JARVIS_LLM_MODEL)" -match 'qwen3') {
    $TemplateArgs = @('--jinja', '--reasoning-budget', '0')  # a voice reply can't wait for a long think
  } else {
    $TemplateArgs = @('--chat-template', 'chatml')
  }
  $env:JARVIS_LLM_URL = 'http://127.0.0.1:11435'
  if (-not (Test-Health "$($env:JARVIS_LLM_URL)/health")) {
    Say "Loading $($env:JARVIS_LLM_MODEL) onto the GPU with llama-server (about 20 s; up to a few minutes the first time after a reboot)..."
    $ServerArgs = @('--model', "`"$($env:JARVIS_GGUF)`"", '--mmproj', "`"$($env:JARVIS_MMPROJ)`"",
                    '--host', '127.0.0.1', '--port', '11435', '-ngl', '99', '-c', '8192', '-np', '1',
                    '--flash-attn', 'on', '-ctk', 'q8_0', '-ctv', 'q8_0', '--no-webui') + $TemplateArgs
    Start-Process -FilePath $env:JARVIS_LLAMA_SERVER -WindowStyle Hidden -ArgumentList $ServerArgs `
      -RedirectStandardOutput (Join-Path $LogDir 'vlm-server.log') -RedirectStandardError (Join-Path $LogDir 'vlm-server.err.log')
    foreach ($i in 1..300) { if (Test-Health "$($env:JARVIS_LLM_URL)/health") { break }; Start-Sleep 1 }
    if (-not (Test-Health "$($env:JARVIS_LLM_URL)/health")) { Die "llama-server didn't start. See $LogDir\vlm-server.err.log" }
  }
} else {
  $Ollama = (Get-Command ollama -ErrorAction SilentlyContinue).Source
  if (-not $Ollama) { Die "No model runtime. Unzip llama.cpp into $Ssd\tools\llama.cpp, or install Ollama." }
  if (-not $env:JARVIS_VLM_COORDS) { $env:JARVIS_VLM_COORDS = 'pixel' }
  $env:JARVIS_LLM_URL = 'http://127.0.0.1:11434'
  if (-not (Test-Health "$($env:JARVIS_LLM_URL)/api/version")) {
    $env:OLLAMA_MODELS = $OllamaModels  # read the SSD in place; nothing is copied
    Say "Starting Ollama with models from $OllamaModels..."
    Start-Process -FilePath $Ollama -ArgumentList 'serve' -WindowStyle Hidden `
      -RedirectStandardOutput (Join-Path $LogDir 'ollama.log') -RedirectStandardError (Join-Path $LogDir 'ollama.err.log')
    foreach ($i in 1..60) { if (Test-Health "$($env:JARVIS_LLM_URL)/api/version") { break }; Start-Sleep 1 }
    if (-not (Test-Health "$($env:JARVIS_LLM_URL)/api/version")) { Die "Ollama didn't start. See $LogDir\ollama.err.log" }
  }
}

# 2. Stable launch token shared by the backend and the browser extension ----------------------
$TokenFile = Join-Path $DataDir 'token'
if (-not (Test-Path $TokenFile) -or -not (Get-Content $TokenFile -Raw)) {
  $bytes = New-Object byte[] 24; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  'vbt-' + (($bytes | ForEach-Object { $_.ToString('x2') }) -join '') | Set-Content -NoNewline $TokenFile
}
$env:JARVIS_TOKEN = (Get-Content $TokenFile -Raw).Trim()
Say "Extension token: in $TokenFile (paste it once into the Jarvis extension's options)."

# 3. Backend settings for a long live session ---------------------------------------------
$env:JARVIS_LIVE = '1'
$env:JARVIS_DATA_DIR = $DataDir
$env:TTS_ENABLED = 'true'
$env:SESSION_TTL_SECONDS = '604800'
$env:MAX_EVENTS_PER_SESSION = '1000000'
$env:VOICEBOT_RATE_LIMIT_REQUESTS = '100000'
$env:LOG_LEVEL = 'INFO'
$env:HF_HOME = Join-Path $env:JARVIS_MODELS_DIR 'hf'
$env:HF_HUB_OFFLINE = '1'
$Py = Join-Path $Here 'backend\.venv\Scripts\python.exe'
if (-not (Test-Path $Py)) { Die "Backend venv missing. In backend\: python -m venv .venv; .venv\Scripts\pip install -e `".[dev,audio,stt,tts,system,browser]`"" }
$env:JARVIS_BACKEND_PYTHON = $Py  # Electron's sidecar runs this instead of `uv run`
$env:JARVIS_BACKEND_LOG = Join-Path $LogDir 'backend.log'  # what Jarvis heard, chose and did

if ($NoUI) {
  # The same token as with the UI, so the extension bridge and scripted tests can authenticate.
  $env:VOICEBOT_LAUNCH_TOKEN = $env:JARVIS_TOKEN
  Say "Backend on http://127.0.0.1:8000 (Ctrl+C to stop)"
  Push-Location (Join-Path $Here 'backend'); try { & $Py -m app } finally { Pop-Location }
  exit
}

# 4. UI --------------------------------------------------------------------------------------
Push-Location (Join-Path $Here 'frontend')
try {
  if (-not (Test-Path 'node_modules')) { Say 'Installing UI packages...'; npm ci --no-audit --no-fund | Out-Null }
  if (-not (Test-Path 'dist\index.html')) { Say 'Building the companion UI...'; npx vite build | Out-Null }
  if ($Browser) {
    $env:VOICEBOT_LAUNCH_TOKEN = ''
    Say 'Backend on http://127.0.0.1:8000 - UI on http://127.0.0.1:5173'
    $be = Start-Process -FilePath $Py -ArgumentList '-m', 'app' -WorkingDirectory (Join-Path $Here 'backend') -NoNewWindow -PassThru `
      -RedirectStandardOutput (Join-Path $LogDir 'backend.log') -RedirectStandardError (Join-Path $LogDir 'backend.err.log')
    try { npx vite --host 127.0.0.1 --port 5173 } finally { Stop-Process -Id $be.Id -ErrorAction SilentlyContinue }
    exit
  }
  Say 'Starting Jarvis. Say "Hey Jarvis" or click the knot. Ctrl+C here to quit.'
  $env:NODE_ENV = 'production'
  npx electron . 2>&1 | Tee-Object -FilePath (Join-Path $LogDir 'jarvis.log')
} finally { Pop-Location }
