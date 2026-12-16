"""Structured creative specs, duration/quota budgeting, validation, and analytics helpers.

All fields are optional and fully backward-compatible with legacy jobs.
"""
from __future__ import annotations

import math
import re
import statistics
import unicodedata
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

DURATION_MODES = ("exact", "range")
CREATIVE_FREEDOMS = ("strict", "balanced", "high")
CREATIVE_FORMATS = (
    "character_task",
    "impossible_rule",
    "transformation",
    "fictional_versus",
    "mini_world",
    "other",
)
COMPETITIVE_FORMATS = frozenset({"fictional_versus"})
HOOK_TYPES = ("visual_shock", "question", "impossible", "before_after", "challenge", "other")
BEAT_PURPOSES = ("hook", "setup", "escalation", "reversal", "payoff", "loop")
CONTINUITY_MODES = ("same_scene", "new_scene", "match_cut")
MEMORY_PRIORITIES = ("must", "should", "nice_to_have")
MEMORY_SCOPES = ("character", "setting", "style", "story", "audio", "other")
ANALYTICS_WINDOWS = ("24h", "72h", "7d", "custom")


class CreativeBrief(BaseModel):
    format: Literal[
        "character_task",
        "impossible_rule",
        "transformation",
        "fictional_versus",
        "mini_world",
        "other",
    ] = "other"
    series_id: str | None = Field(default=None, max_length=128)
    audience_promise: str | None = Field(default=None, max_length=500)
    market: str | None = Field(default=None, max_length=64)
    platform: str | None = Field(default=None, max_length=64)
    language: str | None = Field(default=None, max_length=32)
    hook_type: Literal[
        "visual_shock",
        "question",
        "impossible",
        "before_after",
        "challenge",
        "other",
    ] | None = None
    hook_text: str | None = Field(default=None, max_length=240)
    open_loop: str | None = Field(default=None, max_length=400)
    payoff: str | None = Field(default=None, max_length=500)
    share_reason: str | None = Field(default=None, max_length=400)
    save_reason: str | None = Field(default=None, max_length=400)
    comment_prompt: str | None = Field(default=None, max_length=400)
    loop_ending: bool | None = None


class BeatSegment(BaseModel):
    index: int | None = Field(default=None, ge=1, le=20)
    purpose: Literal["hook", "setup", "escalation", "reversal", "payoff", "loop"] | None = None
    target_seconds: float | None = Field(default=None, ge=1, le=60)
    min_seconds: float | None = Field(default=None, ge=1, le=60)
    max_seconds: float | None = Field(default=None, ge=1, le=60)
    duration_seconds: float | None = Field(default=None, ge=1, le=60)
    prompt: str = Field(min_length=1, max_length=4000)
    dialogue: str | None = Field(default=None, max_length=1000)
    caption_text: str | None = Field(default=None, max_length=400)
    camera: str | None = Field(default=None, max_length=300)
    audio_cue: str | None = Field(default=None, max_length=300)
    continuity: Literal["same_scene", "new_scene", "match_cut"] | None = None
    reference_image_urls: list[str] = Field(default_factory=list, max_length=8)
    reference_image_indices: list[int] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def _validate_bounds(self) -> "BeatSegment":
        if self.target_seconds is None and self.duration_seconds is not None:
            self.target_seconds = self.duration_seconds
        if self.min_seconds is not None and self.max_seconds is not None:
            if self.min_seconds > self.max_seconds:
                raise ValueError("Segment min_seconds must be <= max_seconds")
        if self.target_seconds is not None:
            if self.min_seconds is not None and self.target_seconds < self.min_seconds:
                raise ValueError("Segment target_seconds must be >= min_seconds")
            if self.max_seconds is not None and self.target_seconds > self.max_seconds:
                raise ValueError("Segment target_seconds must be <= max_seconds")
        return self


class CaptionItem(BaseModel):
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    text: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def _check_times(self) -> "CaptionItem":
        if self.end <= self.start:
            raise ValueError("Caption item end must be > start")
        return self


class CaptionsConfig(BaseModel):
    enabled: bool = False
    language: str | None = Field(default=None, max_length=32)
    style: str | None = Field(default=None, max_length=120)
    render_engine: Literal["ffmpeg", "system"] = "ffmpeg"
    items: list[CaptionItem] = Field(default_factory=list, max_length=200)


class AudioConfig(BaseModel):
    music_mood: str | None = Field(default=None, max_length=200)
    music_asset_id: str | None = Field(default=None, max_length=200)
    sfx: list[str] | str | None = None
    voice_id: str | None = Field(default=None, max_length=200)
    dialogue_mode: str | None = Field(default=None, max_length=64)


