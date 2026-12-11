from __future__ import annotations

import ast
import re
from typing import Any

from PIL import Image, ImageDraw, ImageEnhance

from app.video_sdk.sdk import draw_rounded_badge, load_font

# Comprehensive Vietnamese accented characters regex
VIETNAMESE_CHAR_RE = re.compile(
    r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ"
    r"ÀÁẠẢÃÂẦẤẬẨẪĂẰẮẶẲẴÈÉẸẺẼÊỀẾỆỂỄÌÍỊỈĨÒÓỌỎÕÔỒỐỘỔỖƠỜỚỢỞỠÙÚỤỦŨƯỪỨỰỬỮỲÝỴỶỸĐ]"
)

# Common unaccented Vietnamese words that shouldn't leak into English video copy
VIETNAMESE_WORD_RE = re.compile(
    r"\b(thang|thua|phan|tiep|theo|ket|qua|trong|xem|phe|doi|chien|dau|luot|vong|man)\b",
    re.IGNORECASE,
)


def contains_vietnamese(text: str) -> bool:
    if not text:
        return False
    return bool(VIETNAMESE_CHAR_RE.search(text))


def scan_code_for_vietnamese_strings(code: str) -> list[str]:
    """
    Inspect string literals inside Python source code (ignoring docstrings/comments)
    to prevent any Vietnamese text from being drawn into the video.
    """
    violations: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        # Fallback regex scan if syntax error (caller will catch syntax error separately)
        for line in code.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if VIETNAMESE_CHAR_RE.search(stripped):
                violations.append(stripped[:120])
        return violations

    docstring_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring_nodes.add(id(node.body[0].value))

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstring_nodes:
                continue
            if contains_vietnamese(node.value):
                violations.append(node.value[:120])
    return violations


def scan_html_for_vietnamese_strings(html_src: str) -> list[str]:
    """
    Scan HTML/JS source (ignoring HTML & JS comments) to guarantee 0% Vietnamese text
    leaks into WebGL / Three.js / Canvas2D rendered scenes.
    """
    cleaned = re.sub(r"<!--.*?-->", " ", html_src, flags=re.DOTALL)
    cleaned = re.sub(r"/\*.*?\*/", " ", cleaned, flags=re.DOTALL)
    violations: list[str] = []
    for raw_line in cleaned.splitlines():
        # Strip trailing // comments only when not inside http:// or https://
        line = re.sub(r"(?<!:)//.*$", "", raw_line).strip()
        if not line:
            continue
        if VIETNAMESE_CHAR_RE.search(line):
            violations.append(line[:120])
    return violations


