# Starting 11 Graphic Renderer

from __future__ import annotations

import asyncio
import logging
import math
import os
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from ballsdex.packages.match.formations import FormationSlot, get_formation_slots

if TYPE_CHECKING:
    from ballsdex.core.models import BallInstance

log = logging.getLogger("ballsdex.packages.match.renderer")
_warned: set[str] = set()


def _warn_once(msg: str) -> None:
    if msg not in _warned:
        _warned.add(msg)
        log.warning(msg)


ASSETS_PATH = Path(os.path.dirname(os.path.abspath(__file__))) / "assets"
PITCH_BACKGROUND = ASSETS_PATH / "pitch.webp"
FONT_PATH = ASSETS_PATH / "Bronta-Regular.otf"

CANVAS = (1280, 752)       # layout coordinates. All the geometry below is in these units.

# The image is rendered at RENDER_SCALE x CANVAS (2 -> 2560x1504). Layout never changes, only
# the pixel count does, so higher = sharper cards/text at the same look. The pitch background
# is stretched to fit, so use a pitch image of at least that size for a crisp background too.
RENDER_SCALE = 2
WEBP_LOSSLESS = True       # True = no compression artefacts at all (bigger file)
WEBP_QUALITY = 97          # only used for the lossy fallback
MAX_FILE_BYTES = 9_500_000 # if the lossless file is bigger than this (Discord's default upload
                           # limit is 10 MB) the renderer falls back to high-quality lossy

# --- pitch geometry (trapezoid in the stadium shot); tune after a test render ---
FAR_Y, NEAR_Y = 190, 725
FAR_LEFT, FAR_RIGHT = 410, 878
NEAR_LEFT, NEAR_RIGHT = 45, 1240
SIDE_INSET = 0.04

# vertical band the rows may use (card edges, not centres). The top row is allowed to
# poke slightly above the far touchline so the cards can be big.
PHYSICAL_PITCH_TOP = 130
PHYSICAL_PITCH_BOTTOM = 748

# push players outward from the centre line (1.0 = exactly on the pitch trapezoid)
H_SPREAD = 1.22

# --- filled slot: the regime's match card image as the frame ---
# Cards are drawn at SS x resolution and shrunk ONCE at the end, which keeps the art
# and text sharp. Sizes below are the NOMINAL size (1.5x the previous 104x136); on
# formations with many rows the whole card is scaled down to fit, see MAX_OVERLAP.
SS = max(3, math.ceil(RENDER_SCALE) + 1)
CARD_W = 156
CARD_H = 204
MIN_SCALE = 0.5
MAX_OVERLAP = 0.05         # how much a row may be covered by the row in front of it
                           # (fraction of card height). Raise it for bigger cards, but
                           # the name text starts to get hidden above ~0.20.
EMOJI_SIZE = round(CARD_W * 1.2)   # emoji width when resizing: 1.2x the card, clipped to the card's outline
EMOJI_CY = 0.47            # emoji centre, fraction of card height (top of the emoji sits ~3% from the card top)
EMOJI_FADE_START = 0.70    # fraction of the emoji's height where its bottom edge starts fading out
EMOJI_SHARPEN = 0          # unsharp-mask strength (0 = off). Only useful when the emoji gets resized.
EMOJI_NATIVE_SIZE = False  # True: draw the emoji at its true pixel size, no resizing at all.
                           # Its size on the card is then whatever size you fetch it at.
                           # False: resize it to EMOJI_SIZE (scaled with the card)

TEXT_CY = 0.80             # name + position row, fraction of card height
TEXT_PAD_X = 0.08          # fraction of card width kept clear on each side for text
TEXT_GAP_EM = 0.34         # space on each side of the separator line, as a fraction of the font size
POS_SIZE_RATIO = 0.80      # position font size relative to the name font size
NAME_FONT_SIZE = 17        # FIXED for every card (never shrinks to fit)
TEXT_OVERFLOW = 0.12       # if even the first name is too wide, it may stick out past each card
                           # edge by this fraction of the card width (then it gets truncated)