class RightsConfig(BaseModel):
    music_license: str | None = Field(default=None, max_length=200)
    image_rights: str | None = Field(default=None, max_length=200)
    character_ip: str | None = Field(default=None, max_length=200)
    notes: str | None = Field(default=None, max_length=1000)


class DisclosureConfig(BaseModel):
    ai_generated: bool = True
    realistic: bool = False
    platform_label_required: bool = False


class ExperimentMeta(BaseModel):
    experiment_id: str | None = Field(default=None, max_length=128)
    hypothesis: str | None = Field(default=None, max_length=600)
    variant_id: str | None = Field(default=None, max_length=128)
    changed_variable: str | None = Field(default=None, max_length=128)
    parent_job_id: str | None = Field(default=None, max_length=128)


class BeatTiming(BaseModel):
    purpose: str | None = Field(default=None, max_length=64)
    start: float = Field(ge=0)
    end: float = Field(ge=0)


class CreativeQA(BaseModel):
    first_frame_clear: bool | None = None
    character_drift: Literal["low", "medium", "high"] | None = None
    text_artifacts: bool | None = None
    audio_issues: list[str] = Field(default_factory=list, max_length=50)
    payoff_clear: bool | None = None


class CreativeReport(BaseModel):
    actual_duration_seconds: float | None = Field(default=None, gt=0, le=65)
    source_clips_generated: int | None = Field(default=None, ge=0, le=50)
    source_clips_used: int | None = Field(default=None, ge=0, le=50)
    regenerations: int | None = Field(default=None, ge=0, le=50)
    rejected_reasons: list[str] = Field(default_factory=list, max_length=50)
    format: str | None = Field(default=None, max_length=64)
    hook_type: str | None = Field(default=None, max_length=64)
    beat_timings: list[BeatTiming] = Field(default_factory=list, max_length=30)
    qa: CreativeQA | None = None


class RetentionPoint(BaseModel):
    second: float | None = Field(default=None, ge=0)
    pct: float | None = Field(default=None, ge=0, le=100)
    beat_purpose: str | None = Field(default=None, max_length=64)
    retention: float = Field(ge=0, le=100)

    @field_validator("retention")
    @classmethod
    def _normalize_retention(cls, v: float) -> float:
        # Allow both 0..1 ratio or 0..100 percentage; normalize internally to 0..100
        if 0.0 < v <= 1.0:
            return round(v * 100.0, 2)
        return round(float(v), 2)


# --- Normalization & Validation Helpers ---

_ENGAGEMENT_BAIT_RE = re.compile(
    r"(?:"
    r"\b(?:comment|type|drop)\s+['\"]?(?:1|2|yes|no|done|emoji|part\s*2)['\"]?\b"
    r"|\btag\s+\d+\s*(?:friends?|people|bạn|người)\b"
    r"|\bbình\s*luận\s+['\"]?(?:1|2|có|không|xin)['\"]?\b"
    r"|\b(?:like|follow|tim|share)\s+(?:để|for|to)\s+(?:nhận|win|xem\s+tiếp|get\s+part)\b"
    r")",
    re.IGNORECASE,
)

_ACTION_CONNECTOR_RE = re.compile(
    r"(?:\bthen\b|\band then\b|\bafter that\b|\bnext\b|\bfinally\b|\bsau đó\b|\brồi\b|\btiếp theo\b|[;])",
    re.IGNORECASE,
)

_UNCLEAR_RIGHTS_VALUES = frozenset({"", "unknown", "unverified", "unclear", "none", "tbd", "pending"})


