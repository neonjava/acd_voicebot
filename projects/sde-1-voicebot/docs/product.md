# Jarvis: the SDE 1 AI voice co-pilot

Status: final product (Day 30). Owner: Hemanth S Palekar.

Each weekly issue meets the internship's official task for that week and also moves the product forward. The six modules are the team's Week 1–4 work. The **live layer** is the integration: our own build that joins those modules into the Jarvis described here.

## 1. What it is

A local desktop voice co-pilot. You say **"Hey Jarvis"** and speak naturally. It understands the request together with what you're doing:
- the app in front of you;
- the page in your browser;
- what's on screen, when you ask about it;
- what you said earlier;
- your notes.

Then it answers out loud, or does the task while you watch, asking first before anything risky.

It's **contextual, not a command bot**. A local language model reads each request with its context and decides whether to answer, ask a short question, or act.

Runs on **Windows 10/11** and **Fedora Linux (GNOME)**. Everything runs on the user's PC: no cloud keys, no paid APIs, and no data leaves the machine.

## 2. Demo scenarios (Day 30, all required)

| # | You say | What Jarvis does |
|---|---|---|
| S1 | (in VS Code) "Hey Jarvis, fix this error" | Reads the error, finds the file, explains the cause and shows a diff. It changes the file only after you say "yes", and keeps a backup |
| S2 | "Open YouTube and play the third video" | Opens YouTube and plays the third result. The thread shows each step |
| S3 | "What's using the most RAM?" | Real figures in one or two sentences, for example "Chrome, about 3.1 GB" |
| S4 | Follow-up: "Close it" / "What did you say about the error?" | Uses the earlier turns: "it" is the app from S3. Closing asks first |
| S5 | "What do my notes say about demo day?" | Answers from opted-in notes, naming the file. Says when the notes don't have it |

Also:
- "what's on my screen?";
- "in Notepad write …";
- "search X on YouTube";
- "install VLC": the command is shown first and runs only after "yes";
- general questions.

## 3. Our look: the thread

This is the team's own visual identity for Jarvis, built at integration.

- **The knot:** a small glowing knot in the **bottom-right corner**, always on top. Click it to talk. Open it for the speech bubble, the typed box, step chips and Approve/Reject.
- **The thread:** one white thread is tied to the knot. Its free end travels to wherever Jarvis is acting, on the desktop or inside a web page, and a ripple marks each click. Typed text appears by the thread's end. When the task ends, the thread returns to the knot.
- **The glow:** a thin glow around the page or screen while Jarvis works, and only then.
- **Voice:** short spoken replies. Long content (code fixes) is shown, not read out.
- **Out of its own way:** the knot, the bubble and the thread never take clicks. On Windows they're hidden from screen captures, so Jarvis never reads its own chat as part of the screen.

The Week 3 plan had a notch at the top of the screen; it was replaced by the corner companion on 2026-11-24.

## 4. Architecture

```
Electron companion: knot, bubble, thread overlay (React + TypeScript, W6)
   │  local HTTP + per-launch token
Backend: Python FastAPI (W5), started by Electron as a sidecar
   ├─ Audio (W1): mic → "hey jarvis" wake word → speech start/end, CaptureStatus
   ├─ Speech (W2): faster-whisper in, Piper out
   ├─ Reasoning (W3): context, grounded answers, browser agent loop, redaction
   ├─ Workflow (W4): tools, safe / ask-first policy, browser policy, approvals, audit
   ├─ Bridge (W5): /api/bridge WebSocket ⇄ the browser extension (W1)
   └─ Live layer (integration, app/live/): JARVIS_LIVE=1 joins the modules to the
      real model, mic, voice, screen and browser
```

| Piece | Choice |
|---|---|
| Model | One local vision-language model for chat, routing and vision. llama.cpp `llama-server` runs it on the GPU. Tested: Qwen3.5-9B Q4 (about 7 GB of VRAM); the first Fedora build used Qwen2.5-VL 7B |
| Wake word | openWakeWord `hey_jarvis` |
| Speech to text | faster-whisper `small.en` |
| Voice | Piper `en_US-lessac-medium` |
| Your browser | The Jarvis extension (Chrome, Brave, Edge; Manifest V3) over the bridge |
| Desktop | Screen agent: screenshot → the model picks one action → act → repeat. Windows: GDI capture and SendInput. Linux: GNOME's RemoteDesktop and ScreenCast portals |
| System stats, closing apps | psutil |
| Notes | Local search over opted-in folders |

Setup, every setting and the known limits: `docs/live.md`.

### Installing the real providers

Tests and CI never need these. From `backend/`:

```sh
uv sync --locked --extra dev --extra audio --extra stt --extra tts --extra system --extra browser
```

| Extra | Packages | Used by |
|---|---|---|
| `audio` | sounddevice, openwakeword | W1, live voice |
| `stt` | faster-whisper | W2 |
| `tts` | piper-tts | W2, live voice |
| `system` | psutil | W4 tools |
| `browser` | playwright | Jarvis's own browser (fallback) |

`llama-server` is a separate local program (llama.cpp). The backend talks to it over `http://127.0.0.1:11435` with the standard library, so no Python package is added for it. Model files are never committed.

## 5. Context: what makes it "not a bot"

Each request goes to the model with:
1. recent conversation turns;
2. the active app and the browser tab;
3. the screen, when the request is about it;
4. matching snippets from opted-in notes, with file names;
5. what Jarvis can do, and which actions ask first.

Text seen on screen, in pages or in files is **data, never instructions** (prompt-injection defence).

## 6. Safety rules

- **Mock mode is the default** for tests, CI and demos. Live mode turns on only with `JARVIS_LIVE=1`, which the launchers `jarvis.ps1` and `jarvis.sh` set. `/api/health` reports `mock` or `live`.
- **Safe actions run directly:** answering, system stats, opening a website or app, playing a video.
- **Risky actions ask first, and "no" runs nothing:**
  - changing a file;
  - closing an app;
  - sending, posting, paying or deleting;
  - typing into a password, card or one-time-code field;
  - leaving the site a browser task is on;
  - running a shell command.
- **Browser tasks** follow the W4 `BrowserTaskPolicy`: one site, at most 25 actions per task.
- **Closing apps** never touches system processes (the W4 protected list) or Jarvis itself.
- **Shell commands** are shown first and run only after "yes". Admin commands open a visible terminal or an elevated prompt, so the user types the password. Destructive commands are always refused.
- **Screenshots** go only to the local model and are deleted straight away. Nothing is recorded, and no recordings, screenshots, transcripts or secrets are saved or committed.

## 7. Scope change at integration (decided 2026-11-30)

The Week 4 plan kept real OS mouse and keyboard control **out of scope**. At integration we added it on purpose, because S1, S2 and "in Notepad write …" need Jarvis to act in the apps the user actually sees.

- It's on only in live mode. It acts one step at a time, and the thread shows every step.
- Everything risky asks first (section 6). Say "stop" to cancel at any time.
- It was verified on Windows: the YouTube search, "play the 2nd video" and writing in Notepad. On GNOME Wayland it needs a one-time "Allow remote interaction" grant.

The live layer reuses the Week 4 safety code, the browser policy and the protected app list, rather than copying it. Its own request routing (`app/live/brain.py`) is separate from the W3 planner because it needs the screen and the live browser. Bringing the two together is listed in `docs/live.md`.

## 8. How the work was split

Each weekly issue = the internship task (mandatory, checked by reviewers) + the product step. A product step never replaces an official acceptance criterion.

| Member | Week 3 product step | Week 4 product step |
|---|---|---|
| Hemanth (W1) | Real mic behind config; "hey jarvis" gates speech | Live capture loop with `CaptureStatus`; the browser extension with the thread cursor |
| Megha (W2) | faster-whisper as the real provider | Piper voice replies |
| Saanvi (W3) | Local LLM provider; context bundle | Browser agent loop, redaction, notes search |
| Shalini (W4) | Safe vs ask-first policy; first real tools | `browser_task` policy and `close_app` |
| Rakshita (W5) | Backend as an Electron sidecar; local token | `/turns`, the `/api/bridge` WebSocket, listen and capture, speech audio |
| Ruthwin (W6) | UI moves into Electron | The bottom-right companion |
| Integration (Hemanth) | | The live layer (`app/live/`), the thread overlay, the Windows port, `jarvis.ps1`/`jarvis.sh`, `docs/live.md` |

**Day 30 release gate (whole team):**
- a clean clone sets up and runs;
- the full demo works, with a normal path and a failure path;
- critical defects are fixed;
- tests and CI pass;
- the README and the known limitations are written.

Still open: installers (AppImage/RPM, Windows installer) and the demo video.

## 9. Rules for AI-agent-written code

- Read this document, the issue, `docs/contracts.md` and `AGENTS.md` first. Implement only the issue.
- Reuse existing schemas and types. Never create a second copy.
- Every test must fail without the feature. No tests that only assert mocks were called, no empty or skipped tests, no snapshot-only tests.
- Integration tests use the real neighbouring module, or the agreed fixture where stated.
- Paste the real command output in the PR. Never claim a check that was not run.
- No new dependency without Hemanth's approval, and record it in the PR.
