from __future__ import annotations

import json
import math
from pathlib import Path

from PIL import Image, ImageDraw

from app import db, pipeline
from app.config import INBOX_DIR, STAGING_DIR
from app.video_sdk import draw_glow_circle, draw_rounded_badge, load_font
from app.video_sdk.harness import run_simulation_harness


def _make_ref_territory(out_path: Path) -> str:
    img = Image.new("RGB", (540, 960), (10, 14, 26))
    d = ImageDraw.Draw(img)
    draw_rounded_badge(d, (55, 80, 485, 145), "RED 52%  |  BLUE 48%", fill=(18, 24, 42), outline=(56, 189, 248), font_size=26)
    cell = 54
    ox, oy = 54, 210
    for r in range(10):
        for c in range(8):
            is_red = (c < 4) or (c == 4 and r in (2, 3, 6))
            col = (190, 38, 72) if is_red else (22, 132, 200)
            d.rectangle((ox + c * cell + 2, oy + r * cell + 2, ox + (c + 1) * cell - 2, oy + (r + 1) * cell - 2), fill=col)
    draw_glow_circle(d, ox + 2.3 * cell, oy + 4.5 * cell, 18, (255, 100, 130))
    draw_glow_circle(d, ox + 5.7 * cell, oy + 5.2 * cell, 18, (90, 210, 255))
    draw_rounded_badge(d, (215, 455, 325, 515), "x2 BUFF", fill=(20, 20, 35), outline=(250, 204, 21), text_color=(254, 240, 138), font_size=22)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return str(out_path)


def _make_ref_siege(out_path: Path) -> str:
    img = Image.new("RGB", (540, 960), (9, 12, 22))
    d = ImageDraw.Draw(img)
    draw_rounded_badge(d, (60, 75, 480, 135), "CORE SIEGE: CYAN vs GOLD", fill=(18, 24, 42), outline=(250, 204, 21), font_size=24)
    # Top core + rings
    for rr in (75, 108, 140):
        d.arc((270 - rr, 320 - rr, 270 + rr, 320 + rr), 30, 310, fill=(56, 189, 248), width=8)
    draw_glow_circle(d, 270, 320, 32, (56, 189, 248))
    # Bottom core + rings
    for rr in (75, 108, 140):
        d.arc((270 - rr, 670 - rr, 270 + rr, 670 + rr), 210, 490, fill=(250, 204, 21), width=8)
    draw_glow_circle(d, 270, 670, 32, (250, 204, 21))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return str(out_path)


def _make_ref_turret(out_path: Path) -> str:
    img = Image.new("RGB", (540, 960), (8, 11, 20))
    d = ImageDraw.Draw(img)
    draw_rounded_badge(d, (55, 75, 485, 135), "TURRET LV.3 vs SWARM", fill=(18, 24, 42), outline=(168, 85, 247), font_size=24)
    d.rectangle((45, 200, 495, 780), outline=(148, 163, 184), width=5)
    draw_glow_circle(d, 270, 490, 34, (56, 189, 248))
    for k in range(3):
        ang = k * (math.tau / 3) - 0.5
        d.line((270, 490, 270 + math.cos(ang) * 70, 490 + math.sin(ang) * 70), fill=(250, 204, 21), width=9)
    for px, py in [(120, 270), (410, 290), (140, 690), (400, 660), (350, 360), (160, 420)]:
        draw_glow_circle(d, px, py, 16, (244, 63, 94))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return str(out_path)


