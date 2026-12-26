"""The year's figures by the lines of the Anlage EÜR (docs/GOBD.md item 13, GoBD Rz. 97).

Filling in the form should be copying numbers, and the way from each document to the line it went
into must be traceable. The mapping is data, not code: `euer_zeilen.toml` next to this module holds
the official line numbers and texts per form year (with the sources they were checked against) and
the assignment of expense categories to line keys. Nothing is stored in the database: the lines
are computed from the bookings and the mapping version shipped with the program, whose identity is
logged in `system_events` (`version`).

Which documents count, and with which amount, is exactly expenses.cash_summary:

- Income: every receipt of an invoice (kind ''), status paid or cancelled, in the year of its
  payment date. A Kleinunternehmer has no taxable receipts, so all of it is the § 19 line.
- Refunds: paid Stornorechnungen, in the year of payment, to the line the mapping names for them
  (`refunds`), with their negative amount when that line is an income line.
- Expenses: paid, not voided, not an asset, in their booking year, with the business share only
  (expenses.deductible_sql). The line follows from the category; a category the mapping does not
  know goes to the fallback line and is marked.
- Assets, the private share of mixed expenses, the § 13b tax base and receipts recorded outside
  the tool count in no line. They are shown as notes: the AfA, the § 13b tax payment (an expense of
  its own once paid) and other activities are entered elsewhere.

`reconcile` checks that the lines add up to cash_summary; the page shows its result.
"""

from __future__ import annotations

import sqlite3
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from . import expenses, turnover
from .archive import CANCELLATION

DATA_PATH = Path(__file__).with_name("euer_zeilen.toml")
INCOME, EXPENSE = "income", "expense"
# Line 12 is only for a Kleinunternehmer. Once § 19 UStG no longer applies (previous year above
# 25,000 €, or the limit of the current year crossed), receipts belong in lines 15 to 17 and partly
# carry VAT, which the tool does not compute: the line stays without a number.
LOST_TEXT = ("Kleinunternehmerregelung entfallen: Betriebseinnahmen gehören in die Zeilen 15–17 statt 12, "
             "mit dem Steuerberater klären")
# § 11 Abs. 2 Satz 2 EStG, named in the Anleitung to the Umsatzsteuer line: a regularly recurring
# payment made within ten days after the turn of the year may belong to the previous year.
TEN_DAY_LAST = "01-10"


@dataclass(frozen=True)
class FormLine:
    key: str
    side: str          # income or expense
    label: str         # short name of the line key, independent of the form year
    number: int | None  # Zeile on the form of the year; None without a verified form
    text: str          # line text as printed on the form, or the label without a form


@dataclass
class Document:
    """One document as it counts in a line."""

    source: str        # invoices or expenses
    id: int
    day: str           # payment date (booking date for expenses)
    label: str         # invoice number or vendor and number
    category: str
    cents: int         # what counts in the line
    paid_cents: int    # the amount on the document
    fallback: bool = False  # category unknown to the mapping


@dataclass
class Line:
    line: FormLine
    cents: int = 0
    documents: list[Document] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.documents)

    @property
    def fallback_count(self) -> int:
        return sum(1 for d in self.documents if d.fallback)


@dataclass
class YearLines:
    year: str
    form: dict | None          # the form year's data, None if the program has none for the year
    mapping_version: str
    lines: list[Line]          # every line with at least one document, income lines first
    unmapped: list[str]        # categories that went to the fallback line
    notes: dict
    cash: dict                 # expenses.cash_summary of the year
    problems: list[str]        # reconciliation differences; empty when the lines add up
    small_business_lost: str = ""  # why § 19 UStG does not apply in the year; empty if it does
    hints: list[str] = field(default_factory=list)  # non-blocking, e.g. the 10-day rule

    def side(self, side: str) -> list[Line]:
        return [line for line in self.lines if line.line.side == side]

    def total(self, side: str) -> int:
        return sum(line.cents for line in self.side(side))

    def line(self, key: str) -> Line | None:
        return next((line for line in self.lines if line.line.key == key), None)


@lru_cache(maxsize=1)
def load(path: Path = DATA_PATH) -> dict:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    _validate(data)
    return data


