# VideoGen Studio Backend — Muse v2 Creative Contract & Changelog

Status: **P0, P1, P2 implemented & deployed** (100% backward-compatible with legacy v1 jobs).

## 1. Compatibility & Result v2 Opt-In

- `GET /api/muse` and `POST /api/muse/jobs/claim` return top-level:
  ```json
  "capabilities": {
    "creative_report": true,
    "duration_range": true,
    "regeneration_budget": true,
    "creative_freedom": true,
    "flexible_beats": true
  }
  ```
- Each item in `claim.jobs[]` includes:
  - Legacy job (no v2 fields): `"result_schema_version": 1`, `"supports_creative_report": false`, `"duration_mode": "exact"`, `"creative_freedom": "strict"`, `"regeneration_budget": 0`, `"allow_trim": false`.
  - New v2 job (uses range/balanced/regen/creative spec): `"result_schema_version": 2`, `"supports_creative_report": true`.
- `POST /api/muse/jobs/result` ALWAYS accepts the legacy payload without `creative_report` (never rejects if omitted) and persists `creative_report` when supplied.

## 2. Exact Field Names Returned in `POST /api/muse/jobs/claim` (`jobs[i]`)

### P0 — Duration, Quota, Creative Freedom, Creative Brief, Flexible Beats, Memory Rules
- **Duration & Quota**:
  - `duration_seconds` (legacy int)
  - `duration_mode`: `"exact" | "range"`
  - `duration_target_seconds`: `int` (optional)
  - `duration_min_seconds`: `int` (optional)
  - `duration_max_seconds`: `int` (optional)
  - `source_clip_budget`: `int` (1..6)
  - `regeneration_budget`: `int` (0..6, granted within `min(worker_limit, clip_limit)` without ever cutting `source_clip_budget`)
  - `allow_trim`: `bool`
- **Creative Freedom**:
  - `creative_freedom`: `"strict" | "balanced" | "high"`
  - `must_keep`: `string[]` (optional)
  - `can_change`: `string[]` (optional)
  - `avoid`: `string[]` (optional)
- **Creative Brief (`creative` object, optional)**:
  - `format`: `"character_task" | "impossible_rule" | "transformation" | "fictional_versus" | "mini_world" | "other"`
  - `series_id`, `audience_promise`, `market`, `platform`, `language`, `hook_type`, `hook_text`, `open_loop`, `payoff`, `share_reason`, `save_reason`, `comment_prompt`, `loop_ending`
- **Flexible Beats (`segments[]`, optional)**:
  - `index`, `duration_seconds` (= `target_seconds`), `purpose` (`hook | setup | escalation | reversal | payoff | loop`), `target_seconds`, `min_seconds`, `max_seconds`, `prompt`, `dialogue`, `caption_text`, `camera`, `audio_cue`, `continuity` (`same_scene | new_scene | match_cut`), `reference_image_indices`, `reference_image_urls`
- **Memory Rules (`memory_rules[]`)**:
  - `id`, `topic`, `polarity`, `priority` (`must | should | nice_to_have`), `scope` (`character | setting | style | story | audio | other`), `rule_text`
  - `nice_to_have` rules never fail `memory_audit.all_passed`.
  - Conflicting active rules block queueing (`HTTP 409`) and are queryable at `GET /api/memory/conflicts`.

### P1 — Bibles, Captions/Audio/Rights/Disclosure, Result `creative_report`, Winner Rules, Experiments
- `character_bible`, `set_bible`
- `captions` (`enabled`, `language`, `style`, `render_engine: "ffmpeg"`, `items: [{start, end, text}]`)
- `audio` (`music_mood`, `music_asset_id`, `sfx`, `voice_id`, `dialogue_mode`)
- `rights` (`music_license`, `image_rights`, `character_ip`, `notes`)
- `disclosure` (`ai_generated`, `realistic`, `platform_label_required`)
- `requires_winner`: `bool` — `true` **only** for `creative.format == "fictional_versus"`; `false` for all other formats (where `winner: null` is accepted).
- Experiment fields (present both nested in `experiment` and flat at job top level): `experiment_id`, `hypothesis`, `variant_id`, `changed_variable`, `parent_job_id`.
- `POST /api/muse/jobs/result` optional `creative_report`:
  - `actual_duration_seconds`, `source_clips_generated`, `source_clips_used`, `regenerations`, `rejected_reasons`, `format`, `hook_type`, `beat_timings: [{purpose, start, end}]`, `qa: {first_frame_clear, character_drift, text_artifacts, audio_issues, payoff_clear}`
- QA (`muse_qa.inspect_video`): checks `duration_min_seconds <= duration <= duration_max_seconds` (±0.15s container tolerance) when `duration_mode == "range"`, and `abs(duration - duration_seconds) <= 0.15` when `duration_mode == "exact"`.

### P2 — Publications, Time-Series Analytics & Controlled Test Plans
- `POST/GET /api/publications`, `GET /api/jobs/{job_id}/publications`
- `POST /api/analytics/snapshots`, `POST/GET /api/jobs/{job_id}/analytics` (multiple `24h` / `72h` / `7d` / `custom` snapshots, retention curve, auto `biggest_drop_second` & `biggest_drop_beat`, channel+format median benchmarks, quantitative `feedback`, and automatic `analytics_feedback` in child job claims)
- `GET /api/experiments`, `GET /api/experiments/{experiment_id}`
- `POST/GET /api/experiments/plans`, `GET /api/experiments/plans/{plan_id}/evaluate`
