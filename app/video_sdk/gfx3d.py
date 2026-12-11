from __future__ import annotations

"""
Cinema-grade 3D Perspective, Procedural PBR Material, Volumetric Additive Bloom,
and Shatter Particle toolkit for VideoGen Studio (`1080x1920` 9:16 short videos).

Designed to match high-craft 3D tabletop / arena aesthetics (walnut wood grain,
recessed metallic brass lines, beveled 3D cylindrical pieces with cast shadows,
additive-bloom 3D parabolic laser arcs, and tumbling 3D debris shards) while
running fast and deterministically on CPU (Windows & Linux Cloud).
"""

import math
import random
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

W = 1080
H = 1920


def _solve_homography(
    src_pts: list[tuple[float, float]],
    dst_pts: list[tuple[float, float]],
) -> np.ndarray:
    """Solve 3x3 projective homography H such that dst ~ H @ src."""
    A = []
    b = []
    for (x, y), (u, v) in zip(src_pts, dst_pts):
        A.append([x, y, 1.0, 0.0, 0.0, 0.0, -u * x, -u * y])
        b.append(u)
        A.append([0.0, 0.0, 0.0, x, y, 1.0, -v * x, -v * y])
        b.append(v)
    h = np.linalg.solve(np.array(A, dtype=np.float64), np.array(b, dtype=np.float64))
    return np.array([[h[0], h[1], h[2]], [h[3], h[4], h[5]], [h[6], h[7], 1.0]], dtype=np.float64)


def _pil_perspective_coeffs(
    src_pts: list[tuple[float, float]],
    dst_pts: list[tuple[float, float]],
) -> tuple[float, ...]:
    """PIL PERSPECTIVE transform maps output (dst) pixel -> input (src) pixel."""
    H_inv = _solve_homography(dst_pts, src_pts)
    return (
        float(H_inv[0, 0]),
        float(H_inv[0, 1]),
        float(H_inv[0, 2]),
        float(H_inv[1, 0]),
        float(H_inv[1, 1]),
        float(H_inv[1, 2]),
        float(H_inv[2, 0]),
        float(H_inv[2, 1]),
    )


class PerspectiveBoard:
    """
    True 3D tilted board camera on a 1080x1920 vertical frame.
    Normalized board coordinates:
      u in [0, 1] (left -> right)
      v in [0, 1] (far/top -> near/bottom)
      z >= 0      (vertical elevation in pixels at bottom scale)
    """

    def __init__(
        self,
        top_left: tuple[float, float] = (128.0, 565.0),
        top_right: tuple[float, float] = (952.0, 565.0),
        bottom_right: tuple[float, float] = (1050.0, 1455.0),
        bottom_left: tuple[float, float] = (30.0, 1455.0),
        cols: int = 9,
        rows: int = 10,
        margin_u: float = 0.068,
        margin_v: float = 0.058,
    ) -> None:
        self.tl = top_left
        self.tr = top_right
        self.br = bottom_right
        self.bl = bottom_left
        self.cols = cols
        self.rows = rows
        self.margin_u = margin_u
        self.margin_v = margin_v

        self._H = _solve_homography(
            [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)],
            [self.tl, self.tr, self.br, self.bl],
        )
        self.top_w = self.tr[0] - self.tl[0]
        self.bot_w = self.br[0] - self.bl[0]

    def grid_to_uv(self, col: float, row: float) -> tuple[float, float]:
        u = self.margin_u + (col / max(1, self.cols - 1)) * (1.0 - 2.0 * self.margin_u)
        v = self.margin_v + (row / max(1, self.rows - 1)) * (1.0 - 2.0 * self.margin_v)
        return u, v

    def depth_scale(self, v: float) -> float:
        """Perspective scale factor at normalized depth v (smaller near top, ~1.0 near bottom)."""
        p0 = self.project_uv(0.25, v, 0.0)
        p1 = self.project_uv(0.75, v, 0.0)
        return max(0.55, (p1[0] - p0[0]) / (0.5 * self.bot_w))

    def project_uv(self, u: float, v: float, z: float = 0.0) -> tuple[float, float]:
        vec = self._H @ np.array([u, v, 1.0], dtype=np.float64)
        w = vec[2] if abs(vec[2]) > 1e-9 else 1e-9
        sx = float(vec[0] / w)
        sy = float(vec[1] / w)
        if z != 0.0:
            # Vertical elevation shrinks slightly with depth like a real tilted camera
            scale = (self.top_w / self.bot_w) + (1.0 - self.top_w / self.bot_w) * v
            sy -= float(z) * scale
        return sx, sy

    def project_grid(self, col: float, row: float, z: float = 0.0) -> tuple[float, float]:
        u, v = self.grid_to_uv(col, row)
        return self.project_uv(u, v, z)

    def cell_pixel_width(self, row: float) -> float:
        p0 = self.project_grid(0.0, row)
        p1 = self.project_grid(1.0, row)
        return abs(p1[0] - p0[0])


