"""Build a review-only short from a trusted local agent's artwork and episode plan."""
import argparse
import hashlib
from html import escape
import json
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import sys

from app.config import BASE_DIR
from app.scout import finish
from app.video_sdk.video_post import probe_media

TOOLS = BASE_DIR / ".tools"
BIN = TOOLS / "py/Scripts"
MODULES = TOOLS / "node_modules"
SCRIPTS = BASE_DIR / "scripts"


def run(*args, cwd, timeout=600):
    subprocess.run(args, cwd=cwd, timeout=timeout, check=True)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def analyze(path, dest):
    run(BIN / "rea-video.exe", "decompose", path.resolve(), "-o", dest,
        "--no-vlm", "--no-asr", "--no-stems", "--no-speakers", "--no-ocr",
        "--lang", "en", cwd=dest.parent, timeout=1800)


def reference_shots(day):
    source = day / "reference.mp4"
    if not source.exists():
        previous = sorted(p for p in day.parent.glob("????-??-??/review.mp4")
                          if p.parent.name < day.name)
        if previous:
            source = previous[-1]
        else:
            source = TOOLS / "reel.mp4"
    if source.exists():
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        key = digest.hexdigest()[:20]
        folder = TOOLS / "references" / key
        folder.parent.mkdir(exist_ok=True)
        if not (folder / "breakdown.json").exists():
            analyze(source, folder)
    else:
        raise FileNotFoundError("Place a reference.mp4 in the day's folder before preparing the first cut.")
    return read(folder / "breakdown.json")["shots"]


def timing(shots, track):
    gap = min(.36, max(.12, median(s["duration"] for s in shots) * .035))
    clock = .15
    for cue in track:
        cue["start"] = round(clock, 3)
        clock += cue["duration"] + gap
    return round(clock + .45, 3)


def build(day, prepare=False, wait=1200):
    from app import scout_muse
    plan = read(day / "episode.json")
    out = day / "composition"
    shots = reference_shots(day)
    if not 3 <= len(plan["lines"]) <= 18 or not all(
            isinstance(x, str) and 0 < len(x.strip()) <= 120 for x in plan["lines"]):
        raise ValueError("Expected 3-18 short narration lines")
    if not all(re.fullmatch("#[0-9a-fA-F]{6}", c) for c in plan["palette"].values()):
        raise ValueError("Expected six-digit hex colours")
    run("node", SCRIPTS / "scout_seo.cjs", cwd=day)
    run(BIN / "python.exe", "-X", "utf8", SCRIPTS / "scout_voice.py", day, cwd=day)
    track = read(out / "track.json")
    groups = plan.get("muse_groups")
    total = scout_muse.arrange(track, groups) if groups is not None else timing(shots, track)
    sys.path.insert(0, str(TOOLS / "OpenMontage"))
    try:
        from lib.hyperframes_style_bridge import style_bridge
        from lib.shot_prompt_builder import build_batch_prompts
    finally:
        sys.path.pop(0)
    css, design = style_bridge(dict(name="Scout", identity=dict(
        pace="fast" if shots[0]["duration"] < 5 else "moderate"),
        visual_language=dict(color_palette=plan["palette"])))
    (out / "DESIGN.md").write_text(design, encoding="utf8")
    if len(plan["scenes"]) != len(track) or any(not s.get("description") for s in plan["scenes"]):
        raise ValueError("Expected one visual scene per narration line")
    prompts = build_batch_prompts(plan["scenes"])
    if len(prompts) != len(track):
        raise ValueError("Each narration line needs a visual, not just a transition")
    board = [dict(**cue, visual=prompt["prompt"]) for cue, prompt in zip(track, prompts)]
    (day / "storyboard.json").write_text(json.dumps(dict(
        reference_seconds=[s["duration"] for s in shots], duration=total, scenes=board
    ), ensure_ascii=False, indent=2), encoding="utf8")
    if prepare:
        return day / "storyboard.json"
    style = ";".join(f"{k}:{v}" for k,v in css.items())
    shutil.copyfile(MODULES / "gsap/dist/gsap.min.js", out / "gsap.min.js")
    art = (scout_muse.picture(day, plan["title"], board, groups, total, wait, plan.get("existing_muse"))
           if groups else (day / "art.html").read_text(encoding="utf8"))
    cues = []
    for i, cue in enumerate(track):
        start = cue["start"]
        end = track[i+1]["start"] if i+1 < len(track) else total
        cues.append(f"""<audio id="voice{i}" class="clip" data-start="{start}" data-duration="{cue['duration']}"
            data-track-index="1" src="{cue['file']}"></audio>
            <div id="caption{i}" class="clip caption" data-start="{start}" data-duration="{end-start:.3f}"
            data-track-index="2">{escape(cue['text'])}</div>""")
    compiled = f"""<!doctype html><html lang="vi"><head><meta charset="utf-8">
    <style>:root{{{style}}} body{{margin:0;background:var(--color-bg);color:var(--color-fg)}}
    #stage{{position:relative;overflow:hidden;width:1080px;height:1920px}}
    .caption{{position:absolute;left:78px;width:868px;top:1360px;text-align:center;
    font:700 56px/1.19 Arial;text-shadow:0 3px 10px #000}}</style>
    <script src="gsap.min.js"></script></head><body>
    <div id="stage" data-composition-id="scene" data-width="1080" data-height="1920"
    data-duration="{total}" data-start="0">
    <script>const tl=gsap.timeline({{paused:true}}), starts={json.dumps([x['start'] for x in track])},
    duration={total};window.__timelines={{scene:tl}};</script>
    {art}
    {''.join(cues)}
    <div id="progress" style="position:absolute;top:1630px;left:100px;background:var(--color-accent);height:6px;width:820px"></div>
    </div><script>tl.from("#progress",{{scaleX:0,transformOrigin:"left",duration,ease:"none"}},0);
    starts.forEach((t,i)=>tl.from("#caption"+i,{{y:18,opacity:0,duration:.16}},t));</script></body></html>"""
    (out / "index.html").write_text(compiled, encoding="utf8")
    raw = day / "scout-render.mp4"
    run("node", MODULES / "hyperframes/bin/hyperframes.mjs", "render", ".", "--fps", "30",
        "--workers", "2", "--output", raw, cwd=out, timeout=1800)
    info = probe_media(raw)
    if abs(info["duration"]-total) > .2 or not info["has_audio"]:
        raise ValueError("Render truncated or missing narration")
    tmp = day / "review.tmp.mp4"
    run("ffmpeg","-v","error","-y","-i",raw,"-c:v","copy","-af","loudnorm=I=-16:TP=-1.5:LRA=9",
        "-ar","48000","-c:a","aac","-b:a","160k","-movflags","+faststart",tmp,cwd=day)
    video = day / "review.mp4"
    tmp.replace(video)
    return video


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("day", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--finish", action="store_true")
    parser.add_argument("--wait", type=int, default=1200)
    args = parser.parse_args()
    folder = args.day.resolve()
    if args.finish:
        print(finish(folder, "review.mp4")["qa"])
    else:
        print(build(folder, args.prepare, args.wait))
