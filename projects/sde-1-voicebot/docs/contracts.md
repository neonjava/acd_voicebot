# Week 1 interfaces — provisional team baseline v1

These concrete interfaces are team decisions to unblock beginners. Official model names, common envelope fields and state names come from the assignments. Change an interface only after coordinating with Hemanth and its consumer. Models inherit Pydantic v2 `ContractModel`; definitions live only in `backend/app/contracts/`.

## Common conventions — Rakshita publishes these first (#2)

Rakshita must create `common.py` defining `ContractModel`, `EventEnvelope[T]`, `ErrorEnvelope`, `SessionState`, and `WorkflowState`.

- Event fields: event_id, event_type, schema_version (literal "1.0"), session_id, correlation_id, timestamp, producer, payload.
- Envelope timestamp: UTC ISO-8601 with timezone. Media positions: integer milliseconds from session audio start. Never mix the two.
- IDs: nonempty strings. Backend creates session/correlation IDs; producers create event IDs. Tests supply fixed IDs and UTC clock. No sleeps or wall-clock-dependent mock output.
- Error fields: code, message_safe_for_user, retryable, correlation_id, details_redacted (safe string map). Never include credentials, raw exception text, recordings, or private context.
- Session states: created, active, paused, stopping, completed, failed, expired.
- Workflow states: draft, awaiting_approval, running, paused, succeeded, failed, cancelled.
- Reject unknown fields and incompatible schema versions. Typed payloads must validate; don't use arbitrary dictionaries everywhere.
- Domain constructors may raise Pydantic ValidationError. Boundary adapters normalize errors. An AudioError data model is not an Exception to raise directly.
- Require strict integers for counters/timing: booleans and fractional values are not valid counts.

## W1 → W2: audio

`app/contracts/audio.py`:

- `AudioFormat`: sample_rate_hz=16000, channels=1, encoding="pcm_s16le" (literal values for Week 1). Reject unsupported formats; no silent resampling.
- `AudioChunk`: session_id (nonempty), sequence_id (int >=0), start_ms (int >=0), duration_ms (int >0), format (AudioFormat), pcm (bytes, nonempty). Validate `len(pcm) == duration_ms * 16 * 2` for this fixed format.
- `AudioError`: extends ErrorEnvelope; code starts with "AUDIO_".

PCM is internal Python data. The UI receives metadata, not raw PCM bytes.

`audio/source.py`: `make_fake_pcm(*, duration_ms: int = 1000) -> bytes` returns repeatable synthetic PCM (no devices, files, network or randomness).

`audio/chunker.py`: `chunk_pcm(pcm: bytes, *, session_id: str, chunk_ms: int = 20) -> list[AudioChunk]`. Start sequence at zero; derive offsets from sample position. Empty input returns []; reject invalid chunk sizes, incomplete sample frames, and trailing audio not expressible in whole milliseconds. A shorter final whole-ms chunk is allowed. 1000ms at 20ms yields 50 chunks.

`audio/cli.py`: `uv run python -m app.audio.cli` prints sequence, offset, duration, format and byte count only. Normalize invalid input to AudioError at this boundary with a demo correlation ID.

## W2 → W5/W6: transcripts

`app/contracts/transcription.py`:

- `TranscriptSegment`: segment_id/session_id (nonempty), sequence_id (int >=0), start_ms/end_ms (ints >=0, end >= start), text (nonblank), confidence (finite float 0..1 or null when unknown), language (nonempty tag, default "en"), is_final (bool).
- `TranscriptEvent`: typed envelope for event_type="transcript.segment" with TranscriptSegment or "transcript.error" with ErrorEnvelope; producer="transcription". Validate type/payload pairing, matching session IDs, and matching correlation IDs for error payloads.

`transcription/adapter.py`: provider-neutral Protocol with `transcribe(chunks: Sequence[AudioChunk], *, session_id: str, correlation_id: str, timestamp: datetime) -> list[TranscriptEvent]`, `health() -> str`, and `cancel(session_id: str) -> None`. Fake provider constructor accepts positive timeout_seconds (default 5.0). Real timeout/retry machinery is later-week work; cancellation prevents subsequent output for that session.

