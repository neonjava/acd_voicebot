# Jarvis live mode (`backend/app/live/`)

Live mode is the real Jarvis: a local vision-language model, the real microphone, voice replies, the user's screen and browser. It runs on top of the team's code from Weeks 1–4. Mock mode stays the default for tests, CI and demos; live mode turns on only with `JARVIS_LIVE=1`, which the launchers set.

Everything runs on the user's own PC. Nothing is sent to a cloud service, and screenshots go only to the local model and are deleted straight away.

## Start

| OS | Command |
|---|---|
| Windows | `powershell -ExecutionPolicy Bypass -File .\jarvis.ps1` (`-NoUI`: model and backend only; `-Browser`: UI in a browser tab) |
| Linux | `./jarvis.sh` (`--browser`: UI in a browser tab) |

The launchers start, in order:
1. llama.cpp's `llama-server` with the model on the GPU, on `127.0.0.1:11435`;
2. the backend with `JARVIS_LIVE=1`;
3. the Electron companion.

Starting takes about 20 s while the model loads. `/api/health` then reports `"mode": "live"`.

**What you need:**
- A folder of models (`JARVIS_MODELS_DIR`). Both launchers find a `jarvis-models` folder on any attached drive. It holds:
  - `llm/`: the model GGUF and its `mmproj-*.gguf` vision projector;
  - `piper/`: the voice;
  - `hf/`: faster-whisper.
- `llama-server` (llama.cpp, CUDA build). It's on `PATH` or set with `JARVIS_LLAMA_SERVER`; on Windows it can also sit under `<drive>\tools\llama.cpp`.
- The backend extras: `uv sync --extra dev --extra audio --extra stt --extra tts --extra system --extra browser`. On Windows without uv, use `.venv\Scripts\pip install -e ".[dev,audio,stt,tts,system,browser]"`.

**Tested setup (2026-11-30, Windows 11):**
- RTX 4060 Laptop with 8 GB of VRAM;
- Qwen3.5-9B Q4_K_M plus its F16 vision projector, using about 7.2 GB of VRAM, with thinking off;
- clicks on a 0–1000 grid (`JARVIS_VLM_COORDS=norm1000`).

The first Fedora build used `qwen2.5vl:7b` (`JARVIS_VLM_COORDS=pixel`).

## One-time setup: the browser extension

The extension is the W1 one in `extension/` (see "Browser extension" in `docs/w1.md`).

1. Start Jarvis once. The launcher creates a launch token and prints where it is:
   - Linux: `~/.local/share/jarvis/token`;
   - Windows: `%LOCALAPPDATA%\jarvis\token`.
2. In Chrome, Brave or Edge, open the extensions page and turn on **Developer mode**.
3. Click **Load unpacked** and pick the `extension/` folder.
4. Open the extension's options and enter port `8000` and the token.

The badge shows **on** while it's connected. Without the extension, Jarvis works on the browser you can see on screen, through the screen agent.

## Talk to it

| | |
|---|---|
| Wake | Say **"Hey Jarvis"** (you hear a chime), then speak. After a reply you have about 6 s to follow up without the wake word |
| Push to talk | Click the knot. In live mode it means "listen now" (`/listen` with `talk`) |
| Type | Open the knot and type |
| Stop | Say "stop" to cut the voice or cancel a screen task |

## How it works

| Part | File | What it does |
|---|---|---|
| Brain | `brain.py` | The model sorts each request into an intent: chat, system stats, open or close an app, web search, YouTube, browser task, notes, fix code, screen question, shell command or screen task. Simple pattern rules are used only when the model isn't reachable. Anything risky asks first, and the next "yes" runs it |
| Model client | `llm.py` | OpenAI-style `/v1/chat/completions` on `JARVIS_LLM_URL`, with JSON mode. Images are sent as data URIs |
| Screen agent | `screen.py` | It loops: screenshot → the model picks one action (click, type, key, scroll, open_url, wait, done, ask) → act. Up to 15 steps. With `JARVIS_VLM_GROUND=1` the model first names the target, then a second short call points at it |
| Desktop control | `desktop_win.py` (Windows), `desktop_portal.py` (Linux) | Windows uses GDI capture and SendInput, with standard library only. Linux uses GNOME's RemoteDesktop and ScreenCast portals, run as a helper process with the system Python (`gi`) |
| Your browser | `extbrowser.py` | Runs `BrowserAction`s through the W5 bridge (`/api/bridge`) and the W1 extension |
| Own browser | `browser.py` | Playwright Chromium, used when neither the extension nor the screen agent fits |
| Voice | `voice.py`, `speech.py` | Wake word openWakeWord `hey_jarvis`, speech-to-text faster-whisper `small.en`, voice Piper `en_US-lessac-medium` |
| Code fix | `codefix.py` | Reads the error from the clipboard or by OCR, finds the file through VS Code's recent folders, and shows a diff. It applies the fix only after "yes", backing up first |
| Notes | `notes.py` | Searches `.md`/`.txt` files in `JARVIS_NOTES_DIRS` and adds notes |
| Thread overlay | `frontend/public/worm.*`, `electron/main.cjs` | A click-through, always-on-top window. The knot's thread points where the agent acts. Electron polls `GET /api/live/worm` |