def render_walnut_wood_texture(width: int = 1400, height: int = 1600, seed: int = 17) -> Image.Image:
    """
    Generate a rich procedural dark walnut / rosewood tabletop texture with vertical wood
    grain fibers, subtle cathedral rings, fine dark pores, and overhead studio lighting.
    """
    rng = np.random.default_rng(seed)
    xs = np.linspace(0.0, 1.0, width, dtype=np.float32)
    ys = np.linspace(0.0, 1.0, height, dtype=np.float32)
    X, Y = np.meshgrid(xs, ys)

    # Multi-frequency vertical wood grain with slight organic waviness
    warp = (
        0.018 * np.sin(Y * 7.5 + 1.2)
        + 0.009 * np.sin(Y * 19.0 + X * 4.0)
        + 0.004 * np.cos(Y * 41.0 - X * 9.0)
    )
    gx = (X + warp) * 38.0
    grain = (
        0.45 * np.sin(gx * 2.1 + 0.7 * np.sin(Y * 5.0 + X * 11.0))
        + 0.30 * np.sin(gx * 5.3 + 1.4)
        + 0.15 * np.sin(gx * 13.7 + Y * 2.5)
        + 0.10 * np.sin(gx * 29.0)
    )
    # Normalize to [0, 1] and add soft plank variation
    grain = 0.5 + 0.5 * np.clip(grain, -1.0, 1.0)
    plank = 0.08 * np.sin(X * 14.0 + 0.5) + 0.06 * np.cos(X * 27.0)
    # Fine vertical wood pores (deterministic noise smoothed vertically)
    fine = rng.normal(0.0, 0.045, size=(height // 4, width)).astype(np.float32)
    fine = np.repeat(fine, 4, axis=0)[:height, :]

    val = np.clip(grain * 0.75 + 0.18 + plank + fine, 0.0, 1.0)

    # Studio overhead soft specular sheen (slightly brighter center-bottom, rich vignette edges)
    dx = (X - 0.50) * 1.45
    dy = (Y - 0.58) * 1.25
    spotlight = np.clip(1.08 - 0.42 * (dx * dx + dy * dy), 0.45, 1.12)

    # Dark walnut RGB ramp: deep espresso (#1d110a) -> warm walnut (#4e2f1e) -> golden-brown highlight
    r = np.clip((30.0 + val * 62.0) * spotlight, 12, 130)
    g = np.clip((18.0 + val * 39.0) * spotlight, 7, 88)
    b = np.clip((12.0 + val * 25.0) * spotlight, 5, 60)

    rgb = np.stack([r, g, b], axis=-1).astype(np.uint8)
    img = Image.fromarray(rgb, mode="RGB")
    return img


def _draw_engraved_line(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    width: int = 4,
    gold: tuple[int, int, int] = (205, 174, 108),
    shadow: tuple[int, int, int] = (14, 8, 5),
) -> None:
    draw.line([(p0[0] + 1, p0[1] + 2), (p1[0] + 1, p1[1] + 2)], fill=shadow, width=width + 2)
    draw.line([p0, p1], fill=gold, width=width)


def _draw_xiangqi_crosshair(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    d: float = 9.0,
    arm: float = 18.0,
    left: bool = True,
    right: bool = True,
) -> None:
    gold = (205, 174, 108)
    for sx in ((-1, 1) if (left and right) else ((-1,) if left else (1,))):
        for sy in (-1, 1):
            x0 = cx + sx * d
            y0 = cy + sy * d
            _draw_engraved_line(draw, (x0, y0), (x0 + sx * arm, y0), width=3, gold=gold)
            _draw_engraved_line(draw, (x0, y0), (x0, y0 + sy * arm), width=3, gold=gold)


def bake_xiangqi_3d_board(
    board: PerspectiveBoard,
    seed: int = 17,
    slab_thickness: int = 34,
    show_palaces: bool = True,
    river_after_row: int = 4,
) -> Image.Image:
    """
    Pre-bake the full 1080x1920 background frame with a photorealistic 3D tilted dark
    walnut Xiangqi board, recessed brass-gold lines, beveled wooden slab edge, and
    soft studio floor shadow on pure obsidian black.
    """
    tw, th = 1400, 1600
    tex = render_walnut_wood_texture(tw, th, seed=seed)
    draw = ImageDraw.Draw(tex)

    def gxy(col: float, row: float) -> tuple[float, float]:
        u, v = board.grid_to_uv(col, row)
        return u * tw, v * th

    gold = (210, 178, 112)
    gold_outer = (194, 162, 98)

    # Outer double brass border frame
    x0, y0 = gxy(0, 0)
    x1, y1 = gxy(board.cols - 1, board.rows - 1)
    pad = 22
    draw.rectangle([x0 - pad, y0 - pad, x1 + pad, y1 + pad], outline=(16, 9, 6), width=9)
    draw.rectangle([x0 - pad, y0 - pad, x1 + pad, y1 + pad], outline=gold_outer, width=5)

    # Horizontal grid lines
    for r in range(board.rows):
        _draw_engraved_line(draw, gxy(0, r), gxy(board.cols - 1, r), width=4, gold=gold)

    # Vertical grid lines (outer edges continuous; inner edges break across river!)
    for c in range(board.cols):
        if c == 0 or c == board.cols - 1 or river_after_row < 0:
            _draw_engraved_line(draw, gxy(c, 0), gxy(c, board.rows - 1), width=4, gold=gold)
        else:
            _draw_engraved_line(draw, gxy(c, 0), gxy(c, river_after_row), width=4, gold=gold)
            _draw_engraved_line(draw, gxy(c, river_after_row + 1), gxy(c, board.rows - 1), width=4, gold=gold)

    # Subtle decorative gold river hairline accents (0% text, pure classical ornamentation)
    if 0 <= river_after_row < board.rows - 1:
        _, ry0 = gxy(0, river_after_row)
        _, ry1 = gxy(0, river_after_row + 1)
        rmid = 0.5 * (ry0 + ry1)
        for seg_c0, seg_c1 in [(0.7, 2.3), (board.cols - 3.3, board.cols - 1.7)]:
            sx0, _ = gxy(seg_c0, river_after_row)
            sx1, _ = gxy(seg_c1, river_after_row)
            draw.line([(sx0, rmid - 4), (sx1, rmid - 4)], fill=(120, 96, 56), width=2)
            draw.line([(sx0, rmid + 4), (sx1, rmid + 4)], fill=(120, 96, 56), width=2)
        # Central ornamental brass diamond emblem in river
        mcx, _ = gxy((board.cols - 1) * 0.5, river_after_row)
        diam = [(mcx, rmid - 16), (mcx + 28, rmid), (mcx, rmid + 16), (mcx - 28, rmid)]
        draw.polygon(diam, outline=(168, 138, 84))

    # Top & Bottom Palaces (3x3 center X)
    if show_palaces and board.cols >= 7 and board.rows >= 9:
        mid = (board.cols - 1) // 2
        cL, cR = mid - 1, mid + 1
        # Top palace
        _draw_engraved_line(draw, gxy(cL, 0), gxy(cR, 2), width=4, gold=gold)
        _draw_engraved_line(draw, gxy(cR, 0), gxy(cL, 2), width=4, gold=gold)
        # Bottom palace
        b0, b2 = board.rows - 3, board.rows - 1
        _draw_engraved_line(draw, gxy(cL, b0), gxy(cR, b2), width=4, gold=gold)
        _draw_engraved_line(draw, gxy(cR, b0), gxy(cL, b2), width=4, gold=gold)

        # Authentic Xiangqi corner crosshairs on cannon & soldier spots
        if board.rows == 10:
            for c_pos in (1, board.cols - 2):
                _draw_xiangqi_crosshair(draw, *gxy(c_pos, 2))
                _draw_xiangqi_crosshair(draw, *gxy(c_pos, 7))
            for c_pos in range(0, board.cols, 2):
                _draw_xiangqi_crosshair(
                    draw, *gxy(c_pos, 3), left=(c_pos > 0), right=(c_pos < board.cols - 1)
                )
                _draw_xiangqi_crosshair(
                    draw, *gxy(c_pos, 6), left=(c_pos > 0), right=(c_pos < board.cols - 1)
                )

    # Subtle outer wood bevel shading on flat texture
    bevel = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bevel)
    bd.rectangle([0, 0, tw - 1, th - 1], outline=(0, 0, 0, 170), width=18)
    bd.line([(0, 4), (tw, 4)], fill=(255, 220, 180, 38), width=6)
    tex = Image.alpha_composite(tex.convert("RGBA"), bevel)

    # Perspective warp onto 1080x1920 obsidian black canvas
    canvas = Image.new("RGBA", (W, H), (4, 4, 6, 255))

    # 1. Soft dark ambient drop shadow beneath the 3D wooden slab
    shadow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow_layer)
    poly_sh = [
        (board.tl[0] - 8, board.tl[1] + 18),
        (board.tr[0] + 8, board.tr[1] + 18),
        (board.br[0] + 22, board.br[1] + slab_thickness + 26),
        (board.bl[0] - 22, board.bl[1] + slab_thickness + 26),
    ]
    sd.polygon(poly_sh, fill=(0, 0, 0, 230))
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(26))
    canvas = Image.alpha_composite(canvas, shadow_layer)

    # Subtle warm studio floor ambient light behind the board
    amb = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ad = ImageDraw.Draw(amb)
    ad.ellipse([60, 520, 1020, 1540], fill=(38, 22, 14, 75))
    amb = amb.filter(ImageFilter.GaussianBlur(95))
    canvas = Image.alpha_composite(canvas, amb)

    # 2. 3D Wooden Slab Front Bevel Face (gives solid physical tabletop thickness!)
    slab = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sld = ImageDraw.Draw(slab)
    front_poly = [
        board.bl,
        board.br,
        (board.br[0] - 4, board.br[1] + slab_thickness),
        (board.bl[0] + 4, board.bl[1] + slab_thickness),
    ]
    sld.polygon(front_poly, fill=(28, 17, 11, 255))
    # Subtle wood grain lines on front edge
    for i in range(4, slab_thickness - 3, 5):
        frac = i / max(1, slab_thickness)
        c_val = int(42 - 18 * frac)
        sld.line(
            [(board.bl[0] + 2, board.bl[1] + i), (board.br[0] - 2, board.br[1] + i)],
            fill=(c_val, int(c_val * 0.62), int(c_val * 0.42), 255),
            width=2,
        )
    # Specular top lip highlight along front edge
    sld.line([board.bl, board.br], fill=(118, 82, 54, 180), width=3)
    canvas = Image.alpha_composite(canvas, slab)

    # 3. Perspective-warped top surface
    coeffs = _pil_perspective_coeffs(
        [(0.0, 0.0), (float(tw), 0.0), (float(tw), float(th)), (0.0, float(th))],
        [board.tl, board.tr, board.br, board.bl],
    )
    warped = tex.transform((W, H), Image.Transform.PERSPECTIVE, coeffs, Image.Resampling.BICUBIC)
    canvas = Image.alpha_composite(canvas, warped)

    return canvas.convert("RGB")