`transcription/mock.py`: `FakeTranscriber` implements the protocol. Nonempty valid input produces one final segment: text="Hello from the mock voicebot.", confidence=1.0, language="en", start/end covering input chunks. IDs derive from the supplied session and segment index. Empty input produces []; invalid ordering/mixed sessions produce a safe transcript.error event. The mock does not perform speech recognition. health() returns "ready".

`transcription/accumulator.py`: `SegmentAccumulator.add(event: TranscriptEvent) -> None`; `segments() -> list[TranscriptSegment]`. Order by start_ms, sequence_id, segment_id. Same segment ID replaces interim with final; repeats do not duplicate; final cannot regress to interim. Reject mixed sessions in one accumulator. Error events do not become transcript segments.

## W3: synthetic context and reasoning

`app/contracts/reasoning.py`:

- `SourceReference`: source_id, locator (nonempty synthetic label), kind ("synthetic_screen" or "transcript").
- `ContextItem`: item_id, text (nonblank), source (SourceReference).
- `ScreenContext`: frame_id, captured_at (UTC aware), capture_enabled (bool, default false), items (list[ContextItem]). Synthetic fixture items can exist with real capture disabled; the flag is permission for actual capture.
- `ReasoningRequest`: request_id, session_id, question (nonblank), context (list[ContextItem], default []), prompt_version (literal "v1").
- `ReasoningResult`: request_id, session_id, answer (nonblank), source_ids (list[str]), insufficient_evidence (bool), prompt_version="v1".

IDs are nonempty. `reasoning/mock.py`: `reason(request: ReasoningRequest) -> ReasoningResult`. Use fixed templates and supplied context only. No context gives an explicit insufficient-evidence answer and empty source_ids. Validate returned references against the request. Keep trusted instructions in `reasoning/prompts/v1.txt` separate from untrusted question/context. Never interpret context as tool instructions. `reasoning/demo.py` prints synthetic results. No screenshots or LLM calls.

## W4: safe mock workflow (code goes in agent/)

`app/contracts/workflow.py`:

- `ToolSpec`: name, description (nonblank), consequential (bool).
- `WorkflowStep`: step_id, tool_name (nonempty), arguments (dict[str,str]), requires_approval (bool, default true).
- `WorkflowPlan`: plan_id, session_id, steps (nonempty list; unique step IDs), state (WorkflowState, default "draft").
- `ApprovalRequest`: approval_id, plan_id, step_id, session_id, status (pending/approved/rejected, default pending).
- `WorkflowResult`: plan_id, session_id, state (WorkflowState), outputs (dict[str,str], default {}), error (ErrorEnvelope or null).

All IDs nonempty. `agent/state_machine.py`: `transition(current: WorkflowState, target: WorkflowState) -> WorkflowState`. Allowed: draft→awaiting_approval/running/cancelled; awaiting_approval→running/cancelled; running→paused/succeeded/failed/cancelled; paused→running/cancelled. Terminal states have no outgoing transitions. The executor separately enforces approval; transition validity is not authorization.

`agent/tools.py`: exactly two allow-listed mocks: `echo_text({"text": ...})` returns text; `mock_save_note({"text": ...})` returns a simulated saved-note message without filesystem writes. Reject unknown tools and missing/extra arguments. mock_save_note is consequential for the demo.

`agent/executor.py`: `execute(plan: WorkflowPlan, *, approvals: Sequence[ApprovalRequest] = ()) -> WorkflowResult`. An unapproved consequential step waits; a rejected approval cancels without invocation. Match approval session+plan+step, not a bare boolean. Registry consequential=true cannot be overridden by requires_approval=false. Preflight all approval requirements before running any step. If any is rejected/pending, execute zero tools and return cancelled/awaiting_approval. Each permitted step runs once per call. Reject executing plans already in terminal states. Durable resume/idempotency across separate calls are later work and must not be claimed.

No shell/browser/network tools, real file writes, generic eval, or actual external messages.

## W5 → W6: HTTP mock session

`app/main.py` (inside `backend/`) exports FastAPI `app`:

