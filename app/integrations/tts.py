from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

# Curated built-in voice catalogs split cleanly by language (Vietnamese & English)
VOICE_CATALOG: dict[str, dict[str, list[dict[str, str]]]] = {
    "elevenlabs": {
        "vi": [
            {"id": "21m00Tcm4TlvDq8ikWAM", "name": "Rachel · Nữ truyền cảm (Multilingual v2)", "gender": "female"},
            {"id": "pNInz6obpgDQGcFmaJgB", "name": "Adam · Nam trầm kể chuyện (Multilingual v2)", "gender": "male"},
            {"id": "EXAVITQu4vr4xnSDxMaL", "name": "Sarah · Nữ tự nhiên, rõ chữ (Multilingual v2)", "gender": "female"},
            {"id": "TX3LPaxmHKxFdv7VOQHJ", "name": "Liam · Nam năng động review (Multilingual v2)", "gender": "male"},
            {"id": "XrExE9yKIg1WjnnlVkGX", "name": "Matilda · Nữ ấm áp storytelling (Multilingual v2)", "gender": "female"},
        ],
        "en": [
            {"id": "pNInz6obpgDQGcFmaJgB", "name": "Adam · Deep Viral Narrator (US Male)", "gender": "male"},
            {"id": "21m00Tcm4TlvDq8ikWAM", "name": "Rachel · Crisp Storytelling (US Female)", "gender": "female"},
            {"id": "TX3LPaxmHKxFdv7VOQHJ", "name": "Liam · High-Energy Shorts (US Male)", "gender": "male"},
            {"id": "EXAVITQu4vr4xnSDxMaL", "name": "Sarah · Warm Documentary (US Female)", "gender": "female"},
            {"id": "N2lVS1w4EtoT3dr4eOWO", "name": "Callum · Dramatic Trailer (UK Male)", "gender": "male"},
        ],
    },
    "edge_tts": {
        "vi": [
            {"id": "vi-VN-HoaiMyNeural", "name": "Hoài My · Nữ Việt tự nhiên (Neural)", "gender": "female"},
            {"id": "vi-VN-NamMinhNeural", "name": "Nam Minh · Nam Việt rõ chữ (Neural)", "gender": "male"},
        ],
        "en": [
            {"id": "en-US-AndrewNeural", "name": "Andrew · US Male Storytelling (Neural)", "gender": "male"},
            {"id": "en-US-AriaNeural", "name": "Aria · US Female Expressive (Neural)", "gender": "female"},
            {"id": "en-US-GuyNeural", "name": "Guy · US Male Energetic (Neural)", "gender": "male"},
            {"id": "en-US-JennyNeural", "name": "Jenny · US Female Clear (Neural)", "gender": "female"},
            {"id": "en-GB-RyanNeural", "name": "Ryan · UK Male Narrator (Neural)", "gender": "male"},
            {"id": "en-GB-SoniaNeural", "name": "Sonia · UK Female Crisp (Neural)", "gender": "female"},
        ],
    },
    "local_http": {
        "vi": [
            {"id": "vi_female", "name": "Local Voice VI Female (Kokoro / Piper / VieNeu-TTS)", "gender": "female"},
            {"id": "vi_male", "name": "Local Voice VI Male (Kokoro / Piper / VieNeu-TTS)", "gender": "male"},
        ],
        "en": [
            {"id": "af_heart", "name": "af_heart · Kokoro US Female", "gender": "female"},
            {"id": "am_michael", "name": "am_michael · Kokoro US Male", "gender": "male"},
            {"id": "bm_george", "name": "bm_george · Kokoro UK Male", "gender": "male"},
            {"id": "alloy", "name": "alloy · OpenAI-Compatible Default", "gender": "neutral"},
        ],
    },
    "local_offline": {
        "vi": [
            {"id": "vi", "name": "Offline Tiếng Việt (Piper / espeak-ng)", "gender": "neutral"},
        ],
        "en": [
            {"id": "en-us", "name": "Offline English US (Piper / espeak-ng)", "gender": "neutral"},
            {"id": "en-gb", "name": "Offline English UK (Piper / espeak-ng)", "gender": "neutral"},
        ],
    },
}


