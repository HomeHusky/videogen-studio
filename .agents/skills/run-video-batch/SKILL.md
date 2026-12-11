---
name: run-video-batch
description: Process queued dynamic game video jobs (from remote Render Web App via app.remote_worker OR local pipeline.db) using Antigravity natively (0 API key, supports both Cloud Remote Agents and Local PC): claim queued scripts + reference images, write custom BaseGameSim sim.py, run rule-enforcement harness (0% Vietnamese, guaranteed winner, auto-split + EN bio CTA), audit qa_sheet.jpg, upload MP4 parts to Google Drive via gdrive plugin, and sync back to the Web App as PENDING_APPROVAL.
---

# VideoGen Studio — Antigravity Native Batch Worker (Cloud Remote Agents & Local)

Use this skill whenever asked to process queued game video batches in this repository (manually, via Cloud `/automation` on `https://antigravity.google.com`, or via local `agent_daemon`). Works identically on Linux (Antigravity Cloud Remote Agents), macOS, and Windows.

## Choose Mode Automatically
- **Remote Render Cloud Mode** (default whenever `REMOTE_APP_URL` is set in environment variables or `.env`, or explicitly provided in prompt):
  Use `uv run python -m app.remote_worker` (`claim`, `pull`, `status`, `render`, `push`).
- **Local Mode** (only when no `REMOTE_APP_URL` is configured):
  Use `uv run python -m app.worker_cli` (`list-queued`, `set-status`, `render-job`, `record-qa`, `record-gdrive`).

## Visual Craft Standard & Dual-Engine Selection (MANDATORY — No Cheap Flat 2D!)
- **Always inspect `ref_1.*` via `read_file` FIRST** and match its exact dimensionality, camera angle, materials, lighting, and UI polish. Never draw flat MS-Paint circles/rectangles when the reference image is 3D, metallic, wooden, glossy, or cinematic.
- **Choose the right rendering engine per genre (`app.remote_worker render <job_id>` auto-detects `scene.html` vs `sim.py`)**:
  1. **Universal 3D / WebGL / Physics Engine — `<work_dir>/scene.html` (PREFERRED for 3D arenas, Marble Races, Beyblades, Boss fights, Physics/Ragdoll, Sci-Fi, Meme 3D, or ANY stylized 3D visual!)**:
     - Load offline vendor scripts (served locally at `/vendor/` — zero internet needed!):
       - `/vendor/three.min.js`, `/vendor/CopyShader.js`, `/vendor/LuminosityHighPassShader.js`, `/vendor/EffectComposer.js`, `/vendor/RenderPass.js`, `/vendor/ShaderPass.js`, `/vendor/UnrealBloomPass.js`
       - `/vendor/matter.min.js` (rigid-body 2D physics)
       - `/vendor/vg_web_sdk.js` (`VG.createStudio3D`, `VG.createRNG`, `VG.emitNote`, `VG.emitSfx`, `VG.emitVictoryFanfare`, `VG.createWoodTexture`, `VG.createRadialGlowTexture`)
     - Export `window.VG_SIM = { reset(seed), step(dt), render(), getStatus() -> { winner, tension, scores } }`.
     - Use real Three.js PBR `MeshStandardMaterial` / `MeshPhysicalMaterial`, shadows (`castShadow`/`receiveShadow`), `UnrealBloomPass` for glowing lasers/sparks, crisp HTML/CSS overlay typography inside the 9:16 safe-zone (`top >= 220px`, `bottom <= 1560px`).
  2. **3D Tabletop / Xiangqi Fast Engine — `<work_dir>/sim.py` + `app.video_sdk.gfx3d`**:
     - Best for Xiangqi / chess / tilted wooden board games (`PerspectiveBoard`, `bake_xiangqi_3d_board`, `bake_3d_piece_sprite`, `BloomComposer`, `ShatterFX3D`).
- **Hard Side-by-Side Reference QA Gate (`qa_sheet.jpg`)**:
  - The harness automatically places **`REFERENCE TARGET (MUST MATCH)`** in Slot 0 right beside your rendered frames in `qa_sheet.jpg`!
  - In `review.json`, you MUST score `scores.visual_craft` (`/25`) and `scores.ref_fidelity` (`/25`) plus `rules.matches_reference` (`true/false`).
  - **Automatic Rejection**: If `visual_craft < 18` OR `ref_fidelity < 18` OR `matches_reference == false`, you MUST treat the render as **FAILED**, rebuild `scene.html`/`sim.py` to truly match the reference art direction, and re-render before pushing! (`remote_worker push` enforces this gate in code.)