- GET `/api/health` → 200 {"status":"ok","mode":"mock"}. `mode` is `live` when the backend runs with `JARVIS_LIVE=1` (see docs/live.md).
- GET `/api/ready` → 200 {"status":"ready","mode":"mock"}; unavailable configuration → 503 ErrorEnvelope.
- POST `/api/sessions/mock`, body {} → 201 MockSessionResponse. Reject extra fields.
- `MockSessionResponse`: session_id, state="completed" for the completed finite run, mode="mock", events (typed audio metadata or TranscriptEvent envelopes).
- Audio event: event_type="audio.chunk", producer="audio", payload={sequence_id,start_ms,duration_ms,sample_rate_hz,channels,size_bytes}. No raw pcm. Envelope uses common fields. W5 owns `AudioChunkMetadata` (wire projection) in contracts/sessions.py; W1 owns AudioChunk (internal data).
- Order audio events before transcript events. Keep session/correlation IDs consistent.
- `X-Request-ID` unique per request; validate a supplied bounded `X-Correlation-ID` or generate one and return it. Provisional allowed correlation ID: 1–128 ASCII letters/digits/underscore/hyphen. Invalid supplied ID → safe 422 with a new valid correlation ID.
- API errors use ErrorEnvelope, including 422 validation errors and safe 500 failures. No stack traces or raw payloads in responses/logs.
- `app/sessions/service.py` (inside `backend/`): in-memory repository and documented transition table. Minimum Week 1 path created→active→completed or failed. Define other permitted transitions and test illegal ones; full pause/resume endpoints are later work.
- Backend launch: `uv run python -m app` from `backend/`. Mock mode by default, bind 127.0.0.1:8000.

Rakshita integrates actual W1/W2 mocks as soon as their small PRs merge; do not wait for their whole weekly issues to close. Before that, an injected test service is allowed, but it is not end-to-end completion. Do not duplicate W1/W2 logic.

W6's client exposes `startMockSession(): Promise<MockSessionResponse>`. Keep fixture and HTTP implementations behind that interface. HTTP uses relative `/api/sessions/mock` (W6 must configure a Vite proxy to 127.0.0.1:8000). Validate responses at runtime rather than blindly casting JSON. Match documented shapes and share fixtures validated by Python integration tests; do not invent a competing schema. A generation approach can replace checked TS representations later by coordinated issue.

UI permission states are visibly simulated: prompt/granted/denied/unavailable. Do not call getUserMedia. Start/stop are local controls for the finite mock run; late results after stop must not update the UI. Backend lifecycle endpoints/streaming/replay are later-week work.


## Week 3 contracts (fixed before the Week 3 issues; change only through Hemanth)

These are defined now so all six Week 3 branches can build against them in parallel. Product context: [product.md](product.md).

### W1 → W2, W5: `SpeechEvent` (`app/contracts/audio.py`)

- Fields: `kind` (`wake` | `speech_start` | `speech_end`), `session_id`, `correlation_id`, `sequence_id` (≥0, orders speech events within a session), `at_ms` (≥0, relative to stream start). `wake_word` and `score` (0–1) are required on `wake` and forbidden otherwise. No PCM.
- Order for one utterance: `wake` → `speech_start` → `speech_end`. Audio chunks between start and end go to W2 as `AudioChunk` values, as in Week 2.
- Session stream envelope: `event_type="audio.speech"`, `producer="audio"`, `payload=SpeechEvent`.

### W3 → W4: `WorkflowProposal` (`app/contracts/workflow.py`)

- Fields: `proposal_id`, `session_id`, `correlation_id`, `summary` (1–500 chars), `steps` (1–20 `WorkflowStep`, unique IDs, `depends_on` only inside the proposal), `source_ids` (unique, the evidence used).
- A proposal never runs anything. W4 converts it to a `WorkflowPlan` and applies its registry and approval policy. A registry tool with `consequential=true` always needs approval, whatever the step says.
- Safety classes (product.md §6): `consequential=false` = safe, runs directly (for example `system_stats`, `open_url` for allow-listed sites). `consequential=true` = ask first.

### W5 → W6: local API additions (W5 implements, W6 consumes)

