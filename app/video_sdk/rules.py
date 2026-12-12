from __future__ import annotations

import ast
import math
import re
from typing import Any

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from app.video_sdk.sdk import SAFE_BOTTOM, SAFE_TOP, draw_rounded_badge, load_font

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


def _cinematic_scrim_and_zoom(
    base_frame: Image.Image,
    progress: float,
    max_zoom: float = 0.045,
    band_center_y: int = 960,
    band_half_h: int = 340,
    peak_alpha: int = 205,
) -> tuple[Image.Image, float]:
    """
    Apply a subtle slow dolly-in zoom and a smooth feathered obsidian-black horizontal scrim
    (no clunky cartoon boxes, no navy blue!) so floating typography reads crisply while
    preserving the 3D game world above and below.
    """
    w, h = base_frame.size
    ease_in = min(1.0, progress / 0.24) if progress > 0 else 0.0
    ease_in = 1.0 - (1.0 - ease_in) ** 3

    zoom = 1.0 + max_zoom * min(1.0, progress)
    if zoom > 1.001:
        zw, zh = int(w * zoom), int(h * zoom)
        zoomed = base_frame.resize((zw, zh), Image.Resampling.BILINEAR)
        left = (zw - w) // 2
        top = (zh - h) // 2
        frame = zoomed.crop((left, top, left + w, top + h)).convert("RGBA")
    else:
        frame = base_frame.convert("RGBA")

    # Feathered horizontal gradient scrim (transparent -> obsidian -> transparent)
    scrim = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scrim)
    y0 = max(0, band_center_y - band_half_h)
    y1 = min(h, band_center_y + band_half_h)
    # Build 1px wide vertical alpha ramp and resize across width (super fast!)
    ramp = Image.new("L", (1, h), 0)
    px = ramp.load()
    for y in range(y0, y1):
        d = abs(y - band_center_y) / max(1.0, float(band_half_h))
        # Smooth cosine bell curve
        a = int(peak_alpha * ease_in * (0.5 * (1.0 + math.cos(math.pi * d))) ** 1.15)
        px[0, y] = max(0, min(255, a))
    # Slight global vignette dim (12% max) so foreground text pops effortlessly
    alpha_full = ramp.resize((w, h), Image.Resampling.NEAREST)
    black_band = Image.new("RGBA", (w, h), (6, 6, 9, 255))
    black_band.putalpha(alpha_full)
    frame = Image.alpha_composite(frame, black_band)
    return frame, ease_in


def _draw_shadowed_text(
    base_rgba: Image.Image,
    pos: tuple[int, int],
    text: str,
    font: Any,
    fill: tuple[int, int, int, int],
    shadow_alpha: int = 190,
    blur_radius: int = 10,
) -> Image.Image:
    w, h = base_rgba.size
    sh = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    sd.text((pos[0], pos[1] + 5), text, fill=(0, 0, 0, shadow_alpha), font=font, anchor="mm")
    sh = sh.filter(ImageFilter.GaussianBlur(blur_radius))
    out = Image.alpha_composite(base_rgba, sh)
    od = ImageDraw.Draw(out)
    od.text(pos, text, fill=fill, font=font, anchor="mm")
    return out


def _wrap_lines(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int) -> list[str]:
    words = text.split()
    lines: list[str] = []
    cur = ""
    for word in words:
        cand = f"{cur} {word}".strip()
        bbox = draw.textbbox((0, 0), cand, font=font)
        if bbox[2] - bbox[0] <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines or [text]


