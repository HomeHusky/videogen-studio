---
name: run-video-batch
description: Process queued dynamic game video jobs (from local pipeline.db OR remote Render Web App via app.remote_worker) using Antigravity natively (0 API key): pull scripts + reference images, write custom BaseGameSim sim.py, run rule-enforcement harness (0% Vietnamese, guaranteed winner, auto-split + EN bio CTA), audit qa_sheet.jpg, upload MP4 parts to Google Drive via gdrive plugin, and sync back to the Web App as PENDING_APPROVAL.
---

# VideoGen Studio — Antigravity Native Batch Worker (Local & Render Cloud)

Use this skill whenever asked to process queued game video batches in `d:\video_gen` (manually or via `/schedule` every morning).

## Choose Mode Automatically
- **Remote Render Cloud Mode** (when `REMOTE_APP_URL` is configured in `d:\video_gen\.env` or explicitly provided in prompt):
  Use `uv run python -m app.remote_worker` (`pull`, `status`, `render`, `push`).
- **Local Mode** (when no `REMOTE_APP_URL` is set):
  Use `uv run python -m app.worker_cli` (`list-queued`, `set-status`, `render-job`, `record-qa`, `record-gdrive`).

## Hard Video Rules (Non-Negotiable)
1. **0% Vietnamese in video**: Every HUD label, title, team name, and winner name inside `sim.py` MUST be natural English.
2. **Decisive winner required**: Every simulation MUST end cleanly with a non-empty `status.winner` (include Sudden Death escalation so matches never draw/hang).
3. **Auto-split & EN bio CTA**: Never draw `"Part 2 in bio"` or full-screen `"WINS!"` cards inside `sim.py` — `harness.py` automatically splits long matches at peak `status.tension` and burns English bio CTAs on parts `1..N-1` and Winner card on part `N`.
4. **9:16 Safe-Zone (`1080x1920`)**: Keep HUD and core action inside `SAFE_TOP (220)` .. `SAFE_BOTTOM (1560)`, `SAFE_LEFT (60)` .. `SAFE_RIGHT (940)`.

## Remote Render Cloud Procedure (Recommended for `/schedule`)

### Step 1: Authenticate & Pull queued scripts + reference images from Render
```powershell
uv run python -m app.remote_worker pull
```
If `count == 0`, report "No queued jobs on Web App" and stop.

### Step 2: For each pulled job — Write bespoke `sim.py`
1. Push live status to Render so user sees progress on their phone:
   ```powershell
   uv run python -m app.remote_worker status <job_id> CODING --stage CODER --msg "Antigravity designing custom game simulation"
   ```
2. Call `read_file` on EVERY downloaded image in `job.image_paths`. Read `job.brief`, `job.max_part_sec`, and `job.user_note`.
3. Write custom `sim.py` subclassing `BaseGameSim` (`app.video_sdk`) to `<job.work_dir>/sim.py` with pentatonic/SFX audio and guaranteed winner.

### Step 3: Render locally via Rule-Enforcement Harness (Self-debug up to 3 tries)
```powershell
uv run python -m app.remote_worker render <job_id>
```
If `ok: false`, fix `sim.py` and re-run (max 3 tries). If still failing, report `FAILED` via `remote_worker status <job_id> FAILED --msg "..."` and continue to next job.

### Step 4: Multimodal QA Audit on `qa_sheet.jpg`
1. Call `read_file` on `qa_sheet_path`.
2. Check 4 hard rules (`no_vietnamese`, `has_winner`, `split_cta_ok`, `visual_sanity`) and score `/100` (`hook_2s`, `visual_craft`, `pacing_cliffhanger`, `safezone_english`).
3. If failed or `< min_qa_score`, repair `sim.py` and re-render (up to `max_repair_rounds`).
4. Save `<job.work_dir>/review.json` with `passed`, `total_score`, `hard_fails`, `rules`, `scores`, `summary_vi`.

### Step 5: Upload MP4 parts to Google Drive (`gdrive` plugin) & Sync back to Render
1. Push status `UPLOADING_GDRIVE`.
2. Using `gdrive` CLI (`gdrive mutate mkdir` & `gdrive mutate upload`), upload all `part_*.mp4` and `qa_sheet.jpg` under `settings.gdrive_folder_id` (or `VideoGen_Pipeline`) → `<batch_name>/<job_title>/`.
3. Capture `folder_url` and each part's `{part_index, file_id, web_link}` JSON array.
4. Sync everything back to Render so the user can preview & approve on their phone:
   ```powershell
   uv run python -m app.remote_worker push <job_id> --qa-file "<job.work_dir>/review.json" --gdrive-folder-url "<folder_url>" --gdrive-parts-json '<[{"part_index":1,"file_id":"...","web_link":"..."}]>'
   ```

## Local Mode Procedure
Same 5 steps using `app.worker_cli list-queued`, `set-status`, `render-job`, `record-qa`, `record-gdrive`.