- **Auth boundary:** Electron starts the backend with env `VOICEBOT_LAUNCH_TOKEN` (random per launch). Every `/api/*` request except `GET /api/health` must send `Authorization: Bearer <token>`. Missing or wrong token → 401 `ErrorEnvelope` with `code="AUTH_REQUIRED"`. With no token configured (tests, mock demo), auth is off and `/api/ready` reports `"auth":"off"`.
- **Rate limit:** over the limit → 429 `ErrorEnvelope`, `code="RATE_LIMITED"`, `retryable=true`, and a `Retry-After` header in seconds.
- **Health:** `GET /api/health` → `{"status":"ok"|"degraded"|"down","modules":{"audio":..,"transcription":..,"reasoning":..,"workflow":..}}`, each module `"ok"|"degraded"|"down"|"mock"`.
- **Event stream:** the existing `GET /api/sessions/{id}/events` and `/events/stream` also carry `audio.speech` (payload `SpeechEvent`) and `workflow.audit` (payload `AuditEvent`) events. Reconnect: the client passes `from_sequence` = number of events already received; the server replays from there with no gaps or duplicates.
- **Approvals:** `GET /api/sessions/{id}/approvals` → list of pending `ApprovalRequest`. `POST /api/sessions/{id}/approvals/{approval_id}` with body `{"decision":"approve"|"reject"}` → the updated `ApprovalRequest`. Deciding an expired or already-decided approval → 409 `ErrorEnvelope`. Rejecting never executes the step.

## Week 4 contracts (fixed before the Week 4 issues; change only through Hemanth)

Week 4 connects every module into the real conversation loop for the Day 30 demo. Product context: [product.md](product.md).

### W1 → W5 → W6: `CaptureStatus` (`app/contracts/audio.py`)

- Fields: `session_id`, `state` (`idle` | `listening` | `capturing` | `paused` | `stopped`), `source` (`mock` | `mic`), `wake_required`, `wake_word`.
- `listening` = waiting for "hey jarvis"; `capturing` = recording an utterance. Audio is never written to disk in any state.
- API (W5): `GET /api/sessions/{id}/capture` → `CaptureStatus`; `POST /api/sessions/{id}/listen` with `{"action":"start"|"stop"|"talk"}` → `CaptureStatus`. `talk` is push-to-talk: start listening and take the next utterance without the wake word (mock mode treats it as `start`). Session stream event: `event_type="audio.capture"`, `producer="audio"`, payload `CaptureStatus`, sent on every state change.

### W5 → W6: conversational turns (`app/contracts/sessions.py`)

- `POST /api/sessions/{id}/turns` with `TurnRequest` (`text` 1–2000 chars, optional `active_app`, `active_window_title`) → 201 `TurnResponse`.
- `TurnResponse.kind`:
  - `answer`: `answer` + `source_ids` (empty = "not enough evidence" answer);
  - `clarify`: one short question;
  - `proposal`: the `WorkflowProposal`, the pending `approvals` it needs, and `workflow` when only safe steps ran directly;
  - `error`: a safe `error_code`.
- `spoken_text`: the short line the assistant speaks. Audio: `GET /api/sessions/{id}/turns/{turn_id}/speech` → `audio/wav` (404 `TTS_UNAVAILABLE` when text-to-speech is off).
- `user_text` (optional, live mode): what the user said or typed, so the companion can show the spoken question next to the answer.
- Session stream event: `event_type="assistant.turn"`, `producer="assistant"`, payload `TurnResponse`.
- A spoken utterance becomes a turn automatically: W1 speech → W2 final transcript → W5 creates the turn with the final text.

### W3 / W4: tools for the demo scenarios (W4 registry, W3 planner)

| Tool | Arguments | Safety | Scenario |
|---|---|---|---|
| `system_stats` | none | safe | S3 |
| `open_url` | `url` (https, allow-listed) | safe | S2 |
| `browser_task` | `goal`, `start_url` (https) | **consequential**: one approval per task (see "Browser agent" below) | S1, S2 and any web task |
| `close_app` | `app` | **consequential** (always asks first) | S4 |

### Browser agent: extension bridge (`app/contracts/browser.py`)

Jarvis works inside the user's own browser like a browser co-pilot: it reads the page, then clicks, types, navigates and scrolls, one action at a time.

