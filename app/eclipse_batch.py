"""One-time production order. Both cuts require review. No publishing targets."""
import json
import os

from app import db

BATCH = "batch_5d26a780ef"
MASTER = "job_b94ae72df0"
DUB = "job_347a528b1e"
BRIEF = """Vertical photoreal science short, no dialogue, lettering or narration. 0-2s: an enormous sharply cratered full Moon hangs over a dark pine ridge. A curved shadow sweeps rapidly across it, revealing deep copper red in eclipse time lapse. Low resonant pulse. 2-6s: match cut to an orbital side view, white Sun far left, Earth in center, Moon traveling into Earth's shadow on the right. 6-10s: push toward Earth's night side, a razor-thin orange atmospheric ring against black space fills the frame. Quiet rising strings.

Vertical photoreal science short, no dialogue, lettering or narration. 0-4s: start on Earth's dark disk edged by a razor-thin orange atmospheric ring. Track along the curved limb as white sunlight from the left grazes the atmosphere, blue light scatters outward, warm red rays refract slightly inward behind Earth. 4-7s: follow the red light to the right onto detailed lunar craters. 7-10s: pull back into a telephoto view of a huge copper-red Moon above the dark pine ridge. Resolve the strings on a single soft bell. Hold the final composition for half a second."""
SCRIPT = """Vì sao Mặt Trăng bỗng đỏ như máu? Khi nguyệt thực toàn phần, Trái Đất chắn ánh sáng trực tiếp từ Mặt Trời. Nhưng một phần ánh sáng vẫn đi qua khí quyển.
Ánh sáng xanh bị tán xạ mạnh hơn. Ánh sáng đỏ lại được bẻ cong vào vùng bóng tối, chiếu lên Mặt Trăng. Đó cũng là sắc đỏ ta thấy lúc hoàng hôn."""


def enqueue_once():
    now = db.utc_now()
    with db.get_conn(immediate=True) as conn:
        claimed = conn.execute(
            "INSERT INTO app_settings(key,value) VALUES (?,?) ON CONFLICT(key) DO NOTHING",
            ("order_" + BATCH, now))
        if not claimed.rowcount:
            return False
        conn.execute("INSERT INTO batches(id,name,status,created_at) VALUES (?,?,?,?)",
                     (BATCH, "Nguyệt thực · So sánh hai bản", "RUNNING", now))
        for jid, label, mode, status, kind, parent in [
            (MASTER, "Không lời", "muse_hook", "QUEUED", "silent_game", None),
            (DUB, "Giọng Việt", "voiceover_direct", "AWAITING_VIDEO", "voiceover", MASTER),
        ]:
            config = {"genre": "science"}
            if parent:
                config.update(visual_mode="muse_master", tts_provider="elevenlabs",
                              model_id="eleven_v3", burn_subtitles=True, bgm_volume=0.17)
            conn.execute("""INSERT INTO jobs(id,batch_id,title,brief,max_part_sec,status,
                source_mode,source_provider,video_type,language,voice_script,voice_config_json,
                duration_target_seconds,source_clip_budget,parent_job_id,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (jid, BATCH, "Vì sao Mặt Trăng đỏ? · " + label, BRIEF, 30 if parent else 20,
                 status, mode, "muse_hook" if not parent else "src_antigravity", kind, "vi",
                 SCRIPT, json.dumps(config), 20, 2, parent, now, now))
    return True


def release_voice(job_id):
    if job_id != MASTER:
        return
    from app import pipeline
    with db.get_conn(immediate=True) as conn:
        row = conn.fetchone("""SELECT m.attempt,p.gdrive_file_id,d.voice_config_json
            FROM jobs m JOIN video_parts p ON p.job_id=m.id JOIN jobs d ON d.parent_job_id=m.id
            WHERE m.id=? AND d.id=? AND d.status='AWAITING_VIDEO' AND m.qa_passed=1
            AND m.status='PENDING_APPROVAL' AND p.total_parts=1""", (MASTER, DUB))
        if not row or not row["gdrive_file_id"]:
            return
        config = json.loads(row["voice_config_json"])
        config.update(master_job=MASTER, master_file=row["gdrive_file_id"], master_attempt=row["attempt"])
        if not conn.execute("""UPDATE jobs SET status='QUEUED',voice_config_json=?,updated_at=?
                WHERE id=? AND status='AWAITING_VIDEO'""",
                (json.dumps(config), db.utc_now(), DUB)).rowcount:
            return
    pipeline.run_voiceover_job_async(DUB)


def on_deploy():
    if os.getenv("RENDER_EXTERNAL_HOSTNAME") != "videogen-studio.onrender.com" or not db.IS_POSTGRES:
        return
    if db.utc_now()[:10] <= "2026-12-19":
        enqueue_once()
    release_voice(MASTER)
