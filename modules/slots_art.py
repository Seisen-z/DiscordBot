"""
modules/slots_art.py
Renders the 777 key machine as a modern PNG (dark glass panel, glowing reels).
Everything is drawn with vector shapes, so no emoji font is needed on the host.
"""

from __future__ import annotations

import io
import math
import random

from PIL import Image, ImageDraw, ImageFilter

import os
from PIL import ImageFont

_FONT_FILES = ["segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "NotoSans-Bold.ttf"]
_FONT_DIRS = ["", os.path.join(os.getenv("WINDIR", "C:\\Windows"), "Fonts"),
              "/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype/liberation",
              "/usr/share/fonts/truetype/noto"]
_font_cache: dict = {}


def _font(size: int, bold: bool = True):
    size = max(8, int(size))
    if size in _font_cache:
        return _font_cache[size]
    f = None
    for d in _FONT_DIRS:
        for name in _FONT_FILES:
            try:
                f = ImageFont.truetype(os.path.join(d, name) if d else name, size)
                break
            except Exception:
                continue
        if f:
            break
    if f is None:
        try:
            f = ImageFont.load_default(size=size)  # Pillow >= 10.1 scalable default
        except Exception:
            f = ImageFont.load_default()
    _font_cache[size] = f
    return f


W, H, S = 860, 330, 2          # output size and supersampling factor
CARD, GAP = 210, 30            # reel card size / spacing (1x)

SYMBOLS = {"7️⃣": "seven", "🔑": "key", "🍒": "cherry", "🍋": "lemon", "🔔": "bell", "⭐": "star", "💎": "diamond"}
RANDOM_SPIN = ["seven", "key", "cherry", "lemon", "bell", "star", "diamond"]

GOLD = (255, 196, 61)
GREEN = (46, 204, 113)
INDIGO = (88, 101, 242)
LINE = (58, 62, 90)


_grad_cache: dict = {}


def _vgrad(w: int, h: int, top, bottom) -> Image.Image:
    key = (w, h, top, bottom)
    g = _grad_cache.get(key)
    if g is None:
        col = Image.new("RGBA", (1, h))
        for y in range(h):
            t = y / max(1, h - 1)
            col.putpixel((0, y), tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)) + (255,))
        g = col.resize((w, h), Image.NEAREST)
        _grad_cache[key] = g
    return g.copy()


_mask_cache: dict = {}