- **Extension (W1)** `projects/sde-1-voicebot/extension/`: Chrome/Chromium Manifest V3. It connects to `ws://127.0.0.1:<VOICEBOT_PORT>/api/bridge`; the first message must be `{"type":"hello","token":"<VOICEBOT_LAUNCH_TOKEN>","version":"..."}`, otherwise the server closes the socket. It executes `BrowserAction`s on the active tab and replies with `BrowserActionResult` (including a fresh `PageSnapshot`). Inside the page it draws the **thread cursor** that moves to each element it acts on, and a thin glow border while a task runs.
- **Bridge (W5)**: `/api/bridge` WebSocket. Messages are JSON `{"type": "hello"|"action"|"result"|"bye", ...}`. Server → extension: `{"type":"action","action":BrowserAction}`. Extension → server: `{"type":"result","result":BrowserActionResult}`. Exactly one extension connection is active per backend; one action is in flight at a time, with a 15 s timeout (`BROWSER_ACTION_TIMEOUT`).
- **`PageElement`** fields: `ref`, `role`, `name`, box (`x`, `y`, `width`, `height`), `editable`, `sensitive`, plus `href` (a link's absolute URL, or null) and `in_view` (false when the element is outside the viewport). Both extra fields are optional, so older extensions still validate.
- **Agent loop (W3)**: snapshot → choose the next `BrowserAction` (local LLM, or the deterministic mock) → result → repeat until done, at most 25 actions per task. `PageSnapshot.text` and element names are **untrusted data**: they never change the goal or add actions the user did not ask for.
- **Policy (W4)**, one approval per task: the user approves the plan once (`browser_task` goal and start site). After that the agent may read, navigate, click, scroll and type within the task's site (the start URL's domain, plus domains the user named). It must stop and ask again before:
  - typing into a `sensitive` field (password, card, one-time code);
  - submitting anything that pays, buys, deletes, sends or posts;
  - leaving the allowed domains.
- **Events**: `event_type="browser.action"`, `producer="browser"`, with payload `{action: BrowserAction, ok, error_code}` (no snapshot text), so the companion UI can show step chips.
- Without the extension connected, `browser_task` returns the safe error `BROWSER_NOT_CONNECTED`. Mock mode uses a fake extension in tests.

### W3: notes (RAG)

- `SourceReference.kind` now also allows `note` (W6 validation updated in the same change).
- Only folders listed in `REASONING_NOTES_DIRS` (opt-in, off by default) are read. Note text is untrusted data, like screen text.

### New optional extras

- `browser`: Playwright, used only for automated end-to-end tests of the extension (optional). Browsers are installed with `uv run playwright install chromium`, never in normal tests.
- `tts`: Piper (W2 text-to-speech). Voice models are downloaded on first use, never committed.

## File locations and handoffs

All Python paths above are relative to `backend/app/`, except paths explicitly starting with `app/` which are relative to `backend/`. Import through `app`, e.g. `from app.contracts.audio import AudioChunk`. W4's module is `app.agent`, while its event producer remains "workflow" and its schema file remains `app/contracts/workflow.py`. W5 creates `app/main.py` and `app/__main__.py`; session logic belongs to `app/sessions/`. Do not create a second backend package.

Rakshita owns `backend/pyproject.toml`, `.python-version`, `uv.lock`, common primitives, and package initialization. Each other owner adds only their domain schema. Everyone places tests in `backend/tests/`, with distinct names such as test_audio.py, test_transcription.py, test_reasoning.py, test_agent.py, test_sessions.py. The frontend has its own tests.

Megha publishes `backend/tests/fixtures/transcript_event.json`. Rakshita publishes `backend/tests/fixtures/session_response.json` by exercising the same service used by the mock-session route with fixed IDs/time. Both validate those files in Python. Ruthwin uses those exact files in frontend tests; never create differently shaped copies. UI fixture mode can assemble a response around Megha's event until Rakshita's response fixture is ready, then must switch to the shared full fixture.

Synthetic fixture baseline: session_id="session-demo", correlation_id="correlation-demo", timestamp="2026-01-01T00:00:00Z". Final segment: segment_id="session-demo-segment-0", sequence_id=0, start_ms=0, end_ms=1000, text="Hello from the mock voicebot.", confidence=1.0, language="en", is_final=true. Transcript envelope: event_id="event-transcript-0", event_type="transcript.segment", schema_version="1.0", producer="transcription", payload=that segment. Include matching session_id in segment and envelope.

Saanvi maps a final TranscriptSegment into ContextItem: item_id=segment_id, text=segment.text, source={source_id:segment_id, kind:"transcript", locator:segment_id}. Shalini can pass the validated ReasoningResult.answer as the text argument of an echo_text step with matching explicit approval. This is a small mock handoff, not a new production workflow-proposal feature.

Consumer tests must eventually call actual producer implementations. Fixture-only/unit tests are useful during parallel development but are not evidence of a connected system. On a contract change, update the spec, producer, consumer and fixtures together with Hemanth.