def _fold_text(text: str) -> str:
    s = unicodedata.normalize("NFD", (text or "").lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("đ", "d")
    return re.sub(r"\s+", " ", s).strip()


def _text_tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", _fold_text(text)) if len(t) >= 2}


def _jaccard_similarity(a: str, b: str) -> float:
    ta, tb = _text_tokens(a), _text_tokens(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def normalize_duration_and_budget(
    *,
    max_part_sec: int | None,
    duration_mode: str | None = None,
    duration_target_seconds: int | None = None,
    duration_min_seconds: int | None = None,
    duration_max_seconds: int | None = None,
    source_clip_budget: int | None = None,
    regeneration_budget: int | None = None,
    allow_trim: bool | None = None,
    segments: list[dict[str, Any]] | None = None,
    is_muse: bool = True,
) -> dict[str, Any]:
    """Validate and normalize flexible duration + quota budget parameters."""
    mode = (duration_mode or "exact").strip().lower()
    if mode not in DURATION_MODES:
        raise ValueError("duration_mode must be 'exact' or 'range'")

    target = int(duration_target_seconds) if duration_target_seconds is not None else None
    dmin = int(duration_min_seconds) if duration_min_seconds is not None else None
    dmax = int(duration_max_seconds) if duration_max_seconds is not None else None

    if mode == "range":
        if dmin is None and dmax is None:
            base = int(target or max_part_sec or 26)
            dmin = max(3, base - 5)
            dmax = min(60, base + 5)
        elif dmin is None:
            dmin = max(3, min(dmax or 30, (target or dmax or 20) - 5))
        elif dmax is None:
            dmax = min(60, max(dmin, target or max_part_sec or min(60, dmin + 10)))

        if is_muse and not (3 <= dmin <= dmax <= 60):
            raise ValueError("Muse duration range must satisfy 3 <= duration_min_seconds <= duration_max_seconds <= 60")
        if not is_muse and not (3 <= dmin <= dmax <= 90):
            raise ValueError("Duration range must satisfy 3 <= duration_min_seconds <= duration_max_seconds <= 90")

        if target is None:
            target = max(dmin, min(dmax, int(max_part_sec) if max_part_sec is not None else (dmin + dmax) // 2))
        elif not (dmin <= target <= dmax):
            raise ValueError("duration_target_seconds must be within [duration_min_seconds, duration_max_seconds]")

        effective_max_part = int(max_part_sec) if max_part_sec is not None else dmax
        if is_muse and not (3 <= effective_max_part <= 60):
            raise ValueError("Muse duration_seconds must be between 3 and 60")
        if allow_trim is None:
            allow_trim = True
    else:
        effective_max_part = int(max_part_sec) if max_part_sec is not None else (target or (10 if is_muse else 45))
        if dmin is not None and dmax is not None and dmin > dmax:
            raise ValueError("duration_min_seconds must be <= duration_max_seconds")
        if target is not None and is_muse and not (3 <= target <= 60):
            raise ValueError("duration_target_seconds must be between 3 and 60")

    src_budget: int | None = None
    if source_clip_budget is not None:
        src_budget = int(source_clip_budget)
        if not (1 <= src_budget <= 6):
            raise ValueError("source_clip_budget must be between 1 and 6")
    elif segments:
        # Each beat in Muse uses at most 1 source clip (up to 10s each)
        computed = sum(max(1, math.ceil(float(s.get("max_seconds") or s.get("target_seconds") or 10) / 10.0)) for s in segments)
        src_budget = max(1, min(6, computed))

    regen_budget = int(regeneration_budget) if regeneration_budget is not None else 0
    if not (0 <= regen_budget <= 6):
        raise ValueError("regeneration_budget must be between 0 and 6")

    return {
        "max_part_sec": effective_max_part,
        "duration_mode": mode,
        "duration_target_seconds": target,
        "duration_min_seconds": dmin,
        "duration_max_seconds": dmax,
        "source_clip_budget": src_budget,
        "regeneration_budget": regen_budget,
        "allow_trim": allow_trim,
    }


def compute_job_clip_budgets(job_row: dict[str, Any]) -> tuple[int, int]:
    """Return (source_clip_budget, regeneration_budget) for a job row."""
    raw_src = job_row.get("source_clip_budget")
    if raw_src is not None:
        src = max(1, int(raw_src))
    else:
        sec = int(job_row.get("max_part_sec") or 10)
        src = max(1, (sec + 9) // 10)
    regen = max(0, int(job_row.get("regeneration_budget") or 0))
    return src, regen


def allocate_jobs_within_quota(
    candidates: list[dict[str, Any]],
    clip_budget: int,
    video_limit: int,
) -> list[tuple[dict[str, Any], int, int]]:
    """Select jobs in FIFO order respecting source_clip_budget + regeneration_budget.

    Returns list of `(row, source_clips, granted_regeneration_budget)`.
    - Never exceeds `clip_budget` or `video_limit`.
    - Never silently cuts `source_clip_budget`.
    - If a single head job cannot fit with full regeneration_budget, gracefully reduces
      `regeneration_budget` down to `clip_budget - source_clips` (if `source_clips <= clip_budget`)
      so it doesn't starve forever; if subsequent jobs don't fit with full budget, leaves them
      for the next run.
    """
    remaining = max(0, int(clip_budget))
    selected: list[tuple[dict[str, Any], int, int]] = []
    for row in candidates:
        if len(selected) >= video_limit:
            break
        src, req_regen = compute_job_clip_budgets(row)
        if src > remaining:
            break
        full_cost = src + req_regen
        if full_cost <= remaining:
            selected.append((row, src, req_regen))
            remaining -= full_cost
        elif not selected:
            # Head job fits source clips, reduce regen budget instead of starving or cutting content
            granted_regen = max(0, remaining - src)
            selected.append((row, src, granted_regen))
            remaining -= src + granted_regen
            break
        else:
            # Leave subsequent job for the next cycle so it keeps its full regeneration_budget
            break
    return selected


def requires_winner(job: dict[str, Any] | None) -> bool:
    """Winner is ONLY required for competitive formats (e.g. fictional_versus).

    Non-competitive formats (character_task, impossible_rule, transformation, mini_world, other)
    and legacy Muse jobs without an explicit versus format allow winner=None.
    """
    if not job:
        return False
    fmt = (job.get("creative_format") or "").strip().lower()
    if not fmt:
        creative = job.get("creative")
        if isinstance(creative, dict):
            fmt = str(creative.get("format") or "").strip().lower()
    return fmt in COMPETITIVE_FORMATS


def normalize_creative_freedom(value: str | None) -> str:
    raw = (value or "strict").strip().lower()
    if raw not in CREATIVE_FREEDOMS:
        raise ValueError("creative_freedom must be 'strict', 'balanced', or 'high'")
    return raw


def parse_and_validate_creative_payload(
    raw: dict[str, Any],
    *,
    is_muse: bool = True,
    existing_jobs: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse optional P0/P1 creative fields from a job creation/intake payload.

    Returns `(normalized_fields, validation_warnings)`.
    Raises `ValueError` for invalid enum/bound inputs.
    """
    warnings: list[dict[str, Any]] = []

    creative_freedom = normalize_creative_freedom(raw.get("creative_freedom"))

    def _str_list(key: str) -> list[str] | None:
        v = raw.get(key)
        if v is None:
            return None
        if not isinstance(v, list):
            raise ValueError(f"{key} must be a list of strings")
        return [str(x).strip() for x in v if str(x).strip()]

    must_keep = _str_list("must_keep")
    can_change = _str_list("can_change")
    avoid = _str_list("avoid")

    creative_obj: dict[str, Any] | None = None
    if raw.get("creative") is not None:
        if not isinstance(raw["creative"], dict):
            raise ValueError("creative must be an object")
        creative_obj = CreativeBrief(**raw["creative"]).model_dump(exclude_none=False)

    segments_list: list[dict[str, Any]] | None = None
    if raw.get("segments") is not None:
        if not isinstance(raw["segments"], list):
            raise ValueError("segments must be a list")
        segments_list = []
        for idx, seg_raw in enumerate(raw["segments"], 1):
            if not isinstance(seg_raw, dict):
                raise ValueError(f"segments[{idx - 1}] must be an object")
            seg_model = BeatSegment(**seg_raw)
            d = seg_model.model_dump(exclude_none=True)
            d.setdefault("index", idx)
            segments_list.append(d)

    captions_obj: dict[str, Any] | None = None
    if raw.get("captions") is not None:
        if not isinstance(raw["captions"], dict):
            raise ValueError("captions must be an object")
        captions_obj = CaptionsConfig(**raw["captions"]).model_dump(exclude_none=True)

    audio_obj: dict[str, Any] | None = None
    if raw.get("audio") is not None:
        if not isinstance(raw["audio"], dict):
            raise ValueError("audio must be an object")
        audio_obj = AudioConfig(**raw["audio"]).model_dump(exclude_none=True)

    rights_obj: dict[str, Any] | None = None
    if raw.get("rights") is not None:
        if not isinstance(raw["rights"], dict):
            raise ValueError("rights must be an object")
        rights_obj = RightsConfig(**raw["rights"]).model_dump(exclude_none=True)

    disclosure_obj: dict[str, Any] | None = None
    if raw.get("disclosure") is not None:
        if not isinstance(raw["disclosure"], dict):
            raise ValueError("disclosure must be an object")
        disclosure_obj = DisclosureConfig(**raw["disclosure"]).model_dump()

    character_bible = raw.get("character_bible")
    if character_bible is not None and not isinstance(character_bible, (dict, list)):
        raise ValueError("character_bible must be an object or list")

    set_bible = raw.get("set_bible")
    if set_bible is not None and not isinstance(set_bible, dict):
        raise ValueError("set_bible must be an object")

    exp_raw: dict[str, Any] = {}
    if isinstance(raw.get("experiment"), dict):
        exp_raw.update(raw["experiment"])
    for ek in ("experiment_id", "hypothesis", "variant_id", "changed_variable", "parent_job_id"):
        if raw.get(ek) is not None:
            exp_raw[ek] = raw[ek]
    experiment_obj: dict[str, Any] | None = None
    if exp_raw:
        experiment_obj = ExperimentMeta(**exp_raw).model_dump(exclude_none=True)

    # Duration & budget normalization
    raw_sec = raw.get("max_part_sec")
    if raw_sec is None and raw.get("duration_seconds") is not None:
        raw_sec = raw.get("duration_seconds")
    dur_cfg = normalize_duration_and_budget(
        max_part_sec=raw_sec,
        duration_mode=raw.get("duration_mode"),
        duration_target_seconds=raw.get("duration_target_seconds"),
        duration_min_seconds=raw.get("duration_min_seconds"),
        duration_max_seconds=raw.get("duration_max_seconds"),
        source_clip_budget=raw.get("source_clip_budget"),
        regeneration_budget=raw.get("regeneration_budget"),
        allow_trim=raw.get("allow_trim"),
        segments=segments_list,
        is_muse=is_muse,
    )

    # --- Creative & Craft Warnings ---
    if segments_list:
        first_purpose = segments_list[0].get("purpose")
        if first_purpose and first_purpose != "hook":
            warnings.append({
                "code": "MISSING_FIRST_HOOK",
                "severity": "warning",
                "segment_index": 1,
                "message": "Beat đầu tiên nên có purpose='hook' để giữ người xem trong 2 giây đầu.",
            })
        elif not first_purpose:
            warnings.append({
                "code": "MISSING_FIRST_HOOK",
                "severity": "warning",
                "segment_index": 1,
                "message": "Beat đầu tiên chưa khai báo purpose='hook'.",
            })

        purposes = [s.get("purpose") for s in segments_list]
        last_purpose = purposes[-1]
        has_valid_payoff = last_purpose == "payoff" or (
            last_purpose == "loop" and len(purposes) >= 2 and purposes[-2] == "payoff"
        )
        if not has_valid_payoff:
            warnings.append({
                "code": "MISSING_FINAL_PAYOFF",
                "severity": "warning",
                "segment_index": len(segments_list),
                "message": "Beat cuối nên có purpose='payoff' (hoặc 'loop' nối ngay sau 'payoff').",
            })

        for idx, seg in enumerate(segments_list, 1):
            prompt_txt = seg.get("prompt") or ""
            # Too many physical actions heuristic
            connector_hits = len(_ACTION_CONNECTOR_RE.findall(prompt_txt))
            sentence_parts = [p.strip() for p in re.split(r"[.!?]+", prompt_txt) if len(p.strip()) > 12]
            if connector_hits >= 3 or len(sentence_parts) >= 4:
                warnings.append({
                    "code": "TOO_MANY_ACTIONS",
                    "severity": "warning",
                    "segment_index": idx,
                    "message": f"Segment {idx} có vẻ nhồi nhiều hơn 1-2 hành động vật lý; nên tách hoặc rút gọn để Muse render chính xác.",
                })
            # Dialogue length vs target_seconds
            dlg = (seg.get("dialogue") or "").strip()
            t_sec = float(seg.get("target_seconds") or seg.get("duration_seconds") or 10)
            if dlg:
                word_count = len(dlg.split())
                est_sec = word_count / 2.6
                if est_sec > t_sec * 0.85:
                    warnings.append({
                        "code": "DIALOGUE_TOO_LONG",
                        "severity": "warning",
                        "segment_index": idx,
                        "message": f"Thoại segment {idx} ({word_count} từ, ~{est_sec:.1f}s) quá dài so với target_seconds={t_sec:g}s.",
                    })
            if float(seg.get("max_seconds") or seg.get("target_seconds") or 0) > 10 and is_muse:
                warnings.append({
                    "code": "EXCEEDS_MUSE_CLIP_10S",
                    "severity": "warning",
                    "segment_index": idx,
                    "message": f"Segment {idx} vượt quá 10 giây (giới hạn mỗi source clip của Muse Video là ~10 giây).",
                })

    # Long video warning without escalation/reversal
    eff_dur = dur_cfg.get("duration_max_seconds") or dur_cfg.get("max_part_sec") or 0
    if eff_dur >= 45:
        purposes_set = {s.get("purpose") for s in (segments_list or [])}
        if not ({"escalation", "reversal"} & purposes_set):
            warnings.append({
                "code": "LONG_DURATION_LOW_ESCALATION",
                "severity": "warning",
                "message": "Video 45-60s rất dễ chán nếu thiếu leo thang (escalation/reversal); khuyến nghị mặc định 20-30s (2-3 source clip).",
            })

    # Engagement bait detection
    bait_surfaces = [
        ("creative.comment_prompt", (creative_obj or {}).get("comment_prompt") or ""),
        ("creative.hook_text", (creative_obj or {}).get("hook_text") or ""),
        ("brief", str(raw.get("brief") or "")),
    ]
    for surface, txt in bait_surfaces:
        if txt and _ENGAGEMENT_BAIT_RE.search(txt):
            warnings.append({
                "code": "ENGAGEMENT_BAIT",
                "severity": "warning",
                "field": surface,
                "message": f"Phát hiện dấu hiệu engagement bait trong {surface} ('comment 1', 'tag 3 người'...). Hãy dùng câu hỏi tranh luận thật thay thế.",
            })

    # Rights safety check
    if audio_obj and audio_obj.get("music_asset_id"):
        lic = str((rights_obj or {}).get("music_license") or "").strip().lower()
        if lic in _UNCLEAR_RIGHTS_VALUES:
            warnings.append({
                "code": "UNCLEAR_MUSIC_RIGHTS",
                "severity": "warning",
                "message": "Đã chỉ định music_asset_id nhưng rights.music_license chưa rõ ràng.",
            })
    if rights_obj:
        for rk in ("music_license", "image_rights", "character_ip"):
            val = str(rights_obj.get(rk) or "").strip().lower()
            if val in ("unknown", "unverified", "unclear"):
                warnings.append({
                    "code": "UNCLEAR_RIGHTS",
                    "severity": "warning",
                    "field": f"rights.{rk}",
                    "message": f"Quyền sử dụng rights.{rk} chưa được xác minh; không nên dùng nhạc/IP/người thật khi quyền chưa rõ.",
                })

    # Duplicate / template mass-produced check (Section I)
    if creative_obj and existing_jobs:
        dup_matches = detect_similar_creative_jobs(
            creative_obj,
            existing_jobs,
            parent_job_id=(experiment_obj or {}).get("parent_job_id"),
            changed_variable=(experiment_obj or {}).get("changed_variable"),
        )
        if dup_matches:
            top = dup_matches[0]
            warnings.append({
                "code": "DUPLICATE_TEMPLATE_RISK",
                "severity": "warning",
                "similar_job_ids": [m["job_id"] for m in dup_matches[:3]],
                "similarity": top["similarity"],
                "message": (
                    f"Job này quá giống job cũ {top['job_id']} về format + hook + open_loop + payoff "
                    f"(độ giống {int(top['similarity'] * 100)}%). Hãy đổi ít nhất 1 biến chính để tránh nội dung template."
                ),
            })

    creative_spec: dict[str, Any] = {}
    if must_keep is not None:
        creative_spec["must_keep"] = must_keep
    if can_change is not None:
        creative_spec["can_change"] = can_change
    if avoid is not None:
        creative_spec["avoid"] = avoid
    if creative_obj is not None:
        creative_spec["creative"] = creative_obj
    if segments_list is not None:
        creative_spec["segments"] = segments_list
    if character_bible is not None:
        creative_spec["character_bible"] = character_bible
    if set_bible is not None:
        creative_spec["set_bible"] = set_bible
    if captions_obj is not None:
        creative_spec["captions"] = captions_obj
    if audio_obj is not None:
        creative_spec["audio"] = audio_obj
    if rights_obj is not None:
        creative_spec["rights"] = rights_obj
    if disclosure_obj is not None:
        creative_spec["disclosure"] = disclosure_obj
    if experiment_obj is not None:
        creative_spec["experiment"] = experiment_obj
    if warnings:
        creative_spec["validation_warnings"] = warnings

    normalized = {
        **dur_cfg,
        "creative_freedom": creative_freedom,
        "creative_spec": creative_spec if creative_spec else None,
        "creative_format": (creative_obj or {}).get("format"),
        "series_id": (creative_obj or {}).get("series_id"),
        "experiment_id": (experiment_obj or {}).get("experiment_id"),
        "parent_job_id": (experiment_obj or {}).get("parent_job_id"),
    }
    return normalized, warnings


def detect_similar_creative_jobs(
    candidate_creative: dict[str, Any],
    existing_jobs: list[dict[str, Any]],
    *,
    parent_job_id: str | None = None,
    changed_variable: str | None = None,
    threshold: float = 0.72,
) -> list[dict[str, Any]]:
    """Detect existing jobs that look nearly identical in format + hook + open_loop + payoff."""
    cand_fmt = str(candidate_creative.get("format") or "").strip().lower()
    if not cand_fmt:
        return []
    cand_hook = f"{candidate_creative.get('hook_type') or ''} {candidate_creative.get('hook_text') or ''}".strip()
    cand_loop = str(candidate_creative.get("open_loop") or "").strip()
    cand_payoff = str(candidate_creative.get("payoff") or "").strip()
    cand_sig = " ".join(x for x in (cand_hook, cand_loop, cand_payoff) if x).strip()
    if not cand_sig:
        return []

    matches: list[dict[str, Any]] = []
    for job in existing_jobs:
        if job.get("status") == "REJECTED":
            continue
        other = job.get("creative")
        if not isinstance(other, dict):
            continue
        other_fmt = str(other.get("format") or "").strip().lower()
        if other_fmt != cand_fmt:
            continue
        other_hook = f"{other.get('hook_type') or ''} {other.get('hook_text') or ''}".strip()
        other_loop = str(other.get("open_loop") or "").strip()
        other_payoff = str(other.get("payoff") or "").strip()
        other_sig = " ".join(x for x in (other_hook, other_loop, other_payoff) if x).strip()
        if not other_sig:
            continue

        sim = _jaccard_similarity(cand_sig, other_sig)
        # If this is an explicit experiment variant of parent_job_id and the changed_variable actually differs, allow it
        if parent_job_id and job.get("id") == parent_job_id and changed_variable:
            cv = changed_variable.strip().lower()
            if cv == "hook" and _jaccard_similarity(cand_hook, other_hook) < 0.7:
                continue
            if cv == "payoff" and _jaccard_similarity(cand_payoff, other_payoff) < 0.7:
                continue
            if cv == "open_loop" and _jaccard_similarity(cand_loop, other_loop) < 0.7:
                continue
            if cv in ("duration", "length", "pacing"):
                continue

        if sim >= threshold:
            matches.append({"job_id": job["id"], "title": job.get("title", ""), "similarity": round(sim, 3)})

    matches.sort(key=lambda m: m["similarity"], reverse=True)
    return matches


# --- Analytics, Retention Drop-Off & Channel/Format Median Benchmarking (P2) ---

def analyze_retention_drop(
    retention_curve: list[dict[str, Any]],
    beat_timings: list[dict[str, Any]] | None = None,
    segments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Identify the largest single drop-off moment and map it to the corresponding beat."""
    if not retention_curve or len(retention_curve) < 2:
        return {"biggest_drop_second": None, "biggest_drop_delta": None, "biggest_drop_beat": None}

    # Sort by second if present, else by pct
    has_sec = all(p.get("second") is not None for p in retention_curve)
    ordered = sorted(
        retention_curve,
        key=lambda p: float(p["second"]) if has_sec else float(p.get("pct") or 0.0),
    )

    best_drop = 0.0
    best_point: dict[str, Any] | None = None
    for prev, cur in zip(ordered, ordered[1:]):
        delta = float(prev.get("retention") or 0.0) - float(cur.get("retention") or 0.0)
        if delta > best_drop:
            best_drop = delta
            best_point = cur

    if not best_point or best_drop <= 0:
        return {"biggest_drop_second": None, "biggest_drop_delta": 0.0, "biggest_drop_beat": None}

    drop_sec = float(best_point["second"]) if best_point.get("second") is not None else None
    drop_beat = best_point.get("beat_purpose")

    if not drop_beat and drop_sec is not None:
        if beat_timings:
            for bt in beat_timings:
                st = float(bt.get("start") or 0.0)
                en = float(bt.get("end") or 0.0)
                if st <= drop_sec <= en:
                    drop_beat = bt.get("purpose")
                    break
        elif segments:
            cursor = 0.0
            for idx, seg in enumerate(segments, 1):
                dur = float(seg.get("target_seconds") or seg.get("duration_seconds") or 10.0)
                if cursor <= drop_sec <= cursor + dur:
                    drop_beat = seg.get("purpose") or f"segment_{idx}"
                    break
                cursor += dur

    return {
        "biggest_drop_second": round(drop_sec, 2) if drop_sec is not None else None,
        "biggest_drop_delta": round(best_drop, 2),
        "biggest_drop_beat": drop_beat,
    }


def compute_snapshot_rates(snap: dict[str, Any]) -> dict[str, float | None]:
    views = max(0, int(snap.get("views") or 0))
    if views == 0:
        return {
            "shares_per_1k": None,
            "saves_per_1k": None,
            "follows_per_1k": None,
            "comments_per_1k": None,
            "likes_per_1k": None,
        }
    scale = 1000.0 / views
    return {
        "shares_per_1k": round(int(snap.get("shares") or 0) * scale, 2),
        "saves_per_1k": round(int(snap.get("saves") or 0) * scale, 2),
        "follows_per_1k": round(int(snap.get("follows") or 0) * scale, 2),
        "comments_per_1k": round(int(snap.get("comments") or 0) * scale, 2),
        "likes_per_1k": round(int(snap.get("likes") or 0) * scale, 2),
    }


def compute_median_benchmarks(snapshots: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute honest channel+format medians from real observed snapshots (no fabricated thresholds)."""
    if not snapshots:
        return {"sample_size": 0}

    def _med(vals: list[float]) -> float | None:
        return round(float(statistics.median(vals)), 3) if vals else None

    views_v = [float(s["views"]) for s in snapshots if s.get("views") is not None]
    avd_v = [float(s["avg_view_duration_sec"]) for s in snapshots if s.get("avg_view_duration_sec") is not None]
    comp_v = [float(s["completion_rate"]) for s in snapshots if s.get("completion_rate") is not None]
    shares_1k = [r["shares_per_1k"] for s in snapshots if (r := compute_snapshot_rates(s))["shares_per_1k"] is not None]
    saves_1k = [r["saves_per_1k"] for s in snapshots if (r := compute_snapshot_rates(s))["saves_per_1k"] is not None]
    follows_1k = [r["follows_per_1k"] for s in snapshots if (r := compute_snapshot_rates(s))["follows_per_1k"] is not None]

    return {
        "sample_size": len(snapshots),
        "median_views": _med(views_v),
        "median_avg_view_duration_sec": _med(avd_v),
        "median_completion_rate": _med(comp_v),
        "median_shares_per_1k": _med(shares_1k),
        "median_saves_per_1k": _med(saves_1k),
        "median_follows_per_1k": _med(follows_1k),
    }


def build_data_driven_feedback(
    latest_snapshot: dict[str, Any] | None,
    benchmarks: dict[str, Any],
) -> dict[str, Any] | None:
    """Build structured quantitative feedback for the next iteration (never subjective fluff)."""
    if not latest_snapshot:
        return None
    rates = compute_snapshot_rates(latest_snapshot)
    comp: dict[str, Any] = {}
    metrics_vs_median = [
        ("avg_view_duration_sec", latest_snapshot.get("avg_view_duration_sec"), benchmarks.get("median_avg_view_duration_sec")),
        ("completion_rate", latest_snapshot.get("completion_rate"), benchmarks.get("median_completion_rate")),
        ("shares_per_1k", rates.get("shares_per_1k"), benchmarks.get("median_shares_per_1k")),
        ("saves_per_1k", rates.get("saves_per_1k"), benchmarks.get("median_saves_per_1k")),
        ("follows_per_1k", rates.get("follows_per_1k"), benchmarks.get("median_follows_per_1k")),
    ]
    above = 0
    compared = 0
    for key, val, med in metrics_vs_median:
        if val is not None and med is not None and med > 0:
            ratio = round(float(val) / float(med), 2)
            comp[key] = {"value": val, "channel_format_median": med, "ratio": ratio}
            compared += 1
            if float(val) >= float(med):
                above += 1

    action_notes: list[str] = []
    drop_beat = latest_snapshot.get("biggest_drop_beat")
    drop_sec = latest_snapshot.get("biggest_drop_second")
    drop_delta = latest_snapshot.get("biggest_drop_delta")
    if drop_sec is not None:
        beat_lbl = f" (beat '{drop_beat}')" if drop_beat else ""
        delta_lbl = f", tụt {drop_delta:g} điểm %" if drop_delta else ""
        action_notes.append(f"Tụt retention mạnh nhất tại {drop_sec:g}s{beat_lbl}{delta_lbl} — ưu tiên siết nhịp hoặc đổi hình ảnh ở beat này.")
    if comp.get("completion_rate") and comp["completion_rate"]["ratio"] < 0.9:
        action_notes.append("Completion rate thấp hơn median cùng kênh/format — rút ngắn đoạn giữa hoặc làm rõ open loop sớm hơn.")
    if comp.get("shares_per_1k") and comp["shares_per_1k"]["ratio"] < 0.9:
        action_notes.append("Share/1k views thấp hơn median — tăng tính bất ngờ ở payoff hoặc khoảnh khắc dễ hiểu không cần giải thích.")

    return {
        "window_label": latest_snapshot.get("window_label"),
        "views": latest_snapshot.get("views"),
        "avg_view_duration_sec": latest_snapshot.get("avg_view_duration_sec"),
        "completion_rate": latest_snapshot.get("completion_rate"),
        "rates_per_1k": rates,
        "biggest_drop_second": drop_sec,
        "biggest_drop_beat": drop_beat,
        "biggest_drop_delta": drop_delta,
        "vs_median": comp,
        "benchmarks_sample_size": benchmarks.get("sample_size", 0),
        "verdict": (
            "above_median" if compared >= 2 and above >= (compared + 1) // 2
            else ("below_median" if compared >= 2 else "insufficient_benchmark_data")
        ),
        "action_notes": action_notes,
    }
