from __future__ import annotations

import importlib.util
import inspect
import json
import subprocess
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw

from app.video_sdk.audio import synthesize_audio
from app.video_sdk.rules import (
    apply_video_watermark,
    build_watermark_badge,
    pick_split_timestamps,
    render_cliffhanger_overlay,
    render_winner_overlay,
    sanitize_english_cta,
    scan_code_for_vietnamese_strings,
)
from app.video_sdk.sdk import BaseGameSim


@dataclass
class HarnessResult:
    ok: bool
    winner: str | None = None
    seed: int | None = None
    total_duration: float = 0.0
    parts: list[dict[str, Any]] | None = None
    qa_sheet_path: str | None = None
    events_path: str | None = None
    error: str | None = None


def _load_sim_class(sim_path: Path) -> type[BaseGameSim]:
    mod_name = f"generated_sim_{sim_path.parent.name}_{sim_path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, str(sim_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module from {sim_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)

    for _, obj in inspect.getmembers(module, inspect.isclass):
        if issubclass(obj, BaseGameSim) and obj is not BaseGameSim:
            return obj
    raise RuntimeError("sim.py must define a subclass of BaseGameSim")


def _find_winning_seed(
    sim_cls: type[BaseGameSim],
    width: int,
    height: int,
    fps: int,
    min_sec: float,
    max_total_sec: float,
    preferred_seeds: list[int],
) -> tuple[int, str, float, list[tuple[float, float]]]:
    """
    Headless fast simulation to guarantee:
    1) A decisive winner exists (never a draw / infinite loop).
    2) Match duration is engaging (>= min_sec when possible).
    """
    dt = 1.0 / fps
    max_steps = int(max_total_sec * fps)
    # Final winner overlay adds ~2.6s to MP4, so require sim duration >= min_sec - 2.6
    required_sim_sec = max(1.0, float(min_sec) - 2.6)
    best_short: tuple[int, str, float] | None = None

    for seed in preferred_seeds:
        sim = sim_cls(width=width, height=height, fps=fps)
        sim.reset(seed)
        tensions: list[tuple[float, float]] = []
        winner: str | None = None

        for step_idx in range(max_steps):
            sim.time = step_idx * dt
            sim.step(dt)
            if step_idx % 10 == 0:
                st = sim.get_status()
                tensions.append((sim.time, float(st.tension)))
                if st.winner:
                    winner = str(st.winner).strip()
                    break
            else:
                # Check winner on every 3rd step for speed
                if step_idx % 3 == 0:
                    st = sim.get_status()
                    if st.winner:
                        winner = str(st.winner).strip()
                        tensions.append((sim.time, float(st.tension)))
                        break

        if winner:
            dur = sim.time
            if dur >= required_sim_sec:
                return seed, winner, dur, tensions
            if best_short is None or dur > best_short[2]:
                best_short = (seed, winner, dur)

    if best_short is not None:
        est_total = round(best_short[2] + 2.6, 1)
        raise RuntimeError(
            f"Rule violation (MIN_DURATION): Longest winning match was {best_short[2]:.1f}s "
            f"(~{est_total}s with winner card), below required minimum {min_sec:.0f}s. "
            "Slow down pacing, increase HP/waves, or tune escalation so the match lasts >= 30s!"
        )

    raise RuntimeError(
        f"No seed produced a decisive winner within {max_total_sec}s across {len(preferred_seeds)} trials. "
        "Ensure get_status().winner returns a non-empty winning side name and include a Sudden Death escalation."
    )


def _pipe_frames_to_mp4(
    frames_iter,
    audio_wav: Path,
    audio_start: float,
    audio_duration: float,
    width: int,
    height: int,
    fps: int,
    output_mp4: Path,
) -> None:
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    err_log = output_mp4.with_suffix(".ffmpeg.log")
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "-",
        "-ss",
        f"{audio_start:.3f}",
        "-t",
        f"{audio_duration:.3f}",
        "-i",
        str(audio_wav),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        "-shortest",
        str(output_mp4),
    ]
    with err_log.open("wb") as err_f:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=err_f,
        )
        assert proc.stdin is not None
        try:
            for img in frames_iter:
                if img.mode != "RGB":
                    img = img.convert("RGB")
                if img.size != (width, height):
                    img = img.resize((width, height), Image.Resampling.BILINEAR)
                proc.stdin.write(img.tobytes())
            proc.stdin.close()
        except BrokenPipeError:
            pass
        ret = proc.wait()

    stderr_text = err_log.read_text(encoding="utf-8", errors="ignore") if err_log.exists() else ""
    try:
        err_log.unlink(missing_ok=True)
    except Exception:
        pass
    if ret != 0:
        raise RuntimeError(f"FFmpeg failed ({ret}): {stderr_text[-800:]}")


def _find_reference_image(output_dir: Path, explicit: Path | None = None) -> Path | None:
    if explicit and explicit.exists():
        return explicit
    for name in ("ref_1.png", "ref_1.jpg", "ref_1.jpeg", "ref_1.webp"):
        cand = output_dir / name
        if cand.exists():
            return cand
    return None


