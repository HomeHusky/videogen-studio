from __future__ import annotations

"""
Universal Headless WebGL / Three.js / Canvas2D 3D Frame-Capture Harness.

Allows AI agents to write any genre of 3D game in `scene.html` using bundled offline
Three.js + UnrealBloomPass + Matter.js + VG Web SDK (`/vendor/vg_web_sdk.js`),
deterministically stepped frame-by-frame via Chrome DevTools Protocol (0 dropped frames),
encoded via FFmpeg with synthesized pentatonic/SFX audio, 0% Vietnamese rule enforcement,
automatic multi-part splitting + EN Bio CTA + Winner overlay, and Side-by-Side Reference QA sheet.
"""

import asyncio
import base64
import functools
import http.server
import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

import httpx
from PIL import Image
import websockets

from app.video_sdk.audio import synthesize_audio
from app.video_sdk.harness import (
    HarnessResult,
    _build_qa_contact_sheet,
    _find_reference_image,
    _pipe_frames_to_mp4,
)
from app.video_sdk.rules import (
    apply_video_watermark,
    build_watermark_badge,
    pick_split_timestamps,
    render_cliffhanger_overlay,
    render_winner_overlay,
    scan_html_for_vietnamese_strings,
)
from app.video_sdk.sdk import SoundEvent

VENDOR_DIR = Path(__file__).resolve().parent / "web_vendor"


def find_headless_browser() -> str | None:
    """Locate Chrome, Chromium, or Edge on Windows / Linux / macOS."""
    env_bin = (os.getenv("VIDEOGEN_CHROME_BIN") or os.getenv("CHROME_BIN") or "").strip()
    if env_bin and Path(env_bin).exists():
        return env_bin
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for p in candidates:
        if Path(p).exists():
            return p
    for cmd in ("google-chrome", "chromium", "chromium-browser", "chrome", "msedge"):
        found = shutil.which(cmd)
        if found:
            return found
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _DualRootHandler(http.server.SimpleHTTPRequestHandler):
    """Serves `/vendor/*` from `app/video_sdk/web_vendor/` and `/*` from `work_dir`."""

    def __init__(self, *args: Any, work_dir: Path, **kwargs: Any) -> None:
        self._work_dir = work_dir
        super().__init__(*args, directory=str(work_dir), **kwargs)

    def translate_path(self, path: str) -> str:
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if clean.startswith("/vendor/"):
            rel = clean[len("/vendor/"):].lstrip("/")
            return str((VENDOR_DIR / rel).resolve())
        return super().translate_path(path)

    def log_message(self, format: str, *args: Any) -> None:
        return


def _start_local_server(work_dir: Path) -> tuple[http.server.ThreadingHTTPServer, int]:
    port = _free_port()
    handler = functools.partial(_DualRootHandler, work_dir=work_dir)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


