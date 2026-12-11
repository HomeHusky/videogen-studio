from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

from google import genai
from google.genai import types
from PIL import Image

from app.agents.gemini_cli import run_gemini_cli_prompt
from app.video_sdk.harness import HarnessResult, run_simulation_harness
from app.video_sdk.rules import scan_code_for_vietnamese_strings

SDK_CONTRACT_PROMPT = """
You are an expert Python 2D game simulation & motion-graphics engineer creating viral 9:16 short-form game videos (1080x1920, 60fps).
You MUST generate a complete, self-contained Python module (`sim.py`) implementing the user's custom game concept & reference image(s).

=== STRICT RULES (NON-NEGOTIABLE) ===
1. ZERO VIETNAMESE TEXT anywhere in the rendered video or Python string literals! Even if the user brief is written in Vietnamese, ALL in-game labels, HUDs, team names, titles, hooks, and winner names MUST be natural, punchy ENGLISH (e.g., "RED", "BLUE", "WHO WINS?", "SUDDEN DEATH!").
2. DECISIVE WINNER REQUIRED: Every match MUST end with a clear winner (`status.winner = "BLUE"` or similar English name). NEVER end in a draw or infinite stalemate. Include a Sudden Death escalation (e.g. after 50-75% of match time: double speed / shrinking arena / 2x damage / shield break) so the match is guaranteed to conclude decisively between ~24s and ~95s.
3. VISUAL FIDELITY: Faithfully match the mechanics, layout, colors, and mood of the user's reference image(s) and scenario brief. Use dark high-contrast neon/arcade visuals, motion trails, hit flashes, sparks/particles, smooth easing, and clean typography.
4. SAFE-ZONE LAYOUT (1080x1920): Keep all critical HUD, titles, and gameplay inside:
   - X: SAFE_LEFT (60) to SAFE_RIGHT (940) (or centered within 60..1020 with generous margins)
   - Y: SAFE_TOP (220) to SAFE_BOTTOM (1560)
   Do NOT put important text in the top 200px or bottom 340px (TikTok/Shorts UI covers those areas).
5. DO NOT DRAW "Part 2 in bio" OR FINAL "WINS!" FULL-SCREEN OVERLAYS YOURSELF — the Harness automatically splits long matches at high-tension moments and overlays English bio CTAs & the final Winner end-card! Just set `status.tension` accurately (0.0 calm -> 1.0 peak climax/near-win) and set `status.winner` the moment a side wins.
6. AUDIO: Call `self.emit_note(...)` (pentatonic scale) or `self.emit_sfx(wave="pop"|"boom"|"synth", ...)` on collisions, captures, upgrades, and big impacts. Keep volume tasteful so it feels musical and satisfying.
7. PERFORMANCE & DETERMINISM:
   - Use ONLY Python standard library (`math`, `random`, `collections`, `dataclasses`) + `numpy` + `PIL` (`Image`, `ImageDraw`) + `app.video_sdk`.
   - Seed ALL randomness via `random.Random(seed)` and `np.random.default_rng(seed)` inside `reset(seed)` so headless pass and render pass are 100% deterministic!
   - Keep each `render()` fast (< 12ms per frame — avoid heavy `ImageFilter.GaussianBlur` every frame; use layered `draw_glow_circle` or simple alpha shapes instead).

=== SDK API AVAILABLE ===
```python
from app.video_sdk import (
    BaseGameSim,
    SimStatus,
    SAFE_TOP, SAFE_BOTTOM, SAFE_LEFT, SAFE_RIGHT,
    load_font,
    draw_glow_circle,
    draw_rounded_badge,
    lerp_color,
)
```
Your subclass must look like:
```python
class CustomGameSim(BaseGameSim):
    def reset(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.time = 0.0
        self.sound_events.clear()
        self._combo_idx = 0

    def step(self, dt: float) -> None:
        pass

    def render(self, img: Image.Image, draw: ImageDraw.ImageDraw) -> None:
        pass

    def get_status(self) -> SimStatus:
        return SimStatus(
            winner=self._winner,
            tension=self._tension,
            scores={"RED": ..., "BLUE": ...},
        )
```

Return ONLY the complete Python code inside a single ```python ... ``` block. No commentary outside the code block.
""".strip()