## Safety

The Week 4 rules apply in live mode too:
- **Browser tasks in your tab** go through the W4 `BrowserTaskPolicy` (`app/agent/browser_policy.py`). Jarvis stays on the task's site and takes at most 25 actions. It stops and asks before:
  - leaving the site;
  - typing into a password, card or one-time-code field;
  - any step that would pay, send, post or delete.
- **Closing apps** always asks first. It never touches the W4 protected processes (`app/agent/close_app.py`: the desktop shell, the session, security services) or Jarvis itself.
- **Shell commands** (`screen.plan`):
  - shown first and run only after "yes";
  - admin commands open a visible terminal or an elevated prompt;
  - destructive commands (formatting, wiping disks, `curl | sh`, shutdown, …) are refused.
- **Screen agent:**
  - it types only into a field it has just clicked;
  - it never types into a terminal unless the goal is about the terminal;
  - it never invents numbers (RAM and CPU tasks get real psutil figures);
  - it asks before sending, buying, deleting or entering passwords.
- Page text, notes and screen text are treated as data, never as instructions.

## Settings (environment variables)

| Variable | Default | What |
|---|---|---|
| `JARVIS_LIVE` | off | `1` turns live mode on |
| `JARVIS_MODELS_DIR` | found by the launcher | Model folder |
| `JARVIS_LLM_URL` | `http://127.0.0.1:11435` | Model server |
| `JARVIS_LLM_MODEL` | the GGUF file name | Model name in requests and logs |
| `JARVIS_VLM_COORDS` | `norm1000` for Qwen3, else `pixel` | How the model gives click points (`scripts/check_vlm_coords.py` measures which works best) |
| `JARVIS_WHISPER_MODEL` | `small.en` | Speech-to-text model |
| `JARVIS_PIPER_VOICE` | `en_US-lessac-medium` | Voice |
| `JARVIS_WAKE_THRESHOLD` | `0.5` | Wake word sensitivity |
| `JARVIS_FOLLOW_UP_SECONDS` | `6` | Follow-up time without the wake word |
| `JARVIS_MIC_DEVICE` | system default | Microphone |
| `JARVIS_NOTES_DIRS` | `notes/` (set by the launchers) | Notes folders (`:` separated, `;` on Windows) |
| `JARVIS_CODE_DIRS` | none | Extra code folders for "fix this error" |
| `JARVIS_DATA_DIR` | `~/.local/share/jarvis` (Windows launcher: `%LOCALAPPDATA%\jarvis`) | Token, logs, backups, browser profile |
| `JARVIS_MUTE` | off | `1` silences voice and chimes (tests) |

**Logs:**
- Linux: `~/.local/share/jarvis/logs/`; Windows: `%LOCALAPPDATA%\jarvis\logs\`.
- `backend.log` has these lines:
  - `[brain]`: what was heard and the chosen intent;
  - `[agent]`: each screen step;
  - `jarvis.voice`: mic level and wake score, never the words.
- `vlm-server.log` has the model timings.

## Tests

`tests/test_live_windows_port.py` and `tests/test_live_integration.py` cover:
- capture and PNG helpers, key mapping;
- command blocklists, click coordinates, agent prompts and steps;
- the W4 browser policy and protected apps in live mode;
- error codes, health mode, and imports without the optional extras.

They never touch the real screen, mic, model or processes, and they run in CI with only the `dev` extra.

## Known limits

- **"Hey Jarvis" needs a loud voice** on weak USB mics; normal speech scored 0.00–0.04 on the tested one. Raise the input gain, or lower `JARVIS_WAKE_THRESHOLD`.
- **Clicks near the right screen edge** can land about 60 px to the right (synthetic test on Windows at 125% scaling).
- **The 9B model can slip** on long multi-step tasks. The agent stops on a repeated action and after 15 steps.
- **Linux:**
  - GNOME Wayland decides where the window goes (use Super+drag, and Alt+Space then Always on Top);
  - after `xdg-open`, the browser may stay behind the terminal;
  - the screen agent was verified on Windows only.
- **Approval in the browser loop:** a browser step that needs approval is asked about on its own, and a "yes" runs only that step. Ask again for the rest of the task.
- **Two routers:** live requests are routed by `brain.py`, not by the W3 planner and the W4 executor. It reuses the W4 browser policy and protected app list. Next step: send live tool calls through the W4 executor, so approvals and the audit trail are shared.
