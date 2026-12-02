"""Render the 8 carousel slides as JPEGs (Pillow only; no paid image API needed for the demo).

Instagram's Content Publishing API accepts JPEG only (max 8 MB per image), so slides are written as
1080x1350 (4:5) JPEGs. In the Make.com build the same job is done by a template service such as
Placid; see docs/MAKE_COM_MAPPING.md.
"""

from __future__ import annotations

import os
import random
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .copywriter import SLIDE_COUNT, CarouselCopy
from .facts import DayFacts, Facts, fmt_in

W, H = 1080, 1350
PAD = 64
BG_TOP, BG_BOT = (9, 24, 51), (36, 74, 118)
ACCENT, WARM = (125, 211, 252), (251, 191, 36)
TEXT, MUTED = (240, 247, 255), (168, 188, 214)
TILE = (255, 255, 255, 30)

SLIDE_KINDS = ["cover", "today", "snow", "wind", "next3", "chart7", "pick", "cta"]
MAX_JPEG_BYTES = 8 * 1024 * 1024  # Instagram limit per image

_BOLD_CANDIDATES = [
    os.environ.get("FONT_BOLD", ""),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]
_REGULAR_CANDIDATES = [
    os.environ.get("FONT_REGULAR", ""),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]


@lru_cache(maxsize=None)
def _font(size: int, bold: bool) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _BOLD_CANDIDATES if bold else _REGULAR_CANDIDATES:
        if path and Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)  # last resort; set FONT_BOLD/FONT_REGULAR for brand fonts


def _gradient() -> Image.Image:
    img = Image.new("RGBA", (W, H))
    px = ImageDraw.Draw(img)
    for y in range(H):
        t = y / (H - 1)
        px.line([(0, y), (W, y)], fill=tuple(round(a + (b - a) * t) for a, b in zip(BG_TOP, BG_BOT)) + (255,))
    return img


