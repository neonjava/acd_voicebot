"""Local model client: llama.cpp's llama-server (OpenAI-style API), loopback only.

One model (qwen2.5vl:7b) does chat, routing and vision. It runs in llama-server
started by jarvis.sh with the vision encoder on the GPU (Ollama keeps it on the
CPU, which made screen questions take ~40 s).
"""

from __future__ import annotations

import json
import os
import urllib.request

LLM_URL = os.getenv("JARVIS_LLM_URL", "http://127.0.0.1:11435")
MODEL = os.getenv("JARVIS_LLM_MODEL", "qwen2.5vl:7b")

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class LLMError(RuntimeError):
    pass


def _to_openai(msg: dict) -> dict:
    images = msg.get("images") or []
    if not images:
        return {"role": msg["role"], "content": msg.get("content", "")}
    parts: list[dict] = [{"type": "text", "text": msg.get("content", "")}]
    for b64 in images:
        parts.append(
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
        )
    return {"role": msg["role"], "content": parts}


def chat(
    messages: list[dict],
    *,
    json_mode: bool = False,
    temperature: float = 0.3,
    max_tokens: int = 400,
    timeout: float = 120.0,
    model: str | None = None,  # kept for callers; the server has one model loaded
    keep_alive: str = "30m",  # unused with llama-server (the model stays loaded)
) -> str:
    body: dict = {
        "model": model
        or MODEL,  # llama-server ignores it; Ollama's /v1 endpoint needs it
        "messages": [_to_openai(m) for m in messages],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    req = urllib.request.Request(
        f"{LLM_URL}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with _opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        text = data["choices"][0]["message"]["content"] or ""
    except Exception as exc:  # connection refused, timeout, bad JSON
        raise LLMError(f"model server not reachable: {exc}") from exc
    if not text.strip():
        raise LLMError("empty model reply")
    return text.strip()


def warm_up() -> None:
    try:
        chat([{"role": "user", "content": "hi"}], max_tokens=1, timeout=180)
    except LLMError:
        pass
