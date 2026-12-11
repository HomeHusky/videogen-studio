from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import httpx
from dotenv import load_dotenv

from app.config import BASE_DIR

load_dotenv(BASE_DIR / ".env")


def _client(url: str, key: str) -> httpx.Client:
    base = url.rstrip("/")
    is_local = "127.0.0.1" in base or "localhost" in base
    headers = {"X-API-Key": key} if key else {}
    return httpx.Client(base_url=base, headers=headers, timeout=60.0, trust_env=not is_local)


def main() -> None:
    parser = argparse.ArgumentParser(description="Push game ideas & reference images into VideoGen Studio AI Intake API")
    parser.add_argument("--url", default=os.getenv("REMOTE_APP_URL", "https://videogen-studio.onrender.com"))
    parser.add_argument("--key", default=os.getenv("INTAKE_API_KEY") or os.getenv("WORKER_API_TOKEN", ""))
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show active batches, queued counts, and online agents")

    p_push = sub.add_parser("push", help="Push a game idea + local image files into a batch")
    p_push.add_argument("--title", required=True)
    p_push.add_argument("--brief", default="")
    p_push.add_argument("--brief-file", default="")
    p_push.add_argument("--batch-id", default="")
    p_push.add_argument("--batch-name", default="")
    p_push.add_argument("--max-part-sec", type=int, default=45)
    p_push.add_argument("--source-provider", default="src_antigravity")
    p_push.add_argument("--image", action="append", default=[], help="Local image path (repeatable)")
    p_push.add_argument("--auto-run", action="store_true")

    args = parser.parse_args()
    with _client(args.url, args.key) as client:
        if args.cmd == "status":
            r = client.get("/api/intake/status")
            r.raise_for_status()
            print(json.dumps(r.json(), ensure_ascii=False, indent=2))
            return

        brief = args.brief
        if args.brief_file:
            brief = Path(args.brief_file).read_text(encoding="utf-8").strip()
        if not brief:
            raise SystemExit("Provide --brief or --brief-file")

        files = []
        opened = []
        try:
            for img_path in args.image:
                p = Path(img_path)
                if not p.exists():
                    raise SystemExit(f"Image not found: {p}")
                fh = p.open("rb")
                opened.append(fh)
                files.append(("images", (p.name, fh, "application/octet-stream")))
            data = {
                "title": args.title,
                "brief": brief,
                "batch_id": args.batch_id,
                "batch_name": args.batch_name,
                "max_part_sec": str(args.max_part_sec),
                "source_provider": args.source_provider,
                "auto_run": "true" if args.auto_run else "false",
            }
            r = client.post("/api/intake/upload", data=data, files=files or None)
            r.raise_for_status()
            print(json.dumps(r.json(), ensure_ascii=False, indent=2))
        finally:
            for fh in opened:
                fh.close()


if __name__ == "__main__":
    main()
