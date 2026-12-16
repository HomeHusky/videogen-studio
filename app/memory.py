from __future__ import annotations

import re
import unicodedata
from typing import Any

from app import db

_STOPWORDS = {
    "va", "la", "cua", "cho", "trong", "nay", "kia", "cac", "nhung", "mot", "cai",
    "thi", "ma", "de", "khi", "voi", "den", "tu", "o", "ra", "vao", "len", "xuong",
    "hon", "qua", "rat", "lam", "hay", "bi", "duoc", "nhieu", "it", "video", "game",
    "the", "and", "for", "with", "that", "this", "from", "into", "more", "very", "too",
    "clip", "phan", "doan", "can", "nen", "phai",
}

_TOPIC_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("VISUAL", (
        "3d", "2d", "do hoa", "anh goc", "hinh", "mau", "anh sang", "bloom", "bong",
        "chat lieu", "ban co", "go ", "da ", "neon", "camera", "goc nhin", "net",
        "shader", "webgl", "three", "visual", "graphic", "render", "texture", "lighting",
    )),
    ("PHYSICS", (
        "toc do", "vat ly", "va cham", "nay", "hitstop", "impact", "lat keo", "kich tinh",
        "combo", "hp", "mau ", "luoi cua", "ban ", "laser", "nhanh", "cham", "chuyen dong",
        "speed", "physics", "pacing", "bounce", "clash", "hook", "2 giay", "2s",
    )),
    ("AUDIO", (
        "am thanh", "nhac", "tieng", "sfx", "marimba", "kalimba", "bass", "loa", "to",
        "sound", "audio", "music", "pentatonic", "volume",
    )),
    ("ENDING", (
        "ket thuc", "cuoi", "cta", "bio", "thang", "winner", "clear", "part", "chia",
        "30s", "30 giay", "thoi luong", "het gio", "timer", "ending", "outro",
    )),
    ("TEXT", (
        "chu", "font", "tieng anh", "tieng viet", "safe-zone", "safe zone", "caption",
        "tieu de", "text", "label", "overlay", "de doc", "chet chu",
    )),
]

_OPPOSITE_PAIRS = [
    ("nhanh", "cham"),
    ("tang", "giam"),
    ("to hon", "nho hon"),
    ("sang hon", "toi hon"),
    ("dai hon", "ngan hon"),
    ("giu", "bo"),
    ("them", "bo"),
    ("bat", "tat"),
    ("co thoai", "khong thoai"),
    ("dung yen", "chuyen dong"),
    ("faster", "slower"),
    ("bigger", "smaller"),
    ("more", "less"),
    ("still", "handheld"),
    ("static", "dynamic"),
    ("silent", "dialogue"),
    ("no dialogue", "add dialogue"),
    ("always", "never"),
]

_SCOPE_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("character", ("nhan vat", "character", "khuon mat", "trang phuc", "outfit", "face", "hair", "costume", "hero", "duck", "cat")),
    ("setting", ("boi canh", "background", "setting", "phong", "canh", "san dau", "environment", "room", "street", "arena")),
    ("audio", ("am thanh", "nhac", "tieng", "sfx", "audio", "music", "voice", "giong", "thoai", "dialogue", "volume")),
    ("story", ("ket thuc", "payoff", "hook", "open loop", "story", "kich ban", "plot", "twist", "ending", "winner")),
    ("style", ("mau", "anh sang", "camera", "goc may", "3d", "2d", "style", "lighting", "texture", "font", "caption", "pacing")),
]