@dataclass
class TTSResult:
    audio_path: Path
    duration: float
    srt_path: Path
    provider: str
    voice_id: str
    language: str


def _run_ff(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg/FFprobe error ({proc.returncode}): {proc.stderr[-700:]}")
    return proc.stdout


def probe_duration(media_path: Path) -> float:
    out = _run_ff([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "json",
        str(media_path),
    ])
    data = json.loads(out or "{}")
    dur = float((data.get("format") or {}).get("duration") or 0.0)
    return max(0.2, dur)


def _fmt_srt_time(seconds: float) -> str:
    sec = max(0.0, float(seconds))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    ms = int(round((sec - int(sec)) * 1000))
    if ms >= 1000:
        ms = 999
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _split_subtitle_chunks(text: str, max_chars: int = 34) -> list[str]:
    """Split narration script into short punchy 1-2 line vertical video caption chunks."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return []
    raw_sentences = re.split(r"(?<=[.!?;:…\n])\s+", cleaned)
    chunks: list[str] = []
    for sent in raw_sentences:
        s = sent.strip()
        if not s:
            continue
        if len(s) <= max_chars:
            chunks.append(s)
            continue
        # Split long sentences on commas first, then word count
        sub_parts = [p.strip() for p in re.split(r"(?<=[,])\s+", s) if p.strip()]
        for part in sub_parts:
            if len(part) <= max_chars:
                chunks.append(part)
                continue
            words = part.split()
            cur = ""
            for w in words:
                cand = f"{cur} {w}".strip()
                if len(cand) <= max_chars:
                    cur = cand
                else:
                    if cur:
                        chunks.append(cur)
                    cur = w
            if cur:
                chunks.append(cur)
    return chunks or [cleaned[:max_chars]]


def write_proportional_srt(text: str, total_duration: float, srt_path: Path) -> Path:
    chunks = _split_subtitle_chunks(text, max_chars=34)
    if not chunks:
        srt_path.write_text("", encoding="utf-8")
        return srt_path
    weights = [max(4, len(c)) for c in chunks]
    total_w = float(sum(weights))
    cur_t = 0.0
    lines: list[str] = []
    for idx, (chunk, w) in enumerate(zip(chunks, weights), start=1):
        seg_dur = total_duration * (w / total_w)
        t0 = cur_t
        t1 = min(total_duration, cur_t + max(0.35, seg_dur))
        cur_t = t1
        lines.append(f"{idx}\n{_fmt_srt_time(t0)} --> {_fmt_srt_time(t1)}\n{chunk}\n")
    srt_path.write_text("\n".join(lines), encoding="utf-8")
    return srt_path


def list_elevenlabs_voices(api_key: str) -> list[dict[str, Any]]:
    key = (api_key or os.getenv("ELEVENLABS_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("Chưa nhập ElevenLabs API Key.")
    with httpx.Client(timeout=20.0) as client:
        r = client.get(
            "https://api.elevenlabs.io/v1/voices",
            headers={"xi-api-key": key, "Accept": "application/json"},
        )
        r.raise_for_status()
        data = r.json()
    voices = []
    for v in data.get("voices") or []:
        labels = v.get("labels") or {}
        accent = labels.get("accent") or labels.get("language") or ""
        desc = " · ".join(x for x in [labels.get("gender"), accent, labels.get("use_case")] if x)
        voices.append({
            "id": v.get("voice_id", ""),
            "name": f"{v.get('name', 'Voice')}{' (' + desc + ')' if desc else ''}",
            "category": v.get("category", "premade"),
            "preview_url": v.get("preview_url") or "",
        })
    return voices


def _synthesize_elevenlabs(
    text: str,
    voice_id: str,
    out_mp3: Path,
    api_key: str,
    model_id: str = "eleven_multilingual_v2",
    stability: float = 0.5,
    similarity_boost: float = 0.75,
    speed: float = 1.0,
) -> Path:
    key = (api_key or os.getenv("ELEVENLABS_API_KEY") or "").strip()
    if not key:
        raise RuntimeError(
            "Thiếu ElevenLabs API Key. Hãy nhập trong Cài đặt → Giọng đọc TTS (hoặc biến môi trường ELEVENLABS_API_KEY)."
        )
    vid = (voice_id or "21m00Tcm4TlvDq8ikWAM").strip()
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{vid}"
    payload: dict[str, Any] = {
        "text": text,
        "model_id": (model_id or "eleven_multilingual_v2").strip(),
        "voice_settings": {
            "stability": max(0.0, min(1.0, float(stability))),
            "similarity_boost": max(0.0, min(1.0, float(similarity_boost))),
            "speed": max(0.7, min(1.2, float(speed))),
        },
    }
    headers = {
        "xi-api-key": key,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=120.0) as client:
        resp = client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            detail = resp.text[:320]
            raise RuntimeError(f"ElevenLabs API lỗi ({resp.status_code}): {detail}")
        out_mp3.write_bytes(resp.content)
    return out_mp3


def _synthesize_edge_tts(
    text: str,
    voice_id: str,
    language: str,
    out_mp3: Path,
    srt_path: Path,
    speed: float = 1.0,
) -> tuple[Path, bool]:
    try:
        import edge_tts  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Chưa cài gói `edge-tts`. Chạy `pip install edge-tts` (hoặc chọn Local HTTP / Offline TTS)."
        ) from exc

    default_v = "vi-VN-HoaiMyNeural" if language == "vi" else "en-US-AndrewNeural"
    vid = (voice_id or default_v).strip()
    pct = int(round((max(0.65, min(1.5, float(speed))) - 1.0) * 100))
    rate_str = f"{pct:+d}%"

    async def _run() -> list[tuple[float, float, str]]:
        comm = edge_tts.Communicate(text=text, voice=vid, rate=rate_str)
        boundaries: list[tuple[float, float, str]] = []
        out_mp3.parent.mkdir(parents=True, exist_ok=True)
        with out_mp3.open("wb") as audio_f:
            async for chunk in comm.stream():
                ctype = chunk.get("type")
                if ctype == "audio":
                    audio_f.write(chunk["data"])
                elif ctype in ("WordBoundary", "SentenceBoundary"):
                    off_s = float(chunk.get("offset", 0)) / 10_000_000.0
                    dur_s = float(chunk.get("duration", 0)) / 10_000_000.0
                    txt = str(chunk.get("text") or "").strip()
                    if txt:
                        boundaries.append((off_s, off_s + max(0.15, dur_s), txt))
        return boundaries

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        # Run inside a fresh thread so FastAPI async endpoints never deadlock
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            boundaries = pool.submit(lambda: asyncio.run(_run())).result(timeout=120)
    else:
        boundaries = asyncio.run(_run())

    if not out_mp3.exists() or out_mp3.stat().st_size < 200:
        raise RuntimeError(f"Edge TTS không tạo được âm thanh cho giọng '{vid}'.")

    # Group word boundaries into readable 4-7 word caption segments (~34 chars)
    if boundaries:
        grouped: list[tuple[float, float, str]] = []
        buf_words: list[str] = []
        buf_start = boundaries[0][0]
        buf_end = boundaries[0][1]
        for t0, t1, w in boundaries:
            cand = " ".join(buf_words + [w])
            if buf_words and (len(cand) > 34 or (t0 - buf_end) > 0.45):
                grouped.append((buf_start, max(buf_end, buf_start + 0.3), " ".join(buf_words)))
                buf_words = [w]
                buf_start = t0
                buf_end = t1
            else:
                if not buf_words:
                    buf_start = t0
                buf_words.append(w)
                buf_end = max(buf_end, t1)
        if buf_words:
            grouped.append((buf_start, max(buf_end, buf_start + 0.3), " ".join(buf_words)))

        srt_lines = [
            f"{i}\n{_fmt_srt_time(s0)} --> {_fmt_srt_time(s1)}\n{txt}\n"
            for i, (s0, s1, txt) in enumerate(grouped, start=1)
        ]
        srt_path.write_text("\n".join(srt_lines), encoding="utf-8")
        return out_mp3, True

    return out_mp3, False


def _synthesize_local_http(
    text: str,
    voice_id: str,
    out_mp3: Path,
    endpoint_url: str,
    api_key: str = "",
    speed: float = 1.0,
) -> Path:
    url = (endpoint_url or os.getenv("LOCAL_TTS_URL") or "http://127.0.0.1:8880/v1/audio/speech").strip()
    headers = {"Content-Type": "application/json", "Accept": "audio/mpeg, audio/wav, */*"}
    tok = (api_key or os.getenv("LOCAL_TTS_API_KEY") or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    payload = {
        "model": "kokoro",
        "input": text,
        "text": text,
        "voice": voice_id or "alloy",
        "speed": max(0.6, min(1.6, float(speed))),
        "response_format": "mp3",
    }
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=120.0, follow_redirects=True) as client:
        resp = client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"Local TTS HTTP lỗi ({resp.status_code}): {resp.text[:280]}")
        ctype = (resp.headers.get("content-type") or "").lower()
        if "wav" in ctype or resp.content[:4] == b"RIFF":
            tmp_wav = out_mp3.with_suffix(".tmp.wav")
            tmp_wav.write_bytes(resp.content)
            _run_ff([
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(tmp_wav), "-c:a", "libmp3lame", "-b:a", "192k", str(out_mp3),
            ])
            tmp_wav.unlink(missing_ok=True)
        else:
            out_mp3.write_bytes(resp.content)
    return out_mp3


def _synthesize_local_offline(
    text: str,
    voice_id: str,
    language: str,
    out_mp3: Path,
    speed: float = 1.0,
) -> Path:
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = out_mp3.with_suffix(".offline.wav")

    # 1. Try Piper CLI if installed and a matching model path is provided
    piper_bin = shutil.which("piper")
    if piper_bin and voice_id and Path(voice_id).exists():
        proc = subprocess.run(
            [piper_bin, "--model", voice_id, "--output_file", str(tmp_wav)],
            input=text,
            text=True,
            capture_output=True,
        )
        if proc.returncode == 0 and tmp_wav.exists():
            _run_ff([
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(tmp_wav), "-c:a", "libmp3lame", "-b:a", "192k", str(out_mp3),
            ])
            tmp_wav.unlink(missing_ok=True)
            return out_mp3

    # 2. Try espeak-ng / espeak (Linux & Docker)
    espeak_bin = shutil.which("espeak-ng") or shutil.which("espeak")
    if espeak_bin:
        lang_code = "vi" if language == "vi" else (voice_id if voice_id in ("en-us", "en-gb") else "en-us")
        wpm = int(round(160 * max(0.65, min(1.5, float(speed)))))
        proc = subprocess.run(
            [espeak_bin, "-v", lang_code, "-s", str(wpm), "-w", str(tmp_wav), text],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and tmp_wav.exists():
            _run_ff([
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(tmp_wav), "-c:a", "libmp3lame", "-b:a", "192k", str(out_mp3),
            ])
            tmp_wav.unlink(missing_ok=True)
            return out_mp3

    # 3. Try macOS `say`
    say_bin = shutil.which("say")
    if say_bin:
        tmp_aiff = out_mp3.with_suffix(".aiff")
        cmd = [say_bin, "-o", str(tmp_aiff)]
        if language == "vi":
            cmd += ["-v", "Linh"]
        cmd.append(text)
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0 and tmp_aiff.exists():
            _run_ff([
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(tmp_aiff), "-c:a", "libmp3lame", "-b:a", "192k", str(out_mp3),
            ])
            tmp_aiff.unlink(missing_ok=True)
            return out_mp3

    raise RuntimeError(
        "Không tìm thấy bộ TTS offline (piper / espeak-ng / say) trên máy chủ này. "
        "Hãy chọn Edge Neural TTS (miễn phí), Local HTTP TTS hoặc ElevenLabs API."
    )


def synthesize_speech(
    text: str,
    output_dir: Path,
    language: str = "vi",
    tts_provider: str = "edge_tts",
    voice_id: str = "",
    settings: dict[str, Any] | None = None,
    speed: float = 1.0,
    stability: float = 0.5,
    similarity_boost: float = 0.75,
    model_id: str = "",
    filename_stem: str = "voiceover",
) -> TTSResult:
    """
    Unified speech synthesis supporting ElevenLabs API and 3 Local TTS modes:
      - `elevenlabs`: ElevenLabs REST API
      - `edge_tts`: Free high-quality Microsoft Edge Neural voices (VI & EN) with timed SRT
      - `local_http`: Self-hosted OpenAI-compatible TTS server (Kokoro / Piper / F5-TTS / VieNeu-TTS)
      - `local_offline`: Offline CLI fallback (piper / espeak-ng / macOS say)
    """
    clean_text = (text or "").strip()
    if not clean_text:
        raise RuntimeError("Lời thoại giọng đọc đang trống.")

    lang = "vi" if str(language or "").lower().startswith("vi") else "en"
    prov = (tts_provider or "edge_tts").strip().lower()
    cfg = settings or {}
    output_dir.mkdir(parents=True, exist_ok=True)
    out_mp3 = output_dir / f"{filename_stem}.mp3"
    srt_path = output_dir / f"{filename_stem}.srt"

    if prov == "local_tts":
        prov = str(cfg.get("local_tts_mode") or "edge_tts").strip().lower()

    has_exact_srt = False
    if prov == "elevenlabs":
        vid = voice_id or cfg.get(f"elevenlabs_voice_{lang}") or ("21m00Tcm4TlvDq8ikWAM" if lang == "vi" else "pNInz6obpgDQGcFmaJgB")
        _synthesize_elevenlabs(
            text=clean_text,
            voice_id=vid,
            out_mp3=out_mp3,
            api_key=str(cfg.get("elevenlabs_api_key") or ""),
            model_id=model_id or str(cfg.get("elevenlabs_model_id") or "eleven_multilingual_v2"),
            stability=stability,
            similarity_boost=similarity_boost,
            speed=speed,
        )
    elif prov == "local_http":
        vid = voice_id or cfg.get(f"local_tts_voice_{lang}") or ("vi_female" if lang == "vi" else "af_heart")
        _synthesize_local_http(
            text=clean_text,
            voice_id=vid,
            out_mp3=out_mp3,
            endpoint_url=str(cfg.get("local_tts_url") or ""),
            api_key=str(cfg.get("local_tts_api_key") or ""),
            speed=speed,
        )
    elif prov == "local_offline":
        vid = voice_id or ("vi" if lang == "vi" else "en-us")
        _synthesize_local_offline(
            text=clean_text,
            voice_id=vid,
            language=lang,
            out_mp3=out_mp3,
            speed=speed,
        )
    else:
        prov = "edge_tts"
        vid = voice_id or cfg.get(f"local_tts_voice_{lang}") or ("vi-VN-HoaiMyNeural" if lang == "vi" else "en-US-AndrewNeural")
        try:
            _, has_exact_srt = _synthesize_edge_tts(
                text=clean_text,
                voice_id=vid,
                language=lang,
                out_mp3=out_mp3,
                srt_path=srt_path,
                speed=speed,
            )
        except Exception as edge_err:
            # Graceful fallback to offline espeak-ng if Edge WebSocket is blocked in a restricted sandbox
            if shutil.which("espeak-ng") or shutil.which("espeak"):
                prov = "local_offline"
                vid = "vi" if lang == "vi" else "en-us"
                _synthesize_local_offline(clean_text, vid, lang, out_mp3, speed=speed)
            else:
                raise edge_err

    dur = probe_duration(out_mp3)
    if not has_exact_srt or not srt_path.exists() or srt_path.stat().st_size == 0:
        write_proportional_srt(clean_text, dur, srt_path)

    return TTSResult(
        audio_path=out_mp3,
        duration=round(dur, 2),
        srt_path=srt_path,
        provider=prov,
        voice_id=vid,
        language=lang,
    )


def build_kenburns_video_from_images(
    image_paths: list[str],
    target_duration: float,
    out_mp4: Path,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    log_cb: Callable[[str], None] | None = None,
) -> Path:
    """
    Create a crisp 9:16 1080x1920 vertical video with smooth Ken Burns zoom/pan motion
    from 1..N storyboard/reference images, sized cleanly to `target_duration`.
    """
    log = log_cb or (lambda _m: None)
    valid = [Path(p) for p in image_paths if p and Path(p).exists()]
    if not valid:
        raise RuntimeError("Cần ít nhất 1 ảnh minh họa hoặc 1 file video .mp4 để dựng video giọng đọc.")

    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = out_mp4.parent / "_kb_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    total_dur = max(3.0, float(target_duration) + 0.6)
    per_img = max(2.2, total_dur / len(valid))
    seg_files: list[Path] = []

    try:
        for idx, img_p in enumerate(valid):
            seg_out = tmp_dir / f"kb_{idx:02d}.mp4"
            frames = max(int(per_img * fps), fps * 2)
            # Alternate gentle zoom-in / zoom-out with blurred pillarbox fill so any aspect ratio looks clean
            if idx % 2 == 0:
                z_expr = "min(zoom+0.0007,1.12)"
            else:
                z_expr = "if(lte(on,1),1.12,max(1.0,zoom-0.0007))"

            vf = (
                f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},"
                f"zoompan=z='{z_expr}':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={width}x{height}:fps={fps},"
                f"format=yuv420p"
            )
            log(f"Rendering Ken Burns scene {idx + 1}/{len(valid)} ({per_img:.1f}s)...")
            _run_ff([
                "ffmpeg", "-y", "-loglevel", "error",
                "-loop", "1", "-i", str(img_p),
                "-t", f"{per_img:.3f}",
                "-vf", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                "-an",
                str(seg_out),
            ])
            seg_files.append(seg_out)

        if len(seg_files) == 1:
            shutil.copy2(seg_files[0], out_mp4)
        else:
            concat_txt = tmp_dir / "concat.txt"
            concat_txt.write_text(
                "\n".join(f"file '{p.as_posix()}'" for p in seg_files) + "\n",
                encoding="utf-8",
            )
            _run_ff([
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                "-c", "copy", "-movflags", "+faststart",
                str(out_mp4),
            ])
        return out_mp4
    finally:
        for f in tmp_dir.glob("*"):
            f.unlink(missing_ok=True)
        try:
            tmp_dir.rmdir()
        except Exception:
            pass


def _escape_ff_sub_path(p: Path) -> str:
    s = p.resolve().as_posix()
    return s.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def dub_video_with_voiceover(
    base_video_path: Path,
    voice_audio_path: Path,
    out_mp4: Path,
    srt_path: Path | None = None,
    burn_subtitles: bool = True,
    bgm_volume: float = 0.16,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    log_cb: Callable[[str], None] | None = None,
    preserve_cut: bool = False,
) -> Path:
    """
    Combine base visual video + synthesized voiceover audio (+ optional burned Safe-Zone subtitles):
      - Automatically aligns duration to cover the full voiceover cleanly (loops base video if shorter).
      - Mixes original video audio ducked to `bgm_volume` (0.0 disables original audio) beneath crisp narration.
      - Burns legible UTF-8 subtitles (full Vietnamese diacritics via DejaVu Sans) inside 9:16 Safe-Zone.
    """
    log = log_cb or (lambda _m: None)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    # Probe base video & voiceover duration
    v_info_raw = _run_ff([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration:stream=codec_type,width,height",
        "-of", "json",
        str(base_video_path),
    ])
    v_data = json.loads(v_info_raw or "{}")
    streams = v_data.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    v_dur = float((v_data.get("format") or {}).get("duration") or 0.0)
    vo_dur = probe_duration(voice_audio_path)
    target_dur = max(vo_dur + 0.45, min(v_dur, vo_dur + 1.2) if v_dur >= vo_dur else vo_dur + 0.45)

    # Video filter: 9:16 normalize + optional Safe-Zone burned subtitles
    vw = int((v_stream or {}).get("width") or width)
    vh = int((v_stream or {}).get("height") or height)
    if vh >= vw:
        v_chain = f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps={fps},format=yuv420p"
    else:
        v_chain = (
            f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},boxblur=24:5[bg];"
            f"[0:v]scale={width}:-2:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,fps={fps},format=yuv420p"
        )

    tempo = 1.0
    if preserve_cut:
        if not v_stream or v_dur <= 0 or vo_dur <= 0:
            raise ValueError("Bản hình hoặc giọng đọc không hợp lệ.")
        target_dur = vo_dur + 0.45
        tempo = v_dur / target_dur
        if not 0.85 <= tempo <= 1.18:
            raise ValueError(f"Hình {v_dur:.1f}s, giọng {vo_dur:.1f}s. "
                             "Điều chỉnh tốc độ đọc hoặc độ dài lời kể để giữ trọn đoạn kết.")
        v_chain += f",setpts=(PTS-STARTPTS)/{tempo:.8f},fps={fps},tpad=stop_mode=clone:stop_duration=0.15"

    use_subs = bool(burn_subtitles and srt_path and srt_path.exists() and srt_path.stat().st_size > 4)
    if use_subs and srt_path is not None:
        # Copy SRT into a simple temp path without spaces/colons for rock-solid FFmpeg filter parsing
        with tempfile.NamedTemporaryFile(suffix=".srt", delete=False) as tmp:
            tmp_srt = Path(tmp.name)
        shutil.copy2(srt_path, tmp_srt)
        esc_srt = _escape_ff_sub_path(tmp_srt)
        style = (
            "FontName=DejaVu Sans,FontSize=15,Bold=1,"
            "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BackColour=&H70000000,"
            "BorderStyle=1,Outline=2.2,Shadow=1,Alignment=2,MarginL=28,MarginR=28,MarginV=72"
        )
        v_filter = f"{v_chain},subtitles='{esc_srt}':force_style='{style}'[vout]"
    else:
        tmp_srt = None
        v_filter = f"{v_chain}[vout]"

    # Audio filter: loud clear voiceover + optional ducked original audio
    duck = max(0.0, min(0.8, float(bgm_volume)))
    if a_stream is not None and duck > 0.01:
        a_filter = (
            f"[0:a]atempo={tempo:.8f},volume={duck:.2f},aresample=44100[bgm];"
            f"[1:a]volume=1.18,aresample=44100[vo];"
            f"[bgm][vo]amix=inputs=2:duration=longest:dropout_transition=2,alimiter=limit=0.95[aout]"
        )
    else:
        a_filter = "[1:a]volume=1.15,aresample=44100,alimiter=limit=0.95[aout]"

    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if not preserve_cut and v_dur > 0.2 and v_dur + 0.1 < target_dur:
        cmd += ["-stream_loop", "-1"]
    cmd += [
        "-i", str(base_video_path),
        "-i", str(voice_audio_path),
        "-t", f"{target_dur:.3f}",
        "-filter_complex", f"{v_filter};{a_filter}",
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    log(f"Mixing voiceover ({vo_dur:.1f}s) + {'subtitles + ' if use_subs else ''}video -> {out_mp4.name}...")
    try:
        _run_ff(cmd)
    except Exception:
        # Fallback if FFmpeg build lacks libass `subtitles` filter: retry cleanly without burned subtitles
        if use_subs and not preserve_cut:
            log("Subtitles filter unavailable in FFmpeg build — retrying voiceover mix without burned SRT.")
            cmd_no_sub = ["ffmpeg", "-y", "-loglevel", "error"]
            if not preserve_cut and v_dur > 0.2 and v_dur + 0.1 < target_dur:
                cmd_no_sub += ["-stream_loop", "-1"]
            cmd_no_sub += [
                "-i", str(base_video_path),
                "-i", str(voice_audio_path),
                "-t", f"{target_dur:.3f}",
                "-filter_complex", f"{v_chain}[vout];{a_filter}",
                "-map", "[vout]", "-map", "[aout]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
                "-movflags", "+faststart",
                str(out_mp4),
            ]
            _run_ff(cmd_no_sub)
        else:
            raise
    finally:
        if tmp_srt is not None:
            tmp_srt.unlink(missing_ok=True)

    return out_mp4
