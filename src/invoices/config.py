"""Runtime configuration, read from environment variables and the sender TOML file."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import MISSING, dataclass, fields
from pathlib import Path

from .pdf import Sender


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    backup_dir: Path
    sender_file: Path
    retention_years: int
    backup_keep: int
    founding_year: int | None = None  # year the business started; § 19 UStG limits differ then

    @property
    def db_path(self) -> Path:
        return self.data_dir / "invoices.sqlite3"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def expenses_dir(self) -> Path:
        return self.data_dir / "expenses"

    @property
    def docs_dir(self) -> Path:
        """Documents kept next to the data, above all the business-specific part 6 of the
        Verfahrensdokumentation. In the data directory so every backup carries it (GoBD Rz. 154:
        kept as long as the records it explains)."""
        return self.data_dir / "dokumentation"


def load_settings() -> Settings:
    data_dir = Path(os.environ.get("INVOICES_DATA_DIR", "data")).resolve()
    return Settings(
        data_dir=data_dir,
        backup_dir=Path(
            os.environ.get("INVOICES_BACKUP_DIR", str(data_dir.parent / "backups"))
        ).resolve(),
        sender_file=Path(
            os.environ.get("INVOICES_SENDER_FILE", "config/sender.toml")
        ).resolve(),
        retention_years=int(os.environ.get("INVOICES_RETENTION_YEARS", "10")),
        backup_keep=int(os.environ.get("INVOICES_BACKUP_KEEP", "30")),
        founding_year=_founding_year(os.environ.get("INVOICES_FOUNDING_YEAR", "")),
    )


def _founding_year(raw: str) -> int | None:
    raw = raw.strip()
    if not raw:
        return None
    if not raw.isdigit() or not 1900 <= int(raw) <= 2100:
        raise ConfigError(f"INVOICES_FOUNDING_YEAR muss eine Jahreszahl sein, nicht {raw!r}.")
    return int(raw)


def load_sender(path: Path) -> Sender:
    if not path.is_file():
        raise ConfigError(
            f"Absenderdaten fehlen: {path} existiert nicht "
            "(Vorlage: config/sender.example.toml)."
        )
    with path.open("rb") as f:
        raw = tomllib.load(f).get("sender", {})
    required = [f.name for f in fields(Sender) if f.default is MISSING]
    missing = [n for n in required if not str(raw.get(n, "")).strip()]
    if missing:
        raise ConfigError(f"{path}: fehlende Felder in [sender]: {', '.join(missing)}")
    values = {n: str(raw[n]).strip() for n in required}
    values["iban"] = _iban(path, values["iban"])
    values.update(_optional_sender_fields(path, raw))
    return Sender(**values)


def _iban(path: Path, raw: str) -> str:
    """Upper-cased with the spacing kept as written (it is printed), checked with ISO 13616 MOD 97:
    a typo in the IBAN would send the customer's payment nowhere."""
    iban = " ".join(raw.split()).upper()
    compact = iban.replace(" ", "")
    if not re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", compact) or int(
            "".join(str(int(c, 36)) for c in compact[4:] + compact[:4])) % 97 != 1:
        raise ConfigError(f"{path}: iban = {raw!r} ist keine gültige IBAN (Prüfziffer oder Aufbau falsch).")
    return iban


def _optional_sender_fields(path: Path, raw: dict) -> dict:
    """country, phone and vat_id: only e-invoices use them (docs/EINVOICE-ISSUE.md). Checked here
    so a typo shows when the file is loaded, not in an e-invoice a customer rejects."""
    from .einvoice_out import COUNTRIES, DE_VAT_ID_RE, PHONE_RE, VAT_ID_RE

    country = " ".join(str(raw.get("country", "")).split()).upper() or "DE"
    if country not in COUNTRIES:
        raise ConfigError(f"{path}: country = {country!r} ist kein Ländercode nach ISO 3166 (z. B. \"DE\").")
    phone = " ".join(str(raw.get("phone", "")).split())
    if phone and not PHONE_RE.fullmatch(phone):
        raise ConfigError(f"{path}: phone = {phone!r} ist keine gültige Telefonnummer (z. B. \"+49 30 1234567\").")
    vat_id = "".join(str(raw.get("vat_id", "")).split()).upper()
    if vat_id and not (DE_VAT_ID_RE if vat_id.startswith("DE") else VAT_ID_RE).fullmatch(vat_id):
        raise ConfigError(f"{path}: vat_id = {vat_id!r} ist keine gültige USt-IdNr (z. B. \"DE123456789\").")
    return {"country": country, "phone": phone, "vat_id": vat_id}