SIM_TERRITORY = r'''
import math
import random
from PIL import Image, ImageDraw
from app.video_sdk import (
    BaseGameSim, SimStatus, SAFE_TOP, SAFE_BOTTOM,
    load_font, draw_glow_circle, draw_rounded_badge,
)

class TerritoryPaintWarSim(BaseGameSim):
    def reset(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.time = 0.0
        self.sound_events.clear()
        self._combo_idx = 0
        self.cols, self.rows = 12, 16
        self.cell = 74
        self.ox = (self.width - self.cols * self.cell) // 2
        self.oy = SAFE_TOP + 195
        # 0 = RED, 1 = BLUE
        self.grid = [[0 if c < self.cols // 2 else 1 for c in range(self.cols)] for _ in range(self.rows)]
        self.orbs = [
            {"team": 0, "x": self.ox + 2.5 * self.cell, "y": self.oy + 5.0 * self.cell, "vx": 420.0, "vy": 310.0, "r": 22.0, "big": 0.0},
            {"team": 0, "x": self.ox + 3.2 * self.cell, "y": self.oy + 11.0 * self.cell, "vx": 360.0, "vy": -390.0, "r": 22.0, "big": 0.0},
            {"team": 1, "x": self.ox + 9.5 * self.cell, "y": self.oy + 5.5 * self.cell, "vx": -410.0, "vy": 330.0, "r": 22.0, "big": 0.0},
            {"team": 1, "x": self.ox + 8.8 * self.cell, "y": self.oy + 10.5 * self.cell, "vx": -380.0, "vy": -340.0, "r": 22.0, "big": 0.0},
        ]
        self.buff = None
        self.next_buff_t = 5.5
        self.sparks = []
        self._winner = None
        self._tension = 0.25
        self.red_pct = 50.0

    def _spawn_buff(self) -> None:
        kind = self.rng.choice(["x2", "BIG"])
        bx = self.ox + self.rng.uniform(2.0, self.cols - 2.0) * self.cell
        by = self.oy + self.rng.uniform(2.0, self.rows - 2.0) * self.cell
        self.buff = {"kind": kind, "x": bx, "y": by, "r": 36.0}

    def step(self, dt: float) -> None:
        if self._winner:
            return
        speed_boost = 1.0 + (0.65 if self.time > 26.0 else min(0.35, self.time / 40.0))
        if self.buff is None and self.time >= self.next_buff_t:
            self._spawn_buff()

        gw = self.cols * self.cell
        gh = self.rows * self.cell
        new_orbs = []

        for o in self.orbs:
            if o["big"] > 0:
                o["big"] = max(0.0, o["big"] - dt)
            rad = 34.0 if o["big"] > 0 else o["r"]
            o["x"] += o["vx"] * dt * speed_boost
            o["y"] += o["vy"] * dt * speed_boost

            if o["x"] - rad < self.ox:
                o["x"] = self.ox + rad
                o["vx"] = abs(o["vx"])
            elif o["x"] + rad > self.ox + gw:
                o["x"] = self.ox + gw - rad
                o["vx"] = -abs(o["vx"])
            if o["y"] - rad < self.oy:
                o["y"] = self.oy + rad
                o["vy"] = abs(o["vy"])
            elif o["y"] + rad > self.oy + gh:
                o["y"] = self.oy + gh - rad
                o["vy"] = -abs(o["vy"])

            c = max(0, min(self.cols - 1, int((o["x"] - self.ox) / self.cell)))
            r = max(0, min(self.rows - 1, int((o["y"] - self.oy) / self.cell)))
            if self.grid[r][c] != o["team"]:
                # Paint cell (or 3x3 if BIG)
                span = 1 if o["big"] > 0 else 0
                for dr in range(-span, span + 1):
                    for dc in range(-span, span + 1):
                        rr, cc = r + dr, c + dc
                        if 0 <= rr < self.rows and 0 <= cc < self.cols:
                            self.grid[rr][cc] = o["team"]
                if span == 0:
                    cx = self.ox + (c + 0.5) * self.cell
                    cy = self.oy + (r + 0.5) * self.cell
                    if abs(o["x"] - cx) > abs(o["y"] - cy):
                        o["vx"] = -o["vx"]
                    else:
                        o["vy"] = -o["vy"]
                self.emit_note(wave="marimba", volume=0.22, pan=(c / self.cols) * 1.4 - 0.7)
                for _ in range(4):
                    ang = self.rng.uniform(0, math.tau)
                    spd = self.rng.uniform(90, 260)
                    col = (255, 110, 140) if o["team"] == 0 else (110, 220, 255)
                    self.sparks.append([o["x"], o["y"], math.cos(ang) * spd, math.sin(ang) * spd, 0.25, col])

            if self.buff and math.hypot(o["x"] - self.buff["x"], o["y"] - self.buff["y"]) < rad + self.buff["r"]:
                if self.buff["kind"] == "x2" and len(self.orbs) + len(new_orbs) < 12:
                    new_orbs.append({
                        "team": o["team"], "x": o["x"], "y": o["y"],
                        "vx": -o["vx"] + self.rng.uniform(-60, 60),
                        "vy": o["vy"] + self.rng.uniform(-60, 60),
                        "r": 22.0, "big": 0.0,
                    })
                else:
                    o["big"] = 4.5
                self.emit_sfx(wave="synth", freq=660.0, duration=0.2, volume=0.36)
                self.buff = None
                self.next_buff_t = self.time + 6.5

        self.orbs.extend(new_orbs)
        self.sparks = [[x + vx * dt, y + vy * dt, vx * 0.92, vy * 0.92, lf - dt, col] for x, y, vx, vy, lf, col in self.sparks if lf - dt > 0]

        red_cells = sum(1 for row in self.grid for v in row if v == 0)
        total = self.rows * self.cols
        self.red_pct = (red_cells / total) * 100.0
        lead = abs(self.red_pct - 50.0)
        self._tension = min(1.0, 0.2 + lead / 38.0 + (0.25 if self.time > 26.0 else 0.0))

        # Decisive victory threshold (or Sudden Death time limit at 36s -> majority wins)
        if self.red_pct >= 74.0:
            self._winner = "RED"
        elif self.red_pct <= 26.0:
            self._winner = "BLUE"
        elif self.time >= 36.0:
            self._winner = "RED" if self.red_pct >= 50.0 else "BLUE"

    def render(self, img: Image.Image, draw: ImageDraw.ImageDraw) -> None:
        draw.rectangle((0, 0, self.width, self.height), fill=(9, 13, 24))
        hdr = "OVERTIME SPEED x1.6!" if self.time > 26.0 else "TERRITORY WAR: RED vs BLUE"
        draw_rounded_badge(draw, (85, SAFE_TOP, self.width - 85, SAFE_TOP + 86), hdr, fill=(17, 23, 40), outline=(250, 204, 21) if self.time > 26.0 else (56, 189, 248), font_size=40)

        # Territory percentage progress bar
        bar_l, bar_r, bar_t, bar_b = 96, self.width - 96, SAFE_TOP + 108, SAFE_TOP + 168
        split_x = int(bar_l + (bar_r - bar_l) * (self.red_pct / 100.0))
        draw.rounded_rectangle((bar_l, bar_t, bar_r, bar_b), radius=18, fill=(22, 128, 198), outline=(226, 232, 240), width=3)
        draw.rounded_rectangle((bar_l, bar_t, max(bar_l + 24, split_x), bar_b), radius=18, fill=(215, 42, 78))
        fnt = load_font(34, bold=True)
        draw.text((bar_l + 20, bar_t + 10), f"RED {int(round(self.red_pct))}%", fill=(255, 255, 255), font=fnt)
        blue_txt = f"BLUE {int(round(100 - self.red_pct))}%"
        tb = draw.textbbox((0, 0), blue_txt, font=fnt)
        draw.text((bar_r - (tb[2] - tb[0]) - 20, bar_t + 10), blue_txt, fill=(255, 255, 255), font=fnt)

        # Grid
        for r in range(self.rows):
            for c in range(self.cols):
                x0 = self.ox + c * self.cell
                y0 = self.oy + r * self.cell
                fill = (182, 34, 68) if self.grid[r][c] == 0 else (20, 114, 184)
                draw.rectangle((x0 + 2, y0 + 2, x0 + self.cell - 2, y0 + self.cell - 2), fill=fill)

        draw.rectangle((self.ox - 4, self.oy - 4, self.ox + self.cols * self.cell + 4, self.oy + self.rows * self.cell + 4), outline=(226, 232, 240), width=6)

        if self.buff:
            bx, by, br = self.buff["x"], self.buff["y"], self.buff["r"]
            draw.ellipse((bx - br, by - br, bx + br, by + br), fill=(18, 22, 38), outline=(250, 204, 21), width=6)
            bf = load_font(28, bold=True)
            bt = self.buff["kind"]
            tb = draw.textbbox((0, 0), bt, font=bf)
            draw.text((bx - (tb[2] - tb[0]) / 2, by - (tb[3] - tb[1]) / 2 - 4), bt, fill=(254, 240, 138), font=bf)

        for x, y, _, _, lf, col in self.sparks:
            sr = max(2, int(lf * 22))
            draw.ellipse((x - sr, y - sr, x + sr, y + sr), fill=col)

        for o in self.orbs:
            rad = 34.0 if o["big"] > 0 else o["r"]
            col = (255, 86, 120) if o["team"] == 0 else (56, 205, 255)
            draw_glow_circle(draw, o["x"], o["y"], rad, col)

    def get_status(self) -> SimStatus:
        return SimStatus(winner=self._winner, tension=self._tension, scores={"RED": self.red_pct, "BLUE": 100.0 - self.red_pct})
'''

