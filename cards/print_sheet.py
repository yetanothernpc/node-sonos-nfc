"""The printable A4 sheet: three fold-over cards per page.

Each card is two 85 mm squares side by side: the art on the left, the artist, title and track
list on the right. Cut round each pair, fold down the middle (the NFC sticker goes inside),
and laminate.
"""

import os

from reportlab.lib.colors import Color, black
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

# Andika: designed for children learning to read (Debian package fonts-sil-andika)
FONTS = [
    ("/usr/share/fonts/truetype/andika/Andika-Regular.ttf",
     "/usr/share/fonts/truetype/andika/Andika-Bold.ttf"),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
]
_fonts_ready = False


def register_fonts():
    global _fonts_ready  # pylint: disable=global-statement
    if _fonts_ready:
        return
    for regular, bold in FONTS:
        if os.path.exists(regular) and os.path.exists(bold):
            pdfmetrics.registerFont(TTFont("Andika", regular))
            pdfmetrics.registerFont(TTFont("Andika-Bold", bold))
            _fonts_ready = True
            return
    raise OSError("No font for the cards: sudo apt install fonts-sil-andika")


PAGE_W, PAGE_H = A4
CARD = 85 * mm  # each square
FOLD_GAP = 6 * mm  # between art and text: the fold runs down the middle
ROW_GAP = 10 * mm  # between cards: room to cut and laminate
PAD = 6 * mm  # inside the text square
GUIDE = Color(0.75, 0.75, 0.75)

GRID_W = 2 * CARD + FOLD_GAP
GRID_H = 3 * CARD + 2 * ROW_GAP
LEFT = (PAGE_W - GRID_W) / 2
TOP = PAGE_H - (PAGE_H - GRID_H) / 2


def wrap(c, text, font, size, width):
    words, lines, line = text.split(), [], ""
    for word in words:
        trial = (line + " " + word).strip()
        if c.stringWidth(trial, font, size) <= width or not line:
            line = trial
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def ellipsize(c, line, font, size, width):
    while line and c.stringWidth(line + "…", font, size) > width:
        line = line[:-1].rstrip()
    return line + "…"


