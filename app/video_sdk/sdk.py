from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from PIL import Image, ImageDraw, ImageFont

# 9:16 Vertical Short-Video Safe Zone (1080x1920)
# Avoids TikTok/Reels/Shorts top bar, right action buttons, and bottom caption area.
SAFE_TOP = 220
SAFE_BOTTOM = 1560
SAFE_LEFT = 60
SAFE_RIGHT = 940

# C-major pentatonic scale spanning 3 octaves (satisfying combo melody)
PENTATONIC_HZ = [
    261.63, 293.66, 329.63, 392.00, 440.00,
    523.25, 587.33, 659.25, 783.99, 880.00,
    1046.50, 1174.66, 1318.51, 1567.98, 1760.00,
]


@dataclass
class SoundEvent:
    time: float
    freq: float
    duration: float = 0.14
    wave: str = "marimba"  # marimba | synth | pop | boom | fanfare
    volume: float = 0.32
    pan: float = 0.0  # -1.0 left .. +1.0 right


@dataclass
class SimStatus:
    winner: str | None = None
    tension: float = 0.0  # 0.0 .. 1.0 (used by harness to pick cliffhanger cut point)
    scores: dict[str, float] = field(default_factory=dict)
    label: str = ""  # Optional English-only status ticker


class BaseGameSim:
    """
    Base class every dynamically generated sim.py MUST subclass.

    Rules enforced by harness:
    - All rendered text MUST be strictly English (no Vietnamese).
    - Simulation MUST reach a decisive winner (status.winner is non-empty string).
    - Keep core gameplay inside SAFE_LEFT..SAFE_RIGHT, SAFE_TOP..SAFE_BOTTOM.
    """

    def __init__(self, width: int = 1080, height: int = 1920, fps: int = 60) -> None:
        self.width = width
        self.height = height
        self.fps = fps
        self.time: float = 0.0
        self.sound_events: list[SoundEvent] = []
        self._combo_idx: int = 0

    def reset(self, seed: int) -> None:
        raise NotImplementedError

    def step(self, dt: float) -> None:
        raise NotImplementedError

    def render(self, img: Image.Image, draw: ImageDraw.ImageDraw) -> None:
        raise NotImplementedError

    def get_status(self) -> SimStatus:
        raise NotImplementedError

    # --- Audio helper methods ---

    def emit_note(
        self,
        scale_index: int | None = None,
        duration: float = 0.13,
        wave: str = "marimba",
        volume: float = 0.28,
        pan: float = 0.0,
    ) -> None:
        if scale_index is None:
            idx = self._combo_idx % len(PENTATONIC_HZ)
            self._combo_idx += 1
        else:
            idx = max(0, min(len(PENTATONIC_HZ) - 1, int(scale_index)))
        self.sound_events.append(
            SoundEvent(
                time=self.time,
                freq=PENTATONIC_HZ[idx],
                duration=duration,
                wave=wave,
                volume=volume,
                pan=max(-1.0, min(1.0, pan)),
            )
        )

    def emit_sfx(
        self,
        wave: str = "pop",
        freq: float = 180.0,
        duration: float = 0.12,
        volume: float = 0.35,
        pan: float = 0.0,
    ) -> None:
        self.sound_events.append(
            SoundEvent(
                time=self.time,
                freq=freq,
                duration=duration,
                wave=wave,
                volume=volume,
                pan=max(-1.0, min(1.0, pan)),
            )
        )

    def emit_victory_fanfare(self) -> None:
        for i, note_idx in enumerate([5, 7, 9, 10]):
            self.sound_events.append(
                SoundEvent(
                    time=self.time + i * 0.09,
                    freq=PENTATONIC_HZ[note_idx],
                    duration=0.35,
                    wave="fanfare",
                    volume=0.38,
                    pan=0.0,
                )
            )


@lru_cache(maxsize=32)
def load_font(size: int = 48, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/calibrib.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/calibri.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def lerp_color(
    c1: tuple[int, int, int], c2: tuple[int, int, int], t: float
) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(c1[0] + (c2[0] - c1[0]) * t),
        int(c1[1] + (c2[1] - c1[1]) * t),
        int(c1[2] + (c2[2] - c1[2]) * t),
    )


def draw_glow_circle(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    color: tuple[int, int, int],
    core_color: tuple[int, int, int] = (255, 255, 255),
) -> None:
    r = max(2.0, float(radius))
    # Outer halo layers (fast, no blur filter needed)
    for mult, alpha_scale in ((1.65, 0.22), (1.3, 0.45)):
        rr = r * mult
        c = tuple(int(ch * alpha_scale) for ch in color)
        draw.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), fill=c)
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color)
    cr = r * 0.45
    draw.ellipse((cx - cr, cy - cr, cx + cr, cy + cr), fill=core_color)


def draw_rounded_badge(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    text: str,
    fill: tuple[int, int, int] = (20, 24, 38),
    outline: tuple[int, int, int] = (255, 255, 255),
    text_color: tuple[int, int, int] = (255, 255, 255),
    font_size: int = 44,
    radius: int = 24,
    outline_width: int = 4,
) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=outline_width)
    font = load_font(font_size, bold=True)
    tb = draw.textbbox((0, 0), text, font=font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    cx = (box[0] + box[2]) / 2 - tw / 2 - tb[0]
    cy = (box[1] + box[3]) / 2 - th / 2 - tb[1]
    draw.text((cx, cy), text, fill=text_color, font=font)