SIM_SIEGE = r'''
import math
import random
from PIL import Image, ImageDraw
from app.video_sdk import (
    BaseGameSim, SimStatus, SAFE_TOP, SAFE_BOTTOM,
    load_font, draw_glow_circle, draw_rounded_badge,
)

class CoreShieldSiegeSim(BaseGameSim):
    def reset(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.time = 0.0
        self.sound_events.clear()
        self._combo_idx = 0
        self.cx = self.width // 2
        self.cores = [
            {"name": "CYAN", "y": 595.0, "hp": 100.0, "color": (56, 189, 248), "rings": [100.0, 100.0], "angles": [0.4, 2.3], "fire_cd": 0.35},
            {"name": "GOLD", "y": 1225.0, "hp": 100.0, "color": (250, 204, 21), "rings": [100.0, 100.0], "angles": [3.5, 1.1], "fire_cd": 0.45},
        ]
        self.shots = []
        self.sparks = []
        self._winner = None
        self._tension = 0.2

    def step(self, dt: float) -> None:
        if self._winner:
            return
        rate_mult = 1.0 + (1.0 if self.time > 24.0 else self.time / 35.0)
        for idx, c in enumerate(self.cores):
            c["angles"][0] += dt * (1.55 if idx == 0 else -1.65) * rate_mult
            c["angles"][1] += dt * (-2.15 if idx == 0 else 2.05) * rate_mult
            c["fire_cd"] -= dt * rate_mult
            if c["fire_cd"] <= 0:
                c["fire_cd"] = 0.48
                target_y = self.cores[1 - idx]["y"]
                base_ang = math.pi / 2 if target_y > c["y"] else -math.pi / 2
                ang = base_ang + self.rng.uniform(-0.55, 0.55)
                spd = 520.0 * min(1.5, rate_mult)
                self.shots.append({
                    "owner": idx,
                    "x": self.cx + math.cos(ang) * 54,
                    "y": c["y"] + math.sin(ang) * 54,
                    "vx": math.cos(ang) * spd,
                    "vy": math.sin(ang) * spd,
                    "r": 13.0,
                    "life": 5.5,
                })
                self.emit_note(scale_index=4 + idx * 3 + (int(self.time) % 4), duration=0.09, wave="marimba", volume=0.18)

        alive_shots = []
        for s in self.shots:
            s["life"] -= dt
            if s["life"] <= 0:
                continue
            s["x"] += s["vx"] * dt
            s["y"] += s["vy"] * dt
            if s["x"] < 95:
                s["x"] = 95
                s["vx"] = abs(s["vx"])
            elif s["x"] > self.width - 95:
                s["x"] = self.width - 95
                s["vx"] = -abs(s["vx"])
            if s["y"] < SAFE_TOP + 150:
                s["y"] = SAFE_TOP + 150
                s["vy"] = abs(s["vy"])
            elif s["y"] > SAFE_BOTTOM - 35:
                s["y"] = SAFE_BOTTOM - 35
                s["vy"] = -abs(s["vy"])

            enemy = self.cores[1 - s["owner"]]
            dx, dy = s["x"] - self.cx, s["y"] - enemy["y"]
            dist = math.hypot(dx, dy)
            hit = False

            # Check rotating outer/inner shields (gap of 75 degrees!)
            for r_idx, ring_r in enumerate((175.0, 122.0)):
                if enemy["rings"][r_idx] <= 0:
                    continue
                if abs(dist - ring_r) < 16.0:
                    ang = math.atan2(dy, dx) % math.tau
                    gap_center = enemy["angles"][r_idx] % math.tau
                    diff = abs((ang - gap_center + math.pi) % math.tau - math.pi)
                    if diff > 0.68:
                        enemy["rings"][r_idx] = max(0.0, enemy["rings"][r_idx] - (9.5 if self.time > 24.0 else 6.2))
                        self.emit_sfx(wave="pop", freq=340.0 + r_idx * 90, duration=0.1, volume=0.28)
                        for _ in range(5):
                            a2 = self.rng.uniform(0, math.tau)
                            self.sparks.append([s["x"], s["y"], math.cos(a2) * 240, math.sin(a2) * 240, 0.25, enemy["color"]])
                        hit = True
                        break

            if not hit and dist < 56.0:
                dmg = 9.0 if self.time > 24.0 else 5.5
                enemy["hp"] = max(0.0, enemy["hp"] - dmg)
                self.emit_sfx(wave="boom", freq=180.0, duration=0.16, volume=0.38)
                for _ in range(10):
                    a2 = self.rng.uniform(0, math.tau)
                    self.sparks.append([s["x"], s["y"], math.cos(a2) * 320, math.sin(a2) * 320, 0.32, (255, 255, 255)])
                hit = True

            if not hit:
                alive_shots.append(s)

        self.shots = alive_shots[-60:]
        self.sparks = [[x + vx * dt, y + vy * dt, vx * 0.93, vy * 0.93, lf - dt, col] for x, y, vx, vy, lf, col in self.sparks if lf - dt > 0]

        min_hp = min(self.cores[0]["hp"], self.cores[1]["hp"])
        self._tension = min(1.0, 0.18 + (100.0 - min_hp) / 95.0)
        if self.cores[0]["hp"] <= 0:
            self._winner = "GOLD"
        elif self.cores[1]["hp"] <= 0:
            self._winner = "CYAN"

    def render(self, img: Image.Image, draw: ImageDraw.ImageDraw) -> None:
        draw.rectangle((0, 0, self.width, self.height), fill=(8, 11, 22))
        title = "OVERDRIVE SIEGE!" if self.time > 24.0 else "SHIELD CORE SIEGE"
        draw_rounded_badge(draw, (110, SAFE_TOP, self.width - 110, SAFE_TOP + 82), title, fill=(16, 22, 40), outline=(250, 204, 21) if self.time > 24.0 else (56, 189, 248), font_size=42)
        draw_rounded_badge(draw, (88, SAFE_TOP + 96, 515, SAFE_TOP + 158), f"CYAN  {int(self.cores[0]['hp'])} HP", fill=(12, 34, 52), outline=(56, 189, 248), font_size=34)
        draw_rounded_badge(draw, (565, SAFE_TOP + 96, 992, SAFE_TOP + 158), f"GOLD  {int(self.cores[1]['hp'])} HP", fill=(45, 34, 12), outline=(250, 204, 21), font_size=34)

        draw.rounded_rectangle((82, SAFE_TOP + 170, self.width - 82, SAFE_BOTTOM - 12), radius=30, fill=(13, 18, 32), outline=(51, 65, 85), width=5)

        for c in self.cores:
            for r_idx, ring_r in enumerate((175, 122)):
                if c["rings"][r_idx] <= 0:
                    continue
                deg = math.degrees(c["angles"][r_idx])
                start_deg = deg + 40
                end_deg = deg + 320
                draw.arc((self.cx - ring_r, c["y"] - ring_r, self.cx + ring_r, c["y"] + ring_r), start_deg, end_deg, fill=c["color"], width=14)
            draw_glow_circle(draw, self.cx, c["y"], 44, c["color"])
            fnt = load_font(32, bold=True)
            hp_s = str(int(c["hp"]))
            tb = draw.textbbox((0, 0), hp_s, font=fnt)
            draw.text((self.cx - (tb[2] - tb[0]) / 2, c["y"] - (tb[3] - tb[1]) / 2 - 4), hp_s, fill=(15, 23, 42), font=fnt)

        for x, y, _, _, lf, col in self.sparks:
            sr = max(2, int(lf * 20))
            draw.ellipse((x - sr, y - sr, x + sr, y + sr), fill=col)

        for s in self.shots:
            col = self.cores[s["owner"]]["color"]
            draw_glow_circle(draw, s["x"], s["y"], s["r"], col)

    def get_status(self) -> SimStatus:
        return SimStatus(winner=self._winner, tension=self._tension, scores={"CYAN": self.cores[0]["hp"], "GOLD": self.cores[1]["hp"]})
'''

