"""The pictures the jukebox's screen shows while cards are being written.

Drawn here with Pillow, as 720x720 JPEGs, and sent to the display's /picture route, so the
display needn't know anything about cards.
"""

import io
import math
import os

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

import print_sheet

SIZE = 720
BACKGROUND = (28, 35, 64)  # what the writer passes for "nothing special": the calm look
GOOD = (46, 160, 90)  # ...for "it worked"
PROBLEM = (226, 120, 40)  # ...for "something's wrong"
PAPER = (255, 255, 255)
INK = (30, 30, 30)

# The look of the jukebox's own splash and error pictures: a dark stage lit by two spotlights
# from the top corners, a glowing sound wave, and glowing words. Each mood sets the colours.
SKY_TOP, SKY_BOTTOM = (6, 10, 30), (20, 26, 60)
WAVE = (70, 215, 255)
TEXT = (236, 240, 250)
MUTED = (160, 170, 205)
MOODS = {
    #          spotlights        heading          small words
    "calm": ((110, 160, 255), (255, 210, 105), TEXT),
    "good": ((70, 225, 140), (150, 245, 175), TEXT),
    "problem": ((235, 55, 60), (255, 120, 100), TEXT),
}


def mood_for(colour):
    return {GOOD: "good", PROBLEM: "problem"}.get(colour, "calm")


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


def _rounded_mask(size, radius):
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius, fill=255)
    return mask