async def _cdp_run_web_scene(
    scene_url: str,
    browser_bin: str,
    output_dir: Path,
    width: int,
    height: int,
    fps: int,
    max_part_sec: int,
    min_part_sec: int,
    max_total_sec: int,
    cta_pool: list[str],
    ref_image_path: Path | None,
    log: Callable[[str], None],
    watermark_enabled: bool = True,
    watermark_text: str = "@husveo",
    watermark_position: str = "top_left",
    watermark_opacity: float = 0.62,
) -> HarnessResult:
    cdp_port = _free_port()
    prof_dir = Path(tempfile.mkdtemp(prefix="vg_webgl_"))
    browser_args = [
        browser_bin,
        "--headless=new",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--enable-webgl",
        "--ignore-gpu-blocklist",
        "--autoplay-policy=no-user-gesture-required",
        "--remote-allow-origins=*",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={prof_dir}",
        "about:blank",
    ]
    # On Linux headless servers without GPU, SwiftShader guarantees WebGL works cleanly
    if os.name != "nt":
        browser_args.extend(["--use-gl=angle", "--use-angle=swiftshader"])

    proc = subprocess.Popen(browser_args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ws_url = None
        with httpx.Client(trust_env=False, timeout=1.5) as hc:
            for _ in range(50):
                try:
                    r = hc.get(f"http://127.0.0.1:{cdp_port}/json/list")
                    pages = [p for p in r.json() if p.get("type") == "page"]
                    if pages:
                        ws_url = pages[0]["webSocketDebuggerUrl"]
                        break
                except Exception:
                    await asyncio.sleep(0.2)
        if not ws_url:
            raise RuntimeError("Headless Chrome CDP failed to start for WebGL rendering.")

        async with websockets.connect(ws_url, max_size=50_000_000, proxy=None) as ws:
            mid = 0

            async def send(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
                nonlocal mid
                mid += 1
                await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
                while True:
                    msg = json.loads(await ws.recv())
                    if msg.get("id") == mid:
                        if "error" in msg:
                            raise RuntimeError(f"CDP {method} error: {msg['error']}")
                        return msg.get("result", {})

            async def eval_js(expr: str) -> Any:
                res = await send(
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True, "awaitPromise": True},
                )
                if "exceptionDetails" in res:
                    exc = res["exceptionDetails"]
                    text = (exc.get("exception") or {}).get("description") or exc.get("text") or str(exc)
                    raise RuntimeError(f"JS error in scene.html: {text}")
                return (res.get("result") or {}).get("value")

            await send("Page.enable")
            await send(
                "Emulation.setDeviceMetricsOverride",
                {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
            )
            await send("Page.navigate", {"url": scene_url})

            # Wait for window.VG_SIM to initialize
            ready = False
            for _ in range(60):
                ready = bool(await eval_js("Boolean(window.VG_SIM && typeof window.VG_SIM.step === 'function')"))
                if ready:
                    break
                await asyncio.sleep(0.15)
            if not ready:
                raise RuntimeError("scene.html did not define window.VG_SIM ({reset, step, render, getStatus}).")

            # Phase 1: Ultra-fast headless winning-seed search inside V8 JS (no GPU rendering!)
            log("Running fast JS winning-seed search...")
            req_sim_sec = max(1.0, float(min_part_sec) - 2.6)
            search_js = f"""
            (() => {{
              const seeds = [101, 202, 303, 404, 505, 707, 909, 1337];
              const dt = 1.0 / {fps};
              const minFrames = Math.floor({req_sim_sec:.3f} * {fps});
              const maxFrames = Math.floor({max_total_sec} * {fps});
              let bestShort = null;
              for (const seed of seeds) {{
                if (window.VG) window.VG.resetAudio();
                window.VG_SIM.reset(seed);
                const tensions = [];
                let winner = null;
                let dur = 0;
                for (let f = 0; f < maxFrames; f++) {{
                  const t = f * dt;
                  if (window.VG) window.VG.setTime(t);
                  window.VG_SIM.step(dt);
                  const st = window.VG_SIM.getStatus() || {{}};
                  if (f % Math.max(1, Math.floor({fps} / 4)) === 0) {{
                    tensions.push([t, Number(st.tension || 0)]);
                  }}
                  if (st.winner) {{
                    winner = String(st.winner).trim();
                    dur = (f + 1) * dt;
                    if (f >= minFrames) {{
                      return {{ ok: true, seed, winner, dur, tensions }};
                    }}
                    if (!bestShort || dur > bestShort.dur) {{
                      bestShort = {{ ok: false, too_short: true, seed, winner, dur }};
                    }}
                    break;
                  }}
                }}
              }}
              return bestShort || {{ ok: false }};
            }})()
            """
            found = await eval_js(search_js)
            if not found or not found.get("ok"):
                if found and found.get("too_short"):
                    est = round(float(found.get("dur", 0.0)) + 2.6, 1)
                    raise RuntimeError(
                        f"Rule violation (MIN_DURATION): Longest winning match was {found.get('dur', 0):.1f}s "
                        f"(~{est}s with winner card), below required minimum {min_part_sec}s. "
                        "Slow pacing / increase HP / add waves so match lasts >= 30s!"
                    )
                raise RuntimeError(
                    "Rule violation (NO_WINNER): scene.html failed to produce a decisive winner across 8 seeds."
                )

            seed = int(found["seed"])
            winner = str(found["winner"])
            sim_duration = float(found["dur"])
            tensions = [(float(a), float(b)) for a, b in found.get("tensions", [])]
            log(f"Found WebGL winning seed={seed}, winner='{winner}', duration={sim_duration:.2f}s")

            segments = pick_split_timestamps(
                tensions=tensions,
                total_duration=sim_duration,
                max_part_sec=float(max_part_sec),
                min_part_sec=float(min_part_sec),
            )
            total_parts = len(segments)
            log(f"Split plan: {total_parts} part(s) -> {[(round(a, 1), round(b, 1)) for a, b in segments]}")

            # Phase 2: Full deterministic replay & frame capture into FFmpeg
            await eval_js(f"if (window.VG) window.VG.resetAudio(); window.VG_SIM.reset({seed}); window.VG_SIM.render();")

            # First simulate full match audio in one pass? No — capture audio events during real replay!
            # We stream frames per segment directly into FFmpeg!
            # Since we need master_audio.wav synchronized to the replay, we collect audio events live
            # OR pre-collect audio events in 0.05s during a clean headless replay of `seed` first!
            audio_events_raw = await eval_js(f"""
            (() => {{
              const dt = 1.0 / {fps};
              const totalFrames = Math.ceil({sim_duration} * {fps});
              if (window.VG) window.VG.resetAudio();
              window.VG_SIM.reset({seed});
              for (let f = 0; f < totalFrames; f++) {{
                if (window.VG) window.VG.setTime(f * dt);
                window.VG_SIM.step(dt);
              }}
              const evs = window.VG ? window.VG._flushAudio() : [];
              if (window.VG) window.VG.resetAudio();
              window.VG_SIM.reset({seed});
              return evs;
            }})()
            """)
            sound_events = [
                SoundEvent(
                    time=float(e.get("time", 0.0)),
                    freq=float(e.get("freq", 440.0)),
                    duration=float(e.get("duration", 0.13)),
                    wave=str(e.get("wave", "marimba")),
                    volume=float(e.get("volume", 0.28)),
                    pan=float(e.get("pan", 0.0)),
                )
                for e in (audio_events_raw or [])
            ]
            master_wav = output_dir / "master_audio.wav"
            synthesize_audio(sound_events, sim_duration + 4.5, master_wav)

            dt = 1.0 / fps
            cta_hold_sec = 2.3
            winner_hold_sec = 2.6
            cur_frame = 0
            qa_samples: list[tuple[str, Image.Image]] = []
            parts_out: list[dict[str, Any]] = []

            wm_badge = build_watermark_badge(watermark_text, watermark_opacity) if watermark_enabled else None

            for part_idx, (t_start, t_end) in enumerate(segments, start=1):
                is_final = part_idx == total_parts
                end_frame = int(round(t_end * fps))
                frames_in_part = max(1, end_frame - cur_frame)
                hold_sec = winner_hold_sec if is_final else cta_hold_sec
                hold_frames = int(round(hold_sec * fps))
                cta_text = None
                if not is_final:
                    tpl = cta_pool[(part_idx - 1) % len(cta_pool)]
                    cta_text = tpl.format(next_part=part_idx + 1, total_parts=total_parts)

                # Capture frames for this part
                part_frames: list[Image.Image] = []
                sample_targets = {
                    0,
                    min(frames_in_part - 1, int(1.5 * fps)),
                    frames_in_part // 2,
                    max(0, frames_in_part - 1),
                }
                last_img: Image.Image | None = None

                for local_i in range(frames_in_part):
                    t_now = cur_frame * dt
                    await eval_js(
                        f"if (window.VG) window.VG.setTime({t_now:.6f}); window.VG_SIM.step({dt:.6f}); window.VG_SIM.render();"
                    )
                    shot = await send("Page.captureScreenshot", {"format": "jpeg", "quality": 92})
                    img = Image.open(io.BytesIO(base64.b64decode(shot["data"]))).convert("RGB")
                    if img.size != (width, height):
                        img = img.resize((width, height), Image.Resampling.BILINEAR)
                    if wm_badge is not None:
                        apply_video_watermark(img, wm_badge, watermark_position)
                    part_frames.append(img)
                    last_img = img
                    if local_i in sample_targets:
                        qa_samples.append((f"P{part_idx} t={t_now:.1f}s", img.copy()))
                    cur_frame += 1

                assert last_img is not None
                for h_i in range(hold_frames):
                    prog = h_i / max(1, hold_frames - 1)
                    if is_final:
                        ov = render_winner_overlay(last_img, winner, prog)
                    else:
                        ov = render_cliffhanger_overlay(last_img, cta_text or "", part_idx, total_parts, prog)
                    if wm_badge is not None:
                        apply_video_watermark(ov, wm_badge, watermark_position)
                    part_frames.append(ov)
                    if h_i == hold_frames - 1:
                        qa_samples.append(
                            (f"P{part_idx} END ({'WINNER' if is_final else 'CTA'})", ov.copy())
                        )

                part_path = output_dir / f"part_{part_idx}.mp4"
                part_dur = (t_end - t_start) + hold_sec
                _pipe_frames_to_mp4(
                    frames_iter=iter(part_frames),
                    audio_wav=master_wav,
                    audio_start=t_start,
                    audio_duration=part_dur,
                    width=width,
                    height=height,
                    fps=fps,
                    output_mp4=part_path,
                )
                parts_out.append(
                    {
                        "part_index": part_idx,
                        "total_parts": total_parts,
                        "file_path": str(part_path),
                        "duration": round(part_dur, 2),
                        "has_cta": not is_final,
                        "cta_text": cta_text,
                        "is_final": is_final,
                    }
                )
                log(f"Encoded WebGL Part {part_idx}/{total_parts} ({round(part_dur, 2)}s)")

            qa_sheet = _build_qa_contact_sheet(
                qa_samples,
                output_dir / "qa_sheet.jpg",
                ref_image_path=_find_reference_image(output_dir, ref_image_path),
            )
            events_path = output_dir / "events.json"
            events_path.write_text(
                json.dumps(
                    {
                        "engine": "webgl_threejs",
                        "seed": seed,
                        "winner": winner,
                        "sim_duration": round(sim_duration, 2),
                        "total_parts": total_parts,
                        "parts": parts_out,
                        "sound_event_count": len(sound_events),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            return HarnessResult(
                ok=True,
                winner=winner,
                seed=seed,
                total_duration=round(sum(p["duration"] for p in parts_out), 2),
                parts=parts_out,
                qa_sheet_path=str(qa_sheet),
                events_path=str(events_path),
            )
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(prof_dir, ignore_errors=True)


def run_web_simulation_harness(
    scene_html_path: Path,
    output_dir: Path,
    max_part_sec: int = 45,
    min_part_sec: int = 30,
    max_total_sec: int = 240,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    cta_pool: list[str] | None = None,
    log_cb: Callable[[str], None] | None = None,
    ref_image_path: Path | None = None,
    watermark_enabled: bool = True,
    watermark_text: str = "@husveo",
    watermark_position: str = "top_left",
    watermark_opacity: float = 0.62,
) -> HarnessResult:
    """
    Synchronous entrypoint matching `run_simulation_harness` for `scene.html` (Three.js/WebGL).
    """
    log = log_cb or (lambda _m: None)
    cta_pool = cta_pool or [
        "Part {next_part} in bio!",
        "Check bio for the winner!",
        "Watch Part {next_part} in bio to see who wins!",
    ]
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        html_src = scene_html_path.read_text(encoding="utf-8")
        vi_leaks = scan_html_for_vietnamese_strings(html_src)
        if vi_leaks:
            return HarnessResult(
                ok=False,
                error=f"Rule violation (NO_VIETNAMESE): Vietnamese strings detected in scene.html: {vi_leaks[:5]}",
            )

        browser_bin = find_headless_browser()
        if not browser_bin:
            return HarnessResult(
                ok=False,
                error="No headless Chrome/Chromium/Edge binary found for WebGL harness.",
            )

        srv, port = _start_local_server(scene_html_path.parent)
        try:
            scene_url = f"http://127.0.0.1:{port}/{scene_html_path.name}"
            return asyncio.run(
                _cdp_run_web_scene(
                    scene_url=scene_url,
                    browser_bin=browser_bin,
                    output_dir=output_dir,
                    width=width,
                    height=height,
                    fps=fps,
                    max_part_sec=max_part_sec,
                    min_part_sec=min_part_sec,
                    max_total_sec=max_total_sec,
                    cta_pool=cta_pool,
                    ref_image_path=ref_image_path,
                    log=log,
                    watermark_enabled=watermark_enabled,
                    watermark_text=watermark_text,
                    watermark_position=watermark_position,
                    watermark_opacity=watermark_opacity,
                )
            )
        finally:
            srv.shutdown()
            srv.server_close()
    except Exception as exc:
        return HarnessResult(
            ok=False,
            error=f"{exc}\n{traceback.format_exc()}",
        )