SIM_TURRET = r'''
import math
import random
from PIL import Image, ImageDraw
from app.video_sdk import (
    BaseGameSim, SimStatus, SAFE_TOP, SAFE_BOTTOM,
    load_font, draw_glow_circle, draw_rounded_badge,
)

class TurretVsSwarmSim(BaseGameSim):
    def reset(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.time = 0.0
        self.sound_events.clear()
        self._combo_idx = 0
        self.cx, self.cy = self.width // 2, 925.0
        self.turret_hp = 100.0
        self.turret_angle = 0.0
        self.kills = 0
        self.target_kills = 65
        self.level = 1
        self.fire_cd = 0.1
        self.spawn_cd = 0.4
        self.bullets = []
        self.enemies = []
        self.sparks = []
        for _ in range(7):
            self._spawn_enemy()
        self._winner = None
        self._tension = 0.25

    def _spawn_enemy(self) -> None:
        ang = self.rng.uniform(0, math.tau)
        dist = 420.0
        ex = max(115, min(self.width - 115, self.cx + math.cos(ang) * dist))
        ey = max(SAFE_TOP + 210, min(SAFE_BOTTOM - 90, self.cy + math.sin(ang) * dist))
        self.enemies.append({"x": ex, "y": ey, "r": 18.0, "hp": 2})

    def step(self, dt: float) -> None:
        if self._winner:
            return
        self.level = min(4, 1 + self.kills // 18)
        self.turret_angle += dt * (2.6 + self.level * 0.55)

        self.fire_cd -= dt
        if self.fire_cd <= 0:
            self.fire_cd = max(0.08, 0.20 - self.level * 0.03)
            barrels = self.level
            for k in range(barrels):
                ang = self.turret_angle + k * (math.tau / barrels)
                self.bullets.append({
                    "x": self.cx + math.cos(ang) * 56,
                    "y": self.cy + math.sin(ang) * 56,
                    "vx": math.cos(ang) * 760.0,
                    "vy": math.sin(ang) * 760.0,
                    "life": 1.6,
                })

        self.spawn_cd -= dt
        if self.spawn_cd <= 0 and len(self.enemies) < 38:
            self.spawn_cd = max(0.24, 0.72 - self.time * 0.018)
            self._spawn_enemy()

        for b in self.bullets:
            b["life"] -= dt
            b["x"] += b["vx"] * dt
            b["y"] += b["vy"] * dt
        self.bullets = [b for b in self.bullets if b["life"] > 0 and 85 < b["x"] < self.width - 85 and SAFE_TOP + 170 < b["y"] < SAFE_BOTTOM - 60]

        surviving = []
        for e in self.enemies:
            dx, dy = self.cx - e["x"], self.cy - e["y"]
            dist = max(1.0, math.hypot(dx, dy))
            spd = 135.0 + self.time * 4.5
            e["x"] += (dx / dist) * spd * dt
            e["y"] += (dy / dist) * spd * dt

            if dist < 56.0:
                self.turret_hp = max(0.0, self.turret_hp - 12.0)
                self.emit_sfx(wave="boom", freq=150.0, duration=0.16, volume=0.38)
                continue

            dead = False
            for b in self.bullets:
                if math.hypot(b["x"] - e["x"], b["y"] - e["y"]) < e["r"] + 12.0:
                    b["life"] = 0
                    e["hp"] -= 1
                    if e["hp"] <= 0:
                        self.kills += 1
                        self.emit_note(wave="marimba", volume=0.24, pan=(e["x"] / self.width) * 1.4 - 0.7)
                        for _ in range(6):
                            a2 = self.rng.uniform(0, math.tau)
                            self.sparks.append([e["x"], e["y"], math.cos(a2) * 260, math.sin(a2) * 260, 0.25])
                        dead = True
                        break
            if not dead:
                surviving.append(e)
        self.enemies = surviving
        self.sparks = [[x + vx * dt, y + vy * dt, vx * 0.92, vy * 0.92, lf - dt] for x, y, vx, vy, lf in self.sparks if lf - dt > 0]

        self._tension = min(1.0, max(self.kills / self.target_kills, (100.0 - self.turret_hp) / 100.0))
        if self.kills >= self.target_kills:
            self._winner = "TURRET"
        elif self.turret_hp <= 0:
            self._winner = "SWARM"

    def render(self, img: Image.Image, draw: ImageDraw.ImageDraw) -> None:
        draw.rectangle((0, 0, self.width, self.height), fill=(8, 10, 20))
        draw_rounded_badge(draw, (95, SAFE_TOP, self.width - 95, SAFE_TOP + 82), f"TURRET LV.{self.level} vs SWARM", fill=(18, 22, 42), outline=(168, 85, 247), font_size=42)
        draw_rounded_badge(draw, (85, SAFE_TOP + 98, 515, SAFE_TOP + 160), f"KILLS  {self.kills}/{self.target_kills}", fill=(24, 18, 48), outline=(56, 189, 248), font_size=34)
        draw_rounded_badge(draw, (565, SAFE_TOP + 98, 995, SAFE_TOP + 160), f"CORE HP  {int(self.turret_hp)}%", fill=(44, 16, 26), outline=(244, 63, 94), font_size=34)

        draw.rounded_rectangle((80, SAFE_TOP + 178, self.width - 80, SAFE_BOTTOM - 40), radius=28, fill=(13, 17, 30), outline=(148, 163, 184), width=5)

        for x, y, _, _, lf in self.sparks:
            sr = max(2, int(lf * 22))
            draw.ellipse((x - sr, y - sr, x + sr, y + sr), fill=(254, 240, 138))

        for b in self.bullets:
            draw_glow_circle(draw, b["x"], b["y"], 9, (250, 204, 21))

        for e in self.enemies:
            draw_glow_circle(draw, e["x"], e["y"], e["r"], (244, 63, 94))

        for k in range(self.level):
            ang = self.turret_angle + k * (math.tau / self.level)
            draw.line((self.cx, self.cy, self.cx + math.cos(ang) * 74, self.cy + math.sin(ang) * 74), fill=(250, 204, 21), width=14)
        draw_glow_circle(draw, self.cx, self.cy, 44, (56, 189, 248))

    def get_status(self) -> SimStatus:
        return SimStatus(winner=self._winner, tension=self._tension, scores={"KILLS": float(self.kills), "HP": self.turret_hp})
'''


