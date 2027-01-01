"""Outgoing e-invoices: UN/CEFACT CII XML (EN 16931) for an invoice of a Kleinunternehmer.

Built in step 1 of docs/EINVOICE-ISSUE.md; step 2 embeds it in the PDF (pdfa.py). The XML is the
Factur-X / ZUGFeRD "EN 16931" profile; with a buyer reference (Leitweg-ID) it carries the
XRechnung guideline ID and the fields the XRechnung CIUS requires. Standard library only, and
deterministic: the same record always gives the same bytes, so the XML can be rebuilt from the
immutable `payload_json` of an invoice (`from_payload`).

§ 19 UStG is encoded as validated in the spike: VAT category E at rate 0 with the exemption reason
as text (BT-120, no VATEX code exists for it), the printed § 34a note as a BT-22 note with subject
code REG, the Steuernummer as BT-32 (scheme FC) and, without a USt-IdNr, repeated as seller
identifier BT-29 (BR-CO-26). A Stornorechnung is type 384 with a reference to the original (BG-3)
and its positions at quantity -1, since BR-27 forbids a negative price.

Receiving e-invoices is `einvoice.py`; this module only writes.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, fields
from datetime import date
from decimal import Decimal

from .pdf import SMALL_BUSINESS_NOTE, Cancellation, InvoiceData, LineItem, Sender, format_amount, format_date

# Switched on with build step 2, which archives the XML and the hybrid PDF. The `einvoice` column
# of an invoice is immutable and tied to its archived XML (migration 16), so a row can never claim
# an e-invoice without it. Off refuses every new e-invoice (form, issue_invoice, cancel_invoice).
ISSUING_ENABLED = True

RSM = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
RAM = "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
UDT = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"
QDT = "urn:un:unece:uncefact:data:standard:QualifiedDataType:100"
NSMAP = {"rsm": RSM, "ram": RAM, "udt": UDT, "qdt": QDT}
for _prefix, _uri in NSMAP.items():
    ET.register_namespace(_prefix, _uri)

EN16931 = "en16931"
XRECHNUNG = "xrechnung"
# BT-24. The plain EN 16931 ID is the ZUGFeRD 2.x / Factur-X "EN 16931" (COMFORT) profile; the
# XRechnung ID adds the German CIUS rules (BR-DE-*), which the KoSIT configuration checks.
GUIDELINES = {
    EN16931: "urn:cen.eu:en16931:2017",
    XRECHNUNG: "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0",
}
PROFILE_NAMES = {EN16931: "ZUGFeRD (EN 16931)", XRECHNUNG: "XRechnung"}
# BT-23, recommended by XRechnung (Peppol billing process).
PROCESS = "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"

# § 19 UStG: VAT category E (exempt), rate 0, tax 0, with the reason as text (BT-120). There is no
# VATEX code for § 19, so BT-121 stays empty (see the design note).
VAT_CATEGORY = "E"
# Wording from the XRechnung 3.0.2 specification, section 13.3, which also puts it into BT-33.
EXEMPTION_REASON = "Kein Ausweis von Umsatzsteuer, da Kleinunternehmer gemäß § 19 UStG"

# ISO 3166-1 alpha-2, plus XI (Northern Ireland) and 1A (Kosovo) of the EN 16931 country code list.
COUNTRIES = frozenset("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT
BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH
ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT
HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS
LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI
NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG
SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG
UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW XI 1A
""".split())

EMAIL_RE = re.compile(r"[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[^@\s<>\"',;]+")
PHONE_RE = re.compile(r"\+?[0-9][0-9 ()/.\-]{4,29}")
VAT_ID_RE = re.compile(r"[A-Z]{2}[0-9A-Z+*.]{2,12}")
DE_VAT_ID_RE = re.compile(r"DE[0-9]{9}")
# A Leitweg-ID: Grobadressierung, optional Feinadressierung, two check digits (KoSIT Leitweg-ID
# 2.0). Matched after removing spaces and upper-casing.
LEITWEG_RE = re.compile(r"([0-9]{2,12})(?:-([0-9A-Z]{1,30}))?-([0-9]{2})")
# Characters XML 1.0 cannot carry (tab, LF and CR are allowed). A value containing one would make
# the document not well-formed. archive._clean refuses them in the form already.
INVALID_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


class EInvoiceError(ValueError):
    """Input that cannot become a valid e-invoice; the message is shown to the user."""