def _validate(data: dict) -> None:
    keys = data["keys"]
    for name in ("income", "refunds", "fallback"):
        if data["rules"][name] not in keys:
            raise ValueError(f"euer_zeilen.toml: rules.{name} names an unknown key")
    for category, key in data["categories"].items():
        if key not in keys or keys[key]["side"] != EXPENSE:
            raise ValueError(f"euer_zeilen.toml: category {category!r} maps to {key!r}, not an expense key")
        if category != normalise(category):
            raise ValueError(f"euer_zeilen.toml: category {category!r} must be written in lower case")
    for year, form in data["forms"].items():
        numbers = [entry["line"] for entry in form["lines"].values()]
        if len(numbers) != len(set(numbers)):
            raise ValueError(f"euer_zeilen.toml: form {year} uses a line number twice")
        for key in form["lines"]:
            if key not in keys:
                raise ValueError(f"euer_zeilen.toml: form {year} has unknown key {key!r}")
        # The keys every year's documents can land in must have a line, or the sums would not add up.
        for name in ("income", "refunds", "fallback"):
            if data["rules"][name] not in form["lines"]:
                raise ValueError(f"euer_zeilen.toml: form {year} lacks the line for rules.{name}")


def normalise(category: str) -> str:
    return " ".join((category or "").split()).casefold()


def mapping_version() -> str:
    return load()["version"]


def form_for(year: str) -> dict | None:
    """The form data of a tax year. Never another year's: line numbers change between years."""
    return load()["forms"].get(str(year))


def category_key(category: str) -> tuple[str, bool]:
    """The line key of an expense category and whether it is the fallback for an unknown one."""
    data = load()
    key = data["categories"].get(normalise(category))
    if key is None:
        return data["rules"]["fallback"], True
    return key, False


def form_line(key: str, form: dict | None) -> FormLine:
    meta = load()["keys"][key]
    entry = (form or {}).get("lines", {}).get(key)
    if entry is None:
        return FormLine(key, meta["side"], meta["label"], None, meta["label"])
    return FormLine(key, meta["side"], meta["label"], entry["line"], entry["text"])


def _documents(conn: sqlite3.Connection, year: str) -> list[tuple[str, Document]]:
    """(line key, document) for every document counting in the year, same rules as cash_summary."""
    rules = load()["rules"]
    found: list[tuple[str, Document]] = []
    for r in conn.execute(
            "SELECT id, number, kind, paid_date, amount_cents FROM invoices WHERE paid_date IS NOT NULL"
            " AND substr(paid_date, 1, 4) = ? AND ((kind = '' AND status IN ('paid', 'cancelled'))"
            " OR (kind = ? AND status = 'paid')) ORDER BY paid_date, number", (year, CANCELLATION)):
        refund = r["kind"] == CANCELLATION
        key = rules["refunds"] if refund else rules["income"]
        cents = r["amount_cents"]
        # A refund is negative on the Stornorechnung: it lowers an income line, and counts as a
        # positive amount in an expense line.
        if refund and load()["keys"][key]["side"] == EXPENSE:
            cents = -cents
        found.append((key, Document("invoices", r["id"], r["paid_date"],
                                    ("Stornorechnung " if refund else "Rechnung ") + r["number"],
                                    "", cents, r["amount_cents"])))
    booked = expenses.booking_date_sql()
    for r in conn.execute(
            f"SELECT id, vendor, invoice_number, category, amount_cents, business_percent, {booked} AS booked_on"
            f" FROM expenses WHERE status = 'paid' AND treatment = '' AND substr({booked}, 1, 4) = ?"
            " ORDER BY booked_on, id", (year,)):
        key, fallback = category_key(r["category"])
        label = " ".join(p for p in (r["vendor"] or f"Beleg {r['id']}", r["invoice_number"] or "") if p)
        found.append((key, Document("expenses", r["id"], r["booked_on"], label, r["category"] or "",
                                    expenses.deductible_cents(r["amount_cents"], r["business_percent"]),
                                    r["amount_cents"] or 0, fallback)))
    return found