def render_cliffhanger_overlay(
    base_frame: Image.Image,
    cta_text: str,
    part_index: int,
    total_parts: int,
    progress: float,
) -> Image.Image:
    """
    Render an attention-grabbing English-only cliffhanger end-card for non-final parts.
    progress: 0.0 -> 1.0 over the ~2.2s CTA hold.
    """
    w, h = base_frame.size
    # Gentle zoom-in + dim background for crisp readability
    zoom = 1.0 + 0.08 * min(1.0, progress)
    zw, zh = int(w * zoom), int(h * zoom)
    zoomed = base_frame.resize((zw, zh), Image.Resampling.BILINEAR)
    left = (zw - w) // 2
    top = (zh - h) // 2
    frame = zoomed.crop((left, top, left + w, top + h))
    frame = ImageEnhance.Brightness(frame).enhance(0.42)

    draw = ImageDraw.Draw(frame)

    # Top badge: TO BE CONTINUED...
    draw_rounded_badge(
        draw,
        (140, 560, w - 140, 675),
        f"PART {part_index} / {total_parts}  •  WAIT FOR IT",
        fill=(22, 26, 46),
        outline=(56, 189, 248),
        text_color=(186, 230, 253),
        font_size=40,
        radius=28,
        outline_width=5,
    )

    # Center bold CTA box (inside TikTok/Shorts safe zone)
    pulse = 1.0 + 0.03 * (1.0 - abs(2.0 * (progress % 0.5) / 0.5 - 1.0))
    pad_x = int(75 / pulse)
    box = (pad_x, 760, w - pad_x, 1100)
    draw.rounded_rectangle(box, radius=40, fill=(14, 17, 30), outline=(250, 204, 21), width=8)

    # Word-wrap English CTA cleanly
    font_big = load_font(68, bold=True)
    words = cta_text.split()
    lines: list[str] = []
    cur = ""
    for word in words:
        cand = f"{cur} {word}".strip()
        bbox = draw.textbbox((0, 0), cand, font=font_big)
        if bbox[2] - bbox[0] <= (w - 2 * pad_x - 80):
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)

    line_h = 84
    total_h = len(lines) * line_h
    start_y = 760 + (340 - total_h) // 2
    for i, line in enumerate(lines):
        tb = draw.textbbox((0, 0), line, font=font_big)
        tw = tb[2] - tb[0]
        draw.text(((w - tw) // 2, start_y + i * line_h), line, fill=(255, 255, 255), font=font_big)

    # Bottom sub-CTA pill
    draw_rounded_badge(
        draw,
        (200, 1170, w - 200, 1275),
        f"NEXT: PART {part_index + 1} IN BIO",
        fill=(250, 204, 21),
        outline=(255, 255, 255),
        text_color=(15, 23, 42),
        font_size=44,
        radius=32,
        outline_width=4,
    )
    return frame


def render_winner_overlay(
    base_frame: Image.Image,
    winner_name: str,
    progress: float,
) -> Image.Image:
    """Render decisive English Winner banner at the end of the final part."""
    w, h = base_frame.size
    frame = base_frame.copy()
    frame = ImageEnhance.Brightness(frame).enhance(0.65 + 0.2 * (1.0 - min(1.0, progress)))
    draw = ImageDraw.Draw(frame)

    clean_winner = re.sub(VIETNAMESE_CHAR_RE, "", winner_name or "WINNER").strip().upper()
    if not clean_winner:
        clean_winner = "CHAMPION"

    draw_rounded_badge(
        draw,
        (160, 720, w - 160, 825),
        "FINAL RESULT",
        fill=(20, 26, 44),
        outline=(52, 211, 153),
        text_color=(167, 243, 208),
        font_size=40,
        radius=26,
        outline_width=4,
    )
    draw_rounded_badge(
        draw,
        (90, 865, w - 90, 1085),
        f"{clean_winner} WINS!",
        fill=(15, 23, 42),
        outline=(250, 204, 21),
        text_color=(254, 240, 138),
        font_size=76,
        radius=38,
        outline_width=8,
    )
    draw_rounded_badge(
        draw,
        (210, 1135, w - 210, 1230),
        "COMMENT WHO YOU PICKED!",
        fill=(30, 41, 59),
        outline=(148, 163, 184),
        text_color=(248, 250, 252),
        font_size=36,
        radius=24,
        outline_width=3,
    )
    return frame


def sanitize_english_cta(template: str, next_part: int) -> str:
    text = template.format(next_part=next_part)
    if contains_vietnamese(text):
        return f"Part {next_part} in bio!"
    return text


def pick_split_timestamps(
    tensions: list[tuple[float, float]],
    total_duration: float,
    max_part_sec: float,
    min_part_sec: float = 30.0,
) -> list[tuple[float, float]]:
    """
    Decide whether to keep as 1 video or split into multiple parts.
    When total_duration > max_part_sec, picks high-tension cliffhanger cut points
    so every part stays within [min_part_sec, max_part_sec].
    """
    if total_duration <= max_part_sec:
        return [(0.0, total_duration)]

    segments: list[tuple[float, float]] = []
    cur = 0.0
    while total_duration - cur > max_part_sec:
        low = cur + max(min_part_sec, max_part_sec * 0.62)
        high = min(cur + max_part_sec - 2.5, total_duration - min_part_sec)
        if high <= low:
            cut = min(cur + max_part_sec - 2.5, total_duration - 8.0)
        else:
            # Choose peak tension timestamp within [low, high]
            candidates = [(t, score) for (t, score) in tensions if low <= t <= high]
            if candidates:
                cut = max(candidates, key=lambda x: x[1])[0]
            else:
                cut = (low + high) / 2.0
        segments.append((cur, cut))
        cur = cut
    segments.append((cur, total_duration))
    return segments
