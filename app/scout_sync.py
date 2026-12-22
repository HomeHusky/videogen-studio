"""Report only the selected day's editorial summary and verified file identity."""
import argparse
import hashlib
import json
from datetime import date
from pathlib import Path
import re

from app.remote_worker import _build_client, _get_base_url
from app.scout import ROOT


def payload(day, stage, error=""):
    result = dict(stage=stage, error=error[:500])

    def read(name):
        return json.loads((day / name).read_text(encoding="utf8"))

    if (day / "research.json").exists():
        data = read("research.json")
        result.update(stories=len(data["stories"]), guides=len(data["guides"]))
    if (day / "brief.md").exists():
        result["notes"] = (day / "brief.md").read_text(encoding="utf8")[:18000]
    if (day / "youtube.json").exists():
        seo = read("youtube.json")
        result["ideas"] = seo["ideas"]
    if (day / "muse.json").exists():
        master = read("muse.json")
        result.update(muse_job=master["job_id"], muse_file=master.get("file_id"),
                      reused=master.get("reused", False))
    if stage == "READY":
        data = read("research.json")
        if data["status"] != "PENDING_APPROVAL" or data["video"] != "review.mp4":
            raise ValueError("Run scout_render --finish before delivery")
        episode = read("episode.json")
        seo = read("youtube.json")
        link = (day / "drive.txt").read_text(encoding="utf8").strip()
        match = re.fullmatch(r"https://drive\.google\.com/file/d/([\w-]+)/view(?:\?.*)?", link)
        if not match:
            raise ValueError("Invalid Drive link")
        digest = hashlib.sha256()
        with (day / "review.mp4").open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        result["delivery"] = dict(file_id=match[1], digest=digest.hexdigest(),
            title=seo["value"]["title"], voice=episode["voice"], duration=data["qa"]["duration"],
            caption=seo["value"]["description"] + "\n\n" + " ".join(seo["hashtags"]),
            script="\n".join(episode["lines"]))
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["controls", "RESEARCH", "PENDING_LLM", "PLANNING",
                                        "MUSE", "RENDERING", "QA", "DRIVE", "FAILED", "READY"])
    parser.add_argument("--variant", default="daily", type=str)
    parser.add_argument("--day", type=date.fromisoformat, default=date.today())
    parser.add_argument("--error", default="")
    args = parser.parse_args()
    key = args.day.isoformat()
    if not re.fullmatch("[a-z][a-z0-9-]{0,30}", args.variant):
        parser.error("Invalid variant")
    folder = ROOT / key if args.variant == "daily" else ROOT / key / args.variant
    with _build_client(_get_base_url(None), None, None, None) as client:
        if args.stage == "controls":
            data = client.get("/api/scout").raise_for_status().json()
            run_key = key if args.variant == "daily" else key + "_" + args.variant
            today = next((r for r in data["runs"] if r["day"] == run_key), {})
            print(json.dumps(dict(**data["controls"], delivered=bool(today.get("job_id"))), ensure_ascii=False))
        else:
            report = payload(folder, args.stage, args.error)
            response = client.put(f"/api/scout/runs/{key}", params={"variant": args.variant}, json=report)
            if response.is_error:
                print(response.status_code, response.text[:200])
            print(response.raise_for_status().json())


if __name__ == "__main__":
    main()
