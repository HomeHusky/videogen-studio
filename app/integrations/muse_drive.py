"""Private Muse previews. Only the worker can provision a Drive reader."""
import base64
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import hmac
import json
import re
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials
from requests.exceptions import RequestException
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app import auth, db
from app.config import APP_SECRET_KEY

router = APIRouter()
FILES = "https://www.googleapis.com/drive/v3/files/"
READ_ONLY = "https://www.googleapis.com/auth/drive.readonly"


def _cipher():
    if not APP_SECRET_KEY or APP_SECRET_KEY == "videogen-local-dev-secret-change-on-render":
        raise HTTPException(503, "Set a unique APP_SECRET_KEY before configuring Drive")
    key = hmac.digest(APP_SECRET_KEY.encode(), b"videogen:muse-drive:v1", hashlib.sha256)
    return Fernet(base64.urlsafe_b64encode(key))


def _session(config):
    info = config["service_account"]
    if (info.get("type") != "service_account" or
            info.get("token_uri") != "https://oauth2.googleapis.com/token" or
            info.get("universe_domain", "googleapis.com") != "googleapis.com"):
        raise ValueError("Invalid Google credential")
    return AuthorizedSession(Credentials.from_service_account_info(info, scopes=[READ_ONLY]))


@router.put("/api/worker/muse-drive")
async def configure(request: Request):
    identity = auth.get_request_identity(request)
    if not identity or identity["kind"] != "worker_token":
        raise HTTPException(403, "Worker authorization required")
    raw = b""
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 16384:
            raise HTTPException(413, "Invalid credential size")
        raw += chunk
    return await run_in_threadpool(_configure, raw)


def _configure(raw):
    cipher = _cipher()
    try:
        config = json.loads(raw)
        folder = config["folder_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{10,200}", folder):
            raise ValueError()
        with _session(config) as client:
            r = client.get(FILES + folder, params={"fields": "mimeType,trashed,capabilities(canEdit)"},
                           timeout=15)
            r.raise_for_status()
            meta = r.json()
            if (meta["mimeType"] != "application/vnd.google-apps.folder" or meta["trashed"]
                    or meta["capabilities"]["canEdit"]):
                raise ValueError()
    except (ValueError, KeyError, AttributeError, TypeError, GoogleAuthError, RequestException):
        raise HTTPException(400, "Verify service account and Viewer access to the folder") from None
    with db.get_conn(immediate=True) as conn:
        conn.execute("""INSERT INTO muse_drive_reader(id,encrypted_config) VALUES(1,?)
            ON CONFLICT(id) DO UPDATE SET encrypted_config=excluded.encrypted_config""",
            (cipher.encrypt(raw).decode(),))
    return {"ok": True, "folder_id": folder}


@router.get("/api/parts/{part_id}/poster")
def poster(part_id: str):
    with db.get_conn() as conn:
        part = conn.fetchone("""SELECT p.job_id,p.gdrive_file_id,j.attempt FROM video_parts p
            JOIN jobs j ON j.id=p.job_id WHERE p.id=? AND j.source_mode='muse_hook'""", (part_id,))
    if not part:
        raise HTTPException(404, "Unknown Muse part")
    return preview(part["gdrive_file_id"], part["job_id"], poster_only=True, version=part["attempt"])


def filename(job_id, version):
    return f"{job_id}_v{version}.mp4" if version > 1 else f"{job_id}.mp4"


@contextmanager
def _source(fid, job_id, version, *, digest=None):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{10,200}", fid or ""):
        raise HTTPException(404, "Invalid file")
    with db.get_conn() as conn:
        row = conn.fetchone("SELECT encrypted_config FROM muse_drive_reader WHERE id=1")
    if not row:
        raise HTTPException(503, "Muse Drive reader not configured")
    client = None
    try:
        config = json.loads(_cipher().decrypt(row["encrypted_config"].encode()))
        client = _session(config)
        r = client.get(FILES + fid, params={"fields": "name,parents,mimeType,trashed,thumbnailLink,sha256Checksum"}, timeout=15)
        r.raise_for_status()
        meta = r.json()
        matches = (meta.get("name") == filename(job_id, version) if digest is None
                   else bool(digest) and digest == meta.get("sha256Checksum"))
        if (config["folder_id"] not in meta.get("parents", []) or meta.get("trashed")
                or not matches or meta.get("mimeType") != "video/mp4"):
            raise HTTPException(404, "File does not match Muse job")
        yield client, meta
    except (InvalidToken, ValueError, KeyError, GoogleAuthError, RequestException):
        raise HTTPException(502, "Cannot read private Drive media") from None
    finally:
        if client is not None:
            client.close()