def _draw_piece_icon(draw: ImageDraw.ImageDraw, kind: str, cx: float, cy: float, r: float, color: tuple[int, int, int, int]) -> None:
    """Draw razor-sharp high-res embossed icons inside a 3D piece at 4x supersampling."""
    shadow = (10, 10, 12, 160)
    off = r * 0.06

    def _poly(pts: list[tuple[float, float]]) -> None:
        draw.polygon([(x + off, y + off) for x, y in pts], fill=shadow)
        draw.polygon(pts, fill=color)

    if kind == "soldier":
        # Sleek metallic upward arrow / spearhead pawn icon matching reference image
        arrow = [
            (cx, cy - r * 0.56),
            (cx + r * 0.42, cy - r * 0.06),
            (cx + r * 0.17, cy - r * 0.06),
            (cx + r * 0.17, cy + r * 0.40),
            (cx + r * 0.34, cy + r * 0.40),
            (cx + r * 0.38, cy + r * 0.54),
            (cx - r * 0.38, cy + r * 0.54),
            (cx - r * 0.34, cy + r * 0.40),
            (cx - r * 0.17, cy + r * 0.40),
            (cx - r * 0.17, cy - r * 0.06),
            (cx - r * 0.42, cy - r * 0.06),
        ]
        _poly(arrow)

    elif kind == "cannon":
        # Classic wheeled cannon silhouette matching the glowing red pieces in reference image
        barrel = [
            (cx - r * 0.54, cy - r * 0.04),
            (cx + r * 0.48, cy - r * 0.40),
            (cx + r * 0.58, cy - r * 0.14),
            (cx - r * 0.36, cy + r * 0.24),
        ]
        _poly(barrel)
        # Breech knob
        kr = r * 0.11
        draw.ellipse([cx - r * 0.56 - kr, cy + r * 0.08 - kr, cx - r * 0.56 + kr, cy + r * 0.08 + kr], fill=color)
        # Carriage tail
        tail = [
            (cx - r * 0.46, cy + r * 0.28),
            (cx - r * 0.05, cy + r * 0.10),
            (cx + r * 0.04, cy + r * 0.36),
            (cx - r * 0.48, cy + r * 0.46),
        ]
        _poly(tail)
        # Spoked wheel
        wx, wy, wr = cx + r * 0.14, cy + r * 0.26, r * 0.27
        draw.ellipse([wx - wr + off, wy - wr + off, wx + wr + off, wy + wr + off], fill=shadow)
        draw.ellipse([wx - wr, wy - wr, wx + wr, wy + wr], outline=color, width=max(4, int(r * 0.10)))
        draw.ellipse([wx - wr * 0.32, wy - wr * 0.32, wx + wr * 0.32, wy + wr * 0.32], fill=color)
        for ang in range(0, 180, 45):
            rad = math.radians(ang)
            draw.line(
                [(wx - wr * 0.85 * math.cos(rad), wy - wr * 0.85 * math.sin(rad)),
                 (wx + wr * 0.85 * math.cos(rad), wy + wr * 0.85 * math.sin(rad))],
                fill=color,
                width=max(2, int(r * 0.05)),
            )

    elif kind == "chariot":
        # Bold crenellated war-rook / chariot tower
        pts = [
            (cx - r * 0.42, cy - r * 0.48),
            (cx - r * 0.20, cy - r * 0.48),
            (cx - r * 0.20, cy - r * 0.30),
            (cx - r * 0.08, cy - r * 0.30),
            (cx - r * 0.08, cy - r * 0.48),
            (cx + r * 0.08, cy - r * 0.48),
            (cx + r * 0.08, cy - r * 0.30),
            (cx + r * 0.20, cy - r * 0.30),
            (cx + r * 0.20, cy - r * 0.48),
            (cx + r * 0.42, cy - r * 0.48),
            (cx + r * 0.42, cy - r * 0.12),
            (cx + r * 0.28, cy - r * 0.02),
            (cx + r * 0.32, cy + r * 0.36),
            (cx + r * 0.46, cy + r * 0.50),
            (cx - r * 0.46, cy + r * 0.50),
            (cx - r * 0.32, cy + r * 0.36),
            (cx - r * 0.28, cy - r * 0.02),
            (cx - r * 0.42, cy - r * 0.12),
        ]
        _poly(pts)

    elif kind == "horse":
        # Sleek armored chess knight profile
        pts = [
            (cx - r * 0.38, cy + r * 0.50),
            (cx + r * 0.40, cy + r * 0.50),
            (cx + r * 0.30, cy + r * 0.10),
            (cx + r * 0.34, cy - r * 0.25),
            (cx + r * 0.12, cy - r * 0.52),
            (cx - r * 0.04, cy - r * 0.42),
            (cx - r * 0.44, cy - r * 0.16),
            (cx - r * 0.34, cy + r * 0.02),
            (cx - r * 0.04, cy - r * 0.06),
            (cx - r * 0.24, cy + r * 0.26),
        ]
        _poly(pts)

    else:
        # Imperial crown / star crest for General / Boss
        pts = [
            (cx - r * 0.45, cy + r * 0.42),
            (cx + r * 0.45, cy + r * 0.42),
            (cx + r * 0.50, cy - r * 0.28),
            (cx + r * 0.20, cy + r * 0.02),
            (cx, cy - r * 0.48),
            (cx - r * 0.20, cy + r * 0.02),
            (cx - r * 0.50, cy - r * 0.28),
        ]
        _poly(pts)