SEP_W = 1.2                # separator line width, nominal px
SEP_ALPHA = 200            # separator line opacity (0-255)
NAME_UPPER = False         # True if you want names in capitals, like the card art
GRADIENT_START = 0.62      # where the fade begins (fraction of card height)
GRADIENT_MAX_ALPHA = 150   # how dark it gets at the bottom

# --- empty slot: circular placeholder with a position pill ---
CIRCLE_D = 74
CIRCLE_BORDER = 3
PILL_H = 24
PILL_MIN_W = 60
PILL_MAX_W = 140
PILL_PAD_X = 8
GAP = 5

TEXT_COLOR = (255, 255, 255, 255)
POS_COLOR = (255, 214, 102, 255)   # position code; set to TEXT_COLOR for plain white
STROKE_COLOR = (0, 0, 0, 255)
NAME_PLATE_BG = (17, 24, 39, 235)
EMPTY_FACE_BG = (55, 55, 58, 205)


def _load_font(size: int) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(str(FONT_PATH), size)
    except OSError:
        _warn_once(f"font not found or unreadable: {str(FONT_PATH)!r}, using Pillow default")
        return ImageFont.load_default()


@lru_cache(maxsize=64)
def _font(size: int) -> ImageFont.FreeTypeFont:
    return _load_font(size)


PLACEHOLDER_HALF = CIRCLE_D // 2
PLACEHOLDER_BOTTOM_EXTENT = PLACEHOLDER_HALF + GAP + PILL_H


@lru_cache(maxsize=2)
def _pitch_image(size: tuple[int, int], mtime: float) -> Image.Image:
    return ImageOps.fit(Image.open(PITCH_BACKGROUND).convert("RGBA"), size, Image.LANCZOS)


def _pitch_edges(y: float) -> tuple[float, float]:
    t = (y - FAR_Y) / (NEAR_Y - FAR_Y)
    return (
        FAR_LEFT + t * (NEAR_LEFT - FAR_LEFT),
        FAR_RIGHT + t * (NEAR_RIGHT - FAR_RIGHT),
    )


def _slot_position(
    slot: FormationSlot, total_lines: int, y_top: int, y_bottom: int
) -> tuple[int, int]:
    if total_lines <= 1:
        y = y_bottom
    else:
        step = (y_bottom - y_top) / (total_lines - 1)
        y = int(y_bottom - slot.line * step)

    left, right = _pitch_edges(y)
    inset = (right - left) * SIDE_INSET
    span = (right - left) - 2 * inset
    x = left + inset + (slot.line_position + 0.5) * span / slot.line_size
    centre = (left + right) / 2
    x = int(centre + (x - centre) * H_SPREAD)
    return x, y


def _display_names(instance: "BallInstance") -> tuple[str, ...]:
    """Candidate names in order of preference: last name, then first name."""
    # Adjust this one line if your footballer name field is called something else.
    full = getattr(getattr(instance, "countryball", None), "country", None) or ""
    if not full:
        full = getattr(getattr(instance, "ball", None), "country", None) or ""
    parts = full.split()
    if not parts:
        return ("?",)
    last, first = parts[-1], parts[0]
    return (last,) if last == first else (last, first)


def _regime_background_path(instance: "BallInstance", media_path: str) -> Path | None:
    """Path to the regime's match card image. Uses the bot's regime cache."""
    try:
        regime = instance.countryball.cached_regime
        raw = regime.match_card
    except Exception as e:
        _warn_once(f"match_card lookup failed: {e!r}")
        return None
    if not raw:
        _warn_once(f"regime {getattr(regime, 'id', '?')} has an empty match_card in the bot cache")
        return None
    raw = str(raw)
    if raw.startswith("/static/uploads/"):
        path = Path(media_path) / raw.removeprefix("/static/uploads/")
    elif raw.startswith("/ballsdex/"):
        path = Path("." + raw)  # bundled default art
    else:
        path = Path(media_path) / raw
    if not path.exists():
        _warn_once(f"match_card file not found: raw={raw!r} resolved={str(path)!r}")
        return None
    return path


