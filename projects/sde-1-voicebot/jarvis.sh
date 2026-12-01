#!/usr/bin/env bash
# Start Jarvis (live mode) on Linux: local model server + backend + Electron companion.
#   ./jarvis.sh            start everything
#   ./jarvis.sh --browser  open the UI in a normal browser tab instead of Electron (debugging)
#
# Settings (environment variables, all optional):
#   JARVIS_MODELS_DIR    folder with whisper/, piper/ and llm/ (default: the first mounted
#                        drive with a jarvis-models folder, then ~/.local/share/jarvis/models)
#   JARVIS_GGUF          the model file; JARVIS_MMPROJ its vision projector
#                        (default: the first *.gguf / mmproj-*.gguf in $JARVIS_MODELS_DIR/llm)
#   JARVIS_LLAMA_SERVER  llama.cpp's llama-server (default: the one on PATH)
#   JARVIS_LLM_MODEL     the model's name in logs and requests (default: the GGUF file name)
#   JARVIS_VLM_COORDS    how the model gives click points: pixel or norm1000 (see docs/live.md)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
DATA_DIR="${JARVIS_DATA_DIR:-$HOME/.local/share/jarvis}"
LOG_DIR="$DATA_DIR/logs"; mkdir -p "$LOG_DIR"
export JARVIS_DATA_DIR="$DATA_DIR"

say() { printf '\033[1;36m[jarvis]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[jarvis]\033[0m %s\n' "$*" >&2; exit 1; }

if [ -z "${JARVIS_MODELS_DIR:-}" ]; then
  for d in /run/media/"$USER"/*/jarvis-models /media/"$USER"/*/jarvis-models "$DATA_DIR/models"; do
    [ -d "$d" ] && { JARVIS_MODELS_DIR="$d"; break; }
  done
fi
[ -d "${JARVIS_MODELS_DIR:-}" ] || die "No models folder. Plug in the drive with jarvis-models, or set JARVIS_MODELS_DIR."
export JARVIS_MODELS_DIR
export JARVIS_WHISPER_MODEL="${JARVIS_WHISPER_MODEL:-small.en}"
export JARVIS_NOTES_DIRS="${JARVIS_NOTES_DIRS:-$HERE/notes}"

# 1. Local model: one vision-language model does chat, routing and vision, served by
#    llama.cpp's llama-server with the vision encoder on the GPU.
LLM_PORT="${JARVIS_LLM_PORT:-11435}"
export JARVIS_LLM_URL="http://127.0.0.1:$LLM_PORT"
LLM_DIR="$JARVIS_MODELS_DIR/llm"
GGUF="${JARVIS_GGUF:-$(find "$LLM_DIR" -maxdepth 1 -name '*.gguf' ! -name 'mmproj*' 2>/dev/null | sort | head -n1)}"
MMPROJ="${JARVIS_MMPROJ:-$(find "$LLM_DIR" -maxdepth 1 -name 'mmproj*.gguf' 2>/dev/null | sort | head -n1)}"
export JARVIS_LLM_MODEL="${JARVIS_LLM_MODEL:-$(basename "${GGUF:-model}" .gguf)}"
# Qwen3-family vision models point on a 0-1000 grid; Qwen2.5-VL in image pixels.
case "${JARVIS_LLM_MODEL,,}" in
  *qwen3*) export JARVIS_VLM_COORDS="${JARVIS_VLM_COORDS:-norm1000}" ;;
  *) export JARVIS_VLM_COORDS="${JARVIS_VLM_COORDS:-pixel}" ;;
esac
if ! curl -s --max-time 1 "$JARVIS_LLM_URL/health" | grep -q ok; then
  [ -f "$GGUF" ] || die "No model file. Put a GGUF in $LLM_DIR or set JARVIS_GGUF."
  [ -f "$MMPROJ" ] || die "No vision projector. Put mmproj-*.gguf in $LLM_DIR or set JARVIS_MMPROJ."
  SERVER="${JARVIS_LLAMA_SERVER:-$(command -v llama-server || true)}"
  [ -x "$SERVER" ] || die "llama-server not found. Install llama.cpp or set JARVIS_LLAMA_SERVER."
  say "Loading $JARVIS_LLM_MODEL onto the GPU (about 20 s)…"
  # --reasoning-budget 0: no long "thinking"; a spoken reply can't wait for it.
  nohup "$SERVER" --model "$GGUF" --mmproj "$MMPROJ" --host 127.0.0.1 --port "$LLM_PORT" \
    -ngl 99 -c 8192 -np 1 --flash-attn auto --no-webui --jinja --reasoning-budget 0 \
    >"$LOG_DIR/vlm-server.log" 2>&1 &
  for _ in $(seq 1 120); do curl -s --max-time 1 "$JARVIS_LLM_URL/health" | grep -q ok && break; sleep 1; done
  curl -s --max-time 1 "$JARVIS_LLM_URL/health" | grep -q ok || die "The model server didn't start. See $LOG_DIR/vlm-server.log"
fi

# 2. A stable launch token shared by the backend and the browser extension. Enter it once in
#    the extension's options; it never leaves this machine.
TOKEN_FILE="$DATA_DIR/token"
if [ ! -s "$TOKEN_FILE" ]; then
  (umask 077; head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' | sed 's/^/vbt-/' > "$TOKEN_FILE")
  say "New extension token in $TOKEN_FILE: paste it into the Jarvis extension's options."
fi
export JARVIS_TOKEN="$(cat "$TOKEN_FILE")"

# 3. Backend settings for a long live session
export JARVIS_LIVE=1
export TTS_ENABLED=true
export SESSION_TTL_SECONDS=604800
export MAX_EVENTS_PER_SESSION=1000000
export VOICEBOT_RATE_LIMIT_REQUESTS=100000
export LOG_LEVEL=INFO
export HF_HOME="$JARVIS_MODELS_DIR/hf"
export HF_HUB_OFFLINE=1
export JARVIS_BACKEND_LOG="$LOG_DIR/backend.log"

# 4. UI
cd "$HERE/frontend"
[ -d node_modules ] || { say "Installing UI packages…"; npm ci --no-audit --no-fund >/dev/null; }
[ -f dist/index.html ] || { say "Building the companion UI…"; npx vite build >/dev/null; }

if [ "${1:-}" = "--browser" ]; then
  export VOICEBOT_LAUNCH_TOKEN=""
  say "Backend on http://127.0.0.1:8000, UI on http://127.0.0.1:5173"
  (cd "$HERE/backend" && uv run python -m app 2>&1 | tee "$JARVIS_BACKEND_LOG") &
  npx vite --host 127.0.0.1 --port 5173
  exit
fi

say "Starting Jarvis. Say \"Hey Jarvis\" or click the knot. Ctrl+C here to quit."
NODE_ENV=production npx electron . 2>&1 | tee "$LOG_DIR/jarvis.log"