class Canvas:
    """Collects tiles on an overlay and text ops, then composites once (text always on top)."""

    def __init__(self, index: int) -> None:
        self.base = _gradient()
        self.overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        self.od = ImageDraw.Draw(self.overlay)
        self._measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
        self._ops: list[tuple] = []
        rng = random.Random(1000 + index)  # deterministic "snow" so reruns are byte-stable
        for _ in range(70):
            x, y, r = rng.randint(0, W), rng.randint(0, H), rng.choice([2, 2, 3, 4])
            self.od.ellipse((x - r, y - r, x + r, y + r), fill=(255, 255, 255, rng.randint(40, 120)))

    # -- shapes ------------------------------------------------------------
    def tile(self, box: tuple[int, int, int, int], fill=TILE, radius: int = 28) -> None:
        self.od.rounded_rectangle(box, radius=radius, fill=fill, outline=(255, 255, 255, 45), width=2)

    def bar(self, box: tuple[int, int, int, int], color) -> None:
        self.od.rounded_rectangle(box, radius=10, fill=color + (255,))

    # -- text --------------------------------------------------------------
    def text(self, xy: tuple[int, int], text: str, size: int, *, bold=False, fill=TEXT, anchor="la") -> None:
        self._ops.append((xy, text, size, bold, fill, anchor))

    def _wrap(self, text: str, font, max_w: int) -> list[str]:
        lines: list[str] = []
        for para in text.split("\n"):
            line = ""
            for word in para.split():
                trial = f"{line} {word}".strip()
                if self._measure.textlength(trial, font=font) <= max_w or not line:
                    line = trial
                else:
                    lines.append(line)
                    line = word
            lines.append(line)
        return lines

    def block(self, text: str, x: int, y: int, max_w: int, max_h: int, start: int, minimum: int, *,
              bold=False, fill=TEXT, max_lines: int | None = None, gap: float = 1.2, center=False) -> int:
        """Largest font that fits the box; returns the bottom y. Shrinks, wraps, then ellipsizes."""
        if not text:
            return y
        chosen = None
        for size in range(start, minimum - 1, -2):
            font = _font(size, bold)
            lines = self._wrap(text, font, max_w)
            fits_w = all(self._measure.textlength(l, font=font) <= max_w for l in lines)
            if fits_w and (max_lines is None or len(lines) <= max_lines) and len(lines) * size * gap <= max_h:
                chosen = (size, lines)
                break
        if chosen is None:
            size = minimum
            font = _font(size, bold)
            lines = self._wrap(text, font, max_w)[: max(1, min(max_lines or 99, int(max_h // (size * gap))))]
            while lines and self._measure.textlength(lines[-1] + "…", font=font) > max_w and len(lines[-1]) > 1:
                lines[-1] = lines[-1][:-1]
            lines[-1] = lines[-1].rstrip() + "…"
            chosen = (size, lines)
        size, lines = chosen
        for i, line in enumerate(lines):
            if center:
                self.text((x + max_w // 2, int(y + i * size * gap)), line, size, bold=bold, fill=fill, anchor="ma")
            else:
                self.text((x, int(y + i * size * gap)), line, size, bold=bold, fill=fill)
        return int(y + len(lines) * size * gap)

    def finish(self) -> Image.Image:
        img = Image.alpha_composite(self.base, self.overlay)
        draw = ImageDraw.Draw(img)
        for xy, text, size, bold, fill, anchor in self._ops:
            draw.text(xy, text, font=_font(size, bold), fill=fill, anchor=anchor)
        return img.convert("RGB")


# ----------------------------------------------------------------------------- slide parts
def _frame(c: Canvas, facts: Facts, idx: int) -> None:
    c.text((PAD, 58), f"{facts.location.upper()} SKI FORECAST", 28, bold=True, fill=ACCENT)
    c.text((W - PAD, 58), f"{idx + 1}/{SLIDE_COUNT}", 28, bold=True, fill=MUTED, anchor="ra")
    c.text((PAD, H - 74), facts.date_label, 28, bold=True, fill=TEXT)
    c.text((W - PAD, H - 74), "Data: NOAA / NWS", 28, fill=MUTED, anchor="ra")


def _tiles(c: Canvas, y: int, items: list[tuple[str, str, str]], h: int = 300) -> None:
    gap = 24
    w = (W - 2 * PAD - 2 * gap) // 3
    for i, (label, value, sub) in enumerate(items):
        x = PAD + i * (w + gap)
        c.tile((x, y, x + w, y + h))
        c.text((x + w // 2, y + 28), label, 30, bold=True, fill=MUTED, anchor="ma")
        c.block(value, x + 12, y + 90, w - 24, 100, 88, 36, bold=True, fill=ACCENT, max_lines=1, center=True)
        c.block(sub, x + 18, y + 205, w - 36, 80, 30, 22, fill=TEXT, max_lines=2, center=True)


def _extras(c: Canvas, kind: str, facts: Facts) -> None:
    t = facts.today_facts
    y = 560
    if kind == "today":
        elev = f"base ~{facts.elevation_ft:,} ft" if facts.elevation_ft else "base area"
        _tiles(c, y, [
            ("HIGH", f"{t.high_f}°F", elev),
            ("DAWN LOW", f"{t.low_f}°F", "before first chair"),
            ("CLOUDS", f"{t.sky_pct}%", t.sky),
        ])
    elif kind == "snow":
        _tiles(c, y, [
            ("24 HOURS", f"{fmt_in(facts.snow_24h_in)}\"", "from now"),
            ("72 HOURS", f"{fmt_in(facts.snow_72h_in)}\"", f"through {facts.horizon_72h_short}"),
            ("7 DAYS", f"{fmt_in(facts.snow_7d_in)}\"", "forecast total"),
        ])
    elif kind == "wind":
        tomorrow = facts.next_days(1)
        nxt = tomorrow[0] if tomorrow else t
        _tiles(c, y, [
            ("AVG WIND", f"{t.wind_mph} mph", "today, 8am - 4pm"),
            ("MAX GUST", f"{t.gust_mph} mph", "today, 8am - 4pm"),
            ("TOMORROW", f"{nxt.gust_mph} mph", f"max gust {nxt.short}"),
        ])
    elif kind == "next3":
        for i, d in enumerate(facts.next_days(3)):
            top = 330 + i * 206
            c.tile((PAD, top, W - PAD, top + 186))
            c.text((PAD + 32, top + 34), d.label, 48, bold=True)
            c.text((PAD + 32, top + 112), d.sky, 32, fill=MUTED)
            c.text((W // 2 + 90, top + 58), f"{d.high_f}° / {d.low_f}°", 48, bold=True, anchor="ma")
            snow_color = WARM if d.snow_in >= 1.0 else ACCENT
            c.text((W - PAD - 32, top + 54), f"{fmt_in(d.snow_in)} in", 54, bold=True, fill=snow_color, anchor="ra")
    elif kind == "chart7":
        _chart(c, facts.days, y)
    elif kind == "cta":
        c.tile((PAD, y, W - PAD, y + 400))
        ty = y + 70
        for text, color, size in [("DAILY PARK CITY FORECAST", MUTED, 32), ("New snow. Wind. Best day.", ACCENT, 58),
                                  ("Every morning, before first chair", WARM, 38)]:
            ty = c.block(text, PAD + 20, ty, W - 2 * PAD - 40, 120, size, 26, bold=True, fill=color,
                         max_lines=1, center=True) + 26
    elif kind == "pick":
        c.tile((PAD, y, W - PAD, y + 400))
        if facts.powder_day:
            lines = [("BEST POWDER MORNING", MUTED, 32), (facts.powder_day.label, ACCENT, 84),
                     (f"{fmt_in(facts.powder_in)} in overnight", WARM, 52)]
        elif facts.bluebird_day:
            lines = [("BEST BLUEBIRD DAY", MUTED, 32), (facts.bluebird_day.label, ACCENT, 84),
                     (f"{facts.bluebird_day.sky}, gusts {facts.bluebird_day.gust_mph} mph", WARM, 44)]
        else:
            lines = [("NO STANDOUT DAY", MUTED, 32), ("Check back tomorrow", ACCENT, 60)]
        ty = y + 70
        for text, color, size in lines:
            ty = c.block(text, PAD + 20, ty, W - 2 * PAD - 40, 120, size, 30, bold=True, fill=color,
                         max_lines=1, center=True) + 18


def _chart(c: Canvas, days: list[DayFacts], top: int) -> None:
    left, right, height = PAD, W - PAD, 340
    c.tile((left, top, right, top + height + 90))
    peak = max([d.snow_in for d in days] + [1.0])
    n = len(days)
    slot = (right - left - 40) / n
    base_y = top + height
    for i, d in enumerate(days):
        x0 = int(left + 20 + i * slot + slot * 0.18)
        x1 = int(left + 20 + (i + 1) * slot - slot * 0.18)
        h = max(6, int((d.snow_in / peak) * (height - 90))) if d.snow_in >= 0.05 else 6
        if d.snow_in < 0.05:
            color = (110, 140, 180)  # dry day: short muted stub so the axis still reads
        elif d.snow_in == max(x.snow_in for x in days):
            color = WARM  # biggest day
        else:
            color = ACCENT
        c.bar((x0, base_y - h, x1, base_y), color)
        label = fmt_in(d.snow_in) if d.snow_in >= 0.05 else ""
        if label:
            c.text(((x0 + x1) // 2, base_y - h - 40), label, 30, bold=True, anchor="ma")
        c.text(((x0 + x1) // 2, base_y + 22), d.short, 28, fill=MUTED, anchor="ma")


# ----------------------------------------------------------------------------- public API
def render_slide(index: int, facts: Facts, copy: CarouselCopy) -> Image.Image:
    kind = SLIDE_KINDS[index]
    s = copy.slides[index]
    c = Canvas(index)
    _frame(c, facts, index)
    inner_w = W - 2 * PAD
    if kind == "cover":
        c.block(s.title, PAD, 190, inner_w, 300, 112, 56, bold=True, max_lines=3, gap=1.1)
        c.block(s.big, PAD, 560, inner_w, 200, 150, 56, bold=True, fill=ACCENT, max_lines=1)
        c.tile((PAD, 800, W - PAD, 1130))
        c.block(s.body, PAD + 36, 838, inner_w - 72, 260, 50, 30, fill=TEXT)
        return c.finish()

    ny = c.block(s.title, PAD, 150, inner_w, 150, 70, 40, bold=True, max_lines=2, gap=1.1)
    if s.big:
        c.block(s.big, PAD, max(ny + 10, 300), inner_w, 200, 170, 60, bold=True, fill=ACCENT, max_lines=1)
    _extras(c, kind, facts)
    c.block(s.body, PAD, 1020, inner_w, 230, 44, 28, fill=TEXT)
    return c.finish()


def render_carousel(facts: Facts, copy: CarouselCopy, out_dir: Path) -> list[Path]:
    """Write slide_1.jpg ... slide_8.jpg (+ contact_sheet.jpg) and return the slide paths in order."""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for i in range(SLIDE_COUNT):
        path = out_dir / f"slide_{i + 1}.jpg"
        render_slide(i, facts, copy).save(path, "JPEG", quality=92, optimize=True, progressive=False)
        if path.stat().st_size > MAX_JPEG_BYTES:
            raise RuntimeError(f"{path.name} is {path.stat().st_size} bytes; Instagram's limit is 8 MB")
        paths.append(path)
    contact_sheet(paths, out_dir / "contact_sheet.jpg")
    return paths


def contact_sheet(paths: list[Path], out_path: Path, cols: int = 4, thumb_w: int = 300) -> Path:
    thumbs = [Image.open(p).convert("RGB") for p in paths]
    thumb_h = int(thumb_w * H / W)
    gap = 14
    rows = (len(thumbs) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * thumb_w + (cols + 1) * gap, rows * thumb_h + (rows + 1) * gap), (15, 23, 42))
    for i, im in enumerate(thumbs):
        r, col = divmod(i, cols)
        sheet.paste(im.resize((thumb_w, thumb_h), Image.LANCZOS), (gap + col * (thumb_w + gap), gap + r * (thumb_h + gap)))
    sheet.save(out_path, "JPEG", quality=88)
    return out_path