def card_preview(card, art_path, size=300):
    """A little picture of the printed card: the art, then the text side."""
    gap = 8
    preview = Image.new("RGBA", (size * 2 + gap, size), (0, 0, 0, 0))
    art_side = Image.new("RGB", (size, size), (60, 70, 110))
    try:
        with Image.open(art_path) as art:
            art_side = art.convert("RGB").resize((size, size), Image.LANCZOS)
    except (OSError, TypeError, ValueError, AttributeError):  # no art: a plain square
        _note(ImageDraw.Draw(art_side), size / 2, size / 2, size / 5, (150, 160, 200))
    text_side = Image.new("RGB", (size, size), PAPER)
    draw = ImageDraw.Draw(text_side)
    pad = 18
    width = size - 2 * pad
    y = pad
    for text, face, lines in ((card.get("title"), font(30, True), 2),
                              (card.get("subtitle"), font(22), 2)):
        for line in wrap(draw, text, face, width, lines):
            draw.text((pad, y), line, font=face, fill=INK)
            y += face.size + 4
        y += 6
    small = font(18)
    tracks = card.get("tracks") or []
    room = max(0, (size - pad - 30 - y) // (small.size + 3))
    shown = tracks[:room] if len(tracks) <= room else tracks[:max(room - 1, 0)]
    for track in shown:
        draw.text((pad, y), wrap(draw, track, small, width, 1)[0] if track else "",
                  font=small, fill=(90, 90, 90))
        y += small.size + 3
    if len(shown) < len(tracks) and room:
        draw.text((pad, y), "…and %d more" % (len(tracks) - len(shown)), font=small,
                  fill=(90, 90, 90))
    corners = _rounded_mask((size, size), 18)
    preview.paste(art_side, (0, 0), corners)
    preview.paste(text_side, (size + gap, 0), corners)
    return preview


def _note(draw, cx, cy, r, fill):
    """A music note (♪), drawn: not every font has one."""
    head = r * 0.42
    x, y = cx - r * 0.25, cy + r * 0.55
    draw.ellipse((x - head * 1.25, y - head, x + head * 1.25, y + head), fill=fill)
    stem = x + head * 1.25 - r * 0.12
    draw.rectangle((stem, cy - r, stem + r * 0.12, y), fill=fill)
    draw.polygon([(stem, cy - r), (stem + r * 0.75, cy - r * 0.45),
                  (stem + r * 0.6, cy - r * 0.2), (stem, cy - r * 0.6)], fill=fill)


# --- the stage ---

def _light(base, mask, colour):
    """Shine `colour` onto `base` where `mask` is bright, like light, not paint."""
    return ImageChops.screen(base, Image.merge(
        "RGB", [mask.point(lambda v, c=c: v * c // 255) for c in colour]))


def _spotlights():
    beams = Image.new("L", (SIZE, SIZE), 0)
    draw = ImageDraw.Draw(beams)
    draw.polygon([(20, 0), (80, 0), (430, 640), (110, 700)], fill=120)
    draw.polygon([(SIZE - 20, 0), (SIZE - 80, 0), (SIZE - 430, 640), (SIZE - 110, 700)],
                 fill=120)
    beams = beams.filter(ImageFilter.GaussianBlur(45))
    lamps = Image.new("L", (SIZE, SIZE), 0)
    draw = ImageDraw.Draw(lamps)
    for x in (34, SIZE - 34):
        draw.ellipse((x - 20, -14, x + 20, 20), fill=255)
    return beams, lamps


def _sparkle(draw, x, y, r, fill):
    """A four-pointed twinkle, like the stars in the jukebox's pictures."""
    t = r / 4
    draw.polygon([(x, y - r), (x + t, y - t), (x + r, y), (x + t, y + t),
                  (x, y + r), (x - t, y + t), (x - r, y), (x - t, y - t)], fill=fill)


# Where words never go: the top, the side edges and the bottom corners
SPARKLES = ((160, 112, 8), (566, 96, 6), (300, 150, 4), (22, 430, 5), (698, 380, 6),
            (88, 684, 7), (634, 688, 5))


_STAGES = {}


def stage(mood):
    """The empty, lit stage for a mood. Drawn once, then copied: the blurs are the slow part."""
    if mood not in _STAGES:
        lights, _, _ = MOODS[mood]
        sky = ImageOps.colorize(Image.linear_gradient("L").resize((SIZE, SIZE)),
                                SKY_TOP, SKY_BOTTOM)
        beams, lamps = _spotlights()
        image = _light(sky, beams, lights)
        image = _light(image, lamps.filter(ImageFilter.GaussianBlur(14)), lights)
        image = _light(image, lamps, (255, 255, 255))
        draw = ImageDraw.Draw(image)
        for x, y, r in SPARKLES:
            _sparkle(draw, x, y, r, (255, 236, 170) if r > 6 else (200, 210, 240))
        # A little noise, so the 16-bit screen shows a smooth sky rather than bands
        noise = Image.effect_noise((SIZE, SIZE), 3).convert("RGB")
        _STAGES[mood] = ImageChops.add(image, noise, 1, -128)
    return _STAGES[mood].copy()


def wave_points(y, left=40, right=SIZE - 40, height=34):
    """A sound wave: flat at the ends, busiest in the middle. Always the same shape."""
    points = []
    for x in range(left, right + 1, 6):
        t = (x - left) / (right - left)
        envelope = math.sin(math.pi * t) ** 2
        wobble = math.sin(x * 0.21) * math.sin(x * 0.047 + 1.3)
        points.append((x, y - height * envelope * wobble))
    return points


def _wave(image, y, height=34):
    points = wave_points(y, height=height)
    glow = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(glow).line(points, fill=255, width=7, joint="curve")
    image = _light(image, glow.filter(ImageFilter.GaussianBlur(7)), WAVE)
    ImageDraw.Draw(image).line(points, fill=(200, 245, 255), width=2, joint="curve")
    return image


def _glowing_text(image, items, colour_for):
    """Draw text with a soft halo in its own colour. `items` are (x, y, text, font, kind)."""
    halo = Image.new("L", (SIZE, SIZE), 0)
    draw = ImageDraw.Draw(halo)
    for x, y, text, face, kind in items:
        if kind == "heading":
            draw.text((x, y), text, font=face, fill=200)
    if items:
        image = _light(image, halo.filter(ImageFilter.GaussianBlur(9)),
                       colour_for("heading"))
    draw = ImageDraw.Draw(image)
    for x, y, text, face, kind in items:
        draw.text((x, y), text, font=face, fill=colour_for(kind))
    return image


def _centred_items(draw, y, lines, face, kind, gap=8):
    items = []
    for line in lines:
        items.append(((SIZE - draw.textlength(line, font=face)) / 2, y, line, face, kind))
        y += face.size + gap
    return items, y


def _jpeg(image):
    out = io.BytesIO()
    image.save(out, "JPEG", quality=90)
    return out.getvalue()


def _colours(mood):
    _, heading, words = MOODS[mood]
    return {"heading": heading, "words": words, "footer": MUTED}.get


def _tick(image, cx, cy, r, colour):
    ring = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(ring).ellipse((cx - r, cy - r, cx + r, cy + r), outline=255, width=10)
    image = _light(image, ring.filter(ImageFilter.GaussianBlur(10)), colour)
    draw = ImageDraw.Draw(image)
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=colour, width=6)
    draw.line([(cx - r * 0.45, cy + r * 0.02), (cx - r * 0.1, cy + r * 0.36),
               (cx + r * 0.48, cy - r * 0.34)], fill=colour, width=max(8, r // 6),
              joint="curve")
    return image


def title_screen(heading, lines=(), colour=BACKGROUND, tick=False):
    """Big words in the middle, e.g. "Let's make some cards!"."""
    mood = mood_for(colour)
    image = stage(mood)
    draw = ImageDraw.Draw(image)
    big, small = font(62, True), font(34)
    heading_lines = wrap(draw, heading, big, SIZE - 110, 3)
    sub = [wrapped for line in lines for wrapped in wrap(draw, line, small, SIZE - 110, 2)]
    if tick:
        image = _tick(image, SIZE // 2, 230, 80, MOODS[mood][1])
        y = 360
    else:
        y = 300 - len(heading_lines) * (big.size + 8) / 2
    items, y = _centred_items(draw, y, heading_lines, big, "heading")
    image = _wave(image, max(y + 60, 470), height=28)
    more, _ = _centred_items(draw, max(y + 60, 470) + 60, sub, small, "words")
    return _jpeg(_glowing_text(image, items + more, _colours(mood)))


def card_screen(card, art_path, heading, lines=(), accent=None, footer=""):
    """The card's little picture, then what to do with it."""
    mood = mood_for(accent)
    image = stage(mood)
    preview = card_preview(card, art_path)
    left, top = (SIZE - preview.width) // 2, 46
    shadow = Image.new("L", (SIZE, SIZE), 0)
    shadow.paste(preview.getchannel("A").point(lambda v: v * 3 // 4), (left, top))
    image = _light(image, shadow.filter(ImageFilter.GaussianBlur(16)), MOODS[mood][0])
    image.paste(preview, (left, top), preview)
    image = _wave(image, top + preview.height + 34, height=16)
    draw = ImageDraw.Draw(image)
    big, small = font(52, True), font(31)
    heading_lines = wrap(draw, heading, big, SIZE - 80, 2)
    sub = [w for line in lines for w in wrap(draw, line, small, SIZE - 80, 2)]
    top = top + preview.height + 66
    height = len(heading_lines) * (big.size + 8) + (14 + len(sub) * (small.size + 8)
                                                     if sub else 0)
    y = top + (SIZE - top - 44 - height) / 2 - 4
    items, y = _centred_items(draw, y, heading_lines, big, "heading")
    more, _ = _centred_items(draw, y + 14, sub, small, "words")
    if footer:
        more += _centred_items(draw, SIZE - 44, [footer], font(24), "footer")[0]
    return _jpeg(_glowing_text(image, items + more, _colours(mood)))