def _rounded_mask(size, radius) -> Image.Image:
    key = (size, radius)
    m = _mask_cache.get(key)
    if m is None:
        m = Image.new("L", size, 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
        _mask_cache[key] = m
    return m.copy()


# ── symbols (drawn on a transparent N×N layer) ──────────────────────────────

def _sym_seven(d, N):
    d.polygon([(52, 44), (192, 44), (192, 72), (116, 206), (82, 206), (148, 76), (52, 76)], fill=(255, 205, 70))
    d.polygon([(52, 44), (192, 44), (192, 58), (52, 58)], fill=(255, 232, 140))
    d.polygon([(148, 76), (116, 206), (100, 206), (132, 76)], fill=(244, 150, 40))


def _sym_cherry(d, N):
    d.line([(84, 130), (122, 48)], fill=(95, 170, 80), width=8)
    d.line([(158, 118), (122, 48)], fill=(95, 170, 80), width=8)
    d.polygon([(122, 48), (170, 34), (176, 58), (140, 62)], fill=(88, 200, 105))
    for cx, cy in ((84, 162), (158, 150)):
        d.ellipse((cx - 42, cy - 42, cx + 42, cy + 42), fill=(232, 52, 78))
        d.ellipse((cx - 28, cy - 30, cx - 8, cy - 14), fill=(255, 140, 150))


def _sym_lemon(d, N):
    lay = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    ld = ImageDraw.Draw(lay)
    ld.polygon([(22, 120), (50, 104), (50, 136)], fill=(240, 196, 30))
    ld.polygon([(218, 120), (190, 104), (190, 136)], fill=(240, 196, 30))
    ld.ellipse((38, 62, 202, 178), fill=(255, 224, 70))
    ld.ellipse((60, 76, 140, 104), fill=(255, 245, 160))
    d._image.alpha_composite(lay.rotate(28, resample=Image.BICUBIC))


def _sym_bell(d, N):
    d.ellipse((66, 44, 174, 150), fill=(255, 205, 70))
    d.polygon([(66, 98), (174, 98), (202, 170), (38, 170)], fill=(255, 205, 70))
    d.rounded_rectangle((34, 164, 206, 190), radius=12, fill=(244, 164, 40))
    d.ellipse((104, 24, 136, 56), fill=(244, 164, 40))
    d.ellipse((102, 188, 138, 224), fill=(244, 164, 40))
    d.ellipse((84, 62, 112, 110), fill=(255, 238, 150))


def _sym_star(d, N):
    cx, cy, R, r = 120, 128, 98, 42
    pts = []
    for i in range(10):
        a = -math.pi / 2 + i * math.pi / 5
        rad = R if i % 2 == 0 else r
        pts.append((cx + rad * math.cos(a), cy + rad * math.sin(a)))
    d.polygon(pts, fill=(255, 205, 70))
    inner = [(cx + (rad * 0.55) * math.cos(-math.pi / 2 + i * math.pi / 5),
              cy + (rad * 0.55) * math.sin(-math.pi / 2 + i * math.pi / 5))
             for i, rad in enumerate([R if i % 2 == 0 else r for i in range(10)])]
    d.polygon(inner, fill=(255, 232, 130))


def _sym_diamond(d, N):
    d.polygon([(70, 62), (170, 62), (208, 108), (120, 206), (32, 108)], fill=(84, 214, 244))
    d.polygon([(70, 62), (120, 62), (96, 108), (32, 108)], fill=(150, 236, 255))
    d.polygon([(170, 62), (120, 62), (144, 108), (208, 108)], fill=(60, 180, 226))
    d.polygon([(96, 108), (144, 108), (120, 206)], fill=(40, 150, 210))


def _sym_key(d, N):
    lay = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    ld = ImageDraw.Draw(lay)
    mint = (78, 232, 172)
    ld.ellipse((28, 78, 112, 162), fill=mint)
    ld.ellipse((52, 102, 88, 138), fill=(0, 0, 0, 0))
    ld.rounded_rectangle((100, 108, 224, 132), radius=8, fill=mint)
    ld.rectangle((176, 130, 194, 164), fill=mint)
    ld.rectangle((202, 130, 220, 154), fill=mint)
    ld.ellipse((38, 88, 70, 106), fill=(190, 255, 225))
    # punch the ring hole (alpha 0) since ellipse() with alpha fill blends
    hole = Image.new("L", (N, N), 255)
    ImageDraw.Draw(hole).ellipse((52, 102, 88, 138), fill=0)
    lay.putalpha(Image.composite(lay.getchannel("A"), Image.new("L", (N, N), 0), hole))
    d._image.alpha_composite(lay.rotate(35, resample=Image.BICUBIC))


_DRAW = {"seven": _sym_seven, "cherry": _sym_cherry, "lemon": _sym_lemon, "bell": _sym_bell,
         "star": _sym_star, "diamond": _sym_diamond, "key": _sym_key}


def _symbol_layer(name: str, size: int) -> Image.Image:
    N = 240
    img = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d._image = img  # used by the rotated symbols
    _DRAW[name](d, N)
    return img.resize((size, size), Image.LANCZOS)


def _glow(layer: Image.Image, radius: int, strength: float = 1.0) -> Image.Image:
    g = layer.filter(ImageFilter.GaussianBlur(radius))
    a = g.getchannel("A").point(lambda v: min(255, int(v * strength)))
    g.putalpha(a)
    return g


def _card(sym: str | None, *, spinning: bool, accent, lit: bool, scale: int) -> Image.Image:
    cs = CARD * scale
    card = Image.new("RGBA", (cs, cs), (0, 0, 0, 0))
    body = _vgrad(cs, cs, (24, 26, 40), (13, 14, 22))
    card.paste(body, (0, 0), _rounded_mask((cs, cs), 34 * scale))

    # soft inner light
    if lit:
        halo = Image.new("RGBA", (cs, cs), (0, 0, 0, 0))
        ImageDraw.Draw(halo).ellipse((cs * 0.15, cs * 0.15, cs * 0.85, cs * 0.85), fill=accent + (70,))
        card.alpha_composite(halo.filter(ImageFilter.GaussianBlur(26 * scale // 2)))

    size = int(cs * 0.66)
    off = (cs - size) // 2
    if spinning:
        base = _symbol_layer(random.choice(RANDOM_SPIN), size)
        streak = Image.new("RGBA", (cs, cs), (0, 0, 0, 0))
        for dy, al in ((-int(cs * 0.34), 0.18), (-int(cs * 0.17), 0.35), (0, 0.55), (int(cs * 0.17), 0.35), (int(cs * 0.34), 0.18)):
            l = base.copy()
            l.putalpha(l.getchannel("A").point(lambda v, a=al: int(v * a)))
            streak.alpha_composite(l, (off, off + dy))
        card.alpha_composite(streak.filter(ImageFilter.GaussianBlur(7 * scale // 2)))
    else:
        lay = _symbol_layer(sym or "seven", size)
        card.alpha_composite(_glow(lay, 14 * scale // 2, 1.1 if lit else 0.7), (off, off))
        card.alpha_composite(lay, (off, off))

    # border + top sheen
    ring = Image.new("RGBA", (cs, cs), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring)
    col = (accent + (255,)) if lit else (LINE + (255,))
    rd.rounded_rectangle((1, 1, cs - 2, cs - 2), radius=34 * scale, outline=col, width=max(2, 3 * scale // 2))
    sh = Image.new("L", (1, cs // 3))
    for y in range(cs // 3):
        sh.putpixel((0, y), int(22 * (1 - y / (cs / 3))))
    sh = sh.resize((cs, cs // 3))
    clip = _rounded_mask((cs, cs), 34 * scale).crop((0, 0, cs, cs // 3))
    sheen = Image.new("RGBA", (cs, cs // 3), (255, 255, 255, 0))
    sheen.putalpha(Image.composite(sh, Image.new("L", sh.size, 0), clip))
    card.alpha_composite(sheen)
    card.alpha_composite(ring)
    return card


def render(reels: list[str], *, locked: int = 3, mode: str = "idle", days: int = 2) -> io.BytesIO:
    """reels: three emoji symbols. locked: how many reels (left→right) are stopped.
    mode: idle | spin | win | key | pair | miss."""
    names = [SYMBOLS.get(r, "star") for r in reels]
    accent = {"win": GOLD, "key": GREEN, "pair": INDIGO}.get(mode, INDIGO)
    lit_all = mode in ("win", "key")

    w, h = W * S, H * S
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    panel = _vgrad(w, h, (22, 23, 35), (11, 12, 19))
    img.paste(panel, (0, 0), _rounded_mask((w, h), 40 * S))

    # ambient glow behind the reels
    sw, sh_ = w // 4, h // 4  # blur at low resolution, then scale up (much faster)
    amb = Image.new("RGBA", (sw, sh_), (0, 0, 0, 0))
    ImageDraw.Draw(amb).ellipse((sw * 0.18, sh_ * 0.22, sw * 0.82, sh_ * 0.92),
                                fill=accent + ((90 if lit_all else 38),))
    amb = amb.filter(ImageFilter.GaussianBlur(18)).resize((w, h), Image.BILINEAR)
    img.alpha_composite(Image.composite(amb, Image.new("RGBA", (w, h), (0, 0, 0, 0)), _rounded_mask((w, h), 40 * S)))

    d = ImageDraw.Draw(img)
    # header
    f_small = _font(17 * S)
    x = 40 * S
    for ch in "777 KEY MACHINE":
        d.text((x, 24 * S), ch, font=f_small, fill=(160, 166, 200, 255))
        x += int(d.textlength(ch, font=f_small)) + 3 * S
    label = {"win": "JACKPOT", "key": "KEY WIN", "spin": "SPINNING"}.get(mode, "1 WEEK" if days == 7 else f"+{days} DAYS")
    pill_col = {"win": GOLD, "key": GREEN, "spin": INDIGO}.get(mode, (88, 92, 125))
    f_pill = _font(15 * S)
    tw = int(d.textlength(label, font=f_pill))
    px1, py1 = w - 40 * S, 22 * S
    d.rounded_rectangle((px1 - tw - 28 * S, py1, px1, py1 + 30 * S), radius=15 * S, fill=pill_col + (255,))
    ink = (20, 20, 28, 255) if mode in ("win", "key") else (245, 246, 255, 255)
    d.text((px1 - tw - 14 * S, py1 + 5 * S), label, font=f_pill, fill=ink)

    # reels
    total = CARD * 3 + GAP * 2
    left = (W - total) // 2
    top = 76
    for i in range(3):
        spinning = i >= locked
        lit = (lit_all and not spinning) or (mode == "pair" and not spinning and False)
        card = _card(names[i], spinning=spinning, accent=accent, lit=lit, scale=S)
        img.alpha_composite(card, ((left + i * (CARD + GAP)) * S, top * S))

    # pay-line arrows
    cy = (top + CARD // 2) * S
    for side in (0, 1):
        x0 = (left - 22) * S if side == 0 else (left + total + 22) * S
        dirn = 1 if side == 0 else -1
        d.polygon([(x0, cy - 12 * S), (x0 + dirn * 14 * S, cy), (x0, cy + 12 * S)], fill=accent + (255,))

    out = img.resize((W, H), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG", compress_level=2)
    buf.seek(0)
    return buf
