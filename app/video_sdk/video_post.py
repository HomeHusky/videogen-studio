from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from app.video_sdk.harness import HarnessResult, _build_qa_contact_sheet
from app.video_sdk.rules import (
    render_cliffhanger_overlay,
    render_winner_overlay,
    sanitize_cta,
)


def _run_ff(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg/FFprobe error ({proc.returncode}): {proc.stderr[-700:]}")
    return proc.stdout


def probe_media(video_path: Path) -> dict[str, Any]:
    out = _run_ff([
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,width,height",
        "-of", "json",
        str(video_path),
    ])
    data = json.loads(out or "{}")
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    dur = float((data.get("format") or {}).get("duration") or 0.0)
    if not v or dur <= 0.1:
        raise RuntimeError(f"Invalid video file: {video_path}")
    return {
        "width": int(v.get("width", 1080)),
        "height": int(v.get("height", 1920)),
        "has_audio": a is not None,
        "duration": dur,
    }


def _extract_frame(video_path: Path, timestamp: float, out_png: Path) -> Image.Image:
    _run_ff([
        "ffmpeg", "-y", "-loglevel", "error",
        "-ss", f"{max(0.0, timestamp):.3f}",
        "-i", str(video_path),
        "-frames:v", "1",
        str(out_png),
    ])
    return Image.open(out_png).convert("RGB")


def _encode_overlay_tail(
    base_frame: Image.Image,
    duration: float,
    fps: int,
    width: int,
    height: int,
    out_mp4: Path,
    render_fn: Callable[[float], Image.Image],
) -> Path:
    total_frames = max(1, int(duration * fps))
    err_log = out_mp4.with_suffix(".tail.log")
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
        "-f", "lavfi", "-t", f"{duration:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
        "-shortest", str(out_mp4),
    ]
    with err_log.open("wb") as ef:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=ef)
        assert proc.stdin is not None
        try:
            for i in range(total_frames):
                prog = i / max(1, total_frames - 1)
                frame = render_fn(prog)
                if frame.mode != "RGB":
                    frame = frame.convert("RGB")
                if frame.size != (width, height):
                    frame = frame.resize((width, height), Image.Resampling.BILINEAR)
                proc.stdin.write(frame.tobytes())
            proc.stdin.close()
        except BrokenPipeError:
            pass
        ret = proc.wait()
    err_txt = err_log.read_text(encoding="utf-8", errors="ignore") if err_log.exists() else ""
    err_log.unlink(missing_ok=True)
    if ret != 0:
        raise RuntimeError(f"Overlay tail encode failed: {err_txt[-600:]}")
    return out_mp4


