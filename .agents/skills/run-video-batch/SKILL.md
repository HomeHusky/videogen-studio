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
- **Tactile Game Feel / Juice (Use on heavy hits, kills & clutch saves!)**:
  - **Hitstop (`50ms`)**: Use `JuiceController.trigger_hitstop(0.05)` (Python) or `VG.createJuice().triggerHitstop(0.05)` (WebGL) on critical collisions/boss hits/kills to pause physics momentarily so impacts feel weighty.
  - **Impact Frame (`1-2 frames`)**: Use `trigger_impact_frame(2)` right on explosive impacts or killing blows.
  - **Coyote Time (`100ms`)**: For platformer/jump/escape games, use `update_coyote` / `can_coyote_jump` so clutch edge-saves feel dramatic and fair.
  - **Graceful Degradation**: If WebGL context fails in any environment, fall back cleanly to Python `gfx3d` / Canvas2D rather than crashing.
- **Hard Side-by-Side Reference QA Gate (`qa_sheet.jpg`)**:
  - The harness automatically places **`REFERENCE TARGET (MUST MATCH)`** in Slot 0 right beside your rendered frames in `qa_sheet.jpg`!
  - In `review.json`, you MUST score `scores.visual_craft` (`/25`) and `scores.ref_fidelity` (`/25`) plus `rules.matches_reference` (`true/false`).
  - **Automatic Rejection**: If `visual_craft < 18` OR `ref_fidelity < 18` OR `matches_reference == false`, you MUST treat the render as **FAILED**, rebuild `scene.html`/`sim.py` to truly match the reference art direction, and re-render before pushing! (`remote_worker push` enforces this gate in code.)

## Hard Video Rules (Non-Negotiable)
1. **0% Vietnamese in video**: Every HUD label, title, team name, and winner name inside `sim.py` or `scene.html` MUST be natural English.
2. **TRUE FULL-CLEAR GAMEPLAY (NEVER fake-end by timer!)**: Every game simulation MUST play out naturally until one side **genuinely clears / eliminates ALL enemies** (0 pieces left, 0 HP, or real win condition). **STRICTLY FORBIDDEN** to hardcode artificial timer cutoffs like `if time >= 35: winner = ...`! If clearing the board takes 75s, 110s, or 180s, **let it play all the way to a true full clear** (up to `240s`) — the harness will automatically split it into multiple sequential parts (`Part 1`, `Part 2`, ..., `Part N`) with English Bio CTA cliffhangers on parts `1..N-1` and the Winner reveal ONLY after the real final clear!
3. **Minimum duration >= 30 seconds (HARD GATE)**: Every rendered video MUST be **at least 30.0 seconds** long (single-part clips >= 30s; multi-part clips automatically split into >= 30s parts). The harness rejects `< 30s` matches with `Rule violation (MIN_DURATION)`.
4. **Auto-split & EN bio CTA**: Never draw `"Part 2 in bio"` or full-screen `"WINS!"` cards inside `sim.py`/`scene.html` — the harness automatically splits long matches at peak `status.tension` and renders clean cinematic overlays.
5. **9:16 Safe-Zone (`1080x1920`)**: Keep HUD and core action inside `SAFE_TOP (220)` .. `SAFE_BOTTOM (1560)`, `SAFE_LEFT (60)` .. `SAFE_RIGHT (940)`.

## Remote Render Cloud Procedure (Recommended for Cloud `/automation` & Multi-Account)

### Mode A: Hourly Cloud Automation (`Every hour` on `antigravity.google.com` — handles both manual "Chạy Cloud" clicks AND autonomous hourly queue rendering!)
When triggered by the hourly Cloud Automation, **ALWAYS run this check FIRST**:
```bash
uv run python -m app.remote_worker cloud-check --worker-id "${WORKER_ID:-cloud-agy}" --name "${WORKER_NAME:-Cloud-Acc-1}"
```
- The server automatically enforces atomic locking (`pg_advisory_xact_lock` + `FOR UPDATE SKIP LOCKED`), so if 3 Cloud accounts wake up on the exact same hour for 1 queued video, ONLY 1 gets `should_run: true` and the other 2 get `should_run: false`.
- If `should_run == false`: **STOP IMMEDIATELY** and reply `"Idle — no cloud run requested."` (zero wasted work/quota).
- If `should_run == true`: note `command_id` (and optional `job_id` or `batch_id`), execute Steps 1–5 below for the target job/batch, and when finished **ALWAYS auto-clear**:
```bash
uv run python -m app.remote_worker cloud-done <command_id> --worker-id "${WORKER_ID:-cloud-agy}" --status DONE --msg "Processed requested cloud batch"
```

