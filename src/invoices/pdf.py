"""Invoice PDF renderer.

Ported from the original rechnung_branded.py. The canvas drawing model, colours,
fonts, spacing and wave parameters are intentionally unchanged; only the hardcoded
values were replaced by an InvoiceData and a Sender.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import Paragraph

FONT_DIR = Path(__file__).parent / "fonts"
FONT_FILES = {
    "Lora": "Lora-Variable.ttf",
    "Lora-Italic": "Lora-Italic-Variable.ttf",
    "Poppins": "Poppins-Regular.ttf",
    "Poppins-Bold": "Poppins-Bold.ttf",
    "Poppins-Light": "Poppins-Light.ttf",
}

# ── Colours (from the brand website) ───────────────────────────────────
BG = colors.HexColor("#EDEAE4")  # warm linen
TEAL = colors.HexColor("#1D3B4A")  # dark teal
GOLD = colors.HexColor("#B8963E")  # gold accent
WHITE = colors.white
LWAV = colors.HexColor("#B8C8CE")  # wave lines (light teal-gray)
MGRAY = colors.HexColor("#5C5C5C")  # secondary text
ROWBG = colors.HexColor("#E4E1DB")  # alternating row bg
FOOT_SUBTEXT = colors.HexColor("#A8B8BE")

# ── Page geometry ──────────────────────────────────────────────────────────
W, H = A4  # 595.28 x 841.89 pt
LM = 20 * mm
RM = 20 * mm
CW = W - LM - RM  # ~155mm usable
FOOT_H = 26 * mm
WAVE_ZONE_Y = FOOT_H + 22 * mm  # top of footer wave transition zone
FLOOR = WAVE_ZONE_Y + 6 * mm  # lowest point content may reach

# § 34a Nr. 5 UStDV: an invoice of a Kleinunternehmer must state that the exemption for small
# businesses applies. Since 2025 § 19 UStG is a tax exemption; wording in use from 2026-09-18,
# before that "Gemäß § 19 UStG wird keine Umsatzsteuer berechnet." Archived PDFs keep their text.
SMALL_BUSINESS_NOTE = (
    "Für diese Leistung gilt die Steuerbefreiung für Kleinunternehmer (§ 19 UStG). "
    "Es wird keine Umsatzsteuer berechnet."
)
OLD_SMALL_BUSINESS_NOTE = "Gemäß § 19 UStG wird keine Umsatzsteuer berechnet."
NOTE_FONT, NOTE_SIZE, NOTE_LEADING = "Lora-Italic", 8.5, 12


@dataclass(frozen=True)
class Rhythm:
    """Vertical spacing of the page. A one-position invoice keeps the original, roomy rhythm. An
    invoice with several positions moves the fixed blocks closer together and sets the positions
    themselves tighter, so a short list of positions still fits on one page before the layout
    continues on the next one."""

    after_recipient: float
    after_title: float
    meta_row: float
    after_meta: float
    item_head: float  # from the top of a position to its title baseline
    item_foot: float  # below the last line of a position
    item_gap: float   # between two positions
    after_note: float
    block_head: float  # below "Bankverbindung" resp. "Hinweis"


ROOMY = Rhythm(after_recipient=12 * mm, after_title=9 * mm, meta_row=7 * mm, after_meta=10 * mm,
               item_head=6 * mm, item_foot=4 * mm, item_gap=2 * mm, after_note=14 * mm,
               block_head=7 * mm)
TIGHT = Rhythm(after_recipient=10 * mm, after_title=7 * mm, meta_row=6.5 * mm, after_meta=7 * mm,
               item_head=4.5 * mm, item_foot=2 * mm, item_gap=1 * mm, after_note=11 * mm,
               block_head=6 * mm)


class FontsMissingError(RuntimeError):
    pass


class LayoutOverflowError(ValueError):
    """Content does not fit on a single page."""


@dataclass(frozen=True)
class Sender:
    name: str
    tagline: str
    street: str
    city: str
    email: str
    website: str
    tax_number: str
    iban: str
    bic: str
    account_holder: str
    # Optional, used by e-invoices only (einvoice_out.py). Defaults keep older sender files and
    # the sender snapshots in payload_json valid.
    country: str = "DE"   # ISO 3166-1 alpha-2 of the address, BT-40
    phone: str = ""       # BT-42, required for XRechnung
    vat_id: str = ""      # USt-IdNr, BT-31; without one the Steuernummer is the seller ID

    @property
    def address(self) -> str:
        return f"{self.street}, {self.city}"

    @property
    def contact(self) -> str:
        return f"{self.email}  ·  {self.website}"


@dataclass(frozen=True)
class LineItem:
    """One position of an invoice: what was done and what it costs."""

    title: str
    description: str
    amount: Decimal


@dataclass(frozen=True)
class InvoiceData:
    number: str
    issue_date: date
    service_date: str  # free text, e.g. "16.09.2026" or "01.09.2026 bis 15.09.2026"
    due_date: date
    payment_days: int
    customer_name: str
    customer_street: str
    customer_city: str
    items: tuple[LineItem, ...]

    @property
    def amount(self) -> Decimal:
        """The total, the sum of all positions."""
        return sum((item.amount for item in self.items), Decimal(0))


@dataclass(frozen=True)
class Cancellation:
    """Turns the invoice layout into a Stornorechnung (docs/CANCELLATION.md)."""

    original_number: str
    original_date: date
    refund: bool             # the original was paid, so the amount is refunded
    small_business_note: str  # as printed on the original

    @property
    def reference(self) -> str:
        return f"Storno der Rechnung Nr. {self.original_number} vom {format_date(self.original_date)}"


@dataclass(frozen=True)
class Quote:
    """Turns the invoice layout into an Angebot (quotes.py): validity instead of the payment terms,
    a closing line instead of the bank details. `InvoiceData.due_date` and `payment_days` are not
    printed then."""

    valid_until: date

    @property
    def closing(self) -> str:
        return f"Dieses Angebot gilt bis zum {format_date(self.valid_until)}."


def format_date(d: date) -> str:
    return d.strftime("%d.%m.%Y")


def format_amount(amount: Decimal) -> str:
    """Decimal('1234.5') -> '1.234,50 €'"""
    s = f"{amount:,.2f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".") + " €"


_fonts_registered = False


def register_fonts() -> None:
    global _fonts_registered
    if _fonts_registered:
        return
    missing = [f for f in FONT_FILES.values() if not (FONT_DIR / f).is_file()]
    if missing:
        raise FontsMissingError(
            f"Fonts fehlen in {FONT_DIR}: {', '.join(missing)}"
        )
    for alias, filename in FONT_FILES.items():
        pdfmetrics.registerFont(TTFont(alias, str(FONT_DIR / filename)))
    _fonts_registered = True


REFERENCE_WIDTH = CW - 73 * mm  # value column of a meta row


def reference_size(label: str, value: str) -> float:
    """The font size (8 down to 6 pt) at which a reference row's value fits its column, measured
    with the font the PDF uses. Raises LayoutOverflowError if it does not fit even at 6 pt; the
    invoice form calls this too, so a too long reference is refused when it is entered."""
    register_fonts()
    size = 8
    while pdfmetrics.stringWidth(value, "Poppins", size) > REFERENCE_WIDTH and size > 6:
        size -= 0.5
    if pdfmetrics.stringWidth(value, "Poppins", size) > REFERENCE_WIDTH:
        raise LayoutOverflowError(f"{label} ist zu lang für eine Zeile der Rechnung.")
    return size


# ── Helper: wave lines ─────────────────────────────────────────────────────
def draw_waves(c, x, y, width, n=3, amp=1.8, wl=22 * mm, gap=3.5):
    c.saveState()
    c.setStrokeColor(LWAV)
    c.setLineWidth(0.6)
    steps = 300
    for i in range(n):
        ly = y - i * gap
        p = c.beginPath()
        for j in range(steps + 1):
            fx = x + (j / steps) * width
            angle = (j / steps) * (width / wl) * 2 * math.pi
            fy = ly + amp * math.sin(angle)
            if j == 0:
                p.moveTo(fx, fy)
            else:
                p.lineTo(fx, fy)
        c.drawPath(p, stroke=1, fill=0)
    c.restoreState()


# ── Helper: footer waves (teal on linen → darker) ─────────────────────────
def draw_footer_waves(c, x, y, width, n=4, amp=3.0, wl=28 * mm, gap=5):
    """Waves that sit in the transition zone between linen and teal footer."""
    c.saveState()
    for i in range(n):
        # Gradually darken from LWAV toward TEAL
        t = i / max(n - 1, 1)
        r = 0xB8 + int((0x1D - 0xB8) * t)
        g = 0xC8 + int((0x3B - 0xC8) * t)
        b = 0xCE + int((0x4A - 0xCE) * t)
        col = colors.Color(r / 255, g / 255, b / 255, alpha=0.6 + 0.4 * t)
        c.setStrokeColor(col)
        c.setLineWidth(0.7 + i * 0.15)
        steps = 300
        ly = y - i * gap
        p = c.beginPath()
        for j in range(steps + 1):
            fx = x + (j / steps) * width
            angle = (j / steps) * (width / wl) * 2 * math.pi + i * 0.8
            fy = ly + amp * math.sin(angle)
            if j == 0:
                p.moveTo(fx, fy)
            else:
                p.lineTo(fx, fy)
        c.drawPath(p, stroke=1, fill=0)
    c.restoreState()


# ── Helper: draw a Paragraph on canvas ────────────────────────────────────
def draw_para(c, text, x, y, max_w, style):
    p = Paragraph(text, style)
    w, h = p.wrapOn(c, max_w, 9999)
    p.drawOn(c, x, y - h)
    return h


def draw_note(c, text: str, baseline: float) -> float:
    """Draw the § 19 note from its first baseline; wrap within the content width if it does not
    fit on one line. Returns the height taken beyond a single line, so the layout below moves down
    and the overflow check still sees the real space used."""
    c.setFillColor(MGRAY)
    c.setFont(NOTE_FONT, NOTE_SIZE)
    if c.stringWidth(text, NOTE_FONT, NOTE_SIZE) <= CW:
        c.drawString(LM, baseline, text)
        return 0
    style = ParagraphStyle("note", fontName=NOTE_FONT, fontSize=NOTE_SIZE, textColor=MGRAY,
                           leading=NOTE_LEADING)
    # A Paragraph is placed by its top edge; align its first baseline with a single-line note.
    height = draw_para(c, _para_text(text), LM, baseline + NOTE_SIZE, CW, style)
    return height - NOTE_LEADING


def para_height(c, text: str, max_w: float, style) -> float:
    """Height the text will take, without drawing it: for the page-break decision."""
    return Paragraph(text, style).wrapOn(c, max_w, 9999)[1]


def note_extra_height(c, text: str) -> float:
    """What draw_note will take beyond a single line."""
    if c.stringWidth(text, NOTE_FONT, NOTE_SIZE) <= CW:
        return 0
    style = ParagraphStyle("note", fontName=NOTE_FONT, fontSize=NOTE_SIZE, textColor=MGRAY,
                           leading=NOTE_LEADING)
    return para_height(c, _para_text(text), CW, style) - NOTE_LEADING


def _para_text(text: str) -> str:
    """Paragraph parses markup, so user text is escaped and newlines kept."""
    return escape(text.strip()).replace("\n", "<br/>")


def _background(c) -> None:
    c.setFillColor(BG)
    c.rect(0, 0, W, H, fill=1, stroke=0)


def _footer(c, sender: Sender) -> None:
    """Footer waves and the dark block with the sender line; drawn on every page."""
    draw_footer_waves(c, 0, WAVE_ZONE_Y, W, n=4, amp=4.0, wl=32 * mm, gap=5)

    # Dark teal footer block
    c.setFillColor(TEAL)
    c.rect(0, 0, W, FOOT_H, fill=1, stroke=0)

    # Footer content
    c.setFillColor(WHITE)
    c.setFont("Lora", 9)
    c.drawCentredString(W / 2, FOOT_H / 2 + 4.5 * mm, f"{sender.name}  ·  {sender.tagline}")
    c.setFont("Poppins-Light", 6.5)
    c.setFillColor(FOOT_SUBTEXT)
    c.drawCentredString(
        W / 2,
        FOOT_H / 2 - 0.5 * mm,
        f"{sender.address}  ·  Steuernummer: {sender.tax_number}",
    )
    c.drawCentredString(W / 2, FOOT_H / 2 - 5.5 * mm, sender.contact)


def _next_page(c, sender: Sender, doc_title: str, number: str, page: int) -> float:
    """Close the current page and open the next one. Its head names the document and the page, so
    a printed sheet on its own stays identifiable. Returns the cursor below the head."""
    _footer(c, sender)
    c.showPage()
    _background(c)
    cur = H - 15 * mm
    c.setFillColor(TEAL)
    c.setFont("Lora", 11)
    c.drawString(LM, cur, f"{doc_title} {number}")
    c.setFillColor(MGRAY)
    c.setFont("Poppins-Light", 7.5)
    c.drawRightString(W - RM, cur, f"Seite {page}")
    cur -= 5 * mm
    draw_waves(c, LM, cur, CW, n=2)
    return cur - 11 * mm


def _items_head(c, cur: float, caption: bool) -> float:
    """The "Leistungen" caption (first page only) and the table header, repeated on every page."""
    if caption:
        c.setFillColor(GOLD)
        c.setFont("Lora-Italic", 10)
        c.drawString(LM, cur, "Leistungen")
        cur -= 6 * mm

    # Table header
    c.setFillColor(TEAL)
    c.rect(LM, cur - 8 * mm, CW, 8 * mm, fill=1, stroke=0)
    c.setFillColor(WHITE)
    c.setFont("Poppins", 7.5)
    c.drawString(LM + 3 * mm, cur - 5.5 * mm, "Beschreibung")
    c.drawRightString(W - RM - 3 * mm, cur - 5.5 * mm, "Betrag")
    return cur - 8 * mm


def _closing_height(r: Rhythm, note_extra: float, short: bool) -> float:
    """From below the last position to the last line of the closing block (total, § 19 note and
    bank details, or the one-line note of a cancellation or quote). They always stay together on
    one page."""
    total_block = 7 * mm + 8 * mm + 9 * mm
    closing = r.block_head + (5 * mm if short else 15 * mm)
    return total_block + note_extra + r.after_note + closing


def render_invoice(data: InvoiceData, sender: Sender, cancellation: Cancellation | None = None,
                   quote: Quote | None = None, references: tuple[tuple[str, str], ...] = ()) -> bytes:
    """Render the invoice, with `cancellation` its Stornorechnung or with `quote` an Angebot, and
    return the PDF bytes. `references` are further (label, value) rows of the table below the
    title, e.g. the Leitweg-ID of an e-invoice, so the PDF carries the same references as its XML;
    without them the layout is unchanged."""
    if cancellation and quote:
        raise ValueError("A document is either a cancellation or a quote.")
    register_fonts()
    r = ROOMY if len(data.items) == 1 else TIGHT
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4, invariant=1)
    doc_title = "Stornorechnung" if cancellation else "Angebot" if quote else "Rechnung"
    c.setTitle(f"{doc_title} {data.number}")
    c.setAuthor(sender.name)
    c.setSubject(f"{doc_title} {data.number} an {data.customer_name}")
    c.setCreator("invoice-of-reason")

    _background(c)

    cur = H - 15 * mm  # running cursor (top → down)

    # ── LOGO + HEADER ──────────────────────────────────────────────────────
    logo_sz = 13 * mm
    logo_x = LM
    logo_y = cur - logo_sz

    # Logo rounded square
    c.setFillColor(TEAL)
    c.roundRect(logo_x, logo_y, logo_sz, logo_sz, radius=1.8 * mm, fill=1, stroke=0)
    # Initial in logo
    c.setFillColor(WHITE)
    c.setFont("Lora-Italic", 17)
    initial = sender.name.split()[-1][:1].upper() if sender.name.split() else ""
    c.drawCentredString(logo_x + logo_sz / 2, logo_y + 3 * mm, initial)

    # Name beside logo
    name_x = logo_x + logo_sz + 4 * mm
    c.setFillColor(TEAL)
    c.setFont("Lora", 13)
    c.drawString(name_x, logo_y + logo_sz / 2 + 1.5 * mm, sender.name)
    c.setFont("Poppins", 7)
    c.setFillColor(MGRAY)
    c.drawString(name_x, logo_y + logo_sz / 2 - 4.5 * mm, sender.tagline)

    # Sender details top-right
    sender_lines = [
        sender.address,
        sender.contact,
        f"Steuernummer: {sender.tax_number}",
    ]
    c.setFont("Poppins-Light", 7)
    c.setFillColor(MGRAY)
    for i, line in enumerate(sender_lines):
        c.drawRightString(W - RM, cur - 2 * mm - i * 4.5 * mm, line)

    cur = logo_y - 8 * mm

    # ── WAVE SEPARATOR ────────────────────────────────────────────────────
    draw_waves(c, LM, cur, CW, n=3)
    cur -= 12 * mm

    # ── RECIPIENT ─────────────────────────────────────────────────────────
    c.setFillColor(GOLD)
    c.setFont("Poppins", 6.5)
    c.drawString(LM, cur, "AN")
    cur -= 1.5 * mm

    c.setFillColor(TEAL)
    c.setFont("Lora", 10)
    for line in [data.customer_name, data.customer_street, data.customer_city]:
        cur -= 5.5 * mm
        c.drawString(LM, cur, line)

    cur -= r.after_recipient

    # ── RECHNUNG TITLE ────────────────────────────────────────────────────
    c.setFillColor(TEAL)
    c.setFont("Lora", 32)
    c.drawString(LM, cur, doc_title)

    cur -= 3 * mm
    # Gold divider line
    c.setStrokeColor(GOLD)
    c.setLineWidth(1.2)
    c.line(LM, cur, W - RM, cur)
    cur -= r.after_title

    if cancellation:
        # The reference to the original, directly under the title (GoBD Rz. 64).
        c.setFillColor(TEAL)
        c.setFont("Lora-Italic", 11)
        c.drawString(LM, cur + 2 * mm, cancellation.reference)
        cur -= 7 * mm

    # ── META TABLE ────────────────────────────────────────────────────────
    if cancellation:
        meta_rows = [
            ("Stornorechnungsnummer", data.number, True),
            ("Datum der Stornorechnung", format_date(data.issue_date), False),
            ("Liefer-/Leistungsdatum", data.service_date, True),
            ("Bezieht sich auf",
             f"Rechnung Nr. {cancellation.original_number} vom {format_date(cancellation.original_date)}", False),
        ]
    elif quote:
        meta_rows = [
            ("Angebotsnummer", data.number, True),
            ("Angebotsdatum", format_date(data.issue_date), False),
            ("Liefer-/Leistungsdatum", data.service_date, True),
            ("Angebot gültig bis", format_date(quote.valid_until), False),
        ]
    else:
        meta_rows = [
            ("Rechnungsnummer", data.number, True),
            ("Rechnungsdatum", format_date(data.issue_date), False),
            ("Liefer-/Leistungsdatum", data.service_date, True),
            (
                "Zahlungsziel",
                f"{data.payment_days} Tage netto, fällig bis {format_date(data.due_date)}",
                False,
            ),
        ]
    meta_rows += [(label, value, (len(meta_rows) + i) % 2 == 0) for i, (label, value) in enumerate(references)]
    row_h = r.meta_row
    for label, value, shaded in meta_rows:
        if shaded:
            c.setFillColor(ROWBG)
            c.rect(LM, cur - row_h, CW, row_h, fill=1, stroke=0)
        c.setFillColor(MGRAY)
        c.setFont("Poppins-Light", 7.5)
        c.drawString(LM + 3 * mm, cur - 4.5 * mm, label)
        c.setFillColor(TEAL)
        font = "Poppins-Bold" if label in ("Rechnungsnummer", "Stornorechnungsnummer", "Angebotsnummer") \
            else "Poppins"
        size = 8
        if (label, value) in references:
            # A long customer reference is set smaller to fit its row. The other rows are left
            # exactly as they always were.
            size = reference_size(label, value)
        c.setFont(font, size)
        c.drawString(LM + 70 * mm, cur - 4.5 * mm, value)
        cur -= row_h

    cur -= r.after_meta

    # ── LEISTUNGEN ────────────────────────────────────────────────────────
    cur = _items_head(c, cur, caption=True)

    # Positions, one block each, separated by a thin rule. They flow onto further pages; the
    # closing block follows the last position, on its own page if it no longer fits.
    title_style = ParagraphStyle(
        "pt", fontName="Lora", fontSize=9, textColor=TEAL, leading=13
    )
    desc_style = ParagraphStyle(
        "pd", fontName="Lora-Italic", fontSize=8.5, textColor=MGRAY, leading=12.5
    )
    note = cancellation.small_business_note if cancellation else SMALL_BUSINESS_NOTE
    closing_h = _closing_height(r, note_extra_height(c, note), bool(cancellation or quote))
    page, on_page = 1, 0

    for item in data.items:
        title_h = para_height(c, _para_text(item.title), CW - 45 * mm, title_style)
        desc_h = (para_height(c, _para_text(item.description), CW - 45 * mm, desc_style)
                  if item.description.strip() else 0)
        pos_h = r.item_head + title_h + desc_h + r.item_foot
        if cur - pos_h < FLOOR:
            if on_page or page == 1:
                # What is left of this page is too little: continue on the next one.
                page += 1
                cur = _items_head(c, _next_page(c, sender, doc_title, data.number, page),
                                  caption=False)
                on_page = 0
            if cur - pos_h < FLOOR:
                # Nothing but the page head above it: longer than a whole page.
                raise LayoutOverflowError(
                    "Eine Position ist zu lang für eine Seite. Bitte Titel und Beschreibung kürzen "
                    "oder die Position aufteilen."
                )
        if on_page:
            c.setStrokeColor(LWAV)
            c.setLineWidth(0.4)
            c.line(LM + 3 * mm, cur, W - RM - 3 * mm, cur)
        draw_para(c, _para_text(item.title), LM + 3 * mm, cur - r.item_head, CW - 45 * mm, title_style)
        if item.description.strip():
            draw_para(
                c,
                _para_text(item.description),
                LM + 3 * mm,
                cur - r.item_head - 1.5 * mm - title_h,
                CW - 45 * mm,
                desc_style,
            )
        # Amount right-aligned, centred vertically in row
        c.setFillColor(TEAL)
        c.setFont("Lora", 9)
        c.drawRightString(W - RM - 3 * mm, cur - pos_h / 2, format_amount(item.amount))
        cur -= pos_h + r.item_gap
        on_page += 1

    own_page = cur - closing_h < FLOOR - 5 * mm
    if own_page:
        page += 1
        cur = _next_page(c, sender, doc_title, data.number, page)

    amount_text = format_amount(data.amount)

    if not own_page:
        # Separator line; on a page of its own the closing block needs no line above it.
        c.setStrokeColor(LWAV)
        c.setLineWidth(0.5)
        c.line(LM, cur, W - RM, cur)
    cur -= 7 * mm

    # Gesamtbetrag
    c.setFillColor(ROWBG)
    c.rect(LM, cur - 8 * mm, CW, 8.5 * mm, fill=1, stroke=0)
    c.setFillColor(TEAL)
    c.setFont("Lora", 11)
    c.drawString(LM + 3 * mm, cur - 5.5 * mm, "Gesamtbetrag")
    c.drawRightString(W - RM - 3 * mm, cur - 5.5 * mm, amount_text)
    cur -= 8 * mm

    cur -= 9 * mm

    # ── §19 NOTE ──────────────────────────────────────────────────────────
    cur -= draw_note(c, note, cur)
    cur -= r.after_note

    if cancellation:
        # ── ERSTATTUNG / GEGENSTANDSLOS ───────────────────────────────────
        c.setFillColor(GOLD)
        c.setFont("Lora-Italic", 10)
        c.drawString(LM, cur, "Hinweis")
        cur -= r.block_head
        c.setFillColor(TEAL)
        c.setFont("Poppins", 8)
        if cancellation.refund:
            c.drawString(LM, cur, f"Der Betrag von {format_amount(abs(data.amount))} wird erstattet.")
        else:
            c.drawString(LM, cur, f"Die Rechnung Nr. {cancellation.original_number} ist damit gegenstandslos.")
        cur -= 5 * mm
    elif quote:
        # ── GÜLTIGKEIT: nothing is owed yet, so no bank details ──────────
        c.setFillColor(GOLD)
        c.setFont("Lora-Italic", 10)
        c.drawString(LM, cur, "Hinweis")
        cur -= r.block_head
        c.setFillColor(TEAL)
        c.setFont("Poppins", 8)
        c.drawString(LM, cur, quote.closing)
        cur -= 5 * mm
    else:
        # ── BANKVERBINDUNG ────────────────────────────────────────────────
        c.setFillColor(GOLD)
        c.setFont("Lora-Italic", 10)
        c.drawString(LM, cur, "Bankverbindung")
        cur -= r.block_head

        bank = [
            ("Kontoinhaber", sender.account_holder),
            ("IBAN", sender.iban),
            ("BIC", sender.bic),
        ]
        for label, val in bank:
            c.setFillColor(MGRAY)
            c.setFont("Poppins-Light", 7.5)
            c.drawString(LM, cur, label + ":")
            c.setFillColor(TEAL)
            c.setFont("Poppins", 8)
            c.drawString(LM + 28 * mm, cur, val)
            cur -= 5 * mm

    # The last line of the closing block sits at cur + 5mm; it must stay above the footer waves.
    # With the page breaks above this can only happen if a § 19 note grows beyond all measure.
    if cur + 5 * mm < FLOOR:
        raise LayoutOverflowError(
            f"Der Abschluss {'des Angebots' if quote else 'der ' + doc_title} passt nicht auf die Seite.")

    _footer(c, sender)
    c.save()
    return buf.getvalue()