@router.put("/api/parts/{part_id}/drive/{fid}")
def link_review_cut(part_id: str, fid: str):
    """Bind an externally uploaded cut only if it matches the persisted MP4."""
    with db.get_conn() as conn:
        part = conn.fetchone("""SELECT p.job_id,p.file_path,p.gdrive_file_id FROM video_parts p
            JOIN jobs j ON j.id=p.job_id WHERE p.id=? AND j.source_mode='voiceover_direct'
            AND j.status='PENDING_APPROVAL' AND p.total_parts=1""", (part_id,))
    if not part or part["file_path"] != f"db://vblob_{part['job_id']}_p1.mp4":
        raise HTTPException(404, "Không tìm thấy bản dựng đang chờ duyệt")
    if part["gdrive_file_id"] == fid:
        return {"ok": True}
    blob = db.get_media_blob(f"vblob_{part['job_id']}_p1")
    if not blob or part["gdrive_file_id"]:
        raise HTTPException(409, "Bản dựng đã thay đổi")
    digest = hashlib.sha256(base64.b64decode(blob["data_b64"])).hexdigest()
    with _source(fid, part["job_id"], 1) as (_, meta):
        if meta.get("sha256Checksum") != digest:
            raise HTTPException(409, "File Drive không khớp với bản dựng")
    with db.get_conn(immediate=True) as conn:
        updated = conn.execute("""UPDATE video_parts SET gdrive_file_id=?,gdrive_web_link=?
            WHERE id=? AND gdrive_file_id IS NULL AND job_id IN
            (SELECT id FROM jobs WHERE status='PENDING_APPROVAL')
            AND EXISTS (SELECT 1 FROM media_blobs WHERE id=? AND created_at=?)""",
            (fid, f"https://drive.google.com/file/d/{fid}/view", part_id, blob["id"], blob["created_at"]))
        if not updated.rowcount:
            raise HTTPException(409, "Bản dựng đã thay đổi")
    return {"ok": True}


@contextmanager
def local_video(fid, job_id, version):
    with TemporaryDirectory(prefix="muse-") as folder:
        path = Path(folder) / "video.mp4"
        with _source(fid, job_id, version) as (client, _):
            with client.get(FILES + fid, params={"alt": "media"}, stream=True, timeout=45) as media:
                media.raise_for_status()
                with path.open("wb") as out:
                    for chunk in media.iter_content(128 * 1024):
                        if out.tell() + len(chunk) > 256 * 1024 * 1024:
                            raise ValueError("Video exceeds 256 MiB")
                        out.write(chunk)
        yield path


def preview(fid, job_id, byte_range=None, poster_only=False, version=1, *, digest=None):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{10,200}", fid or ""):
        raise HTTPException(404, "Invalid file")
    if byte_range and not re.fullmatch(r"bytes=(?:[0-9]+-[0-9]*|-[0-9]+)", byte_range):
        raise HTTPException(416, "Invalid range")
    source = _source(fid, job_id, version) if digest is None else _source(fid, job_id, version, digest=digest)
    client, meta = source.__enter__()
    media = None

    def close():
        if media is not None:
            media.close()
        source.__exit__(None, None, None)

    try:
        if poster_only:
            url = meta.get("thumbnailLink", "")
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not (parsed.hostname or "").endswith(".googleusercontent.com"):
                raise HTTPException(404, "Thumbnail not ready")
            image = httpx.get(url, timeout=12)
            image.raise_for_status()
            mime = image.headers.get("content-type")
            if mime not in ("image/jpeg", "image/png", "image/webp"):
                raise HTTPException(502, "Invalid thumbnail")
            close()
            return Response(image.content, media_type=mime, headers={"Cache-Control": "private, max-age=3600"})
        headers = {"Range": byte_range} if byte_range else {}
        media = client.get(FILES + fid, params={"alt": "media"}, headers=headers, stream=True, timeout=30)
        if media.status_code == 416:
            raise HTTPException(416, "Range not satisfiable")
        media.raise_for_status()
        response_headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, no-store"}
        for name in ("Content-Length", "Content-Range"):
            if name in media.headers:
                response_headers[name] = media.headers[name]
        return StreamingResponse(media.iter_content(128 * 1024), status_code=media.status_code,
                                 media_type="video/mp4", headers=response_headers, background=BackgroundTask(close))
    except HTTPException:
        close()
        raise
    except (InvalidToken, ValueError, KeyError, GoogleAuthError, RequestException, httpx.HTTPError):
        close()
        raise HTTPException(502, "Cannot read private Drive media") from None
