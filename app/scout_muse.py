"""Use VideoGen's ordered ten-second Muse clips as Scout's picture track."""
import json
import re
import time

import httpx

from app.remote_worker import _build_client, _get_base_url
from app.scout import save
from app.scout_sync import payload
from app.video_sdk.video_post import probe_media


def arrange(track, groups):
    if (not 1 <= len(groups) <= 6 or any(type(n) is not int or n < 1 for n in groups)
            or sum(groups) != len(track)):
        raise ValueError("muse_groups must partition the narration into 1-6 clips")
    index = 0
    for i, count in enumerate(groups):
        lines = track[index:index + count]
        gap = (10 - sum(line["duration"] for line in lines)) / (count + 1)
        if gap < .08:
            raise ValueError(f"Shorten the narration for Muse clip {i+1}")
        start = 10 * i + min(.35, gap)
        for line in lines:
            line["start"] = round(start, 3)
            start += line["duration"] + gap
        index += count
    return 10 * len(groups)


def prompts(board, groups):
    chunks = []
    index = 0
    for i, count in enumerate(groups):
        beats = []
        for cue in board[index:index+count]:
            visual = " ".join(cue["visual"].split())
            beats.append(f"{cue['start']-10*i:.1f}s: {visual}.")
        chunks.append("Vertical 9:16 photoreal cinematic footage, natural motion, clean frame, "
                      "no text or dialogue. " + " ".join(beats))
        index += count
    return "\n\n".join(chunks)


def submit(client, day, title, brief, seconds):
    name = "Scout · Muse · " + title
    jobs = client.get("/api/jobs").raise_for_status().json()["jobs"]
    job = next((j for j in jobs if j["source_mode"] == "muse_hook" and
                j["title"] == name and j["brief"] == brief), None)
    if job is None:
        batch = client.post("/api/batches", json={"name": name}).raise_for_status().json()
        job = client.post("/api/jobs", data=dict(batch_id=batch["id"], title=name,
            brief=brief, source_provider="muse_hook", duration_mode="exact",
            max_part_sec=seconds, duration_target_seconds=seconds, platforms_json="[]",
            target_account_ids_json="[]")).raise_for_status().json()
    save(day / "muse.json", dict(job_id=job["id"], brief=brief))
    return job["id"]

def picture(day, title, board, groups, seconds, wait, existing=None):
    brief = prompts(board, groups)
    path = day / "muse.json"
    daily = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", day.name))
    with _build_client(_get_base_url(None), None, None, None) as client:
        if existing:
            if not re.fullmatch(r"job_[a-zA-Z0-9_]+", existing):
                raise ValueError("Invalid Muse master ID")
            jid = existing
        elif path.exists():
            order = json.loads(path.read_text(encoding="utf8"))
            if order["brief"] != brief:
                raise ValueError("Storyboard changed after Muse submission")
            jid = order["job_id"]
        else:
            jid = submit(client, day, title, brief, seconds)
        if daily:
            client.put("/api/scout/runs/" + day.name, json=payload(day, "MUSE")).raise_for_status()
        deadline = time.monotonic() + wait
        while True:
            try:
                job = client.get("/api/jobs/" + jid).raise_for_status().json()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(15)
                continue
            if job["source_mode"] != "muse_hook" or (not existing and job["brief"] != brief):
                raise ValueError("Unexpected source or revised Muse brief")
            qa = (job.get("qa_report") or {}).get("technical_status")
            print(jid, job["status"], qa, flush=True)
            if job["status"] in ("PENDING_APPROVAL", "APPROVED") and qa == "PASS":
                break
            if job["status"] in ("FAILED", "REJECTED", "QA_FAILED") or qa in ("FAIL", "ERROR"):
                raise RuntimeError(f"Muse {jid} needs review")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Muse {jid} pending. Resume this folder without resubmitting.")
            time.sleep(min(30, max(0, deadline - time.monotonic())))
        part, = job["parts"]
        if not part.get("gdrive_file_id") or not part.get("video_url"):
            raise ValueError("Missing verified Muse master")
        dest = day / "composition" / "muse.mp4"
        tmp = dest.with_suffix(".tmp.mp4")
        try:
            with client.stream("GET", "/api/parts/" + part["id"] + "/stream") as response:
                response.raise_for_status()
                with tmp.open("wb") as f:
                    for chunk in response.iter_bytes():
                        f.write(chunk)
            info = probe_media(tmp)
            if abs(info["duration"] - seconds) > .3 or abs(info["width"]/info["height"] - 9/16) > .02:
                raise ValueError("Unexpected Muse duration or aspect ratio")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
        save(path, dict(job_id=jid, brief=job["brief"], file_id=part["gdrive_file_id"],
                        attempt=job["attempt"], reused=bool(existing)))
        if daily:
            client.put("/api/scout/runs/" + day.name, json=payload(day, "RENDERING")).raise_for_status()
    return f"""<video id="master" class="clip" muted data-volume="0" data-track-index="0"
        data-start="0" data-duration="{seconds}" src="muse.mp4"
        style="position:absolute;width:1080px;height:1920px;object-fit:cover"></video>
        <div style="position:absolute;inset:0;background:linear-gradient(transparent 54%,#000b 81%,#0004)"></div>
        <div id="series" style="position:absolute;top:180px;left:80px;color:var(--color-accent);
        font:bold 36px Arial;background:#061525bb;padding:15px 24px;border-radius:12px">GIẢI MÃ</div>
        <script>tl.from("#series",{{x:-80,opacity:0,duration:.45}},0)</script>"""