def bake_3d_piece_sprite(
    radius_px: int,
    kind: str = "soldier",
    theme: str = "obsidian",  # "obsidian" | "crimson" | "gold" | "emerald"
    foreshorten: float = 0.84,
) -> Image.Image:
    """
    Bake a high-craft 3D glossy cylindrical piece sprite (RGBA) with:
      - Soft directional cast shadow onto wood
      - Warm under-glow for radiant pieces (crimson / gold)
      - 3D extruded cylindrical side wall
      - Specular dome top shading + double engraved metallic rings
      - Crisp 4x supersampled embossed icon
    Anchor center of the top disc is at (sprite.width // 2, sprite.height // 2).
    """
    ss = 4
    R = max(14, int(radius_px)) * ss
    ry = int(R * foreshorten)
    depth = max(8, int(R * 0.30))
    pad = int(R * 0.95)
    sw = 2 * (R + pad)
    sh = 2 * (ry + pad) + depth
    cx = sw // 2
    cy = sh // 2 - depth // 4

    palettes = {
        "obsidian": {
            "side": (18, 19, 23),
            "side_hi": (66, 70, 80),
            "top_lo": (28, 30, 36),
            "top_hi": (78, 82, 92),
            "rim": (152, 158, 170),
            "inner_ring": (178, 184, 194),
            "icon": (222, 226, 232, 245),
            "glow": None,
        },
        "crimson": {
            "side": (96, 12, 10),
            "side_hi": (215, 52, 34),
            "top_lo": (145, 18, 14),
            "top_hi": (245, 76, 42),
            "rim": (255, 175, 130),
            "inner_ring": (255, 224, 196),
            "icon": (255, 246, 236, 255),
            "glow": (255, 58, 28),
        },
        "gold": {
            "side": (110, 74, 16),
            "side_hi": (235, 184, 62),
            "top_lo": (165, 114, 24),
            "top_hi": (252, 214, 102),
            "rim": (255, 240, 185),
            "inner_ring": (255, 248, 215),
            "icon": (255, 252, 238, 255),
            "glow": (255, 190, 50),
        },
        "emerald": {
            "side": (12, 74, 48),
            "side_hi": (44, 185, 120),
            "top_lo": (18, 110, 72),
            "top_hi": (66, 224, 150),
            "rim": (180, 250, 215),
            "inner_ring": (215, 255, 235),
            "icon": (240, 255, 248, 255),
            "glow": (40, 220, 140),
        },
    }
    pal = palettes.get(theme, palettes["obsidian"])

    img = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))

    # 1. Soft directional cast drop shadow on wood
    sh_layer = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh_layer)
    sx0 = cx - int(R * 1.06)
    sy0 = cy + depth - int(ry * 0.90) + int(R * 0.14)
    sx1 = cx + int(R * 1.14)
    sy1 = cy + depth + int(ry * 1.08) + int(R * 0.14)
    sd.ellipse([sx0, sy0, sx1, sy1], fill=(0, 0, 0, 185))
    sh_layer = sh_layer.filter(ImageFilter.GaussianBlur(int(R * 0.22)))
    img = Image.alpha_composite(img, sh_layer)

    # 2. Warm bounce glow onto wood for radiant pieces (Cannon/Gold)
    if pal["glow"]:
        gr, gg, gb = pal["glow"]
        gl_layer = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
        gd = ImageDraw.Draw(gl_layer)
        gd.ellipse(
            [cx - int(R * 1.48), cy + depth // 2 - int(ry * 1.38),
             cx + int(R * 1.48), cy + depth // 2 + int(ry * 1.38)],
            fill=(gr, gg, gb, 115),
        )
        gl_layer = gl_layer.filter(ImageFilter.GaussianBlur(int(R * 0.42)))
        img = Image.alpha_composite(img, gl_layer)

    # 3. 3D Extruded Cylindrical Side Wall
    d = ImageDraw.Draw(img)
    s_lo = pal["side"]
    s_hi = pal["side_hi"]
    for dy in range(depth, -1, -2):
        frac = 1.0 - (dy / max(1, depth))
        col = (
            int(s_lo[0] + (s_hi[0] - s_lo[0]) * frac * 0.65),
            int(s_lo[1] + (s_hi[1] - s_lo[1]) * frac * 0.65),
            int(s_lo[2] + (s_hi[2] - s_lo[2]) * frac * 0.65),
            255,
        )
        d.ellipse([cx - R, cy + dy - ry, cx + R, cy + dy + ry], fill=col)

    # 4. Top Disc with Studio Specular Gradient (rendered via NumPy mask for smooth PBR sheen!)
    top_w = 2 * R + 4
    top_h = 2 * ry + 4
    yy, xx = np.mgrid[0:top_h, 0:top_w].astype(np.float32)
    nx = (xx - top_w * 0.5) / max(1.0, float(R))
    ny = (yy - top_h * 0.5) / max(1.0, float(ry))
    dist2 = nx * nx + ny * ny
    inside = dist2 <= 1.0

    # Directional top-left studio light + radial dome curvature
    light = np.clip(0.55 - 0.36 * nx - 0.42 * ny + 0.22 * np.exp(-((nx + 0.28) ** 2 + (ny + 0.32) ** 2) * 3.5), 0.0, 1.0)
    # Recessed inner dish shading (subtle darker ring right inside bevel)
    dish = np.where((dist2 > 0.68) & (dist2 < 0.86), 0.82, 1.0)
    light = np.clip(light * dish, 0.0, 1.0)

    lo = pal["top_lo"]
    hi = pal["top_hi"]
    top_arr = np.zeros((top_h, top_w, 4), dtype=np.uint8)
    top_arr[..., 0] = np.clip(lo[0] + (hi[0] - lo[0]) * light, 0, 255).astype(np.uint8)
    top_arr[..., 1] = np.clip(lo[1] + (hi[1] - lo[1]) * light, 0, 255).astype(np.uint8)
    top_arr[..., 2] = np.clip(lo[2] + (hi[2] - lo[2]) * light, 0, 255).astype(np.uint8)
    top_arr[..., 3] = np.where(inside, 255, 0).astype(np.uint8)
    top_img = Image.fromarray(top_arr, mode="RGBA")
    img.alpha_composite(top_img, (cx - top_w // 2, cy - top_h // 2))

    # 5. Outer Specular Bevel Rim + Inner Engraved Metallic Ring
    d = ImageDraw.Draw(img)
    rim_w = max(3, int(R * 0.065))
    d.ellipse([cx - R + rim_w // 2, cy - ry + rim_w // 2, cx + R - rim_w // 2, cy + ry - rim_w // 2],
              outline=(*pal["rim"], 190), width=rim_w)

    irx = int(R * 0.78)
    iry = int(ry * 0.78)
    in_w = max(3, int(R * 0.055))
    d.ellipse([cx - irx + 2, cy - iry + 3, cx + irx + 2, cy + iry + 3], outline=(0, 0, 0, 150), width=in_w)
    d.ellipse([cx - irx, cy - iry, cx + irx, cy + iry], outline=(*pal["inner_ring"], 215), width=in_w)

    # 6. Embossed Icon (foreshortened to match piece perspective!)
    icon_layer = Image.new("RGBA", (2 * R, 2 * R), (0, 0, 0, 0))
    idraw = ImageDraw.Draw(icon_layer)
    _draw_piece_icon(idraw, kind, float(R), float(R), float(R) * 0.68, pal["icon"])
    icon_squashed = icon_layer.resize((2 * R, 2 * ry), Image.Resampling.LANCZOS)
    img.alpha_composite(icon_squashed, (cx - R, cy - ry))

    # Downsample 4x -> 1x with LANCZOS for razor-sharp anti-aliasing
    return img.resize((sw // ss, sh // ss), Image.Resampling.LANCZOS)


class BloomComposer:
    """
    Half-resolution optical additive bloom buffer (`540x960` -> upscaled + ImageChops.add).
    Gives true glowing lasers, muzzle flashes, and golden explosion bursts at high FPS!
    """

    def __init__(self, scale: float = 0.5) -> None:
        self.scale = scale
        self.bw = int(W * scale)
        self.bh = int(H * scale)
        self.wide = Image.new("RGB", (self.bw, self.bh), (0, 0, 0))
        self.core = Image.new("RGB", (W, H), (0, 0, 0))
        self.dw = ImageDraw.Draw(self.wide)
        self.dc = ImageDraw.Draw(self.core)

    def clear(self) -> None:
        self.wide.paste((0, 0, 0), [0, 0, self.bw, self.bh])
        self.core.paste((0, 0, 0), [0, 0, W, H])

    def add_glow_orb(self, x: float, y: float, radius: float, color: tuple[int, int, int], core_white: float = 0.5) -> None:
        s = self.scale
        r = max(2.0, radius * s)
        self.dw.ellipse([x * s - r, y * s - r, x * s + r, y * s + r], fill=color)
        if core_white > 0:
            cr = max(2.0, radius * 0.34)
            c = tuple(min(255, int(v + (255 - v) * core_white)) for v in color)
            self.dc.ellipse([x - cr, y - cr, x + cr, y + cr], fill=c)

    def add_volumetric_arc(
        self,
        pts: list[tuple[float, float]],
        outer_color: tuple[int, int, int] = (235, 34, 24),
        mid_color: tuple[int, int, int] = (255, 118, 62),
        core_color: tuple[int, int, int] = (255, 250, 242),
        intensity: float = 1.0,
    ) -> None:
        if len(pts) < 2 or intensity <= 0.01:
            return
        s = self.scale
        spts = [(x * s, y * s) for x, y in pts]
        oc = tuple(int(c * intensity) for c in outer_color)
        mc = tuple(int(c * intensity) for c in mid_color)
        cc = tuple(int(c * intensity) for c in core_color)
        # Wide halo in half-res bloom buffer
        self.dw.line(spts, fill=oc, width=max(4, int(18 * intensity)), joint="curve")
        self.dw.line(spts, fill=mc, width=max(2, int(9 * intensity)), joint="curve")
        # Razor-sharp incandescent core on full-res additive buffer
        self.dc.line(pts, fill=mc, width=max(3, int(9 * intensity)), joint="curve")
        self.dc.line(pts, fill=cc, width=max(2, int(4 * intensity)), joint="curve")

    def add_spark_line(
        self,
        p0: tuple[float, float],
        p1: tuple[float, float],
        color: tuple[int, int, int] = (255, 210, 110),
        width: int = 3,
    ) -> None:
        s = self.scale
        self.dw.line([(p0[0] * s, p0[1] * s), (p1[0] * s, p1[1] * s)], fill=color, width=max(2, int(width * s * 1.8)))
        self.dc.line([p0, p1], fill=(255, 248, 220), width=max(1, width))

    def composite_onto(self, frame: Image.Image) -> Image.Image:
        blurred = self.wide.filter(ImageFilter.GaussianBlur(10)).resize((W, H), Image.Resampling.BILINEAR)
        mid = self.core.filter(ImageFilter.GaussianBlur(2.2))
        out = ImageChops.add(frame, blurred)
        out = ImageChops.add(out, mid)
        out = ImageChops.add(out, self.core)
        return out


@dataclass
class Shard3D:
    u: float
    v: float
    z: float
    vu: float
    vv: float
    vz: float
    rot: float
    vrot: float
    size: float
    life: float
    max_life: float
    color: tuple[int, int, int] = (26, 28, 34)
    rim: tuple[int, int, int] = (155, 160, 170)


@dataclass
class Spark3D:
    u: float
    v: float
    z: float
    vu: float
    vv: float
    vz: float
    life: float
    max_life: float
    color: tuple[int, int, int] = (255, 196, 84)


@dataclass
class ImpactFlash:
    u: float
    v: float
    z: float
    age: float
    duration: float
    color: tuple[int, int, int] = (255, 170, 55)
    radius: float = 95.0


class ShatterFX3D:
    """3D ballistic ceramic shards + golden explosion sparks + flash bursts."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.shards: list[Shard3D] = []
        self.sparks: list[Spark3D] = []
        self.flashes: list[ImpactFlash] = []

    def spawn_shatter(
        self,
        u: float,
        v: float,
        piece_theme: str = "obsidian",
        intensity: float = 1.0,
    ) -> None:
        color = (26, 28, 34) if piece_theme == "obsidian" else (180, 32, 24)
        rim = (170, 176, 188) if piece_theme == "obsidian" else (255, 190, 145)
        n_shards = max(6, int(11 * intensity))
        for _ in range(n_shards):
            ang = self.rng.uniform(0, math.tau)
            spd = self.rng.uniform(0.08, 0.28) * intensity
            life = self.rng.uniform(0.40, 0.80)
            self.shards.append(
                Shard3D(
                    u=u + self.rng.uniform(-0.015, 0.015),
                    v=v + self.rng.uniform(-0.015, 0.015),
                    z=self.rng.uniform(4.0, 18.0),
                    vu=math.cos(ang) * spd,
                    vv=math.sin(ang) * spd,
                    vz=self.rng.uniform(110.0, 290.0) * intensity,
                    rot=self.rng.uniform(0, math.tau),
                    vrot=self.rng.uniform(-14.0, 14.0),
                    size=self.rng.uniform(8.0, 18.0),
                    life=life,
                    max_life=life,
                    color=color,
                    rim=rim,
                )
            )

        n_sparks = max(14, int(30 * intensity))
        for _ in range(n_sparks):
            ang = self.rng.uniform(0, math.tau)
            spd = self.rng.uniform(0.16, 0.56) * intensity
            life = self.rng.uniform(0.22, 0.55)
            col = self.rng.choice([(255, 224, 120), (255, 168, 56), (255, 110, 42)])
            self.sparks.append(
                Spark3D(
                    u=u,
                    v=v,
                    z=self.rng.uniform(6.0, 22.0),
                    vu=math.cos(ang) * spd,
                    vv=math.sin(ang) * spd,
                    vz=self.rng.uniform(90.0, 360.0) * intensity,
                    life=life,
                    max_life=life,
                    color=col,
                )
            )

        self.flashes.append(
            ImpactFlash(
                u=u,
                v=v,
                z=16.0,
                age=0.0,
                duration=0.28,
                color=(255, 178, 66) if piece_theme == "obsidian" else (255, 86, 42),
                radius=92.0 * intensity,
            )
        )

    def update(self, dt: float) -> None:
        g = 860.0
        alive_shards = []
        for s in self.shards:
            s.life -= dt
            if s.life <= 0:
                continue
            s.u += s.vu * dt
            s.v += s.vv * dt
            s.vz -= g * dt
            s.z += s.vz * dt
            if s.z < 0.0:
                s.z = 0.0
                s.vz = abs(s.vz) * 0.35
                s.vu *= 0.65
                s.vv *= 0.65
            s.rot += s.vrot * dt
            alive_shards.append(s)
        self.shards = alive_shards

        alive_sparks = []
        for sp in self.sparks:
            sp.life -= dt
            if sp.life <= 0:
                continue
            sp.u += sp.vu * dt
            sp.v += sp.vv * dt
            sp.vz -= g * 0.65 * dt
            sp.z = max(0.0, sp.z + sp.vz * dt)
            alive_sparks.append(sp)
        self.sparks = alive_sparks

        alive_f = []
        for fl in self.flashes:
            fl.age += dt
            if fl.age < fl.duration:
                alive_f.append(fl)
        self.flashes = alive_f

    def draw(self, frame: Image.Image, bloom: BloomComposer, board: PerspectiveBoard) -> None:
        draw = ImageDraw.Draw(frame)
        # 1. Tumbling 3D broken disc shards
        for s in self.shards:
            sx, sy = board.project_uv(s.u, s.v, s.z)
            sc = board.depth_scale(s.v)
            sz = s.size * sc * min(1.0, s.life / (s.max_life * 0.35))
            if sz < 2.0:
                continue
            # Shadow on board surface
            shx, shy = board.project_uv(s.u, s.v, 0.0)
            draw.ellipse([shx - sz * 0.6, shy - sz * 0.3, shx + sz * 0.6, shy + sz * 0.3], fill=(8, 6, 5))
            # Jagged ceramic wedge shard
            c, sn = math.cos(s.rot), math.sin(s.rot)
            pts = [
                (sx + c * sz, sy + sn * sz * 0.7),
                (sx - sn * sz * 0.7, sy + c * sz * 0.5),
                (sx - c * sz * 0.8, sy - sn * sz * 0.6),
                (sx + sn * sz * 0.4, sy - c * sz * 0.7),
            ]
            draw.polygon(pts, fill=s.color, outline=s.rim)

        # 2. Velocity-stretched golden spark streaks in bloom buffer
        for sp in self.sparks:
            fade = max(0.0, sp.life / sp.max_life)
            p1 = board.project_uv(sp.u, sp.v, sp.z)
            p0 = board.project_uv(sp.u - sp.vu * 0.032, sp.v - sp.vv * 0.032, max(0.0, sp.z - sp.vz * 0.032))
            col = tuple(int(c * fade) for c in sp.color)
            bloom.add_spark_line(p0, p1, color=col, width=max(1, int(3.2 * fade)))

        # 3. Impact starburst flashes
        for fl in self.flashes:
            p = fl.age / fl.duration
            fade = (1.0 - p) ** 1.6
            sx, sy = board.project_uv(fl.u, fl.v, fl.z)
            sc = board.depth_scale(fl.v)
            rad = fl.radius * sc * (0.45 + 0.85 * p)
            col = tuple(int(c * fade) for c in fl.color)
            bloom.add_glow_orb(sx, sy, rad, col, core_white=0.85 * fade)
            # Crisp 6-point starburst rays at early impact
            if p < 0.55:
                ray_len = rad * 1.15 * (1.0 - p * 1.4)
                for k in range(6):
                    ang = k * math.pi / 3.0 + 0.25
                    rx = sx + math.cos(ang) * ray_len
                    ry = sy + math.sin(ang) * ray_len * 0.75
                    bloom.add_spark_line((sx, sy), (rx, ry), color=col, width=2)


class JuiceController:
    """
    Game-Feel / Juice Primitives for 9:16 viral game simulations:
      - Hitstop: freezes simulation physics for 40-70ms on heavy impacts so hits feel weighty.
      - Impact Frame: 1-2 frame high-contrast white/gold/invert flash right at collision.
      - Coyote Time: grace window (~100ms) after leaving a platform/edge for fair clutch jumps.
    """

    def __init__(self, coyote_duration: float = 0.10) -> None:
        self.hitstop_remaining: float = 0.0
        self.impact_frames: int = 0
        self.impact_style: str = "white"
        self.coyote_duration: float = coyote_duration
        self._coyote_timers: dict[str, float] = {}

    def trigger_hitstop(self, seconds: float = 0.055) -> None:
        self.hitstop_remaining = max(self.hitstop_remaining, float(seconds))

    def trigger_impact_frame(self, frames: int = 2, style: str = "white") -> None:
        self.impact_frames = max(self.impact_frames, int(frames))
        self.impact_style = style

    def consume_dt(self, dt: float) -> float:
        """Returns 0.0 during hitstop freeze, else normal dt."""
        if self.hitstop_remaining > 0.0:
            self.hitstop_remaining = max(0.0, self.hitstop_remaining - dt)
            return 0.0
        return dt

    def update_coyote(self, entity_id: str, grounded: bool, dt: float) -> None:
        if grounded:
            self._coyote_timers[entity_id] = self.coyote_duration
        else:
            self._coyote_timers[entity_id] = max(0.0, self._coyote_timers.get(entity_id, 0.0) - dt)

    def can_coyote_jump(self, entity_id: str) -> bool:
        return self._coyote_timers.get(entity_id, 0.0) > 0.0

    def consume_coyote(self, entity_id: str) -> None:
        self._coyote_timers[entity_id] = 0.0

    def apply_impact_frame(self, frame: Image.Image) -> Image.Image:
        """Apply crisp 1-2 frame impact flash if active and decrement counter."""
        if self.impact_frames <= 0:
            return frame
        self.impact_frames -= 1
        if self.impact_style == "invert":
            return ImageChops.invert(frame)
        tint = (255, 248, 224) if self.impact_style == "gold" else (255, 255, 255)
        flash = Image.new("RGB", frame.size, tint)
        return Image.blend(frame, flash, 0.55 if self.impact_frames > 0 else 0.30)
