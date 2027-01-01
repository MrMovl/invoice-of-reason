"""ZUGFeRD / Factur-X hybrid: the invoice PDF as PDF/A-3b with its e-invoice XML embedded.

Build step 2 of docs/EINVOICE-ISSUE.md, the spike's pikepdf way. `pdf.render_invoice` draws the
invoice as for every other invoice; `make_hybrid` then post-processes those bytes with pikepdf
(qpdf): XMP metadata with the PDF/A-3b identification and the Factur-X extension schema, an sRGB
output intent, and the XML as an associated file. reportlab is not patched, so plain PDFs keep
their bytes, and nothing global changes (gunicorn runs several threads).

The output is deterministic: the same PDF and XML always give the same bytes (reportlab's
`invariant=1` fixes the dates, `deterministic_id` the file ID).

AFRelationship is `Alternative`: the Factur-X 1.0 / ZUGFeRD 2.x specification asks for `Data`
only in the MINIMUM and BASIC WL profiles, which are no invoices; from BASIC on, including EN 16931
and XRECHNUNG, the XML is an equivalent representation of the invoice. Checked with Mustang and
veraPDF (docs/EINVOICE-ISSUE.md).
"""

from __future__ import annotations

import io
from pathlib import Path
from xml.sax.saxutils import escape

from .einvoice_out import XRECHNUNG, EInvoiceError

ICC_PATH = Path(__file__).parent / "icc" / "sRGB.icc"  # Debian colord-data 1.4.7, CC0-1.0
OUTPUT_CONDITION = "sRGB IEC61966-2.1"
FX_NS = "urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#"
# The XMP version of the Factur-X / ZUGFeRD 2.x schema; the same for all 2.x releases.
FX_VERSION = "1.0"
FX_PROPERTIES = (
    ("DocumentFileName", "The name of the embedded XML document"),
    ("DocumentType", "The type of the hybrid document in capital letters, e.g. INVOICE or ORDER"),
    ("Version", "The actual version of the standard applying to the embedded XML document"),
    ("ConformanceLevel", "The conformance level of the embedded XML document"),
)


def xml_name(profile: str) -> tuple[str, str]:
    """Attachment file name and fx:ConformanceLevel for an e-invoice profile."""
    return ("xrechnung.xml", "XRECHNUNG") if profile == XRECHNUNG else ("factur-x.xml", "EN 16931")


def pdf_date_to_iso(value: str) -> str:
    """"D:20000101000000+00'00'" -> "2000-01-01T00:00:00+00:00" (XMP wants ISO 8601)."""
    v = value.removeprefix("D:")
    tz = v[14:].replace("'", "") or "Z"
    if tz == "Z":
        tz = "+00:00"
    elif len(tz) == 5:
        tz = f"{tz[:3]}:{tz[3:]}"
    return f"{v[0:4]}-{v[4:6]}-{v[6:8]}T{v[8:10]}:{v[10:12]}:{v[12:14]}{tz}"


def xmp_packet(info: dict[str, str], created: str, filename: str, level: str) -> bytes:
    """XMP for PDF/A-3b plus the Factur-X fields and their PDF/A extension schema (PDF/A requires
    one for every property outside the standard schemas). The values repeat the Info dictionary,
    which PDF/A requires to agree with the XMP."""
    e = escape
    properties = "".join(
        f'     <rdf:li rdf:parseType="Resource"><pdfaProperty:name>{name}</pdfaProperty:name>'
        f"<pdfaProperty:valueType>Text</pdfaProperty:valueType><pdfaProperty:category>external"
        f"</pdfaProperty:category><pdfaProperty:description>{desc}</pdfaProperty:description></rdf:li>\n"
        for name, desc in FX_PROPERTIES)
    return f"""<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:pdfaid="http://www.aiim.org/pdfa/ns/id/">
   <pdfaid:part>3</pdfaid:part>
   <pdfaid:conformance>B</pdfaid:conformance>
  </rdf:Description>
  <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">
   <dc:format>application/pdf</dc:format>
   <dc:title><rdf:Alt><rdf:li xml:lang="x-default">{e(info['Title'])}</rdf:li></rdf:Alt></dc:title>
   <dc:creator><rdf:Seq><rdf:li>{e(info['Author'])}</rdf:li></rdf:Seq></dc:creator>
   <dc:description><rdf:Alt><rdf:li xml:lang="x-default">{e(info['Subject'])}</rdf:li></rdf:Alt></dc:description>
  </rdf:Description>
  <rdf:Description rdf:about="" xmlns:pdf="http://ns.adobe.com/pdf/1.3/">
   <pdf:Producer>{e(info['Producer'])}</pdf:Producer>
   <pdf:Keywords>{e(info['Keywords'])}</pdf:Keywords>
  </rdf:Description>
  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/">
   <xmp:CreatorTool>{e(info['Creator'])}</xmp:CreatorTool>
   <xmp:CreateDate>{created}</xmp:CreateDate>
   <xmp:ModifyDate>{created}</xmp:ModifyDate>
  </rdf:Description>
  <rdf:Description rdf:about="" xmlns:fx="{FX_NS}">
   <fx:DocumentType>INVOICE</fx:DocumentType>
   <fx:DocumentFileName>{filename}</fx:DocumentFileName>
   <fx:Version>{FX_VERSION}</fx:Version>
   <fx:ConformanceLevel>{level}</fx:ConformanceLevel>
  </rdf:Description>
  <rdf:Description rdf:about="" xmlns:pdfaExtension="http://www.aiim.org/pdfa/ns/extension/"
    xmlns:pdfaSchema="http://www.aiim.org/pdfa/ns/schema#" xmlns:pdfaProperty="http://www.aiim.org/pdfa/ns/property#">
   <pdfaExtension:schemas><rdf:Bag><rdf:li rdf:parseType="Resource">
    <pdfaSchema:schema>Factur-X PDFA Extension Schema</pdfaSchema:schema>
    <pdfaSchema:namespaceURI>{FX_NS}</pdfaSchema:namespaceURI>
    <pdfaSchema:prefix>fx</pdfaSchema:prefix>
    <pdfaSchema:property><rdf:Seq>
{properties}    </rdf:Seq></pdfaSchema:property>
   </rdf:li></rdf:Bag></pdfaExtension:schemas>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>""".encode("utf-8")