### Step 1: Atomically claim next QUEUED job (never touches PENDING_APPROVAL / APPROVED / REJECTED)
```bash
uv run python -m app.remote_worker claim --worker-id "${WORKER_ID:-cloud-agy}"
```
- If `claimed == false`, stop cleanly and report "No queued jobs on Web App".
- Loop Steps 1–5 until `claimed == false` so all queued jobs are processed without colliding with other parallel accounts/workers.
- For a specific job ID requested by the user, use `uv run python -m app.remote_worker pull --job-id <job_id>` instead.

### Step 2: Design & write bespoke `sim.py` / `scene.html`
1. Push live status to Render so the user sees progress on their phone:
   ```bash
   uv run python -m app.remote_worker status <job_id> CODING --stage CODER --msg "Antigravity designing custom game simulation"
   ```
2. Call `read_file` on EVERY downloaded image in `job.image_paths`. Read `job.brief`, `job.max_part_sec`, `job.feedback_history` (ALL cumulative feedbacks from `v1`, `v2`, ... — NEVER regress any prior version fix!), AND EVERY item in `memory.rules` (`memory.do`, `memory.dont`, `memory.tune` — active distilled global Memory rules curated by the user). Read the actual user intent in each `rule_text` carefully (even if an older rule's auto-classified polarity tag looks unusual, follow the clear intent of `rule_text`).
3. Write custom `scene.html` (3D WebGL/Three.js) or `sim.py` (`BaseGameSim` + `gfx3d`) into `<job.work_dir>/` obeying every applicable active Memory rule and every accumulated feedback item, with pentatonic/SFX audio, 2s visual hook, escalating mechanics, and true full-clear winner.

### Step 3: Render via Rule-Enforcement Harness (Self-debug up to 3 tries)
```bash
uv run python -m app.remote_worker render <job_id> --fps 30
```
If `ok: false`, inspect the error, fix `sim.py`/`scene.html`, and re-run (max 3 tries). If still failing, report `FAILED` via `uv run python -m app.remote_worker status <job_id> FAILED --msg "..."` and continue to the next job.

### Step 4: Multimodal QA Audit on `qa_sheet.jpg` & Mandatory Active Memory Checklist
1. Call `read_file` on `qa_sheet_path`.
2. Verify all hard rules (`no_vietnamese`, `has_winner`, `split_cta_ok`, `visual_sanity`, `matches_reference`) and score `/100` (`hook_2s`, `visual_craft`, `ref_fidelity`, `pacing_cliffhanger`, `safezone_english`).
3. **MANDATORY Active Memory Audit (HARD GATE)**:
   - Inspect EVERY rule in `job_meta.json -> memory.rules` (all active rules) against `qa_sheet.jpg` and your simulation code.
   - Include a `"memory_checks"` array inside `<job.work_dir>/review.json` containing ONE entry for EVERY active rule `id`:
     ```json
     "memory_checks": [
       {
         "id": "mem_xxxxxxxx",
         "status": "APPLIED",
         "note": "Concrete proof of how this video applied the rule"
       },
       {
         "id": "mem_yyyyyyyy",
         "status": "NOT_APPLICABLE",
         "note": "Why this rule does not apply to this video's genre/mechanic (REQUIRED when NOT_APPLICABLE)"
       }
     ]
     ```
   - Valid `status` values: `"APPLIED"` (rule satisfied), `"NOT_APPLICABLE"` (genuinely unrelated game genre — MUST include a non-empty reason in `note`), or `"VIOLATED"` (rule not met).
   - If ANY applicable active Memory rule is `"VIOLATED"` (or if QA failed / `< min_qa_score`), you MUST repair `scene.html`/`sim.py` and re-render (up to `max_repair_rounds`) until every applicable active Memory rule is `"APPLIED"`.
4. Save `<job.work_dir>/review.json` with `passed`, `total_score`, `hard_fails`, `rules`, `scores`, `memory_checks`, `summary_vi`.

### Step 5: Upload 1080p MP4 parts to Google Drive (`gdrive` plugin) & Sync back to Render
1. Push status `UPLOADING_GDRIVE`.
2. If `gdrive` plugin is connected, upload all `part_*.mp4` and `qa_sheet.jpg` under `settings.gdrive_folder_id` (or `VideoGen_Pipeline`) -> `<batch_name>/<job_title>/`, and write `<job.work_dir>/gdrive_parts.json` as `[{"part_index":1,"file_id":"...","web_link":"..."}]`.
3. Sync everything back to Render (automatically enforces the **Hard Memory Gate** — blocks push with exit code 2 if any active Memory rule is missing, violated, or marked `NOT_APPLICABLE` without reason — then transcodes lightweight 540x960 mobile preview MP4 + uploads to Render + sends Messenger notification):
   ```bash
   uv run python -m app.remote_worker push <job_id> --qa-file "<job.work_dir>/review.json" --gdrive-folder-url "<folder_url>" --gdrive-parts-file "<job.work_dir>/gdrive_parts.json"
   ```

## Local Mode Procedure
Same 5 steps using `app.worker_cli list-queued`, `set-status`, `render-job`, `record-qa`, `record-gdrive`.