def process_raw_video_dropin(
    raw_video_path: Path,
    output_dir: Path,
    max_part_sec: int = 45,
    winner_name: str | None = None,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    cta_pool: list[str] | None = None,
    language: str = "en",
    log_cb: Callable[[str], None] | None = None,
    normalized_input: bool = False,
) -> HarnessResult:
    """
    Post-processor for external/voiceover videos:
      1. Normalizes to crisp 9:16 1080x1920 + 44.1kHz stereo AAC audio.
      2. Splits automatically into Part 1..N when duration > max_part_sec.
      3. Appends 2.2s language-matched bio cliffhanger CTA card to Parts 1..N-1.
      4. Optionally appends 2.4s language-matched Winner/Outro card to Part N if winner_name is provided.
      5. Generates qa_sheet.jpg + events.json for QA Review.
    """
    log = log_cb or (lambda _m: None)
    lang = "vi" if str(language or "en").lower().startswith("vi") else "en"
    default_ctas = (
        [
            "Xem Phần {next_part} ở bio nhé!",
            "Kết cục ra sao? Xem Phần {next_part} trong bio!",
            "Theo dõi kênh để xem ngay Phần {next_part}!",
        ]
        if lang == "vi"
        else [
            "Part {next_part} in bio!",
            "Check bio for the winner!",
            "Watch Part {next_part} in bio to see who wins!",
        ]
    )
    cta_pool = cta_pool or default_ctas
    output_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = output_dir / "_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        info = probe_media(raw_video_path)
        log(f"Imported raw video: {info['width']}x{info['height']}, {info['duration']:.2f}s, audio={info['has_audio']}")

        # Step 1: Normalize to 1080x1920 30fps + stereo AAC
        norm_mp4 = tmp_dir / "normalized.mp4"
        if info["height"] >= info["width"]:
            vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps={fps},format=yuv420p"
        else:
            # Landscape -> blurred pillarbox background + sharp foreground
            vf = (
                f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},boxblur=25:5[bg];"
                f"[0:v]scale={width}:-2:force_original_aspect_ratio=decrease[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,fps={fps},format=yuv420p"
            )

        norm_cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw_video_path)]
        if not info["has_audio"]:
            norm_cmd += ["-f", "lavfi", "-t", f"{info['duration']:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]

        if "[bg]" in vf:
            norm_cmd += ["-filter_complex", f"{vf}[vout]", "-map", "[vout]"]
        else:
            norm_cmd += ["-vf", vf, "-map", "0:v:0"]

        norm_cmd += [
            "-map", "0:a:0" if info["has_audio"] else "1:a:0",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart", "-shortest",
            str(norm_mp4),
        ]
        log("Normalizing raw clip to 9:16 1080x1920...")
        if normalized_input and info["has_audio"] and (info["width"], info["height"]) == (width, height):
            norm_mp4 = raw_video_path
        else:
            _run_ff(norm_cmd)

        total_dur = probe_media(norm_mp4)["duration"]
        if total_dur <= max_part_sec:
            segments = [(0.0, total_dur)]
        else:
            n_parts = max(2, math.ceil(total_dur / max(12.0, max_part_sec - 2.5)))
            seg_len = total_dur / n_parts
            segments = [(i * seg_len, min(total_dur, (i + 1) * seg_len)) for i in range(n_parts)]

        total_parts = len(segments)
        log(f"Splitting into {total_parts} part(s) (max {max_part_sec}s/part, lang={lang})...")

        parts_meta: list[dict[str, Any]] = []
        qa_samples: list[tuple[str, Image.Image]] = []

        for idx, (t0, t1) in enumerate(segments):
            part_num = idx + 1
            is_final = part_num == total_parts
            seg_dur = max(0.5, t1 - t0)
            body_mp4 = tmp_dir / f"body_{part_num}.mp4"

            if total_parts == 1 and normalized_input:
                body_mp4 = norm_mp4
            else:
                _run_ff([
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-ss", f"{t0:.3f}", "-t", f"{seg_dur:.3f}",
                    "-i", str(norm_mp4),
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
                    str(body_mp4),
                ])

            # Sample frames for QA contact sheet
            f_start = _extract_frame(body_mp4, min(1.2, seg_dur * 0.25), tmp_dir / f"p{part_num}_s.png")
            f_mid = _extract_frame(body_mp4, seg_dur * 0.55, tmp_dir / f"p{part_num}_m.png")
            f_last = _extract_frame(body_mp4, max(0.0, seg_dur - 0.12), tmp_dir / f"p{part_num}_e.png")
            qa_samples.append((f"P{part_num} hook", f_start))
            qa_samples.append((f"P{part_num} mid", f_mid))

            final_mp4 = output_dir / f"part_{part_num}.mp4"
            cta_text: str | None = None
            append_tail = False
            tail_mp4 = tmp_dir / f"tail_{part_num}.mp4"

            if not is_final:
                cta_text = sanitize_cta(cta_pool[idx % len(cta_pool)], part_num + 1, language=lang)
                _encode_overlay_tail(
                    base_frame=f_last,
                    duration=2.2,
                    fps=fps,
                    width=width,
                    height=height,
                    out_mp4=tail_mp4,
                    render_fn=lambda prog, _f=f_last, _c=cta_text, _pn=part_num, _tp=total_parts, _lg=lang: render_cliffhanger_overlay(
                        _f, _c, _pn, _tp, prog, language=_lg
                    ),
                )
                qa_samples.append((f"P{part_num} END (CTA)", render_cliffhanger_overlay(f_last, cta_text, part_num, total_parts, 1.0, language=lang)))
                append_tail = True
            elif winner_name and winner_name.strip():
                _encode_overlay_tail(
                    base_frame=f_last,
                    duration=2.4,
                    fps=fps,
                    width=width,
                    height=height,
                    out_mp4=tail_mp4,
                    render_fn=lambda prog, _f=f_last, _w=winner_name, _lg=lang: render_winner_overlay(_f, _w, prog, language=_lg),
                )
                qa_samples.append((f"P{part_num} END (OUTRO)", render_winner_overlay(f_last, winner_name, 1.0, language=lang)))
                append_tail = True
            else:
                qa_samples.append((f"P{part_num} END", f_last))

            if append_tail:
                concat_list = tmp_dir / f"concat_{part_num}.txt"
                concat_list.write_text(
                    f"file '{body_mp4.as_posix()}'\nfile '{tail_mp4.as_posix()}'\n",
                    encoding="utf-8",
                )
                _run_ff([
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-f", "concat", "-safe", "0", "-i", str(concat_list),
                    "-c", "copy", "-movflags", "+faststart",
                    str(final_mp4),
                ])
            else:
                final_mp4.write_bytes(body_mp4.read_bytes())

            final_dur = round(probe_media(final_mp4)["duration"], 2)
            parts_meta.append({
                "part_index": part_num,
                "total_parts": total_parts,
                "file_path": str(final_mp4),
                "duration": final_dur,
                "has_cta": not is_final,
                "cta_text": cta_text,
                "is_final": is_final,
            })

        qa_sheet = _build_qa_contact_sheet(qa_samples, output_dir / "qa_sheet.jpg")
        events_path = output_dir / "events.json"
        events_path.write_text(
            json.dumps({
                "source": "raw_video_dropin",
                "raw_file": str(raw_video_path),
                "winner": winner_name or "VIDEO_ENDING",
                "total_parts": total_parts,
                "parts": parts_meta,
            }, indent=2),
            encoding="utf-8",
        )

        # Cleanup temp files
        for f in tmp_dir.glob("*"):
            f.unlink(missing_ok=True)
        try:
            tmp_dir.rmdir()
        except Exception:
            pass

        return HarnessResult(
            ok=True,
            winner=winner_name or "DECIDED_IN_CLIP",
            seed=0,
            total_duration=round(sum(p["duration"] for p in parts_meta), 2),
            parts=parts_meta,
            qa_sheet_path=str(qa_sheet),
            events_path=str(events_path),
        )
    except Exception as exc:
        return HarnessResult(ok=False, error=str(exc))