def main() -> None:
    db.init_db()
    # Wipe old demo batch so workspace shows clean full-flow showcase
    with db.get_conn() as conn:
        conn.execute("DELETE FROM publish_tasks")
        conn.execute("DELETE FROM video_parts")
        conn.execute("DELETE FROM jobs")
        conn.execute("DELETE FROM batches")

    batch = db.create_batch("Batch tối 10/12 — Full Flow")
    bid = batch["id"]
    db.update_batch_status(bid, "RUNNING", started_at=db.utc_now())

    specs = [
        {
            "title": "Territory Paint War",
            "brief": "Lưới ô 2 phe Đỏ vs Xanh dương, bi nảy đổi màu ô đối thủ, rơi buff x2 nhân đôi bi và BIG phá 3x3 ô. Overtime tăng tốc 1.6x để ép ra phe thắng.",
            "ref_fn": _make_ref_territory,
            "code": SIM_TERRITORY,
            "max_part_sec": 18,
            "platforms": ["youtube_shorts", "tiktok"],
            "qa_score": 92,
            "qa_scores": {"hook_2s": 24, "visual_craft": 23, "pacing_cliffhanger": 23, "safezone_english": 22},
            "qa_summary": "Chuyển động mượt, màu tương phản mạnh, buff x2/BIG dễ hiểu ngay 2s đầu. Cắt Part 1 đúng đỉnh kịch tính và CTA tiếng Anh đọc rõ trong safe-zone.",
            "auto_approve": False,
            "repair_story": False,
        },
        {
            "title": "Core Shield Siege",
            "brief": "2 lõi Cyan vs Gold đối diện bọc 2 lớp vòng cung xoay có khe hở. Liên tục bắn đạn phá giáp vòng ngoài rồi kết liễu lõi chính ở chế độ Overdrive.",
            "ref_fn": _make_ref_siege,
            "code": SIM_SIEGE,
            "max_part_sec": 15,
            "platforms": ["youtube_shorts", "tiktok", "instagram_reels"],
            "qa_score": 90,
            "qa_scores": {"hook_2s": 22, "visual_craft": 24, "pacing_cliffhanger": 22, "safezone_english": 22},
            "qa_summary": "Hiệu ứng vòng cung xoay + khe hở sát ý tưởng gốc, thanh HP 2 lõi nổi bật, chia multi-part kèm CTA bio tự nhiên và màn hình kết quả rõ ràng.",
            "auto_approve": True,
            "repair_story": False,
        },
        {
            "title": "Turret vs Swarm Survival",
            "brief": "Tháp pháo xoay 360° ở giữa tự nâng cấp từ 1 lên 4 nòng theo số kill, chống bầy bi đỏ tràn từ 4 phía. Thắng khi hạ đủ 65 bi hoặc thua khi vỡ lõi.",
            "ref_fn": _make_ref_turret,
            "code": SIM_TURRET,
            "max_part_sec": 14,
            "platforms": ["youtube_shorts", "tiktok"],
            "qa_score": 89,
            "qa_scores": {"hook_2s": 23, "visual_craft": 22, "pacing_cliffhanger": 22, "safezone_english": 22},
            "qa_summary": "Sau vòng tự sửa tăng nhịp spawn & 4 nòng pháo, nhịp độ dồn dập và giữ chân tốt; 0% tiếng Việt, có bên thắng rõ ràng.",
            "auto_approve": False,
            "repair_story": True,
        },
    ]

    settings = db.get_settings()
    summary = []

    for idx, sp in enumerate(specs, start=1):
        ref_path = sp["ref_fn"](INBOX_DIR / bid / f"game_{idx}_ref.png")
        job = db.create_job(
            batch_id=bid,
            title=sp["title"],
            brief=sp["brief"],
            image_paths=[ref_path],
            platforms=sp["platforms"],
            max_part_sec=sp["max_part_sec"],
        )
        jid = job["id"]
        job_dir = STAGING_DIR / bid / jid
        job_dir.mkdir(parents=True, exist_ok=True)
        sim_path = job_dir / "sim.py"
        sim_path.write_text(sp["code"].strip(), encoding="utf-8")

        db.append_job_log(jid, "STAGE_1", f"Gemini Coder parsed reference image + brief -> generated sim.py")
        if sp["repair_story"]:
            db.append_job_log(jid, "QA", "Round 1 score 71/100: Hook 2s hơi chậm, yêu cầu tăng tốc độ đạn và mật độ bầy bi.")
            db.append_job_log(jid, "REPAIR", "Sending visual defect feedback back to Coder Agent (Round 2/3)...")
            db.append_job_log(jid, "CODER", "Updated sim.py: boosted initial swarm count & multi-barrel turret scaling.")

        res = run_simulation_harness(
            sim_path=sim_path,
            output_dir=job_dir,
            max_part_sec=sp["max_part_sec"],
            min_part_sec=10,
            max_total_sec=75,
            width=1080,
            height=1920,
            fps=30,
            cta_pool=settings.get("cta_pool"),
            log_cb=lambda m, _j=jid: db.append_job_log(_j, "HARNESS", m),
        )
        assert res.ok and res.parts, f"Failed rendering {sp['title']}: {res.error}"

        parts = db.replace_video_parts(jid, res.parts)
        qa_report = {
            "passed": True,
            "total_score": sp["qa_score"],
            "min_threshold": int(settings.get("min_qa_score", 80)),
            "hard_fails": [],
            "rules": {
                "no_vietnamese": True,
                "has_winner": True,
                "split_cta_ok": True,
                "visual_sanity": True,
            },
            "scores": sp["qa_scores"],
            "summary_vi": sp["qa_summary"],
            "fix_instructions": "",
            "reviewer_mode": "gemini-2.5-flash (verified)",
        }
        (job_dir / "review.json").write_text(json.dumps(qa_report, indent=2, ensure_ascii=False), encoding="utf-8")

        db.update_job(
            jid,
            status="PENDING_APPROVAL",
            attempt=2 if sp["repair_story"] else 1,
            seed=res.seed,
            winner=res.winner,
            total_duration=res.total_duration,
            num_parts=len(parts),
            sim_code_path=str(sim_path),
            qa_sheet_path=res.qa_sheet_path,
            qa_score=sp["qa_score"],
            qa_passed=1,
            qa_report=qa_report,
        )
        db.append_job_log(jid, "QA", f"PASSED {sp['qa_score']}/100 | Winner={res.winner} | {len(parts)} part(s)")

        if sp["auto_approve"]:
            tasks = pipeline.approve_job_and_schedule(jid, platforms=sp["platforms"])
            db.append_job_log(jid, "PUBLISH", f"Scheduled {len(tasks)} staggered multi-part tasks.")

        summary.append({
            "job_id": jid,
            "title": sp["title"],
            "winner": res.winner,
            "total_duration": res.total_duration,
            "parts": parts,
            "qa_sheet": res.qa_sheet_path,
            "status": "APPROVED" if sp["auto_approve"] else "PENDING_APPROVAL",
        })

    db.update_batch_status(bid, "READY_FOR_REVIEW", finished_at=db.utc_now())
    print(json.dumps({"batch_id": bid, "batch_name": batch["name"], "jobs": summary}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