def make_hybrid(pdf_bytes: bytes, xml: bytes, profile: str) -> bytes:
    """The rendered invoice PDF as PDF/A-3b with `xml` embedded byte for byte. Any failure of
    pikepdf/qpdf (or a missing package or ICC file) becomes an EInvoiceError, which the form
    shows as a message; nothing has been archived at that point."""
    try:
        return _make_hybrid(pdf_bytes, xml, profile)
    except EInvoiceError:
        raise
    except Exception as e:  # pikepdf.PdfError, OSError, ImportError, ...
        raise EInvoiceError(f"Die E-Rechnung (PDF/A-3) konnte nicht erzeugt werden: {type(e).__name__}: {e}") from e


def _make_hybrid(pdf_bytes: bytes, xml: bytes, profile: str) -> bytes:
    import pikepdf
    from pikepdf import Array, Dictionary, Name, String

    filename, level = xml_name(profile)
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        docinfo = pdf.docinfo
        info = {key: str(docinfo.get(f"/{key}", ""))
                for key in ("Title", "Author", "Subject", "Producer", "Creator", "Keywords")}
        pdf_date = str(docinfo.get("/CreationDate", "D:20000101000000+00'00'"))
        pdf.Root.Metadata = pdf.make_stream(xmp_packet(info, pdf_date_to_iso(pdf_date), filename, level),
                                            Type=Name.Metadata, Subtype=Name.XML)
        icc = pdf.make_stream(ICC_PATH.read_bytes(), N=3)
        pdf.Root.OutputIntents = Array([pdf.make_indirect(Dictionary(
            Type=Name.OutputIntent, S=Name.GTS_PDFA1, OutputConditionIdentifier=String(OUTPUT_CONDITION),
            Info=String(OUTPUT_CONDITION), DestOutputProfile=icc))])
        spec = pikepdf.AttachedFileSpec(pdf, xml, filename=filename, description="Factur-X/ZUGFeRD invoice",
                                        mime_type="text/xml", relationship=Name.Alternative,
                                        creation_date=pdf_date, mod_date=pdf_date)
        pdf.attachments[filename] = spec
        pdf.Root.AF = Array([spec.obj])  # PDF/A-3: the file spec is also listed in the catalog
        out = io.BytesIO()
        # No object streams: PDF/A-3 allows them, but plain objects keep the file easy to inspect.
        pdf.save(out, deterministic_id=True, object_stream_mode=pikepdf.ObjectStreamMode.disable)
    return out.getvalue()


def attached_xml(pdf_bytes: bytes) -> tuple[str, bytes] | None:
    """The XML attached to a hybrid this app made, as (file name, bytes), or None. (The receiving
    side has its own `einvoice.embedded_xml`, via pdfdetach.) A PDF pikepdf cannot read raises
    EInvoiceError."""
    try:
        import pikepdf

        with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
            for name in ("factur-x.xml", "xrechnung.xml", "zugferd-invoice.xml"):
                if name in pdf.attachments:
                    return name, pdf.attachments[name].get_file().read_bytes()
    except Exception as e:
        raise EInvoiceError(f"Eingebettete XML nicht lesbar: {type(e).__name__}: {e}") from e
    return None