def _build_qa_contact_sheet(
    sample_frames: list[tuple[str, Image.Image]],
    output_path: Path,
    ref_image_path: Path | None = None,
) -> Path:
    """
    Create a labeled contact sheet of sampled frames + end frames for multimodal QA inspection.
    Prepends REFERENCE TARGET (ref_1) side-by-side in Slot 0 when available so QA can never
    miss visual/3D/material drift from the user's reference image!
    """
    items: list[tuple[str, Image.Image, bool]] = []
    if ref_image_path and ref_image_path.exists():
        try:
            ref_img = Image.open(ref_image_path).convert("RGB")
            items.append(("REFERENCE TARGET (MUST MATCH)", ref_img, True))
        except Exception:
            pass
    for label, img in sample_frames:
        items.append((label, img, False))

    if not items:
        return output_path
    thumb_w, thumb_h = 270, 480
    cols = min(5, len(items))
    rows = (len(items) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * thumb_w, rows * (thumb_h + 38)), (12, 14, 22))
    draw = ImageDraw.Draw(sheet)

    for idx, (label, img, is_ref) in enumerate(items):
        r = idx // cols
        c = idx % cols
        x = c * thumb_w
        y = r * (thumb_h + 38)
        # Preserve aspect ratio cleanly (letterbox on black for reference image)
        if is_ref:
            canvas = Image.new("RGB", (thumb_w, thumb_h), (6, 6, 8))
            copy_img = img.copy()
            copy_img.thumbnail((thumb_w, thumb_h), Image.Resampling.LANCZOS)
            canvas.paste(copy_img, ((thumb_w - copy_img.width) // 2, (thumb_h - copy_img.height) // 2))
            thumb = canvas
            hdr_bg = (180, 92, 24)
            hdr_fg = (255, 250, 240)
        else:
            thumb = img.resize((thumb_w, thumb_h), Image.Resampling.BILINEAR)
            hdr_bg = (25, 30, 46)
            hdr_fg = (230, 240, 255)
        sheet.paste(thumb, (x, y + 38))
        draw.rectangle((x, y, x + thumb_w, y + 38), fill=hdr_bg)
        draw.text((x + 8, y + 11), label[:34], fill=hdr_fg)
        if is_ref:
            draw.rectangle((x, y, x + thumb_w - 1, y + thumb_h + 37), outline=(245, 166, 35), width=3)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(output_path, quality=90)
    return output_path


def run_simulation_harness(
    sim_path: Path,
    output_dir: Path,
    max_part_sec: int = 45,
    min_part_sec: int = 30,
    max_total_sec: int = 240,
    width: int = 1080,
    height: int = 1920,
    fps: int = 60,
    cta_pool: list[str] | None = None,
    log_cb: Callable[[str], None] | None = None,
    ref_image_path: Path | None = None,
    watermark_enabled: bool = True,
    watermark_text: str = "@husveo",
    watermark_position: str = "top_left",
    watermark_opacity: float = 0.62,
) -> HarnessResult:
    """
    Deterministic Rule-Enforcement Harness:
    1. Rejects Vietnamese text in sim.py before execution.
    2. Finds a seed that guarantees a decisive winner.
    3. Splits into Part 1..N if duration > max_part_sec at peak-tension moments.
    4. Burns English bio CTA on Part 1..N-1 and Winner card on Part N.
    5. Synthesizes synced pentatonic/SFX audio & encodes 9:16 60fps MP4.
    """
    log = log_cb or (lambda _m: None)
    cta_pool = cta_pool or [
        "Part {next_part} in bio!",
        "Check bio for the winner!",
        "Watch Part {next_part} in bio to see who wins!",
    ]
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        code = sim_path.read_text(encoding="utf-8")
        vi_leaks = scan_code_for_vietnamese_strings(code)
        if vi_leaks:
            return HarnessResult(
                ok=False,
                error=f"Rule violation (NO_VIETNAMESE): Vietnamese strings detected in sim.py: {vi_leaks[:5]}",
            )

        log("Loading generated simulation module...")
        sim_cls = _load_sim_class(sim_path)

        log("Running headless win-condition search...")
        seeds = [101, 202, 303, 404, 505, 707, 909, 1337]
        seed, winner, sim_duration, tensions = _find_winning_seed(
            sim_cls=sim_cls,
            width=width,
            height=height,
            fps=fps,
            min_sec=float(min_part_sec),
            max_total_sec=float(max_total_sec),
            preferred_seeds=seeds,
        )
        log(f"Found winning seed={seed}, winner='{winner}', match_duration={sim_duration:.2f}s")

        # Determine single vs multi-part split
        segments = pick_split_timestamps(
            tensions=tensions,
            total_duration=sim_duration,
            max_part_sec=float(max_part_sec),
            min_part_sec=float(min_part_sec),
        )
        total_parts = len(segments)
        log(f"Planned {total_parts} video part(s): {[(round(a, 1), round(b, 1)) for a, b in segments]}")

        # Re-run exact deterministic simulation once to record all sound events + capture frames per segment
        sim = sim_cls(width=width, height=height, fps=fps)
        sim.reset(seed)
        dt = 1.0 / fps
        total_steps = int(sim_duration * fps) + 1

        # First pass to collect exact sound events (fast headless)
        for s_idx in range(total_steps):
            sim.time = s_idx * dt
            sim.step(dt)
        sim.time = sim_duration
        sim.emit_victory_fanfare()

        cta_hold_sec = 2.2
        winner_hold_sec = 2.6
        wav_path = output_dir / "master_audio.wav"
        synthesize_audio(sim.sound_events, sim_duration + winner_hold_sec + 1.0, wav_path)

        # Second deterministic pass: stream rendered frames straight into per-part FFmpeg encoders
        sim = sim_cls(width=width, height=height, fps=fps)
        sim.reset(seed)

        parts_meta: list[dict[str, Any]] = []
        qa_samples: list[tuple[str, Image.Image]] = []
        current_step = 0

        for seg_idx, (t_start, t_end) in enumerate(segments):
            part_num = seg_idx + 1
            is_final = part_num == total_parts
            end_step = min(total_steps, int(t_end * fps) + 1)
            hold_sec = winner_hold_sec if is_final else cta_hold_sec
            hold_frames = int(hold_sec * fps)
            cta_text = (
                None
                if is_final
                else sanitize_english_cta(cta_pool[seg_idx % len(cta_pool)], part_num + 1)
            )

            part_mp4 = output_dir / f"part_{part_num}.mp4"
            log(f"Rendering Part {part_num}/{total_parts} ({t_start:.1f}s -> {t_end:.1f}s)...")

            seg_frame_count = max(1, end_step - current_step)
            sample_offsets = {
                0,
                min(seg_frame_count - 1, int(1.5 * fps)),  # 1.5s hook frame
                seg_frame_count // 2,
                seg_frame_count - 1,
            }

            wm_badge = build_watermark_badge(watermark_text, watermark_opacity) if watermark_enabled else None

            def _part_frames():
                nonlocal current_step
                last_frame: Image.Image | None = None
                local_i = 0
                while current_step < end_step:
                    sim.time = current_step * dt
                    sim.step(dt)
                    img = Image.new("RGB", (width, height), (10, 12, 20))
                    draw = ImageDraw.Draw(img)
                    sim.render(img, draw)
                    if wm_badge is not None:
                        apply_video_watermark(img, wm_badge, watermark_position)
                    last_frame = img
                    if local_i in sample_offsets:
                        qa_samples.append((f"P{part_num} t={sim.time:.1f}s", img.copy()))
                    current_step += 1
                    local_i += 1
                    yield img

                if last_frame is None:
                    last_frame = Image.new("RGB", (width, height), (10, 12, 20))

                # Append hold overlay frames (CTA on non-final, Winner banner on final)
                for h_i in range(hold_frames):
                    prog = h_i / max(1, hold_frames - 1)
                    if is_final:
                        ov = render_winner_overlay(last_frame, winner, prog)
                    else:
                        ov = render_cliffhanger_overlay(
                            last_frame, cta_text or f"Part {part_num + 1} in bio!", part_num, total_parts, prog
                        )
                    if wm_badge is not None:
                        apply_video_watermark(ov, wm_badge, watermark_position)
                    if h_i == hold_frames - 1:
                        tag = f"P{part_num} END (WINNER)" if is_final else f"P{part_num} END (CTA)"
                        qa_samples.append((tag, ov.copy()))
                    yield ov

            part_dur = (t_end - t_start) + hold_sec
            _pipe_frames_to_mp4(
                frames_iter=_part_frames(),
                audio_wav=wav_path,
                audio_start=t_start,
                audio_duration=part_dur,
                width=width,
                height=height,
                fps=fps,
                output_mp4=part_mp4,
            )

            parts_meta.append(
                {
                    "part_index": part_num,
                    "total_parts": total_parts,
                    "file_path": str(part_mp4),
                    "duration": round(part_dur, 2),
                    "has_cta": not is_final,
                    "cta_text": cta_text,
                    "is_final": is_final,
                }
            )

        qa_sheet = _build_qa_contact_sheet(
            qa_samples,
            output_dir / "qa_sheet.jpg",
            ref_image_path=_find_reference_image(output_dir, ref_image_path),
        )

        events_payload = {
            "seed": seed,
            "winner": winner,
            "sim_duration": round(sim_duration, 2),
            "total_parts": total_parts,
            "parts": parts_meta,
            "sound_event_count": len(sim.sound_events),
        }
        events_path = output_dir / "events.json"
        events_path.write_text(json.dumps(events_payload, indent=2), encoding="utf-8")

        return HarnessResult(
            ok=True,
            winner=winner,
            seed=seed,
            total_duration=round(sum(p["duration"] for p in parts_meta), 2),
            parts=parts_meta,
            qa_sheet_path=str(qa_sheet),
            events_path=str(events_path),
        )

    except Exception as exc:
        tb = traceback.format_exc(limit=8)
        return HarnessResult(ok=False, error=f"{exc}\n{tb}")
