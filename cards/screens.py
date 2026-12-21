"""The pictures the jukebox's screen shows while cards are being written.

Drawn here with Pillow, as 720x720 JPEGs, and sent to the display's /picture route, so the
display needn't know anything about cards.
"""

import io
import os

from PIL import Image, ImageDraw, ImageFont

import print_sheet

SIZE = 720
BACKGROUND = (28, 35, 64)  # deep blue, kind to a dark room
TEXT = (255, 255, 255)
MUTED = (178, 186, 214)
GOOD = (46, 160, 90)
PROBLEM = (226, 120, 40)
PAPER = (255, 255, 255)
INK = (30, 30, 30)


def _font_files():
    for regular, bold in print_sheet.FONTS:
        if os.path.exists(regular) and os.path.exists(bold):
            return regular, bold
    return None, None


_FONT_CACHE = {}


def font(size, bold=False):
    key = (size, bold)
    if key not in _FONT_CACHE:
        regular, heavy = _font_files()
        path = heavy if bold else regular
        _FONT_CACHE[key] = ImageFont.truetype(path, size) if path else \
            ImageFont.load_default(size)
    return _FONT_CACHE[key]


def wrap(draw, text, face, width, max_lines):
    words, lines, line = (text or "").split(), [], ""
    for word in words:
        trial = (line + " " + word).strip()
        if draw.textlength(trial, font=face) <= width or not line:
            line = trial
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and draw.textlength(lines[-1] + "…", font=face) > width:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip() + "…"
    for i, current in enumerate(lines):  # one long word
        while draw.textlength(current, font=face) > width and len(current) > 1:
            current = current[:-2] + "…"
        lines[i] = current
    return lines


def centred(draw, y, lines, face, fill, gap=8):
    for line in lines:
        width = draw.textlength(line, font=face)
        draw.text(((SIZE - width) / 2, y), line, font=face, fill=fill)
        y += face.size + gap
    return y


def card_preview(card, art_path, size=300):
    """A little picture of the printed card: the art, then the text side."""
    preview = Image.new("RGB", (size * 2 + 6, size), BACKGROUND)
    try:
        with Image.open(art_path) as art:
            preview.paste(art.convert("RGB").resize((size, size), Image.LANCZOS), (0, 0))
    except (OSError, TypeError, ValueError, AttributeError):  # no art: a plain square
        ImageDraw.Draw(preview).rectangle((0, 0, size - 1, size - 1), fill=(70, 80, 110))
    left = size + 6
    draw = ImageDraw.Draw(preview)
    draw.rectangle((left, 0, left + size - 1, size - 1), fill=PAPER)
    pad = 18
    width = size - 2 * pad
    y = pad
    for text, face, lines in ((card.get("title"), font(30, True), 2),
                              (card.get("subtitle"), font(22), 2)):
        for line in wrap(draw, text, face, width, lines):
            draw.text((left + pad, y), line, font=face, fill=INK)
            y += face.size + 4
        y += 6
    small = font(18)
    tracks = card.get("tracks") or []
    room = max(0, (size - pad - 30 - y) // (small.size + 3))
    shown = tracks[:room] if len(tracks) <= room else tracks[:max(room - 1, 0)]
    for track in shown:
        draw.text((left + pad, y), wrap(draw, track, small, width, 1)[0] if track else "",
                  font=small, fill=(90, 90, 90))
        y += small.size + 3
    if len(shown) < len(tracks) and room:
        draw.text((left + pad, y), "…and %d more" % (len(tracks) - len(shown)), font=small,
                  fill=(90, 90, 90))
    if card.get("number"):
        label = "#%d" % card["number"]
        face = font(24, True)
        draw.text((left + size - pad - draw.textlength(label, font=face), size - pad - 24),
                  label, font=face, fill=(120, 120, 120))
    return preview


def _canvas(colour=BACKGROUND):
    image = Image.new("RGB", (SIZE, SIZE), colour)
    return image, ImageDraw.Draw(image)


def _tick(draw, cx, cy, r, colour):
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=TEXT)
    w = max(6, r // 5)
    draw.line([(cx - r * 0.5, cy + r * 0.02), (cx - r * 0.12, cy + r * 0.4),
               (cx + r * 0.52, cy - r * 0.38)], fill=colour, width=w, joint="curve")


def _jpeg(image):
    out = io.BytesIO()
    image.save(out, "JPEG", quality=88)
    return out.getvalue()


def title_screen(heading, lines=(), colour=BACKGROUND, tick=False):
    """Big words in the middle, e.g. "Let's make some cards!"."""
    image, draw = _canvas(colour)
    big, small = font(64, True), font(34)
    heading_lines = wrap(draw, heading, big, SIZE - 100, 3)
    sub = [wrapped for line in lines for wrapped in wrap(draw, line, small, SIZE - 100, 2)]
    height = len(heading_lines) * (big.size + 8) + (len(sub) * (small.size + 8) + 30
                                                     if sub else 0)
    y = (SIZE - height) / 2
    if tick:
        _tick(draw, SIZE / 2, y - 40, 90, colour)
        y += 90
    y = centred(draw, y, heading_lines, big, TEXT)
    if sub:
        centred(draw, y + 30, sub, small, TEXT if colour != BACKGROUND else MUTED)
    return _jpeg(image)


def card_screen(card, art_path, heading, lines=(), accent=None, footer=""):
    """The card's little picture, then what to do with it."""
    image, draw = _canvas()
    preview = card_preview(card, art_path)
    image.paste(preview, ((SIZE - preview.width) // 2, 50))
    top = 50 + preview.height + 30
    if accent is not None:
        draw.rectangle((0, top, SIZE, SIZE), fill=accent)
    big, small = font(54, True), font(32)
    heading_lines = wrap(draw, heading, big, SIZE - 80, 2)
    sub = [w for line in lines for w in wrap(draw, line, small, SIZE - 80, 2)]
    height = len(heading_lines) * (big.size + 8) + (14 + len(sub) * (small.size + 8)
                                                     if sub else 0)
    y = top + (SIZE - top - 40 - height) / 2 - 6
    y = centred(draw, y, heading_lines, big, TEXT)
    centred(draw, y + 14, sub, small, TEXT if accent else MUTED)
    if footer:
        centred(draw, SIZE - 46, [footer], font(24), TEXT if accent else MUTED)
    return _jpeg(image)