def _fit_emoji(face: Image.Image, es: int) -> Image.Image:
    """
    Resize the emoji to fit an es x es box, keeping its aspect ratio. reducing_gap makes
    Pillow shrink huge sources (e.g. 2048px) in a fast pre-pass instead of one slow
    full-size Lanczos pass; quality is practically identical.
    """
    src = face if face.mode == "RGBA" else face.convert("RGBA")
    ratio = min(es / src.width, es / src.height)
    size = (max(1, round(src.width * ratio)), max(1, round(src.height * ratio)))
    emoji = src.resize(size, Image.LANCZOS, reducing_gap=3.0)
    if emoji.size != (es, es):
        boxed = Image.new("RGBA", (es, es), (0, 0, 0, 0))
        boxed.paste(emoji, ((es - emoji.width) // 2, (es - emoji.height) // 2))
        emoji = boxed
    return emoji


def _sharpen_rgb(img: Image.Image) -> Image.Image:
    """Unsharp mask on the colour channels only, so the alpha edge isn't haloed."""
    if EMOJI_SHARPEN <= 0:
        return img
    r, g, b, a = img.split()
    rgb = Image.merge("RGB", (r, g, b)).filter(
        ImageFilter.UnsharpMask(radius=0.5 + 0.5 * RENDER_SCALE, percent=EMOJI_SHARPEN, threshold=2)
    )
    out = rgb.convert("RGBA")
    out.putalpha(a)
    return out


def _fade_bottom(img: Image.Image) -> Image.Image:
    """Fade the emoji's lower part to transparent so its straight cut-off edge disappears."""
    w, h = img.size
    start = int(h * EMOJI_FADE_START)
    ramp = Image.new("L", (1, h), 255)
    px = ramp.load()
    for yy in range(start, h):
        t = (yy - start) / max(1, h - 1 - start)
        px[0, yy] = int(255 * (1 - t) ** 1.2)
    mask = ramp.resize((w, h), Image.NEAREST)
    img.putalpha(ImageChops.multiply(img.getchannel("A"), mask))
    return img


@lru_cache(maxsize=64)
def _load_frame(path_str: str, mtime: float) -> Image.Image | None:
    try:
        img = Image.open(path_str).convert("RGBA")
    except (OSError, ValueError) as e:
        _warn_once(f"match_card could not be opened: {path_str!r}: {e!r}")
        return None
    # trim the transparent padding around the art, otherwise the visible card is much
    # smaller than the box we reserve for it
    bbox = img.getchannel("A").point(lambda a: 255 if a > 20 else 0).getbbox()
    if bbox:
        img = img.crop(bbox)
    # keep the frame's own aspect ratio, centred in the card box (SS resolution)
    box = (CARD_W * SS, CARD_H * SS)
    fitted = ImageOps.contain(img, box, Image.LANCZOS)
    out = Image.new("RGBA", box, (0, 0, 0, 0))
    out.paste(fitted, ((box[0] - fitted.width) // 2, (box[1] - fitted.height) // 2))
    return out


def _frame_for(path: Path | None) -> Image.Image | None:
    if path is None:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    frame = _load_frame(str(path), mtime)
    return frame.copy() if frame else None


@lru_cache(maxsize=1)
def _bottom_gradient() -> Image.Image:
    """Black layer fading from transparent to dark towards the bottom (SS resolution)."""
    w, h = CARD_W * SS, CARD_H * SS
    start = int(h * GRADIENT_START)
    ramp = Image.new("L", (1, h), 0)
    px = ramp.load()
    for yy in range(start, h):
        t = (yy - start) / max(1, h - 1 - start)
        px[0, yy] = int(GRADIENT_MAX_ALPHA * (t ** 1.4))  # eased so it blends softly
    grad = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    grad.putalpha(ramp.resize((w, h), Image.NEAREST))
    return grad


def _fit_text(font: ImageFont.FreeTypeFont, draw: ImageDraw.ImageDraw, text: str, max_w: int) -> str:
    # plain truncation: the font has no ellipsis glyph
    while len(text) > 1 and draw.textlength(text, font=font) > max_w:
        text = text[:-1]
    return text


def _composite_clipped(base: Image.Image, layer: Image.Image, x: int, y: int) -> None:
    """alpha_composite that tolerates a layer hanging off the edge of the canvas."""
    bw, bh = base.size
    lw, lh = layer.size
    sx0, sy0 = max(0, -x), max(0, -y)
    sx1, sy1 = min(lw, bw - x), min(lh, bh - y)
    if sx1 <= sx0 or sy1 <= sy0:
        return
    base.alpha_composite(layer.crop((sx0, sy0, sx1, sy1)), (x + sx0, y + sy0))


def _layout_row(
    draw: ImageDraw.ImageDraw, names: tuple[str, ...], position: str, max_w: int, hard_max: int
) -> tuple[str, ImageFont.FreeTypeFont, ImageFont.FreeTypeFont, int, int]:
    """
    All values are SS pixels. Font sizes are fixed. Picks the first candidate name (last
    name, then first name) whose 'NAME | POS' row fits in max_w. If none fit, uses the
    shorter one and lets it overhang the card; it is only truncated beyond hard_max.
    Returns (name, name_font, pos_font, gap, separator_width).
    """
    nf = _font(NAME_FONT_SIZE * SS)
    pf = _font(round(NAME_FONT_SIZE * POS_SIZE_RATIO) * SS)
    gap = round(NAME_FONT_SIZE * SS * TEXT_GAP_EM)
    sep_w = max(1, round(SEP_W * SS))
    extra = gap * 2 + sep_w + draw.textlength(position, font=pf)

    def total(n: str) -> float:
        return draw.textlength(n, font=nf) + extra

    for n in names:
        if total(n) <= max_w:
            return n, nf, pf, gap, sep_w

    chosen = min(names, key=total)
    while len(chosen) > 1 and total(chosen) > hard_max:
        chosen = chosen[:-1]
    return chosen, nf, pf, gap, sep_w


def _draw_player_card(
    base: Image.Image,
    x: int,
    y: int,
    face: Image.Image,
    names: tuple[str, ...],
    position: str,
    frame: Image.Image | None,
    scale: float,
) -> None:
    """
    Regime art as the card; emoji, gradient fade, then 'NAME | POS' in a fixed-size font.

    The art and the text are drawn at SS x and shrunk once. The emoji is NOT supersampled:
    it is resized straight from its source to its final size. The text sits on its own
    layer that is wider than the card, so a long name can overhang the card edges.
    """
    W, H = CARD_W * SS, CARD_H * SS

    if frame is None:
        # fallback when the regime has no readable match card: dark plate
        art = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(art).rounded_rectangle(
            (0, 0, W - 1, H - 1),
            radius=14 * SS,
            fill=NAME_PLATE_BG,
            outline=(255, 255, 255, 90),
            width=SS,
        )
    else:
        art = frame

    # gradient fade, clipped to the card's silhouette
    gradient = _bottom_gradient().copy()
    gradient.putalpha(ImageChops.multiply(gradient.getchannel("A"), art.getchannel("A")))

    # ---- text layer (wider than the card so overhang isn't clipped) ----
    if NAME_UPPER:
        names = tuple(n.upper() for n in names)
    stroke = SS  # 1px at nominal size
    pad = int(CARD_W * TEXT_OVERFLOW * SS) + 4 * SS
    TW = W + 2 * pad
    text_layer = Image.new("RGBA", (TW, H), (0, 0, 0, 0))

    probe = ImageDraw.Draw(text_layer)
    max_w = int(W * (1 - 2 * TEXT_PAD_X)) - 2 * stroke
    hard_max = int(W * (1 + 2 * TEXT_OVERFLOW)) - 2 * stroke
    name, name_font, pos_font, gap, sep_w = _layout_row(probe, names, position, max_w, hard_max)
    name_w = probe.textlength(name, font=name_font)
    pos_w = probe.textlength(position, font=pos_font)
    row_w = name_w + gap + sep_w + gap + pos_w
    start_x = pad + (W - row_w) / 2
    sep_x = start_x + name_w + gap
    pos_x = sep_x + sep_w + gap

    # all text on ONE shared baseline, the row centred on TEXT_CY by cap height
    cap_h = -name_font.getbbox("H", anchor="ls")[1]
    base_y = H * TEXT_CY + cap_h / 2
    sep_top, sep_bot = base_y - cap_h * 1.05, base_y

    # soft drop shadow
    shadow = Image.new("RGBA", (TW, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    shadow_fill = (0, 0, 0, 200)
    sd.text((start_x, base_y + stroke), name, font=name_font, fill=shadow_fill, anchor="ls", stroke_width=stroke)
    sd.text((pos_x, base_y + stroke), position, font=pos_font, fill=shadow_fill, anchor="ls", stroke_width=stroke)
    sd.rectangle((sep_x, sep_top + stroke, sep_x + sep_w, sep_bot + stroke), fill=shadow_fill)
    text_layer.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(stroke)))

    # crisp text, thin outline, separator line
    draw = ImageDraw.Draw(text_layer)
    draw.text((start_x, base_y), name, font=name_font, fill=TEXT_COLOR,
              anchor="ls", stroke_width=stroke, stroke_fill=(0, 0, 0, 230))
    draw.text((pos_x, base_y), position, font=pos_font, fill=POS_COLOR,
              anchor="ls", stroke_width=stroke, stroke_fill=(0, 0, 0, 230))
    draw.rectangle((sep_x - 1, sep_top - 1, sep_x + sep_w + 1, sep_bot + 1), fill=(0, 0, 0, 230))
    draw.rectangle((sep_x, sep_top, sep_x + sep_w, sep_bot), fill=(255, 255, 255, SEP_ALPHA))

    # ---- shrink everything once, straight to the final output size ----
    r = RENDER_SCALE
    tw, th = round(CARD_W * scale * r), round(CARD_H * scale * r)
    card = art.resize((tw, th), Image.LANCZOS)
    gradient = gradient.resize((tw, th), Image.LANCZOS)

    # emoji: source -> final size in one step, clipped to the card's own outline so it can
    # overlap the frame but never spill outside it
    if EMOJI_NATIVE_SIZE:
        emoji = face.convert("RGBA")  # copy with the original pixels, no resampling
    else:
        emoji = _fit_emoji(face, max(1, round(EMOJI_SIZE * scale * r)))
    emoji = _fade_bottom(_sharpen_rgb(emoji))
    layer = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    ew, eh = emoji.size
    layer.paste(emoji, (tw // 2 - ew // 2, int(th * EMOJI_CY) - eh // 2))
    layer.putalpha(ImageChops.multiply(layer.getchannel("A"), card.getchannel("A")))
    card.alpha_composite(layer)
    card.alpha_composite(gradient)

    cx, cy = round(x * r), round(y * r)
    _composite_clipped(base, card, cx - tw // 2, cy - th // 2)

    lw = round(TW * tw / W)
    text_layer = text_layer.resize((lw, th), Image.LANCZOS)
    _composite_clipped(base, text_layer, cx - lw // 2, cy - th // 2)


def _draw_pill(base: Image.Image, x: int, top_y: int, text: str) -> None:
    """x / top_y are in output pixels."""
    r = RENDER_SCALE
    font = _font(round(12 * r))
    pill_h = round(PILL_H * r)
    pad = round(PILL_PAD_X * r)
    min_w, max_w = round(PILL_MIN_W * r), round(PILL_MAX_W * r)

    draw = ImageDraw.Draw(base)
    fitted = _fit_text(font, draw, text, max_w - pad * 2)
    bbox = draw.textbbox((0, 0), fitted, font=font)
    pill_w = int(max(min_w, min(max_w, (bbox[2] - bbox[0]) + pad * 2)))

    pill = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(pill)
    pdraw.rounded_rectangle(
        (0, 0, pill_w - 1, pill_h - 1), radius=round(6 * r), fill=NAME_PLATE_BG, outline=(255, 255, 255, 90), width=max(1, round(r))
    )
    pdraw.text((pill_w / 2, pill_h / 2), fitted, font=font, fill=TEXT_COLOR, anchor="mm")
    base.alpha_composite(pill, (x - pill_w // 2, top_y))


def _empty_slot(base: Image.Image, x: int, y: int, code: str) -> None:
    """x / y are in layout coordinates (CANVAS units)."""
    r = RENDER_SCALE
    d = round(CIRCLE_D * r)
    half = d // 2
    cx, cy = round(x * r), round(y * r)
    circle = Image.new("RGBA", (d, d), (0, 0, 0, 0))
    ImageDraw.Draw(circle).ellipse(
        (0, 0, d - 1, d - 1),
        fill=EMPTY_FACE_BG,
        outline=(255, 255, 255, 200),
        width=max(1, round(CIRCLE_BORDER * r)),
    )
    base.alpha_composite(circle, (cx - half, cy - half))
    _draw_pill(base, cx, cy + half + round(GAP * r), code)


def draw_starting_xi(
    formation: str,
    slot_artwork: dict[int, tuple["BallInstance", Image.Image | None]],
    media_path: str = "./admin_panel/media/",
) -> Image.Image:
    """
    Draw the Starting XI pitch graphic.

    Filled slots use each player's regime match_card image as the card, with the emoji
    on top, a gradient fade at the bottom, and first name + position side by side.
    A regime with no match_card (or one missing from the cache) falls back to a plain
    dark plate. Empty slots: circle + position pill.

    Rows are allowed to overlap a little (MAX_OVERLAP). The cards are scaled down only
    as far as needed to stay within that, and rows are drawn back to front so the
    nearer row always sits on top.
    """
    out_size = (round(CANVAS[0] * RENDER_SCALE), round(CANVAS[1] * RENDER_SCALE))
    base = _pitch_image(out_size, PITCH_BACKGROUND.stat().st_mtime).copy()

    slots = get_formation_slots(formation)
    total_lines = 1 + len(set(s.line for s in slots if s.line > 0))

    available = PHYSICAL_PITCH_BOTTOM - PHYSICAL_PITCH_TOP
    if total_lines > 1:
        fit_h = available / ((total_lines - 1) * (1 - MAX_OVERLAP) + 1)
        scale = max(MIN_SCALE, min(1.0, fit_h / CARD_H))
    else:
        scale = 1.0

    card_h = CARD_H * scale
    top_extent = max(card_h / 2, PLACEHOLDER_HALF)
    bottom_extent = max(card_h / 2, PLACEHOLDER_BOTTOM_EXTENT)
    y_top = int(PHYSICAL_PITCH_TOP + top_extent)
    y_bottom = int(PHYSICAL_PITCH_BOTTOM - bottom_extent)

    # far rows first, so the rows in front are drawn over them
    for slot in sorted(slots, key=lambda s: -s.line):
        x, y = _slot_position(slot, total_lines, y_top, y_bottom)
        half_w = int(CARD_W * scale / 2) + 8
        x = max(half_w, min(CANVAS[0] - half_w, x))
        entry = slot_artwork.get(slot.index)

        if entry is None or entry[1] is None:
            _empty_slot(base, x, y, slot.code)
            continue

        instance, face = entry
        frame = _frame_for(_regime_background_path(instance, media_path))
        _draw_player_card(base, x, y, face, _display_names(instance), slot.code, frame, scale)

    return base


def render_to_buffer(image: Image.Image) -> BytesIO:
    rgb = image.convert("RGB")
    attempts: list[dict] = []
    if WEBP_LOSSLESS:
        # method 0 is ~10x faster than the default and the file is only ~5% bigger
        attempts.append({"lossless": True, "quality": 0, "method": 0})
    attempts.append({"quality": WEBP_QUALITY, "method": 3})

    buffer = BytesIO()
    for i, opts in enumerate(attempts):
        buffer = BytesIO()
        rgb.save(buffer, format="WEBP", **opts)
        if buffer.tell() <= MAX_FILE_BYTES:
            break
        if i < len(attempts) - 1:
            _warn_once(
                f"lossless render is {buffer.tell() / 1e6:.1f} MB (> {MAX_FILE_BYTES / 1e6:.1f} MB), "
                "falling back to lossy"
            )
    buffer.seek(0)
    return buffer


async def render_starting_xi_buffer(
    formation: str,
    slot_artwork: dict[int, tuple["BallInstance", Image.Image | None]],
    media_path: str = "./admin_panel/media/",
) -> BytesIO:
    """
    Draw + encode in a worker thread. Rendering is CPU-heavy, and running it directly in a
    command blocks the bot's event loop (everything feels slow). Use this from async code:

        buffer = await render_starting_xi_buffer(formation, slot_artwork)
    """
    return await asyncio.to_thread(
        lambda: render_to_buffer(draw_starting_xi(formation, slot_artwork, media_path))
    )