"""Collect public editorial material for the local production agent."""
import html
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx

from app.config import DATA_DIR

ROOT = DATA_DIR / "scout"
FEEDS = {
    "IT Home": "https://www.ithome.com/rss/",
    "Solidot": "https://www.solidot.org/index.rss",
    "SSPAI": "https://sspai.com/feed",
    "Social Media Examiner": "https://www.socialmediaexaminer.com/feed/",
    "Videomaker": "https://www.videomaker.com/feed/",
}
GUIDES = {"Social Media Examiner", "Videomaker"}


def clean(text):
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", text or "")).split())


def parse_feed(name, raw):
    if b"<!ENTITY" in raw.upper():
        raise ValueError("XML entities disabled")
    host = urlsplit(FEEDS[name]).hostname.removeprefix("www.")
    for item in ElementTree.fromstring(raw).findall(".//item")[:80]:
        link = (item.findtext("link") or "").strip()
        parsed = urlsplit(link)
        if parsed.scheme not in ("https", "http") or parsed.netloc not in (host, "www." + host):
            continue
        title = clean(item.findtext("title"))
        body = clean(item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
                     or item.findtext("description"))
        if not title or len(body) < 40 or re.search("优惠券|手慢无|限时优惠|京东购买", title):
            continue
        guide = name in GUIDES
        if guide and not re.search("reels|shorts|tiktok|video|edit|lighting|storytell|shoot|camera",
                                   title, re.I):
            continue
        yield dict(source=name, title=title[:220], url=link, date=item.findtext("pubDate"),
                   text=body[:4500 if guide else 1200])


def fetch(name):
    try:
        with httpx.stream("GET", FEEDS[name], timeout=12) as response:
            response.raise_for_status()
            buf = bytearray()
            for chunk in response.iter_bytes(65536):
                buf.extend(chunk)
                if len(buf) > 4000000:
                    raise ValueError("feed size")
        rows = list(parse_feed(name, bytes(buf)))
        return rows, None if rows else "No usable items"
    except (httpx.HTTPError, ElementTree.ParseError, ValueError) as exc:
        return [], str(exc)[:180]


def read_guide(row):
    # Only fetch article URLs validated against the publisher's host in parse_feed.
    if not row["url"].startswith("https://"):
        return
    try:
        with httpx.stream("GET", row["url"], timeout=10) as response:
            response.raise_for_status()
            buf = bytearray()
            for chunk in response.iter_bytes(65536):
                buf.extend(chunk)
                if len(buf) > 2000000:
                    return
        article = buf.decode("utf-8", "replace")
        article = re.sub(r"<(script|style)\b.*?</\1>", "", article, flags=re.I | re.S)
        paragraphs = [clean(p) for p in re.findall(r"<p\b[^>]*>(.*?)</p>", article, re.I | re.S)]
        text = "\n".join(p for p in paragraphs if len(p) > 70)
        if len(text) > len(row["text"]):
            row["text"] = text[:14000]
    except httpx.HTTPError:
        return


def platform_guide():
    row = dict(source="TikTok", title="TikTok Creative Codes",
               url="https://ads.tiktok.com/business/en/creative-codes", text="")
    read_guide(row)
    return row


def collect(folder):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "research.json"
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved["status"] == "PENDING_APPROVAL" or any(len(g["text"]) > 1000 for g in saved["guides"]):
            return saved
    result = dict(status="PENDING_LLM", stories=[], guides=[], errors={})
    seen = set()
    with ThreadPoolExecutor(max_workers=5) as pool:
        platform = pool.submit(platform_guide)
        for name, (rows, error) in zip(FEEDS, pool.map(fetch, FEEDS)):
            if error:
                result["errors"][name] = error
            for row in rows:
                if row["url"] not in seen:
                    result["guides" if name in GUIDES else "stories"].append(row)
                    seen.add(row["url"])
        selected = [g for g in result["guides"] if re.search(
            "how to|short.form|storytell|tutorial", g["title"], re.I)]
        list(pool.map(read_guide, (selected or result["guides"])[:5]))
        guide = platform.result()
        if guide["text"]:
            result["guides"].append(guide)
        else:
            result["errors"]["TikTok"] = "No readable paragraphs"
    if not result["stories"] or not result["guides"]:
        raise RuntimeError(result["errors"])
    save(path, result)
    return result


def save(path, result):
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def finish(folder, name):
    from app.video_sdk.video_post import probe_media

    path = folder / "research.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    video = (folder / name).resolve()
    if video.parent != folder.resolve() or video.suffix != ".mp4":
        raise ValueError("Expected MP4 inside today's folder")
    report = (folder / "brief.md").read_text(encoding="utf-8")
    for key in ("stories", "guides"):
        if not any(row["url"] in report for row in data[key]):
            raise ValueError(f"Missing citation for {key}")
    info = probe_media(video)
    if (info["width"], info["height"]) != (1080, 1920) or not info["has_audio"]:
        raise ValueError("Expected vertical 1080p with sound")
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-i", str(video),
                    "-f", "null", "-"], timeout=180, check=True)
    data.update(status="PENDING_APPROVAL", video=video.name, qa=info)
    save(path, data)
    return data


if __name__ == "__main__":
    day = ROOT / date.today().isoformat()
    data = finish(day, sys.argv[1]) if len(sys.argv) == 2 else collect(day)
    print(day, data["status"], len(data["stories"]), len(data["guides"]), data["errors"])
