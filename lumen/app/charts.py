"""Lightweight PNG sensor history chart generator using Pillow + DejaVu Cyrillic font."""
from __future__ import annotations

import io
from typing import Any

from PIL import Image, ImageDraw, ImageFont


_FONT_CANDIDATES = (
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/ttf-dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def render_line_chart(
    title: str,
    points: list[dict[str, Any]],
    unit: str = "",
    width: int = 960,
    height: int = 500,
) -> bytes:
    """Render a clean dark-themed PNG line chart from [{"t": str, "v": float|str}, ...]."""
    parsed: list[tuple[str, float]] = []
    for pt in points:
        raw_v = pt.get("v")
        try:
            val = float(raw_v)
        except (TypeError, ValueError):
            continue
        parsed.append((str(pt.get("t") or ""), val))

    if len(parsed) < 2:
        raise ValueError("Недостатньо числових точок для побудови графіка (потрібно щонайменше 2).")

    bg = (18, 22, 30)
    card = (26, 32, 44)
    grid_col = (52, 62, 82)
    line_col = (76, 175, 255)
    fill_col = (76, 175, 255)
    text_col = (232, 238, 248)
    muted_col = (154, 166, 188)

    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    pad_l, pad_r, pad_t, pad_b = 88, 36, 76, 68
    chart_x0, chart_y0 = pad_l, pad_t
    chart_x1, chart_y1 = width - pad_r, height - pad_b
    chart_w = chart_x1 - chart_x0
    chart_h = chart_y1 - chart_y0

    draw.rounded_rectangle([14, 14, width - 14, height - 14], radius=18, fill=card)

    font_title = _load_font(26)
    font_axis = _load_font(17)
    font_small = _load_font(15)

    draw.text((pad_l, 28), title[:60], fill=text_col, font=font_title)

    vals = [v for _, v in parsed]
    v_min = min(vals)
    v_max = max(vals)
    span = v_max - v_min
    if span == 0:
        span = max(abs(v_max) * 0.1, 1.0)
        v_min -= span / 2
        v_max += span / 2
    else:
        margin = span * 0.1
        v_min -= margin
        v_max += margin
        span = v_max - v_min

    # Horizontal grid + Y labels
    for i in range(5):
        frac = i / 4.0
        y = chart_y1 - frac * chart_h
        draw.line([(chart_x0, y), (chart_x1, y)], fill=grid_col, width=1)
        val = v_min + frac * span
        lbl = f"{val:.1f}" if abs(val) < 100 else f"{val:.0f}"
        if unit and i == 4:
            lbl = f"{lbl} {unit}"
        draw.text((24, y - 10), lbl, fill=muted_col, font=font_axis)

    # Map points
    n = len(parsed)
    coords: list[tuple[float, float]] = []
    for idx, (_, val) in enumerate(parsed):
        x = chart_x0 + (idx / (n - 1)) * chart_w
        y = chart_y1 - ((val - v_min) / span) * chart_h
        coords.append((x, y))

    # Draw line + points
    draw.line(coords, fill=line_col, width=4, joint="curve")
    for x, y in coords:
        draw.ellipse([x - 4, y - 4, x + 4, y + 4], fill=fill_col)

    # X axis labels (start, mid, end)
    label_indices = sorted({0, n // 2, n - 1})
    for idx in label_indices:
        x = coords[idx][0]
        t_lbl = parsed[idx][0]
        if len(t_lbl) >= 16:
            t_lbl = t_lbl[5:16]  # MM-DD HH:MM
        offset_x = 0 if idx == 0 else (-80 if idx == n - 1 else -40)
        draw.text((x + offset_x, chart_y1 + 14), t_lbl, fill=muted_col, font=font_small)

    # Summary badge (min / max / last)
    last_v = vals[-1]
    summary = f"мін: {min(vals):.1f}  |  макс: {max(vals):.1f}  |  ост: {last_v:.1f}" + (f" {unit}" if unit else "")
    draw.text((pad_l, height - 34), summary, fill=muted_col, font=font_small)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
