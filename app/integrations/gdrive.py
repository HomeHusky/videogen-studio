from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from google.auth.transport.requests import Request
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

GDRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]


def _get_credentials(settings: dict[str, Any], interactive: bool = False):
    mode = (settings.get("gdrive_auth_mode") or "oauth").lower()
    cred_path = Path(settings.get("gdrive_credentials_path") or "")
    token_path = Path(settings.get("gdrive_token_path") or "")

    if not cred_path.exists():
        raise FileNotFoundError(
            f"Google Drive credentials file not found at: {cred_path}. "
            "Upload your OAuth client_secret.json or Service Account JSON in Settings."
        )

    if mode == "service_account":
        return service_account.Credentials.from_service_account_file(
            str(cred_path), scopes=GDRIVE_SCOPES
        )

    creds: Credentials | None = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), GDRIVE_SCOPES)

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json(), encoding="utf-8")
        return creds

    if creds and creds.valid:
        return creds

    if not interactive:
        raise RuntimeError(
            "Google Drive OAuth chưa xác thực. Bấm 'Authorize Google Drive' trong tab Settings trước."
        )

    flow = InstalledAppFlow.from_client_secrets_file(str(cred_path), GDRIVE_SCOPES)
    creds = flow.run_local_server(port=0)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    return creds


def _build_drive_service(settings: dict[str, Any]):
    return build("drive", "v3", credentials=_get_credentials(settings), cache_discovery=False)


def authorize_gdrive_oauth(settings: dict[str, Any]) -> dict[str, Any]:
    """Run local OAuth consent browser flow and persist refresh token."""
    _get_credentials(settings, interactive=True)
    return test_gdrive_connection(settings)


def test_gdrive_connection(settings: dict[str, Any]) -> dict[str, Any]:
    creds = _get_credentials(settings, interactive=False)
    service = build("drive", "v3", credentials=creds, cache_discovery=False)
    about = service.about().get(fields="user(displayName,emailAddress)").execute()
    user = about.get("user") or {}
    return {
        "ok": True,
        "display_name": user.get("displayName", "Connected"),
        "email": user.get("emailAddress", ""),
    }


def _find_or_create_folder(service, name: str, parent_id: str | None) -> tuple[str, str]:
    safe_name = name.replace("'", "\\'")
    q = f"mimeType='application/vnd.google-apps.folder' and name='{safe_name}' and trashed=false"
    if parent_id:
        q += f" and '{parent_id}' in parents"
    res = service.files().list(q=q, spaces="drive", fields="files(id, webViewLink)").execute()
    files = res.get("files") or []
    if files:
        return files[0]["id"], files[0].get("webViewLink", f"https://drive.google.com/drive/folders/{files[0]['id']}")

    meta: dict[str, Any] = {
        "name": name,
        "mimeType": "application/vnd.google-apps.folder",
    }
    if parent_id:
        meta["parents"] = [parent_id]
    created = service.files().create(body=meta, fields="id, webViewLink").execute()
    fid = created["id"]
    return fid, created.get("webViewLink", f"https://drive.google.com/drive/folders/{fid}")


def upload_job_to_gdrive(
    batch_name: str,
    job_title: str,
    parts: list[dict[str, Any]],
    qa_sheet_path: str | None,
    settings: dict[str, Any],
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """
    Upload all rendered MP4 parts (+ QA contact sheet) to Google Drive under:
    <GDRIVE_FOLDER_ID or Root>/VideoGen/<batch_name>/<job_title>/
    """
    log = log_cb or (lambda _m: None)
    creds = _get_credentials(settings, interactive=False)
    service = build("drive", "v3", credentials=creds, cache_discovery=False)

    root_parent = (settings.get("gdrive_folder_id") or "").strip() or None
    app_folder_id, _ = _find_or_create_folder(service, "VideoGen_Pipeline", root_parent)
    batch_folder_id, _ = _find_or_create_folder(service, batch_name, app_folder_id)
    job_folder_id, job_folder_url = _find_or_create_folder(service, job_title[:80], batch_folder_id)

    uploaded_parts: list[dict[str, str]] = []
    for p in parts:
        mp4 = Path(p["file_path"])
        if not mp4.exists():
            continue
        file_name = f"{job_title[:45].strip()}_part{p['part_index']}_of_{p['total_parts']}.mp4"
        log(f"[Google Drive] Uploading {file_name}...")
        media = MediaFileUpload(str(mp4), mimetype="video/mp4", resumable=True)
        meta = {"name": file_name, "parents": [job_folder_id]}
        created = (
            service.files()
            .create(body=meta, media_body=media, fields="id, webViewLink")
            .execute()
        )
        fid = created["id"]
        web_link = created.get("webViewLink") or f"https://drive.google.com/file/d/{fid}/view"
        uploaded_parts.append(
            {
                "part_id": p["id"],
                "file_id": fid,
                "web_link": web_link,
            }
        )

    if qa_sheet_path and Path(qa_sheet_path).exists():
        media = MediaFileUpload(qa_sheet_path, mimetype="image/jpeg", resumable=False)
        service.files().create(
            body={"name": "qa_sheet.jpg", "parents": [job_folder_id]},
            media_body=media,
            fields="id",
        ).execute()

    return {
        "folder_id": job_folder_id,
        "folder_url": job_folder_url,
        "parts": uploaded_parts,
    }
