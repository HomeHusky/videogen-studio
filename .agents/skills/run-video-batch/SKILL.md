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

## Remote Render Cloud Procedure (Antigravity Cloud, OpenAI Codex Cloud, Claude Code Cloud & Custom Cron)

### Mode A: Scheduled Cloud Automation (`Every hour` / Cron — works identically on Antigravity, Codex, Claude Code & Linux/GitHub Actions!)
When triggered by a scheduled automation, **ALWAYS run this check FIRST**:
```bash
uv run python -m app.remote_worker cloud-check \
  --worker-id "${WORKER_ID:-cloud-agy}" \
  --name "${WORKER_NAME:-Cloud-Acc-1}" \
  --provider "${WORKER_PROVIDER:-antigravity_cloud}" \
  --render-backend "${RENDER_BACKEND:-auto}"
```
- Supported `--provider` values: `antigravity_cloud`, `codex_cloud`, `claude_cloud`, `custom_cloud`.
- Supported `--render-backend` values: `auto` (follow each job's `source_config`), `code_3d` (always write `scene.html`/`sim.py`), `veo_api` (Google Veo 3 via `GEMINI_API_KEY`), `muse_api` (Muse AI / REST Video API via `EXTERNAL_VIDEO_API_URL` + `EXTERNAL_VIDEO_API_KEY`).
- The server automatically enforces atomic locking (`pg_advisory_xact_lock` + `FOR UPDATE SKIP LOCKED`), so if multiple Cloud agents (e.g. Antigravity + Codex + Claude) wake up at the same time for 1 queued video, ONLY 1 gets `should_run: true` and the rest get `should_run: false`.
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

### Step 2 & 3: Choose Render Branch (Code 3D/2D vs External Video API like Veo 3 / Muse AI / Kling)
Check `job_meta.json -> source_config.kind` (and any `--render-backend` requested in your schedule prompt):

#### Branch A — Code Simulation (`code_3d`, default when `source_config.kind == "antigravity_code"`):
1. Push live status to Render so the user sees progress on their phone:
   ```bash
   uv run python -m app.remote_worker status <job_id> CODING --stage CODER --msg "Designing custom 3D simulation"
   ```
2. Inspect EVERY downloaded image in `job.image_paths`. Read `job.brief`, `job.max_part_sec`, `job.feedback_history` (ALL cumulative feedbacks from `v1`, `v2`, ... — NEVER regress any prior version fix!), AND EVERY active rule in `memory.rules` (`id`, `topic`, `rule_text` — read each rule verbatim as written by the user).
3. Write custom `scene.html` (3D WebGL/Three.js) or `sim.py` (`BaseGameSim` + `gfx3d`) into `<job.work_dir>/` obeying every applicable active Memory rule and every accumulated feedback item, with pentatonic/SFX audio, 2s visual hook, escalating mechanics, and true full-clear winner.
4. Render via Rule-Enforcement Harness (Self-debug up to 3 tries):
   ```bash
   uv run python -m app.remote_worker render <job_id> --fps 30
   ```

#### Branch B — External Video AI Provider (`veo_api` / `muse_api` / `kling_api` / `custom_webhook`):
Use this branch when `source_config.kind` is one of `veo_api`, `muse_api`, `kling_api`, `custom_webhook` OR when the scheduled run explicitly requests `--render-backend veo_api` / `muse_api`:
1. Push live status:
   ```bash
   uv run python -m app.remote_worker status <job_id> RENDERING --stage SOURCE_API --msg "Generating video via external video provider"
   ```
2. Inspect `job.image_paths`, `job.brief`, `job.feedback_history`, and `memory.rules`. Craft a crisp, cinematic **100% English** vertical 9:16 video generation prompt that incorporates the reference visual style, active Memory rules, and decisive winner ending, and write it to `<job.work_dir>/video_prompt.txt`.
3. Call `render-external` (automatically calls Google Veo 3 / Muse AI / Kling / Custom Webhook using saved `source_config` or env vars `GEMINI_API_KEY` / `EXTERNAL_VIDEO_API_URL` + `EXTERNAL_VIDEO_API_KEY`, downloads raw MP4, normalizes to 9:16 1080×1920, auto-splits parts, adds EN Bio CTA + Winner card, and builds `qa_sheet.jpg`):
   ```bash
   uv run python -m app.remote_worker render-external <job_id> \
     --provider <veo_api|muse_api|kling_api|custom_webhook> \
     --prompt-file "<job.work_dir>/video_prompt.txt" \
     --winner "<English Winner Name>"
   ```

#### Branch C — Voiceover Video (`job_meta.json -> video_type == "voiceover"`, `language == "vi" | "en"`):
Use this branch whenever `video_type == "voiceover"` (Vietnamese or English narrated videos created from the **Giọng đọc** studio):
1. Push live status:
   ```bash
   uv run python -m app.remote_worker status <job_id> RENDERING --stage TTS --msg "Generating visual + voiceover narration"
   ```
2. Produce the base visual video first (either render custom `scene.html`/`sim.py` matching `job.brief` & `job.image_paths`, OR generate via `render-external`, OR omit `--base-video` to auto-build a smooth 9:16 Ken Burns video from `job.image_paths`).
3. Run `voice-dub` to synthesize speech (ElevenLabs API or Local TTS: `edge_tts` / `local_http` / `local_offline`), mix ducked audio, burn UTF-8 Safe-Zone subtitles (Vietnamese diacritics supported for `vi`; 0% Vietnamese enforced for `en`), auto-split with language-matched CTA/Outro cards, and generate `qa_sheet.jpg` + `render_result.json`:
   ```bash
   uv run python -m app.remote_worker voice-dub <job_id> \
     --base-video "<optional_base_mp4_path>"
   ```
4. For QA audit on `qa_sheet.jpg`: if `language == "vi"`, Vietnamese subtitles/CTA/outro are expected and valid (`no_vietnamese` is NOT a failure); if `language == "en"`, enforce 0% Vietnamese strictly.

If any branch returns `ok: false`, inspect the error, fix and retry (max 3 tries for Code 3D, 2 tries for External API / Voiceover). If still failing, report `FAILED` via `uv run python -m app.remote_worker status <job_id> FAILED --msg "..."` and continue to the next job.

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