def _notes(conn: sqlite3.Connection, year: str, cash: dict) -> dict:
    booked = expenses.booking_date_sql()
    assets_count = conn.execute(
        f"SELECT COUNT(*) FROM expenses WHERE status = 'paid' AND treatment = ? AND substr({booked}, 1, 4) = ?",
        (expenses.ASSET, year)).fetchone()[0]
    mixed_count = conn.execute(
        f"SELECT COUNT(*) FROM expenses WHERE status = 'paid' AND business_percent IS NOT NULL"
        f" AND substr({booked}, 1, 4) = ?", (year,)).fetchone()[0]
    external = conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0), COUNT(*) FROM external_receipts WHERE substr(received_on, 1, 4) = ?",
        (year,)).fetchone()
    return {
        "assets_cents": cash["assets"], "assets_count": assets_count,
        "private_cents": cash["private"], "mixed_count": mixed_count,
        "external_cents": external[0], "external_count": external[1],
        "reverse_charge": cash["reverse_charge"],
    }


def reconcile(result: YearLines) -> list[str]:
    """Differences between the lines and cash_summary, as German sentences; empty if none."""
    cash = result.cash
    keys = load()["keys"]
    refunds_side = keys[load()["rules"]["refunds"]]["side"]
    want_income = cash["income"] - (cash["refunds"] if refunds_side == INCOME else 0)
    want_expense = cash["expenses"] + (cash["refunds"] if refunds_side == EXPENSE else 0)
    problems = []
    if result.total(INCOME) != want_income:
        problems.append(f"Einnahmenzeilen {result.total(INCOME)} Cent, Übersicht {want_income} Cent")
    if result.total(EXPENSE) != want_expense:
        problems.append(f"Ausgabenzeilen {result.total(EXPENSE)} Cent, Übersicht {want_expense} Cent")
    if result.total(INCOME) - result.total(EXPENSE) != cash["surplus_before_afa"]:
        problems.append("Überschuss aus den Zeilen weicht vom Überschuss vor AfA der Übersicht ab")
    return problems


def _small_business_lost(conn: sqlite3.Connection, year: str, founding_year: int | None) -> str:
    st = turnover.status(conn, founding_year, int(year))
    if st.lost_by_previous_year:
        return f"Umsatz des Vorjahres {turnover.eur(st.previous_year)} über {turnover.eur(turnover.PREVIOUS_YEAR_LIMIT_CENTS)}"
    if st.lost:
        return f"Umsatz {turnover.eur(st.received)} über der Grenze von {turnover.eur(st.limit)}"
    return ""


def _ten_day_hints(lines: list[Line]) -> list[str]:
    hints = []
    for line in lines:
        if line.line.key != "umsatzsteuer":
            continue
        for doc in line.documents:
            if doc.day[5:10] <= TEN_DAY_LAST:
                hints.append(f"{doc.label} wurde am {doc.day[8:10]}.{doc.day[5:7]}.{doc.day[:4]} gezahlt. Ist es eine "
                             "Umsatzsteuer-Vorauszahlung für das Vorjahr, die um den Jahreswechsel fällig war, gehört "
                             "sie nach § 11 Abs. 2 Satz 2 EStG (10-Tages-Zeitraum) ins Vorjahr; mit dem Steuerberater "
                             "klären.")
    return hints


def year_lines(conn: sqlite3.Connection, year: str, founding_year: int | None = None) -> YearLines:
    """`founding_year` as in the settings: it decides which § 19 limit applies."""
    year = f"{int(year):04d}"
    form = form_for(year)
    by_key: dict[str, Line] = {}
    unmapped: set[str] = set()
    for key, doc in _documents(conn, year):
        line = by_key.setdefault(key, Line(form_line(key, form)))
        line.cents += doc.cents
        line.documents.append(doc)
        if doc.fallback:
            unmapped.add(doc.category.strip() or "(ohne Kategorie)")
    order = list(load()["keys"])
    lines = sorted(by_key.values(), key=lambda line: (
        line.line.side != INCOME,
        line.line.number if line.line.number is not None else 10_000 + order.index(line.line.key)))
    cash = expenses.cash_summary(conn, year)
    result = YearLines(year, form, mapping_version(), lines, sorted(unmapped, key=str.casefold),
                       _notes(conn, year, cash), cash, [])
    result.small_business_lost = _small_business_lost(conn, year, founding_year)
    if result.small_business_lost:
        for line in result.side(INCOME):
            line.line = FormLine(line.line.key, INCOME, line.line.label, None, LOST_TEXT)
    result.hints = _ten_day_hints(result.lines)
    result.problems = reconcile(result)
    return result