@dataclass(frozen=True)
class Options:
    """What the e-invoice needs beyond the printed invoice, as entered per invoice and stored in
    `payload_json["einvoice"]`. The service period is kept as dates, since the printed text is
    free text."""

    profile: str                       # EN16931 or XRECHNUNG, also the `einvoice` column
    service_from: date                 # BT-72, or BT-73 with service_to
    service_to: date | None = None     # BT-74
    buyer_country: str = "DE"          # BT-55
    leitweg_id: str = ""               # BT-10, public buyers; makes it an XRechnung (BR-DE-15)
    order_reference: str = ""          # BT-13, the customer's order number or reference
    buyer_email: str = ""              # BT-49, XRechnung (PEPPOL-EN16931-R010)
    refund: bool = False               # Stornorechnung only: the original was paid
    exemption_reason: str = EXEMPTION_REASON  # BT-120 as written into this invoice

    def to_payload(self) -> dict:
        out = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in asdict(self).items()}
        out["service_to"] = out["service_to"] or ""
        return out

    @classmethod
    def from_payload(cls, raw: dict) -> Options:
        return cls(
            profile=raw["profile"],
            service_from=date.fromisoformat(raw["service_from"]),
            service_to=date.fromisoformat(raw["service_to"]) if raw.get("service_to") else None,
            buyer_country=raw.get("buyer_country") or "DE",
            leitweg_id=raw.get("leitweg_id") or "",
            order_reference=raw.get("order_reference") or "",
            buyer_email=raw.get("buyer_email") or "",
            refund=bool(raw.get("refund")),
            exemption_reason=raw.get("exemption_reason") or EXEMPTION_REASON,
        )


# ── Input checks ───────────────────────────────────────────────────────────

def _one_line(value: str | None) -> str:
    return " ".join((value or "").split())


def parse_country(value: str | None, label: str) -> str:
    country = _one_line(value).upper() or "DE"
    if country not in COUNTRIES:
        raise EInvoiceError(f"{label}: „{country}“ ist kein Ländercode nach ISO 3166 (z. B. DE, AT, CH).")
    return country


def parse_email(value: str | None, label: str, required: bool = False) -> str:
    email = _one_line(value)
    if not email:
        if required:
            raise EInvoiceError(f"{label} fehlt.")
        return ""
    if len(email) > 200 or not EMAIL_RE.fullmatch(email):
        raise EInvoiceError(f"{label} ist keine gültige E-Mail-Adresse.")
    return email


def leitweg_check_digits(coarse: str, fine: str) -> int:
    """ISO 7064 MOD 97-10 over Grob- and Feinadressierung, letters counted as 10 to 35."""
    digits = "".join(str(int(c, 36)) for c in (coarse + fine).upper())
    return 98 - int(digits + "00") % 97


