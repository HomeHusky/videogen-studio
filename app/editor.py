"""Compose a review copy without changing the worker's source or publishing it."""
import base64
import hashlib
import json
import random
import subprocess
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app import db
from app.integrations import tts
from app.integrations.gdrive import upload_job_to_gdrive
from app.muse_qa import inspect_video


def release(master, fid):
    config = dict(master.get("voice_config") or {})
    if not config.get("board"):
        return
    from app import pipeline
    key = f"{master['id']}:{master['attempt']}:{fid}"
    jid = "job_" + hashlib.sha256(key.encode()).hexdigest()[:20]
    config.update(visual_mode="muse_master", master_file=fid, master_job=master["id"],
                  master_attempt=master["attempt"], auto_cut=True, tts_provider="elevenlabs")
    now = db.utc_now()
    with db.get_conn(immediate=True) as conn:
        created = conn.execute("""INSERT INTO jobs
            (id,batch_id,title,brief,max_part_sec,status,source_mode,video_type,language,
             voice_script,voice_config_json,parent_job_id,platforms_json,target_account_ids_json,created_at,updated_at)
            SELECT ?,batch_id,title || ' · Bản dựng',brief,max_part_sec,'QUEUED','voiceover_direct',
             'voiceover','vi',voice_script,?,id,platforms_json,target_account_ids_json,?,?
            FROM jobs WHERE id=? AND attempt=? AND status='PENDING_APPROVAL' AND qa_passed=1
            AND EXISTS(SELECT 1 FROM video_parts WHERE job_id=? AND gdrive_file_id=?)
            ON CONFLICT(id) DO NOTHING""",
            (jid, json.dumps(config), now, now, master["id"], master["attempt"], master["id"], fid))
        if not created.rowcount:
            return
    pipeline.run_voiceover_job_async(jid)


def label(draw, xy, text, size, color="white"):
    while True:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", size)
        left, top, right, bottom = draw.multiline_textbbox((0, 0), text, font=font, spacing=8)
        if (right-left <= 550 and bottom-top <= 116) or size <= 12:
            break
        size -= 1
    draw.multiline_text(xy, text, font=font, fill=color, anchor="mm", align="center", spacing=8)