def layout_tracks(c, tracks, size, columns, width, height):
    """Lines per track at this size, or None if they don't fit."""
    gap = 4 * mm
    col_w = (width - (columns - 1) * gap) / columns
    numbered = len(tracks) > 1
    number_w = c.stringWidth("00 ", "Andika-Bold", size) if numbered else 0
    text_w = col_w - number_w
    lead = size * 1.22
    per_col = int(height // lead)
    rows = []
    for n, title in enumerate(tracks, 1):
        lines = wrap(c, title, "Andika", size, text_w)
        if numbered and len(lines) > 2:
            lines = [lines[0], ellipsize(c, lines[1], "Andika", size, text_w)]
        rows.append((n, lines))
    if not numbered and len(rows[0][1]) > per_col:  # a long description: trim it
        lines = rows[0][1][:per_col]
        lines[-1] = ellipsize(c, lines[-1], "Andika", size, text_w)
        return [(1, lines)], number_w, col_w
    # fill columns in order; a track never splits across columns
    col, used = 0, 0
    for _, lines in rows:
        if used + len(lines) > per_col:
            col, used = col + 1, 0
        used += len(lines)
        if col >= columns:
            return None
    return rows, number_w, col_w


def fit_tracks(c, tracks, width, height):
    """The biggest text that fits, in one column or two."""
    best = None
    for size in range(16, 7, -1):
        for columns in ((1,) if len(tracks) == 1 else (1, 2)):
            if columns == 2 and size < 9:
                continue
            fitted = layout_tracks(c, tracks, size, columns, width, height)
            if fitted:
                return size, columns, fitted
    # still too many: smallest size, trimmed with "and N more"
    size, columns = 8, 2
    for keep in range(len(tracks) - 1, 0, -1):
        trial = tracks[:keep] + ["…and %d more" % (len(tracks) - keep)]
        fitted = layout_tracks(c, trial, size, columns, width, height)
        if fitted:
            return size, columns, fitted
    return size, columns, layout_tracks(c, tracks[:1], size, columns, width, height)


def draw_text_side(c, x, y, card):
    """(x, y) is the square's bottom-left."""
    inner_w = CARD - 2 * PAD
    cursor = y + CARD - PAD
    for text, font, size in ((card.get("title"), "Andika-Bold", 17),
                             (card.get("subtitle"), "Andika", 13)):
        if not text:
            continue
        for line in wrap(c, text, font, size, inner_w)[:2]:
            cursor -= size * 1.15
            c.setFont(font, size)
            c.setFillColor(black)
            c.drawString(x + PAD, cursor, line)
        cursor -= 1.5 * mm
    cursor -= 1 * mm
    c.setStrokeColor(GUIDE)
    c.setLineWidth(0.6)
    c.line(x + PAD, cursor, x + CARD - PAD, cursor)
    cursor -= 3 * mm

    bottom = y + PAD
    tracks = [t for t in card.get("tracks") or [] if t and t.strip()] or [""]
    size, columns, (rows, number_w, col_w) = fit_tracks(c, tracks, inner_w, cursor - bottom)
    lead = size * 1.22
    per_col = int((cursor - bottom) // lead)
    col, used = 0, 0
    for n, lines in rows:
        if used + len(lines) > per_col:
            col, used = col + 1, 0
        col_x = x + PAD + col * (col_w + 4 * mm)
        for i, line in enumerate(lines):
            line_y = cursor - (used + i + 1) * lead + (lead - size) / 2
            if i == 0 and number_w and not line.startswith("…"):
                c.setFont("Andika-Bold", size)
                c.setFillColor(Color(0.45, 0.45, 0.45))
                c.drawRightString(col_x + number_w - c.stringWidth(" ", "Andika-Bold", size),
                                  line_y, str(n))
            c.setFont("Andika", size)
            c.setFillColor(black)
            c.drawString(col_x + number_w, line_y, line)
        used += len(lines)

    c.setFont("Andika", 7)
    c.setFillColor(Color(0.6, 0.6, 0.6))
    if card.get("number"):
        c.drawRightString(x + CARD - 2 * mm, y + 2 * mm, "#%d" % card["number"])


def draw_guides(c, row_y):
    """Corner cut marks outside each card, and fold ticks above and below the fold."""
    c.setStrokeColor(GUIDE)
    c.setLineWidth(0.4)
    tick = 3 * mm
    x0, x1 = LEFT, LEFT + GRID_W
    for y in (row_y, row_y + CARD):
        c.line(x0 - tick - 1 * mm, y, x0 - 1 * mm, y)
        c.line(x1 + 1 * mm, y, x1 + tick + 1 * mm, y)
    for x in (x0, x1):
        c.line(x, row_y - tick - 1 * mm, x, row_y - 1 * mm)
        c.line(x, row_y + CARD + 1 * mm, x, row_y + CARD + tick + 1 * mm)
    fold_x = LEFT + CARD + FOLD_GAP / 2
    c.setDash(1, 1.5)
    c.line(fold_x, row_y - tick - 1 * mm, fold_x, row_y - 1 * mm)
    c.line(fold_x, row_y + CARD + 1 * mm, fold_x, row_y + CARD + tick + 1 * mm)
    c.setDash()


def draw_art(c, x, y, card):
    art = card.get("art")
    if art and os.path.exists(art):
        try:
            c.drawImage(ImageReader(art), x, y, CARD, CARD)
            return
        except Exception:  # pylint: disable=broad-except
            pass  # a broken image file: draw the placeholder
    c.setFillColor(Color(0.9, 0.9, 0.9))
    c.rect(x, y, CARD, CARD, stroke=0, fill=1)
    c.setFillColor(Color(0.5, 0.5, 0.5))
    c.setFont("Andika", 12)
    c.drawCentredString(x + CARD / 2, y + CARD / 2, "No picture")


def render(cards, out):
    """Write the sheet for `cards` (dicts with number, title, subtitle, tracks, art) to out:
    a file name or a file-like object."""
    register_fonts()
    c = canvas.Canvas(out, pagesize=A4)
    c.setTitle("Jukebox cards")
    for start in range(0, len(cards), 3):
        for row, card in enumerate(cards[start:start + 3]):
            row_y = TOP - (row + 1) * CARD - row * ROW_GAP
            draw_art(c, LEFT, row_y, card)
            draw_text_side(c, LEFT + CARD + FOLD_GAP, row_y, card)
            draw_guides(c, row_y)
        c.showPage()
    c.save()