## Hard Video Rules (Non-Negotiable)
1. **0% Vietnamese in video**: Every HUD label, title, team name, and winner name inside `sim.py` or `scene.html` MUST be natural English.
2. **Decisive winner required**: Every simulation MUST end cleanly with a non-empty `status.winner` (include Sudden Death escalation so matches never draw/hang).
3. **Minimum duration >= 30 seconds (HARD GATE)**: Every rendered video MUST be **at least 30.0 seconds** long (target **32–45s** for 1-part clips, or **>= 30s per part** when split). The harness automatically rejects `< 30s` renders with `Rule violation (MIN_DURATION)` — slow down early tempo, add HP/waves, or pace comebacks so the battle genuinely lasts `>= 30s`!
4. **Auto-split & EN bio CTA**: Never draw `"Part 2 in bio"` or full-screen `"WINS!"` cards inside `sim.py`/`scene.html` — the harness automatically splits long matches at peak `status.tension` and burns English bio CTAs on parts `1..N-1` and Winner card on part `N`.
5. **9:16 Safe-Zone (`1080x1920`)**: Keep HUD and core action inside `SAFE_TOP (220)` .. `SAFE_BOTTOM (1560)`, `SAFE_LEFT (60)` .. `SAFE_RIGHT (940)`.

## Remote Render Cloud Procedure (Recommended for Cloud `/automation` & Multi-Account)

### Mode A: One-Shot Cloud Poll (`/automation` every 15 min — runs ONLY when user clicked "Chạy Cloud" on Web App!)
When triggered by the 15-minute Cloud Poll Automation, **ALWAYS run this check FIRST**:
```bash
uv run python -m app.remote_worker cloud-check --worker-id "${WORKER_ID:-cloud-agy}"
```
- If `should_run == false`: **STOP IMMEDIATELY** and reply `"Idle — no cloud run requested."` (zero wasted work/quota).
- If `should_run == true`: note `command_id` (and optional `job_id` or `batch_id`), execute Steps 1–5 below for the target job/batch, and when finished **ALWAYS auto-clear the one-shot trigger**:
```bash
uv run python -m app.remote_worker cloud-done <command_id> --status DONE --msg "Processed requested cloud batch"
```

### Mode B: Fixed Daily Schedule (`/automation` at 06:00) or Manual Run
Skip `cloud-check` and go directly to Step 1 below.

### Step 1: Atomically claim next QUEUED job (never touches PENDING_APPROVAL / APPROVED / REJECTED)
```bash
uv run python -m app.remote_worker claim --worker-id "${WORKER_ID:-cloud-agy}"
```
- If `claimed == false`, stop cleanly and report "No queued jobs on Web App".
- Loop Steps 1–5 until `claimed == false` so all queued jobs are processed without colliding with other parallel accounts/workers.
- For a specific job ID requested by the user, use `uv run python -m app.remote_worker pull --job-id <job_id>` instead.

### Step 2: Design & write bespoke `sim.py`
1. Push live status to Render so the user sees progress on their phone:
   ```bash
   uv run python -m app.remote_worker status <job_id> CODING --stage CODER --msg "Antigravity designing custom game simulation"
   ```
2. Call `read_file` on EVERY downloaded image in `job.image_paths`. Read `job.brief`, `job.max_part_sec`, and `job.user_note`.
3. Write custom `sim.py` subclassing `BaseGameSim` (`app.video_sdk`) to `<job.work_dir>/sim.py` with pentatonic/SFX audio, 2s visual hook, escalating mechanics, and guaranteed winner.

### Step 3: Render via Rule-Enforcement Harness (Self-debug up to 3 tries)
```bash
uv run python -m app.remote_worker render <job_id> --fps 30
```
If `ok: false`, inspect the error, fix `sim.py`, and re-run (max 3 tries). If still failing, report `FAILED` via `uv run python -m app.remote_worker status <job_id> FAILED --msg "..."` and continue to the next job.

### Step 4: Multimodal QA Audit on `qa_sheet.jpg`
1. Call `read_file` on `qa_sheet_path`.
2. Verify all 4 hard rules (`no_vietnamese`, `has_winner`, `split_cta_ok`, `visual_sanity`) and score `/100` (`hook_2s`, `visual_craft`, `pacing_cliffhanger`, `safezone_english`).
3. If failed or `< min_qa_score`, repair `sim.py` and re-render (up to `max_repair_rounds`).
4. Save `<job.work_dir>/review.json` with `passed`, `total_score`, `hard_fails`, `rules`, `scores`, `summary_vi`.

### Step 5: Upload 1080p MP4 parts to Google Drive (`gdrive` plugin) & Sync back to Render
1. Push status `UPLOADING_GDRIVE`.
2. If `gdrive` plugin is connected, upload all `part_*.mp4` and `qa_sheet.jpg` under `settings.gdrive_folder_id` (or `VideoGen_Pipeline`) -> `<batch_name>/<job_title>/`, and write `<job.work_dir>/gdrive_parts.json` as `[{"part_index":1,"file_id":"...","web_link":"..."}]`.
3. Sync everything back to Render (automatically transcodes lightweight 540x960 mobile preview MP4 + uploads to Render + sends Messenger notification):
   ```bash
   uv run python -m app.remote_worker push <job_id> --qa-file "<job.work_dir>/review.json" --gdrive-folder-url "<folder_url>" --gdrive-parts-file "<job.work_dir>/gdrive_parts.json"
   ```

## Local Mode Procedure
Same 5 steps using `app.worker_cli list-queued`, `set-status`, `render-job`, `record-qa`, `record-gdrive`.