def _extract_python_code(text: str) -> str:
    m = re.search(r"```python\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m = re.search(r"```\s*(.*?)```", text, re.DOTALL)
    if m:
        return m.group(1).strip()
    return text.strip()


def _load_pil_images(image_paths: list[str]) -> list[Image.Image]:
    imgs: list[Image.Image] = []
    for p in image_paths:
        path = Path(p)
        if path.exists():
            try:
                im = Image.open(path).convert("RGB")
                im.thumbnail((1280, 1280))
                imgs.append(im)
            except Exception:
                continue
    return imgs


def build_external_video_prompt(title: str, brief: str, max_part_sec: int) -> str:
    """
    Build a ready-to-paste English prompt for Google Flow, Gemini Web, or Muse AI
    using the user's Google Pro / Ultra subscription without any API key.
    """
    return (
        f"Create a vertical 9:16 high-contrast neon arcade physics game video: '{title}'.\n"
        f"Concept & rules (adapt into pure visual gameplay with 100% ENGLISH HUD only, ZERO Vietnamese text): {brief}\n"
        f"Requirements:\n"
        f"- Vertical 9:16 framing, dark obsidian background, glowing trails, collision sparks, crisp readable English HUD inside TikTok/Shorts safe zone.\n"
        f"- Immediate collision hook within the first 2 seconds.\n"
        f"- Escalating tension with at least one dramatic comeback and a CLEAR, DECISIVE WINNER at the end.\n"
        f"- Satisfying pentatonic percussion/marimba impact sound effects synced with every collision.\n"
        f"- Target full match length: {max_part_sec}-{max_part_sec * 2} seconds (post-processor will automatically split long clips and add English bio CTA overlays)."
    )


def _generate_code_via_api_key(
    api_key: str,
    model: str,
    prompt_body: str,
    image_paths: list[str],
) -> str:
    client = genai.Client(api_key=api_key)
    contents: list[Any] = [SDK_CONTRACT_PROMPT]
    for idx, im in enumerate(_load_pil_images(image_paths)):
        contents.append(f"Reference image #{idx + 1} for visual style & mechanics:")
        contents.append(im)
    contents.append(prompt_body)
    resp = client.models.generate_content(
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(temperature=0.55, max_output_tokens=12000),
    )
    return _extract_python_code(resp.text or "")


def generate_sim_code(
    settings: dict[str, Any],
    title: str,
    brief: str,
    image_paths: list[str],
    max_part_sec: int,
    repair_feedback: str | None = None,
    previous_code: str | None = None,
) -> str:
    auth_mode = (settings.get("ai_auth_mode") or "google_oauth_cli").lower()
    model = settings.get("coder_model") or "gemini-2.5-pro"

    prompt_body = (
        f"GAME TITLE / CONCEPT: {title}\n"
        f"USER SCENARIO BRIEF (may be Vietnamese — translate ALL in-video text to English!):\n"
        f"{brief}\n\n"
        f"TARGET PACING: Max {max_part_sec}s per part. If the scenario naturally creates an epic battle "
        f"that lasts 45-90s, great — the harness will automatically split it into multiple parts with English bio CTAs. "
        f"Always guarantee an exciting comeback and a clear winner."
    )
    if previous_code and repair_feedback:
        prompt_body += (
            "\n\n=== PREVIOUS CODE HAD ISSUES — FIX EVERYTHING BELOW ===\n"
            f"FEEDBACK / ERROR:\n{repair_feedback}\n\n"
            f"PREVIOUS sim.py:\n```python\n{previous_code}\n```\n"
            "Return the complete fixed `sim.py` inside a ```python ... ``` block."
        )

    if auth_mode == "api_key":
        api_key = (settings.get("gemini_api_key") or "").strip()
        if not api_key:
            raise RuntimeError("API key mode selected but GEMINI_API_KEY is empty. Switch to Google Account OAuth (0 API Key) in Settings.")
        code = _generate_code_via_api_key(api_key, model, prompt_body, image_paths)
    else:
        full_prompt = SDK_CONTRACT_PROMPT + "\n\n" + prompt_body
        raw = run_gemini_cli_prompt(
            prompt_text=full_prompt,
            model=model,
            image_paths=image_paths,
            timeout_sec=210,
        )
        code = _extract_python_code(raw)

    if not code:
        raise RuntimeError("Gemini returned empty simulation code.")
    return code


def generate_and_render_game(
    job_dir: Path,
    title: str,
    brief: str,
    image_paths: list[str],
    settings: dict[str, Any],
    max_part_sec: int,
    qa_feedback: str | None = None,
    previous_code: str | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> tuple[HarnessResult, Path]:
    log = log_cb or (lambda _m: None)
    auth_mode = settings.get("ai_auth_mode") or "google_oauth_cli"
    coder_model = settings.get("coder_model") or "gemini-2.5-pro"
    sim_path = job_dir / "sim.py"
    job_dir.mkdir(parents=True, exist_ok=True)

    cur_feedback = qa_feedback
    cur_code = previous_code
    last_result = HarnessResult(ok=False, error="Not started")

    for code_try in range(1, 4):
        log(f"[Coder:{coder_model} via {auth_mode}] Generating custom sim.py (attempt {code_try}/3)...")
        code = generate_sim_code(
            settings=settings,
            title=title,
            brief=brief,
            image_paths=image_paths,
            max_part_sec=max_part_sec,
            repair_feedback=cur_feedback,
            previous_code=cur_code,
        )
        sim_path.write_text(code, encoding="utf-8")

        vi_leaks = scan_code_for_vietnamese_strings(code)
        if vi_leaks:
            log(f"Blocked Vietnamese string literals in sim.py: {vi_leaks[:3]}")
            cur_code = code
            cur_feedback = (
                f"HARD RULE VIOLATION: Vietnamese strings detected in code: {vi_leaks}. "
                "Replace ALL Vietnamese strings with pure English."
            )
            continue

        log("Running Rule-Enforcement Harness (win-condition check + 9:16 render + auto-split)...")
        res = run_simulation_harness(
            sim_path=sim_path,
            output_dir=job_dir,
            max_part_sec=max_part_sec,
            min_part_sec=int(settings.get("min_part_seconds", 30)),
            max_total_sec=int(settings.get("max_total_seconds", 135)),
            width=int(settings.get("video_width", 1080)),
            height=int(settings.get("video_height", 1920)),
            fps=int(settings.get("video_fps", 60)),
            cta_pool=settings.get("cta_pool"),
            log_cb=log,
        )
        last_result = res
        if res.ok:
            return res, sim_path

        log(f"Harness failed on attempt {code_try}: {(res.error or '')[:300]}")
        cur_code = code
        cur_feedback = f"Execution / Harness error:\n{res.error}"

    return last_result, sim_path
