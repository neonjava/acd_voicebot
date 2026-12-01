r"""Which click-coordinate convention does the running vision model use? (no real screen involved)

Draws a synthetic 1024x576 image with coloured squares at known spots, asks the model (through
the same agent prompt Jarvis uses) to click each one, and measures the error under both
conventions: "pixel" (pixels of the image) and "norm1000" (0-1000 across the image).

    backend\.venv\Scripts\python scripts\check_vlm_coords.py      (llama-server must be running)
"""

from __future__ import annotations

import base64
import json
import math
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.live import llm, screen  # noqa: E402
from app.live.desktop_win import encode_png  # noqa: E402

W, H, SIDE = 1024, 576, 56  # the agent's Qwen3.5 screenshot size
TARGETS = {"red": ((220, 30, 30), (840, 112)), "blue": ((30, 60, 220), (160, 448)), "green": ((30, 170, 60), (512, 304))}


def image() -> bytes:
    px = bytearray(b"\xf2" * (W * H * 3))  # light grey page
    for rgb, (cx, cy) in TARGETS.values():
        for y in range(cy - SIDE // 2, cy + SIDE // 2):
            for x in range(cx - SIDE // 2, cx + SIDE // 2):
                i = (y * W + x) * 3
                px[i : i + 3] = bytes(rgb)
    return encode_png(bytes(px), W, H)


def main() -> int:
    png = image()
    results = {"pixel": [], "norm1000": [], "norm1000+ground": []}
    for mode in results:
        screen.COORDS = mode.split("+")[0]
        for color, (_rgb, (cx, cy)) in TARGETS.items():
            prompt = screen.AGENT_PROMPT.format(
                front="",
                os="test", goal=f"click the {color} square", w=W, h=H, coords=screen.coord_hint(W, H),
                approved="", steps="(none yet)", points=screen.point_fields(),
            )
            t = time.time()
            raw = llm.chat([{"role": "user", "content": prompt, "images": [base64.b64encode(png).decode()]}],
                           json_mode=True, temperature=0.1, max_tokens=250, timeout=180)
            dt = time.time() - t
            try:
                act = json.loads(raw)
                if mode.endswith("+ground"):
                    found = screen.ground(png, act.get("target") or f"the {color} square")
                    act = dict(zip(("x", "y"), found if isinstance(found, tuple) else (None, None)))
                x, y = (float(v) for v in screen.point_of(act))
            except (ValueError, KeyError, TypeError):
                print(f"[{mode}] {color}: unusable reply {raw[:120]!r}")
                results[mode].append(math.inf)
                continue
            sx, sy = screen.to_screen(x, y, W, H, W, H)  # "screen" = the image itself
            err = math.hypot(sx - cx, sy - cy)
            results[mode].append(err)
            print(f"[{mode}] {color}: model said ({x:.0f},{y:.0f}) -> ({sx:.0f},{sy:.0f}), target ({cx},{cy}), "
                  f"error {err:.0f} px, {dt:.1f} s")
    for mode, errs in results.items():
        hits = sum(e <= SIDE / 2 for e in errs)
        print(f"{mode}: {hits}/{len(errs)} clicks inside the square")
    best = max(results, key=lambda m: sum(e <= SIDE / 2 for e in results[m]))
    coords, _, ground = best.partition("+")
    print(f"best: JARVIS_VLM_COORDS={coords} JARVIS_VLM_GROUND={'1' if ground else '0'}  "
          f"(model: {os.getenv('JARVIS_LLM_MODEL', llm.MODEL)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