def render_cliffhanger_overlay(
    base_frame: Image.Image,
    cta_text: str,
    part_index: int,
    total_parts: int,
    progress: float,
    language: str = "en",
) -> Image.Image:
    """
    Cinematic minimal cliffhanger end-card for non-final parts (zero cartoon boxes).
    Supports both English ('en') and Vietnamese ('vi') copy.
    """
    is_vi = str(language or "en").lower().startswith("vi")
    w, h = base_frame.size
    frame, alpha = _cinematic_scrim_and_zoom(
        base_frame, progress, max_zoom=0.05, band_center_y=960, band_half_h=330, peak_alpha=215
    )
    a255 = int(255 * alpha)
    if a255 <= 2:
        return frame.convert("RGB")

    # Subtle matte glass pill for Part indicator
    pill_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    pd = ImageDraw.Draw(pill_layer)
    font_eye = load_font(28, bold=True)
    eye_txt = f"PHẦN {part_index} / {total_parts}" if is_vi else f"PART {part_index} OF {total_parts}"
    eb = pd.textbbox((0, 0), eye_txt, font=font_eye)
    ew = (eb[2] - eb[0]) + 56
    px0, py0, px1, py1 = (w - ew) // 2, 796, (w + ew) // 2, 850
    pd.rounded_rectangle(
        (px0, py0, px1, py1),
        radius=27,
        fill=(18, 18, 22, int(175 * alpha)),
        outline=(226, 190, 118, int(170 * alpha)),
        width=2,
    )
    pd.text((w // 2, (py0 + py1) // 2), eye_txt, fill=(235, 206, 146, a255), font=font_eye, anchor="mm")
    frame = Image.alpha_composite(frame, pill_layer)

    # Crisp floating white CTA headline (generous horizontal breathing room)
    font_big = load_font(62 if is_vi else 64, bold=True)
    tmp_draw = ImageDraw.Draw(frame)
    default_cta = f"Xem Phần {part_index + 1} ở bio!" if is_vi else f"Part {part_index + 1} in bio"
    lines = _wrap_lines(tmp_draw, cta_text.strip() or default_cta, font_big, w - 220)
    line_h = 78
    start_y = 955 - ((len(lines) - 1) * line_h) // 2
    for i, line in enumerate(lines):
        frame = _draw_shadowed_text(
            frame, (w // 2, start_y + i * line_h), line, font_big, fill=(252, 252, 254, a255), shadow_alpha=int(210 * alpha)
        )

    # Thin gold hairline + clean continuation subtitle
    sub_y = start_y + len(lines) * line_h + 26
    line_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ld = ImageDraw.Draw(line_layer)
    half_rule = int(95 * alpha)
    ld.line([(w // 2 - half_rule, sub_y - 24), (w // 2 + half_rule, sub_y - 24)], fill=(226, 190, 118, int(190 * alpha)), width=2)
    frame = Image.alpha_composite(frame, line_layer)

    font_sub = load_font(32, bold=False)
    next_sub = f"Tiếp theo: Phần {part_index + 1} trong bio" if is_vi else f"Next: Part {part_index + 1} in bio"
    frame = _draw_shadowed_text(
        frame,
        (w // 2, sub_y + 16),
        next_sub,
        font_sub,
        fill=(220, 214, 204, int(235 * alpha)),
        shadow_alpha=int(180 * alpha),
        blur_radius=6,
    )
    return frame.convert("RGB")


def render_winner_overlay(
    base_frame: Image.Image,
    winner_name: str,
    progress: float,
    language: str = "en",
) -> Image.Image:
    """
    Cinematic luxury Winner / Outro reveal at the end of the final part.
    Supports both English ('en') and Vietnamese ('vi') copy.
    """
    is_vi = str(language or "en").lower().startswith("vi")
    w, h = base_frame.size
    frame, alpha = _cinematic_scrim_and_zoom(
        base_frame, progress, max_zoom=0.04, band_center_y=960, band_half_h=320, peak_alpha=205
    )
    a255 = int(255 * alpha)
    if a255 <= 2:
        return frame.convert("RGB")

    if is_vi:
        clean_winner = (winner_name or "KẾT QUẢ").strip().upper()
        headline = clean_winner or "HẾT PHẦN NÀY"
        eyebrow_txt = "K Ế T   Q U Ả"
        sub_txt = "Bạn nghĩ sao? Bình luận bên dưới!"
    else:
        clean_winner = re.sub(VIETNAMESE_CHAR_RE, "", winner_name or "WINNER").strip().upper()
        if not clean_winner:
            clean_winner = "CHAMPION"
        if clean_winner.endswith((" WIN", " WINS")):
            headline = clean_winner
        elif clean_winner.endswith("S") and not clean_winner.endswith("BOSS"):
            headline = f"{clean_winner} WIN"
        else:
            headline = f"{clean_winner} WINS"
        eyebrow_txt = "V I C T O R Y"
        sub_txt = "Who did you pick?"

    # Subtle warm amber-gold halo behind headline
    halo = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    hd = ImageDraw.Draw(halo)
    hd.ellipse((w // 2 - 340, 865, w // 2 + 340, 1055), fill=(212, 158, 66, int(52 * alpha)))
    halo = halo.filter(ImageFilter.GaussianBlur(58))
    frame = Image.alpha_composite(frame, halo)

    # Tracked gold eyebrow
    font_eye = load_font(28, bold=True)
    frame = _draw_shadowed_text(
        frame,
        (w // 2, 838),
        eyebrow_txt,
        font_eye,
        fill=(232, 198, 128, a255),
        shadow_alpha=int(175 * alpha),
        blur_radius=6,
    )

    # Thin metallic gold hairline above & below headline
    rules_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rules_layer)
    half_rule = int(120 * alpha)
    rd.line([(w // 2 - half_rule, 874), (w // 2 + half_rule, 874)], fill=(226, 190, 118, int(195 * alpha)), width=2)
    rd.line([(w // 2 - half_rule, 1052), (w // 2 + half_rule, 1052)], fill=(226, 190, 118, int(195 * alpha)), width=2)
    frame = Image.alpha_composite(frame, rules_layer)

    # Auto-fit bold display headline so long names never clip
    font_size = 92
    tmp_draw = ImageDraw.Draw(frame)
    while font_size > 48:
        f_test = load_font(font_size, bold=True)
        tb = tmp_draw.textbbox((0, 0), headline, font=f_test)
        if tb[2] - tb[0] <= w - 120:
            break
        font_size -= 6
    font_big = load_font(font_size, bold=True)
    frame = _draw_shadowed_text(
        frame,
        (w // 2, 962),
        headline,
        font_big,
        fill=(255, 254, 250, a255),
        shadow_alpha=int(220 * alpha),
        blur_radius=12,
    )

    # Clean understated engagement prompt
    font_sub = load_font(32, bold=False)
    frame = _draw_shadowed_text(
        frame,
        (w // 2, 1098),
        sub_txt,
        font_sub,
        fill=(216, 212, 204, int(230 * alpha)),
        shadow_alpha=int(180 * alpha),
        blur_radius=6,
    )
    return frame.convert("RGB")


def sanitize_english_cta(template: str, next_part: int) -> str:
    text = template.format(next_part=next_part)
    if contains_vietnamese(text):
        return f"Part {next_part} in bio!"
    return text


def sanitize_cta(template: str, next_part: int, language: str = "en") -> str:
    if str(language or "en").lower().startswith("vi"):
        try:
            text = template.format(next_part=next_part).strip()
        except Exception:
            text = ""
        return text or f"Xem Phần {next_part} ở bio nhé!"
    return sanitize_english_cta(template, next_part)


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


_WATERMARK_CACHE: dict[tuple[str, float], Image.Image] = {}


def build_watermark_badge(text: str = "@husveo", opacity: float = 0.62) -> Image.Image:
    """
    Build a sleek, non-intrusive frosted-obsidian pill watermark with the HusVeo Husky icon
    and English handle text (cached for <0.2ms per-frame compositing across 60fps videos).
    """
    clean_text = (text or "@husveo").strip()[:28] or "@husveo"
    if contains_vietnamese(clean_text):
        clean_text = "@husveo"
    op = max(0.2, min(0.95, float(opacity or 0.62)))
    key = (clean_text, round(op, 2))
    cached = _WATERMARK_CACHE.get(key)
    if cached is not None:
        return cached

    from pathlib import Path

    icon_path = Path(__file__).resolve().parent.parent / "static" / "husveo-icon.png"
    icon_img: Image.Image | None = None
    if icon_path.exists():
        try:
            icon_img = Image.open(icon_path).convert("RGBA")
            icon_img.thumbnail((42, 42), Image.Resampling.LANCZOS)
        except Exception:
            icon_img = None

    fnt = load_font(26, bold=True)
    tmp_d = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    tb = tmp_d.textbbox((0, 0), clean_text, font=fnt)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]

    badge_h = 58
    left_pad = 12
    gap = 9 if icon_img else 0
    icon_w = icon_img.width if icon_img else 0
    badge_w = left_pad + icon_w + gap + tw + 18

    badge = Image.new("RGBA", (badge_w, badge_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(badge)
    d.rounded_rectangle(
        (1, 3, badge_w - 1, badge_h - 3),
        radius=(badge_h - 6) // 2,
        fill=(14, 13, 16, 165),
        outline=(245, 178, 86, 115),
        width=2,
    )
    if icon_img is not None:
        badge.alpha_composite(icon_img, (left_pad, (badge_h - icon_img.height) // 2))
    text_x = left_pad + icon_w + gap
    text_y = (badge_h - th) // 2 - 4
    d.text((text_x, text_y), clean_text, font=fnt, fill=(252, 250, 245, 240))

    # Scale overall alpha cleanly by `opacity`
    if op < 0.99:
        r, g, b, a = badge.split()
        a = a.point(lambda v: int(v * op))
        badge = Image.merge("RGBA", (r, g, b, a))

    _WATERMARK_CACHE[key] = badge
    return badge


def apply_video_watermark(
    frame: Image.Image,
    badge: Image.Image | None,
    position: str = "top_left",
) -> Image.Image:
    """Stamp HusVeo watermark strictly inside the 9:16 Safe-Zone (never blocked by TikTok/Shorts UI)."""
    if badge is None:
        return frame
    w, h = frame.size
    bw, bh = badge.size
    pos = (position or "top_left").lower()
    if pos == "top_right":
        x = max(16, w - bw - 44)
        y = 132
    elif pos == "bottom_left":
        x = 44
        y = max(SAFE_TOP, SAFE_BOTTOM - bh - 12)
    else:  # top_left: cleanly above the SAFE_TOP title (220px) & below mobile status bar (110px)
        x = 44
        y = 132

    if frame.mode != "RGB":
        frame = frame.convert("RGB")
    frame.paste(badge, (x, y), badge)
    return frame