def _fold(text: str) -> str:
    s = unicodedata.normalize("NFD", (text or "").lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("đ", "d")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _tokens(text: str) -> set[str]:
    folded = _fold(text)
    raw = re.findall(r"[a-z0-9]+", folded)
    return {t for t in raw if len(t) >= 2 and t not in _STOPWORDS}


def _similarity(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    jacc = inter / union
    containment = inter / min(len(ta), len(tb))
    return max(jacc, containment * 0.85)


def _split_clauses(text: str) -> list[str]:
    # Split on newlines, semicolons, sentence periods, or Vietnamese discourse connectors
    raw_parts = re.split(r"(?:\r?\n|[;•]+|\.(?:\s+|$)|,\s*(?:nhưng|với cả|ngoài ra|còn lại|tuy nhiên)\b)", text.strip(), flags=re.IGNORECASE)
    out: list[str] = []
    for p in raw_parts:
        c = re.sub(r"^[\-\*\d\)\.\s]+", "", p).strip(" ,;.")
        if len(c) >= 6:
            out.append(c)
    if not out and text.strip():
        out.append(text.strip())
    return out


def _classify_topic(clause: str) -> str:
    f = f" {_fold(clause)} "
    best_topic = "GENERAL"
    best_score = 0
    for topic, kws in _TOPIC_KEYWORDS:
        score = sum(1 for kw in kws if kw in f)
        if score > best_score:
            best_score = score
            best_topic = topic
    return best_topic


def _classify_scope(clause: str, topic: str = "GENERAL") -> str:
    f = f" {_fold(clause)} "
    best_scope = ""
    best_score = 0
    for scope, kws in _SCOPE_KEYWORDS:
        score = sum(1 for kw in kws if kw in f)
        if score > best_score:
            best_score = score
            best_scope = scope
    if best_scope:
        return best_scope
    return db._normalize_memory_scope(None, topic)


def _has_semantic_conflict(
    clause_a: str,
    topic_a: str,
    clause_b: str,
    topic_b: str,
    *,
    scope_a: str | None = None,
    scope_b: str | None = None,
    polarity_a: str | None = None,
    polarity_b: str | None = None,
) -> bool:
    same_domain = (topic_a == topic_b) or (bool(scope_a and scope_b) and scope_a == scope_b and scope_a != "other")
    if not same_domain:
        return False
    fa, fb = f" {_fold(clause_a)} ", f" {_fold(clause_b)} "
    # Opposite DO vs DONT polarity on overlapping subjects
    pa = (polarity_a or "").upper()
    pb = (polarity_b or "").upper()
    if {pa, pb} == {"DO", "DONT"} and _similarity(clause_a, clause_b) >= 0.35:
        return True
    # Opposite directional words on the same topic/scope
    for w1, w2 in _OPPOSITE_PAIRS:
        p1, p2 = f" {w1} ", f" {w2} "
        if (p1 in fa and p2 in fb) or (p2 in fa and p1 in fb):
            if _similarity(clause_a, clause_b) >= 0.18 or topic_a in ("PHYSICS", "VISUAL", "ENDING", "AUDIO") or (scope_a in ("character", "setting", "style", "story", "audio")):
                return True
    return False


def detect_active_rule_conflicts(rules: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Detect contradicting active memory rules before queueing jobs."""
    active = [r for r in (rules if rules is not None else db.list_memory_rules(active_only=True)) if r.get("active", True)]
    conflicts: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for i, r1 in enumerate(active):
        for r2 in active[i + 1 :]:
            if _has_semantic_conflict(
                str(r1.get("rule_text") or ""),
                str(r1.get("topic") or "GENERAL"),
                str(r2.get("rule_text") or ""),
                str(r2.get("topic") or "GENERAL"),
                scope_a=r1.get("scope"),
                scope_b=r2.get("scope"),
                polarity_a=r1.get("polarity"),
                polarity_b=r2.get("polarity"),
            ):
                pair = tuple(sorted((str(r1["id"]), str(r2["id"]))))
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    conflicts.append({
                        "rule_a_id": r1["id"],
                        "rule_b_id": r2["id"],
                        "rule_a_text": r1.get("rule_text", ""),
                        "rule_b_text": r2.get("rule_text", ""),
                        "rule_a_priority": r1.get("priority", "should"),
                        "rule_b_priority": r2.get("priority", "should"),
                        "scope": r1.get("scope") or r2.get("scope") or "other",
                        "reason": "Semantic contradiction between active memory rules",
                    })
    # Also surface any rule explicitly flagged with conflict_flag=True not already paired
    paired_ids = {rid for c in conflicts for rid in (c["rule_a_id"], c["rule_b_id"])}
    flagged = [r for r in active if r.get("conflict_flag") and r["id"] not in paired_ids]
    if len(flagged) >= 2:
        for i in range(0, len(flagged) - 1, 2):
            r1, r2 = flagged[i], flagged[i + 1]
            conflicts.append({
                "rule_a_id": r1["id"],
                "rule_b_id": r2["id"],
                "rule_a_text": r1.get("rule_text", ""),
                "rule_b_text": r2.get("rule_text", ""),
                "rule_a_priority": r1.get("priority", "should"),
                "rule_b_priority": r2.get("priority", "should"),
                "scope": r1.get("scope") or "other",
                "reason": "Active rules flagged as conflicting",
            })
    elif len(flagged) == 1:
        r1 = flagged[0]
        conflicts.append({
            "rule_a_id": r1["id"],
            "rule_b_id": None,
            "rule_a_text": r1.get("rule_text", ""),
            "rule_b_text": "",
            "rule_a_priority": r1.get("priority", "should"),
            "rule_b_priority": None,
            "scope": r1.get("scope") or "other",
            "reason": "Active rule flagged with unresolved conflict_flag",
        })
    return conflicts


def consolidate_feedbacks(reprocess_all: bool = False) -> dict[str, Any]:
    """
    Distills ONLY new (`status='NEW'`) raw user feedbacks into clean, deduplicated topic-tagged memory rules:
    - Never reprocesses already-consolidated historical feedbacks
    - Keeps existing Memory rule wording untouched when merging duplicate observations
    - Tags by domain (VISUAL, PHYSICS, AUDIO, ENDING, TEXT, GENERAL) and scope
    - Flags contradicting directional rules so the user can review and keep the right preference
    """
    entries = db.list_feedback_entries(status="NEW", limit=300)
    if not entries:
        rules = db.list_memory_rules(active_only=False)
        return {
            "processed_feedbacks": 0,
            "created_rules": 0,
            "merged_rules": 0,
            "conflicts_found": sum(1 for r in rules if r["conflict_flag"]),
            "total_active_rules": sum(1 for r in rules if r["active"]),
        }

    existing_rules = db.list_memory_rules(active_only=False)
    created = 0
    merged = 0
    conflicts = 0
    processed_ids: list[str] = []

    for fb in reversed(entries):  # chronological order
        fb_id = fb["id"]
        processed_ids.append(fb_id)
        clauses = _split_clauses(fb.get("feedback_text") or "")

        for clause in clauses:
            topic = _classify_topic(clause)
            scope = _classify_scope(clause, topic)

            # 1. Check duplicate/similar rule (NEVER merge semantic opposites!)
            best_match: dict[str, Any] | None = None
            best_sim = 0.0
            for r in existing_rules:
                if _has_semantic_conflict(
                    clause, topic, r["rule_text"], r["topic"], scope_a=scope, scope_b=r.get("scope")
                ):
                    continue
                sim = _similarity(clause, r["rule_text"])
                if sim > best_sim:
                    best_sim = sim
                    best_match = r

            if best_match and best_sim >= 0.52:
                src_ids = list(best_match.get("source_feedback_ids") or [])
                if fb_id not in src_ids:
                    src_ids.append(fb_id)
                new_ev = max(len(src_ids), int(best_match.get("evidence_count") or 1) + (0 if fb_id in (best_match.get("source_feedback_ids") or []) else 1))
                updated = db.update_memory_rule(
                    best_match["id"],
                    evidence_count=new_ev,
                    source_feedback_ids=src_ids,
                )
                if updated:
                    best_match.update(updated)
                merged += 1
                continue

            # 2. Check contradiction against active existing rules in same topic/scope
            conflict_with: dict[str, Any] | None = None
            for r in existing_rules:
                if not r.get("active"):
                    continue
                if _has_semantic_conflict(
                    clause, topic, r["rule_text"], r["topic"], scope_a=scope, scope_b=r.get("scope")
                ):
                    conflict_with = r
                    break

            rationale = f"Rút ra từ: {fb.get('job_title') or 'Review'} (v{fb.get('attempt', 1)})"
            conflict_flag = False
            if conflict_with:
                conflict_flag = True
                conflicts += 1
                rationale = f"Mâu thuẫn với rule \"{conflict_with['rule_text'][:60]}\" — kiểm tra để giữ 1 bản hợp lý."
                db.update_memory_rule(
                    conflict_with["id"],
                    conflict_flag=True,
                    rationale=f"Mâu thuẫn với rule mới \"{clause[:60]}\" — hãy chọn giữ hoặc tắt 1 bản.",
                )
                conflict_with["conflict_flag"] = True

            new_rule = db.create_memory_rule(
                topic=topic,
                rule_text=clause,
                rationale=rationale,
                evidence_count=1,
                source_feedback_ids=[fb_id],
                conflict_flag=conflict_flag,
                active=True,
                priority="should",
                scope=scope,
            )
            existing_rules.append(new_rule)
            created += 1

    db.mark_feedbacks_status(processed_ids, "CONSOLIDATED")
    all_rules = db.list_memory_rules(active_only=False)
    return {
        "processed_feedbacks": len(processed_ids),
        "created_rules": created,
        "merged_rules": merged,
        "conflicts_found": sum(1 for r in all_rules if r["conflict_flag"]),
        "total_active_rules": sum(1 for r in all_rules if r["active"]),
    }


def _normalize_memory_status(entry: dict[str, Any]) -> str:
    raw_status = str(entry.get("status") or "").strip().upper()
    if raw_status in ("APPLIED", "PASS", "PASSED", "OK", "FOLLOWED", "TRUE"):
        return "APPLIED"
    if raw_status in ("NOT_APPLICABLE", "N/A", "NA", "SKIP", "SKIPPED", "UNRELATED"):
        return "NOT_APPLICABLE"
    if raw_status in ("VIOLATED", "FAIL", "FAILED", "FALSE", "NOT_FOLLOWED"):
        return "VIOLATED"
    if "followed" in entry:
        return "APPLIED" if bool(entry.get("followed")) else "VIOLATED"
    return "MISSING"


def evaluate_memory_audit(
    active_rules: list[dict[str, Any]],
    qa_report: dict[str, Any],
) -> dict[str, Any]:
    """
    Deterministically audit qa_report['memory_checks'] against EVERY active Memory rule
    downloaded with the job. Prevents skipping/violating `must`/`should` rules, while
    allowing `nice_to_have` rules to be treated as advisory so they never ruin hook/payoff.
    """
    raw_checks = qa_report.get("memory_checks")
    if not isinstance(raw_checks, list):
        existing_audit = qa_report.get("memory_audit")
        if isinstance(existing_audit, dict) and isinstance(existing_audit.get("items"), list):
            raw_checks = existing_audit["items"]
        else:
            raw_checks = []

    by_id: dict[str, dict[str, Any]] = {}
    for item in raw_checks:
        if isinstance(item, dict):
            rid = str(item.get("id") or item.get("rule_id") or "").strip()
            if rid:
                by_id[rid] = item

    items: list[dict[str, Any]] = []
    missing_ids: list[str] = []
    violated_ids: list[str] = []
    missing_reason_ids: list[str] = []
    advisory_missing_ids: list[str] = []
    advisory_violated_ids: list[str] = []
    applied_count = 0
    na_count = 0

    for rule in active_rules:
        rid = str(rule.get("id") or "").strip()
        if not rid:
            continue
        priority = str(rule.get("priority") or "should").strip().lower()
        is_advisory = priority == "nice_to_have"
        chk = by_id.get(rid)
        if not chk:
            status = "MISSING"
            note = ""
            if is_advisory:
                advisory_missing_ids.append(rid)
            else:
                missing_ids.append(rid)
        else:
            status = _normalize_memory_status(chk)
            note = str(chk.get("note") or chk.get("reason") or "").strip()
            if status == "APPLIED":
                applied_count += 1
            elif status == "NOT_APPLICABLE":
                if len(note) < 4 and not is_advisory:
                    status = "MISSING_REASON"
                    missing_reason_ids.append(rid)
                else:
                    na_count += 1
            elif status == "VIOLATED":
                if is_advisory:
                    advisory_violated_ids.append(rid)
                else:
                    violated_ids.append(rid)
            else:
                status = "MISSING"
                if is_advisory:
                    advisory_missing_ids.append(rid)
                else:
                    missing_ids.append(rid)

        items.append({
            "id": rid,
            "topic": str(rule.get("topic") or "GENERAL").upper(),
            "priority": priority,
            "scope": str(rule.get("scope") or "other").lower(),
            "rule_text": str(rule.get("rule_text") or ""),
            "status": status,
            "note": note,
        })

    total_active = len(items)
    checked_count = total_active - len(missing_ids) - len(advisory_missing_ids)
    all_passed = (
        len(missing_ids) == 0
        and len(violated_ids) == 0
        and len(missing_reason_ids) == 0
    )
    return {
        "total_active": total_active,
        "checked": checked_count,
        "applied": applied_count,
        "not_applicable": na_count,
        "violated": len(violated_ids),
        "missing": len(missing_ids),
        "missing_reason": len(missing_reason_ids),
        "missing_ids": missing_ids,
        "violated_ids": violated_ids,
        "missing_reason_ids": missing_reason_ids,
        "advisory_missing_ids": advisory_missing_ids,
        "advisory_violated_ids": advisory_violated_ids,
        "all_passed": all_passed,
        "items": items,
    }