# Hyphens a copied Leitweg-ID may carry instead of "-" (some published lists use U+2010).
_HYPHENS = str.maketrans({c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2212"})


def parse_leitweg_id(value: str | None, confirmed: bool = False) -> str:
    """A Leitweg-ID as the public buyer gives it, with or without Feinadressierung
    (04011000-12345-03, 04011000-45), spaces removed, hyphens unified, letters upper-cased,
    check digits verified.

    KoSIT Leitweg-ID Formatspezifikation 2.0.2 (28.07.2021), 2.4: the check digits are ISO/IEC
    7064 MOD 97-10 over Grob- and Feinadressierung without hyphens. The rule is confirmed on real
    published three-part IDs (Freiburg, München, NRW list); a wrong one is refused. For an ID
    without Feinadressierung the spec gives no example and none was found published, so there a
    mismatch is a warning the user can override (`confirmed`, see `leitweg_warning`)."""
    lid = "".join((value or "").split()).upper().translate(_HYPHENS)
    if not lid:
        return ""
    m = LEITWEG_RE.fullmatch(lid)
    if not m:
        raise EInvoiceError(f"„{lid[:60]}“ ist keine gültige Leitweg-ID (Aufbau z. B. 04011000-12345-03). "
                            "Eine Bestellnummer gehört in „Bestellnummer / Referenz des Kunden“.")
    if leitweg_check_digits(m.group(1), m.group(2) or "") != int(m.group(3)):
        if m.group(2):
            raise EInvoiceError(f"Leitweg-ID „{lid}“: die Prüfziffer stimmt nicht. Bitte die Angabe des "
                                "Auftraggebers prüfen.")
        if not confirmed:
            raise EInvoiceError(f"{leitweg_warning(lid)} Bitte die Angabe des Auftraggebers prüfen. Stimmt "
                                "sie so, „Leitweg-ID trotzdem verwenden“ ankreuzen.")
    return lid


def leitweg_warning(lid: str) -> str | None:
    """Why a Leitweg-ID without Feinadressierung is doubtful (its check digits do not match), or
    None. Only ever true for an ID the user confirmed in the form."""
    m = LEITWEG_RE.fullmatch(lid)
    if m and not m.group(2) and leitweg_check_digits(m.group(1), "") != int(m.group(3)):
        return (f"Leitweg-ID „{lid}“: die Prüfziffer passt nicht zur Berechnung nach der "
                "Leitweg-ID-Formatspezifikation (ISO 7064 MOD 97-10).")
    return None


def parse_order_reference(value: str | None) -> str:
    ref = _one_line(value)
    # 70: the most that can fit the row on the PDF (pdf.reference_size measures the real width).
    if len(ref) > 70:
        raise EInvoiceError("Bestellnummer / Referenz des Kunden ist zu lang (max. 70 Zeichen).")
    if INVALID_XML_CHARS.search(ref):
        raise EInvoiceError("Bestellnummer / Referenz des Kunden enthält unzulässige Steuerzeichen.")
    return ref


def split_city(city: str, country: str = "DE") -> tuple[str, str]:
    """The app keeps postcode and city in one field: '12345 Musterstadt' -> ('12345',
    'Musterstadt'). A German postcode has five digits; elsewhere the first word with a digit counts
    as postcode ('1010 Wien'). Without one the whole text is the city."""
    if country == "DE":
        m = re.fullmatch(r"\s*(\d{5})\s+(.+?)\s*", city)
    else:
        # The postcode comes first in most of Europe ('1010 Wien', 'L-1234 Luxembourg'); a first
        # word without a digit ('Dublin 2') means no postcode is recognised.
        m = re.fullmatch(r"\s*((?=\S*\d)[0-9A-Za-z-]{2,10})\s+(.+?)\s*", city)
    return (m.group(1), m.group(2)) if m else ("", city.strip())


def sender_problems(sender: Sender, profile: str) -> list[str]:
    """What config/sender.toml lacks for an e-invoice of this profile, as readable messages."""
    problems = []
    if sender.country not in COUNTRIES:
        problems.append(f"Ländercode „{sender.country}“ ist ungültig (country).")
    if not split_city(sender.city, sender.country)[0]:
        problems.append("PLZ und Ort müssen als „12345 Ort“ angegeben sein (city).")
    if not EMAIL_RE.fullmatch(sender.email):
        problems.append("Die E-Mail-Adresse ist ungültig (email).")
    if profile == XRECHNUNG and not sender.phone:
        problems.append("Für eine XRechnung ist eine Telefonnummer nötig (phone).")
    return problems


def check_sender(sender: Sender, profile: str) -> None:
    problems = sender_problems(sender, profile)
    if problems:
        raise EInvoiceError("Absenderdaten für die E-Rechnung unvollständig (config/sender.toml): "
                            + " ".join(problems))


def parse_form(form, customer_city: str, service_from: date, service_to: date | None) -> Options | None:
    """The e-invoice fields of the new-invoice form: None unless "E-Rechnung" is ticked. With a
    Leitweg-ID the profile is XRechnung, which also needs the buyer's e-mail address. The
    sender data is checked when the invoice is issued (`check_sender`)."""
    if not form.get("einvoice"):
        return None
    if not ISSUING_ENABLED:
        raise EInvoiceError("E-Rechnungen können noch nicht erzeugt werden.")
    country = parse_country(form.get("buyer_country"), "Land des Kunden")
    leitweg_id = parse_leitweg_id(form.get("leitweg_id"), confirmed=bool(form.get("leitweg_confirm")))
    order_reference = parse_order_reference(form.get("order_reference"))
    profile = XRECHNUNG if leitweg_id else EN16931
    email = parse_email(form.get("buyer_email"), "E-Mail-Adresse des Kunden")
    if profile == XRECHNUNG and not email:
        raise EInvoiceError("Für eine XRechnung ist die E-Mail-Adresse des Kunden nötig.")
    # A postcode is required by XRechnung (BR-DE-9) and expected for every German address; for
    # other countries EN 16931 leaves it optional.
    if (profile == XRECHNUNG or country == "DE") and not split_city(customer_city, country)[0]:
        raise EInvoiceError(("Für eine XRechnung" if profile == XRECHNUNG else "Für eine E-Rechnung")
                            + " muss „PLZ und Ort“ des Kunden mit Postleitzahl angegeben sein"
                            + (" (z. B. „24103 Kiel“)." if country == "DE" else " (z. B. „1010 Wien“)."))
    return Options(profile=profile, service_from=service_from,
                   service_to=service_to if service_to and service_to != service_from else None,
                   buyer_country=country, leitweg_id=leitweg_id, order_reference=order_reference,
                   buyer_email=email)


# ── XML ───────────────────────────────────────────────────────────────────

def _el(parent, tag: str, text: str | None = None, **attrib) -> ET.Element:
    for value in (text or "", *attrib.values()):
        if INVALID_XML_CHARS.search(value):
            raise EInvoiceError(f"Unzulässiges Steuerzeichen in {tag.split(':')[1]}: {value[:40]!r}")
    ns, name = tag.split(":")
    el = ET.SubElement(parent, f"{{{NSMAP[ns]}}}{name}", attrib)
    if text is not None:
        el.text = text
    return el


def _date(parent, tag: str, d: date, qualified: bool = False) -> None:
    wrapper = _el(parent, tag)
    _el(wrapper, "qdt:DateTimeString" if qualified else "udt:DateTimeString", d.strftime("%Y%m%d"),
        format="102")


def _amount(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01")))


def _address(party, street: str, city: str, country: str) -> None:
    postcode, city_name = split_city(city, country)
    addr = _el(party, "ram:PostalTradeAddress")
    if postcode:
        _el(addr, "ram:PostcodeCode", postcode)                             # BT-38 / BT-53
    _el(addr, "ram:LineOne", street)                                        # BT-35 / BT-50
    _el(addr, "ram:CityName", city_name)                                    # BT-37 / BT-52
    _el(addr, "ram:CountryID", country)                                     # BT-40 / BT-55


def payment_terms(data: InvoiceData, cancellation: Cancellation | None = None) -> str:
    """BT-20 in the words of the PDF: its "Zahlungsziel" line, or for a Stornorechnung its
    closing note. Zero days reads as due at once rather than "0 Tage netto"."""
    if cancellation:
        if cancellation.refund:
            return f"Der Betrag von {format_amount(abs(data.amount))} wird erstattet."
        return f"Die Rechnung Nr. {cancellation.original_number} ist damit gegenstandslos."
    if data.payment_days == 0:
        return f"Sofort fällig, ohne Abzug, am {format_date(data.due_date)}"
    return f"{data.payment_days} Tage netto, fällig bis {format_date(data.due_date)}"


def build(data: InvoiceData, sender: Sender, options: Options, cancellation: Cancellation | None = None,
          note: str = SMALL_BUSINESS_NOTE) -> bytes:
    """CII for an invoice, or with `cancellation` for its Stornorechnung (type 384, the amounts
    negative as in the app). `note` is the § 19 note as printed on the PDF."""
    root = ET.Element(f"{{{RSM}}}CrossIndustryInvoice")
    ctx = _el(root, "rsm:ExchangedDocumentContext")
    _el(_el(ctx, "ram:BusinessProcessSpecifiedDocumentContextParameter"), "ram:ID", PROCESS)       # BT-23
    _el(_el(ctx, "ram:GuidelineSpecifiedDocumentContextParameter"), "ram:ID", GUIDELINES[options.profile])  # BT-24

    doc = _el(root, "rsm:ExchangedDocument")
    _el(doc, "ram:ID", data.number)                                         # BT-1
    _el(doc, "ram:TypeCode", "384" if cancellation else "380")              # BT-3
    _date(doc, "ram:IssueDateTime", data.issue_date)                        # BT-2
    if cancellation:
        _el(_el(doc, "ram:IncludedNote"), "ram:Content", cancellation.reference)  # BT-22
    n = _el(doc, "ram:IncludedNote")
    _el(n, "ram:Content", note)                                             # BT-22, § 34a Nr. 5 UStDV
    _el(n, "ram:SubjectCode", "REG")                                        # BT-21, regulatory info

    tx = _el(root, "rsm:SupplyChainTradeTransaction")
    total = Decimal(0)
    for i, item in enumerate(data.items, start=1):
        total += item.amount
        line = _el(tx, "ram:IncludedSupplyChainTradeLineItem")
        _el(_el(line, "ram:AssociatedDocumentLineDocument"), "ram:LineID", str(i))  # BT-126
        product = _el(line, "ram:SpecifiedTradeProduct")
        _el(product, "ram:Name", item.title)                                # BT-153
        if item.description:
            _el(product, "ram:Description", item.description)               # BT-154
        # BR-27: the net price must not be negative, so a negative position (Stornorechnung) is
        # quantity -1 at the positive price.
        agreement = _el(line, "ram:SpecifiedLineTradeAgreement")
        _el(_el(agreement, "ram:NetPriceProductTradePrice"), "ram:ChargeAmount", _amount(abs(item.amount)))  # BT-146
        _el(_el(line, "ram:SpecifiedLineTradeDelivery"), "ram:BilledQuantity",
            "-1" if item.amount < 0 else "1", unitCode="C62")               # BT-129, BT-130
        settle = _el(line, "ram:SpecifiedLineTradeSettlement")
        tax = _el(settle, "ram:ApplicableTradeTax")
        _el(tax, "ram:TypeCode", "VAT")
        _el(tax, "ram:CategoryCode", VAT_CATEGORY)                          # BT-151
        _el(tax, "ram:RateApplicablePercent", "0")                          # BT-152
        _el(_el(settle, "ram:SpecifiedTradeSettlementLineMonetarySummation"),
            "ram:LineTotalAmount", _amount(item.amount))                    # BT-131

    agreement = _el(tx, "ram:ApplicableHeaderTradeAgreement")
    if options.leitweg_id:
        _el(agreement, "ram:BuyerReference", options.leitweg_id)             # BT-10
    seller = _el(agreement, "ram:SellerTradeParty")
    # BR-CO-26 wants BT-29, BT-30 or BT-31; the Steuernummer as BT-32 does not count. Without a
    # USt-IdNr the FeRD § 19 sample repeats the Steuernummer as seller identifier BT-29.
    _el(seller, "ram:ID", sender.vat_id or sender.tax_number)                # BT-29
    _el(seller, "ram:Name", sender.name)                                     # BT-27
    _el(seller, "ram:Description", options.exemption_reason)                 # BT-33
    contact = _el(seller, "ram:DefinedTradeContact")                         # BG-6
    _el(contact, "ram:PersonName", sender.account_holder)                    # BT-41
    if sender.phone:
        _el(_el(contact, "ram:TelephoneUniversalCommunication"), "ram:CompleteNumber", sender.phone)  # BT-42
    _el(_el(contact, "ram:EmailURIUniversalCommunication"), "ram:URIID", sender.email)  # BT-43
    _address(seller, sender.street, sender.city, sender.country)             # BG-5
    _el(_el(seller, "ram:URIUniversalCommunication"), "ram:URIID", sender.email, schemeID="EM")  # BT-34
    if sender.vat_id:
        _el(_el(seller, "ram:SpecifiedTaxRegistration"), "ram:ID", sender.vat_id, schemeID="VA")  # BT-31
    _el(_el(seller, "ram:SpecifiedTaxRegistration"), "ram:ID", sender.tax_number, schemeID="FC")  # BT-32
    buyer = _el(agreement, "ram:BuyerTradeParty")
    _el(buyer, "ram:Name", data.customer_name)                               # BT-44
    _address(buyer, data.customer_street, data.customer_city, options.buyer_country)  # BG-8
    if options.buyer_email:
        _el(_el(buyer, "ram:URIUniversalCommunication"), "ram:URIID", options.buyer_email, schemeID="EM")  # BT-49
    if options.order_reference:
        _el(_el(agreement, "ram:BuyerOrderReferencedDocument"), "ram:IssuerAssignedID",
            options.order_reference)                                         # BT-13

    delivery = _el(tx, "ram:ApplicableHeaderTradeDelivery")
    # BT-72 is the service date, or with a period (BG-14 below) its last day, so the delivery
    # element is never empty (PEPPOL-EN16931-R008).
    _date(_el(delivery, "ram:ActualDeliverySupplyChainEvent"), "ram:OccurrenceDateTime",
          options.service_to or options.service_from)                        # BT-72

    settlement = _el(tx, "ram:ApplicableHeaderTradeSettlement")
    _el(settlement, "ram:InvoiceCurrencyCode", "EUR")                        # BT-5
    means = _el(settlement, "ram:SpecifiedTradeSettlementPaymentMeans")      # BG-16, XRechnung BR-DE-1
    if cancellation:
        # The buyer's IBAN for a refund is unknown: "instrument not defined".
        _el(means, "ram:TypeCode", "1")                                      # BT-81
    else:
        _el(means, "ram:TypeCode", "58")                                     # BT-81, SEPA credit transfer
        account = _el(means, "ram:PayeePartyCreditorFinancialAccount")
        _el(account, "ram:IBANID", sender.iban.replace(" ", ""))             # BT-84
        _el(account, "ram:AccountName", sender.account_holder)               # BT-85
        _el(_el(means, "ram:PayeeSpecifiedCreditorFinancialInstitution"), "ram:BICID", sender.bic)  # BT-86
    tax = _el(settlement, "ram:ApplicableTradeTax")                          # BG-23
    _el(tax, "ram:CalculatedAmount", "0.00")                                 # BT-117
    _el(tax, "ram:TypeCode", "VAT")
    _el(tax, "ram:ExemptionReason", options.exemption_reason)                # BT-120
    _el(tax, "ram:BasisAmount", _amount(total))                              # BT-116
    _el(tax, "ram:CategoryCode", VAT_CATEGORY)                               # BT-118
    _el(tax, "ram:RateApplicablePercent", "0")                               # BT-119
    if options.service_to is not None:
        billing = _el(settlement, "ram:BillingSpecifiedPeriod")              # BG-14
        _date(billing, "ram:StartDateTime", options.service_from)            # BT-73
        _date(billing, "ram:EndDateTime", options.service_to)                # BT-74
    terms = _el(settlement, "ram:SpecifiedTradePaymentTerms")
    _el(terms, "ram:Description", payment_terms(data, cancellation))        # BT-20
    if not cancellation:
        _date(terms, "ram:DueDateDateTime", data.due_date)                   # BT-9
    sums = _el(settlement, "ram:SpecifiedTradeSettlementHeaderMonetarySummation")  # BG-22
    _el(sums, "ram:LineTotalAmount", _amount(total))                         # BT-106
    _el(sums, "ram:TaxBasisTotalAmount", _amount(total))                     # BT-109
    _el(sums, "ram:TaxTotalAmount", "0.00", currencyID="EUR")                # BT-110
    _el(sums, "ram:GrandTotalAmount", _amount(total))                        # BT-112
    _el(sums, "ram:DuePayableAmount", _amount(total))                        # BT-115
    if cancellation:
        ref = _el(settlement, "ram:InvoiceReferencedDocument")               # BG-3
        _el(ref, "ram:IssuerAssignedID", cancellation.original_number)       # BT-25
        _date(ref, "ram:FormattedIssueDateTime", cancellation.original_date, qualified=True)  # BT-26

    ET.indent(root)
    return ET.tostring(root, encoding="UTF-8", xml_declaration=True)


def from_payload(payload: dict) -> bytes | None:
    """Rebuild the XML of a recorded invoice from its `payload_json` (parsed), or None if the
    invoice is no e-invoice. Everything comes from the snapshot taken when it was issued: the
    invoice data, the sender, the printed texts and the e-invoice options."""
    if not payload.get("einvoice"):
        return None
    options = Options.from_payload(payload["einvoice"])
    inv = payload["invoice"]
    data = InvoiceData(
        number=inv["number"],
        issue_date=date.fromisoformat(inv["issue_date"]),
        service_date=inv["service_date"],
        due_date=date.fromisoformat(inv["due_date"]),
        payment_days=int(inv["payment_days"]),
        customer_name=inv["customer_name"],
        customer_street=inv["customer_street"],
        customer_city=inv["customer_city"],
        items=tuple(LineItem(i["title"], i["description"], Decimal(i["amount"])) for i in inv["items"]),
    )
    known = {f.name for f in fields(Sender)}
    sender = Sender(**{k: v for k, v in payload["sender"].items() if k in known})
    texts = payload.get("texts") or {}
    note = texts.get("small_business_note") or SMALL_BUSINESS_NOTE
    cancellation = None
    if payload.get("cancels"):
        cancels = payload["cancels"]
        cancellation = Cancellation(original_number=cancels["number"],
                                    original_date=date.fromisoformat(cancels["issue_date"]),
                                    refund=options.refund, small_business_note=note)
    return build(data, sender, options, cancellation=cancellation, note=note)