def graphic(caption, diagram=False, red=False):
    im = Image.new("RGBA", (720, 1280), "#081225" if diagram else (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    if diagram:
        rng = random.Random(12)
        for _ in range(330):
            d.point((rng.randrange(720), rng.randrange(1280)), fill="#7894ae")
        d.polygon([(268, 578), (452, 578), (360, 1070)], fill="#010511")
        for side in (-1, 1):
            x = 360 + side * 96
            d.line([(x, 330), (x, 578)], fill="#ffe5a0", width=3)
            if red:
                d.line([(x, 578), (360 + side * 24, 864)], fill="#ff6442", width=5)
        for y, radius, color, name in [(310, 101, "#ffca65", "Mặt Trời"),
                                       (578, 91, "#297ec0", "Trái Đất"),
                                       (864, 38, "#d45836" if red else "#293447", "Mặt Trăng")]:
            for r in range(radius, 0, -1):
                shade = .54 + .46 * (1 - r / radius)
                rgb = tuple(int(v * shade) for v in bytes.fromhex(color[1:]))
                d.ellipse((360-r, y-r, 360+r, y+r), fill=rgb)
            d.ellipse((360-radius, y-radius, 360+radius, y+radius), outline=color, width=3)
            label(d, (557, y), name, 23)
        label(d, (360, 137), "Ánh đỏ đi qua khí quyển" if red else "Trái Đất chắn ánh sáng", 34)
        label(d, (360, 960), "Sơ đồ minh họa · Không theo tỉ lệ", 18, "#99b4d6")
    else:
        d.rounded_rectangle((56, 117, 646, 253), radius=24, fill=(5, 14, 30, 218))
        d.rounded_rectangle((56, 146, 63, 224), radius=3, fill="#ffc367")
        label(d, (351, 185), textwrap.fill(caption, 20), 29)
    return im


def title_window(genre, i, count):
    if genre == "ad" and i == count - 1:
        return 6.8, 10
    if genre in ("drama", "story", "comedy", "game", "entertainment"):
        return (0, 2) if i == 0 else None
    if genre in ("history", "recap"):
        return 0, 3.4
    return 0, 2.6


def compose(source, folder, board, script, settings, genre="science"):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-filter_complex_threads", "1",
           "-i", str(source)]
    filters, audio = [], []
    video = "0:v"
    index = 0
    lines = script.splitlines()
    if lines and len(lines) != len(board):
        raise ValueError("Lời kể không khớp storyboard.")
    for i, shot in enumerate(board):
        start = i * 10
        window = title_window(genre, i, len(board))
        layers = [(*window, graphic(shot["caption"]))] if window else []
        if shot["diagram"]:
            if len(board) == 1:
                layers.extend([(3, 5, graphic("", True)), (5, 7, graphic("", True, True))])
            else:
                layers.append((3, 7, graphic("", True, i > 0)))
        for a, b, layer in layers:
            index += 1
            path = folder / f"layer{index}.png"
            layer.save(path)
            cmd.extend(["-threads", "1", "-i", str(path)])
            filters.append(f"[{video}][{index}:v]overlay=enable='gte(t,{start+a})*lt(t,{start+b})'[v{index}]")
            video = f"v{index}"
        if lines:
            voice = tts.synthesize_speech(lines[i], folder, language="vi", settings=settings,
                                          tts_provider="elevenlabs", model_id="eleven_v3",
                                          filename_stem=f"line{i}")
            tempo = max(1, voice.duration / 9.75)
            if tempo > 1.2:
                raise ValueError(f"Lời cảnh {i+1} quá dài. Hãy rút gọn.")
            index += 1
            cmd.extend(["-i", str(voice.audio_path)])
            filters.append(f"[{index}:a]atempo={tempo},adelay={start*1000}:all=1[a{i}]")
            audio.append(f"[a{i}]")
            chunks = tts._split_subtitle_chunks(lines[i], 30)
            unit = voice.duration / tempo / sum(map(len, chunks))
            cursor = start
            for chunk in chunks:
                end = cursor + unit * len(chunk)
                index += 1
                im = Image.new("RGBA", (720, 146))
                draw = ImageDraw.Draw(im)
                draw.rounded_rectangle((55, 0, 645, 145), 18, fill=(0, 0, 0, 180))
                label(draw, (350, 72), textwrap.fill(chunk, 18), 29)
                sub = folder / f"sub{index}.png"
                im.save(sub)
                cmd.extend(["-threads", "1", "-i", str(sub)])
                filters.append(f"[{video}][{index}:v]overlay=0:1000:enable='gte(t,{cursor})*lt(t,{end})'[v{index}]")
                video = f"v{index}"
                cursor = end
    sound = "0:a"
    if audio:
        filters.append("[0:a]volume=0.16[bg]")
        filters.append(f"[bg]{''.join(audio)}amix=inputs={len(audio)+1}:duration=first:normalize=0,alimiter=limit=0.95[mix]")
        sound = "[mix]"
    out = folder / "edit.mp4"
    subprocess.run(cmd + ["-filter_complex", ";".join(filters), "-map", f"[{video}]", "-map", sound,
                         "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                         "-crf", "20", "-maxrate", "1650k", "-bufsize", "3300k", "-c:a", "aac",
                         "-movflags", "+faststart", str(out)], check=True, timeout=600)
    return out


def finish(job, source, folder, settings, batch_name):
    jid = job["id"]
    out = compose(source, folder, job["voice_config"]["board"], job.get("voice_script") or "", settings,
                  job["voice_config"]["genre"])
    report, sheet = inspect_video(out, job["max_part_sec"])
    passed = report["technical_status"] == "PASS"
    preview = db.upsert_video_preview_blob(jid, 1, base64.b64encode(out.read_bytes()).decode())
    sheet_id = db.save_media_blob(base64.b64encode(sheet).decode(), filename="qa_sheet.jpg",
                                 mime_type="image/jpeg", kind="qa_sheet", job_id=jid)
    parts = db.replace_video_parts(jid, [dict(part_index=1, total_parts=1, file_path=preview,
                                              duration=report["duration"], is_final=True)])
    if passed and settings.get("gdrive_enabled") and Path(settings.get("gdrive_token_path") or "").is_file():
        try:
            gd = upload_job_to_gdrive(batch_name, job["title"], [dict(parts[0], file_path=str(out))],
                                      str(out.with_suffix(".jpg")), settings)
            for up in gd["parts"]:
                db.update_video_part_gdrive(up["part_id"], up["file_id"], up["web_link"])
            db.update_job(jid, gdrive_folder_url=gd["folder_url"])
        except Exception as exc:
            db.append_job_log(jid, "GDRIVE_WARN", str(exc))
    db.update_job(jid, status="PENDING_APPROVAL" if passed else "QA_FAILED", qa_passed=int(passed),
                  qa_report=report, qa_sheet_path=f"db://{sheet_id}.jpg", num_parts=1,
                  total_duration=report["duration"])
    return db.get_job(jid)
