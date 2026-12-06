# Copyright (C) 2026 Eduard Ralph
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime
from decimal import Decimal

import pdfplumber
from ofxstatement.exceptions import ParseError
from ofxstatement.parser import AbstractStatementParser
from ofxstatement.statement import Statement, StatementLine

from ofxstatement_revolut import (
    MEMO_FORMAT_VERSION,
    check_bank_id,
    is_internal_pocket_transfer,
    normalize_bic,
    plugin_version,
    sub_account_id,
)

logger = logging.getLogger(__name__)

# ── Default x-coordinate thresholds for column detection ─────────────────────
# Used until the parser sees a "Date Description Money out Money in Balance"
# header row, at which point the thresholds are recalibrated from the actual
# header word positions. This makes the parser tolerant of minor layout shifts
# between Revolut PDF versions.
_DEFAULT_DESC_X = 120.0
_DEFAULT_MONEY_OUT_X = 300.0
_DEFAULT_MONEY_IN_X = 400.0
_DEFAULT_BALANCE_X = 500.0

# ── Multi-language month names ───────────────────────────────────────────────
#
# strptime's %b/%B are locale-sensitive and fail silently on non-English month
# names (a German "15. Januar 2025" wouldn't parse in a C-locale process).
# Explicit, locale-independent lookup instead.
#
# Two-dimensional table: one row per language, 12 columns per row (one per
# month, Jan..Dec). Each cell is a tuple of aliases — full name, common
# abbreviation(s), and inflected forms (e.g. Polish genitive "stycznia" used
# in dates like "15 stycznia"). Add a new language by appending a row.
#
# Cross-language collisions are fine as long as both sides map to the same
# month (validated at module load) — e.g. "mai" → 5 in DE, NL, and FR.
_MONTHS_BY_LANGUAGE: dict[str, tuple[tuple[str, ...], ...]] = {
    # ISO 639-1 code → 12 cells, one per month.
    "en": (
        ("jan", "january"),
        ("feb", "february"),
        ("mar", "march"),
        ("apr", "april"),
        ("may",),
        ("jun", "june"),
        ("jul", "july"),
        ("aug", "august"),
        ("sep", "sept", "september"),
        ("oct", "october"),
        ("nov", "november"),
        ("dec", "december"),
    ),
    "de": (
        ("januar", "jän", "jänner"),
        ("februar",),
        ("mär", "märz"),
        ("april",),
        ("mai",),
        ("juni",),
        ("juli",),
        ("august",),
        ("september",),
        ("okt", "oktober"),
        ("november",),
        ("dez", "dezember"),
    ),
    "fr": (
        ("janv", "janvier"),
        ("févr", "fevr", "février", "fevrier"),
        ("mars",),
        ("avr", "avril"),
        ("mai",),
        ("juin",),
        ("juil", "juillet"),
        ("août", "aout"),
        ("septembre",),
        ("octobre",),
        ("novembre",),
        ("déc", "décembre", "decembre"),
    ),
    "es": (
        ("ene", "enero"),
        ("febrero",),
        ("marzo",),
        ("abr", "abril"),
        ("mayo",),
        ("junio",),
        ("julio",),
        ("ago", "agosto"),
        ("septiembre",),
        ("octubre",),
        ("noviembre",),
        ("dic", "diciembre"),
    ),
    "it": (
        ("gen", "gennaio"),
        ("febbraio",),
        ("marzo",),
        ("aprile",),
        ("mag", "maggio"),
        ("giu", "giugno"),
        ("lug", "luglio"),
        ("agosto",),
        ("set", "sett", "settembre"),
        ("ott", "ottobre"),
        ("novembre",),
        ("dicembre",),
    ),
    "pt": (
        ("janeiro",),
        ("fev", "fevereiro"),
        ("março", "marco"),
        ("abril",),
        ("maio",),
        ("junho",),
        ("julho",),
        ("agosto",),
        ("set", "setembro"),
        ("out", "outubro"),
        ("novembro",),
        ("dez", "dezembro"),
    ),
    "nl": (
        ("januari",),
        ("februari",),
        ("mrt", "maart"),
        ("april",),
        ("mei",),
        ("juni",),
        ("juli",),
        ("augustus",),
        ("september",),
        ("okt",),
        ("november",),
        ("december",),
    ),
    # Polish dates use the genitive case: "15 stycznia 2025" (not "styczeń").
    # Both nominative and genitive forms listed so either parses.
    "pl": (
        ("sty", "styczeń", "styczen", "stycznia"),
        ("lut", "luty", "lutego"),
        ("marzec", "marca"),
        ("kwi", "kwiecień", "kwiecien", "kwietnia"),
        ("maj", "maja"),
        ("cze", "czerwiec", "czerwca"),
        ("lip", "lipiec", "lipca"),
        ("sie", "sierpień", "sierpien", "sierpnia"),
        ("wrz", "wrzesień", "wrzesien", "września", "wrzesnia"),
        (
            "paź",
            "paz",
            "październik",
            "pazdziernik",
            "października",
            "pazdziernika",
        ),
        ("lis", "listopad", "listopada"),
        ("gru", "grudzień", "grudzien", "grudnia"),
    ),
}

# Flattened lookup: alias → month number (1..12). Collisions across languages
# are allowed as long as they map to the same month (checked at load time).
_MONTH_NAMES: dict[str, int] = {}
for _lang, _months in _MONTHS_BY_LANGUAGE.items():
    assert len(_months) == 12, f"{_lang!r} row must have 12 months"
    for _idx, _aliases in enumerate(_months):
        _num = _idx + 1
        for _alias in _aliases:
            _key = _alias.casefold()
            if _MONTH_NAMES.setdefault(_key, _num) != _num:
                raise AssertionError(
                    f"Month name collision: {_alias!r} maps to both "
                    f"{_MONTH_NAMES[_key]} and {_num} (seen in {_lang!r})"
                )


# ── Regex patterns ───────────────────────────────────────────────────────────

# Letter-like character (Unicode-aware, excludes digits and underscore) — used
# in date / header patterns so they match non-ASCII month names like "Januar",
# "févr", "março", "październik".
_L = r"[^\W\d_]"

# Transaction-date formats, language-neutral. Month-name variants use the
# _MONTH_NAMES lookup below (locale-independent); numeric variants go through
# strptime. The regex serves as a gatekeeper — "is this line a transaction
# date?" — and accepts any letter sequence in the month-name slot. Actual
# validation happens in _parse_date.
_DATE_RE = re.compile(
    r"^(?:"
    rf"{_L}+\.?\s\d{{1,2}},\s\d{{4}}"  # Jan 15, 2025 / enero 15, 2025
    rf"|\d{{1,2}}\.?\s{_L}+\.?\s\d{{4}}"  # 15 Jan 2025 / 15. Januar 2025
    r"|\d{4}-\d{2}-\d{2}"  # 2025-01-15
    r"|\d{1,2}/\d{1,2}/\d{4}"  # 15/01/2025
    r")$"
)

# Numeric-only strptime formats. Month-name formats bypass strptime entirely
# (see _parse_date) so we avoid %b's locale dependency.
_NUMERIC_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%d/%m/%Y",
)

# Captures the three components of a month-name date in either order.
_MONTH_NAME_DATE_RE = re.compile(
    rf"^(?:"
    rf"({_L}+)\.?\s(\d{{1,2}}),\s(\d{{4}})"
    rf"|(\d{{1,2}})\.?\s({_L}+)\.?\s(\d{{4}})"
    rf")$"
)

_SECTION_DATE_PATTERN = (
    rf"(?:"
    rf"{_L}+\.?\s\d{{1,2}},\s\d{{4}}"
    rf"|\d{{1,2}}\.?\s{_L}+\.?\s\d{{4}}"
    r"|\d{4}-\d{2}-\d{2}"
    r"|\d{1,2}/\d{1,2}/\d{4}"
    r")"
)

# Connectors used in "<date> to <date>" ranges across supported languages.
# Broadened from the English "to" alone. Matched case-insensitively.
_SECTION_CONNECTOR = r"(?:to|bis|au|à|até|hasta|al|a|tot|do|-)"

# Words that introduce a section (equivalent of English "Account" / "Deposit").
# Only the language-specific labels; the structural regex below does not
# require the exact English phrase "transactions from".
# Section-type word lists, one per canonical English label. _SECTION_RE
# matches either set; _canonical_section() maps the matched word back to
# "Account" or "Deposit" so downstream filtering stays language-independent.
_SECTION_ACCOUNT_ALIASES: tuple[str, ...] = (
    "Account",
    "Konto",
    "Compte",
    "Cuenta",
    "Conto",
    "Conta",
    "Rekening",
    "Rachunek",
)
_SECTION_DEPOSIT_ALIASES: tuple[str, ...] = (
    "Deposit",
    "Savings",
    "Einlage",
    "Depot",
    "Sparkonto",
    "Dépôt",
    "Depot",
    "Epargne",
    "Épargne",
    "Depósito",
    "Deposito",
    "Ahorro",
    "Risparmi",
    "Poupança",
    "Poupanca",
    "Spaargeld",
    "Lokata",
    "Oszczędności",
    "Oszczednosci",
)

_SECTION_ACCOUNT_WORDS = (
    r"(?:" + "|".join(re.escape(a) for a in _SECTION_ACCOUNT_ALIASES) + r")"
)
_SECTION_DEPOSIT_WORDS = (
    r"(?:" + "|".join(re.escape(a) for a in _SECTION_DEPOSIT_ALIASES) + r")"
)

_SECTION_ACCOUNT_SET = {a.casefold() for a in _SECTION_ACCOUNT_ALIASES}
_SECTION_DEPOSIT_SET = {a.casefold() for a in _SECTION_DEPOSIT_ALIASES}


def _canonical_section(word: str) -> str:
    """Map a matched section-type word to its canonical English label."""
    w = word.casefold()
    if w in _SECTION_ACCOUNT_SET:
        return "Account"
    if w in _SECTION_DEPOSIT_SET:
        return "Deposit"
    return word  # unknown — preserve as-is so it surfaces in logs


# Final section-header regex. Format:
#   [<Owner>'s ] <section-word> <anything> <date> <connector> <date>
# The "<anything>" middle absorbs language-specific filler like "transactions
# from" / "Kontotransaktionen" / "transactions du" without needing a per-
# language alias. Matching is case-insensitive for the section words and
# connectors so we don't have to enumerate capitalization variants.
_SECTION_RE = re.compile(
    r"^(?:(\w+)(?:'s|'s)\s+)?"
    rf"({_SECTION_ACCOUNT_WORDS}|{_SECTION_DEPOSIT_WORDS})"
    r"\b[^\n]*?\s"
    rf"({_SECTION_DATE_PATTERN})"
    rf"\s{_SECTION_CONNECTOR}\s"
    rf"({_SECTION_DATE_PATTERN})$",
    re.IGNORECASE,
)

# A line that begins with a date: a transaction row of any table.
_DATED_ROW_RE = re.compile(rf"^({_SECTION_DATE_PATTERN})(?:\s|$)", re.IGNORECASE)


# An amount as Revolut prints it: "€5.00", "¥5", "-$19.61", "29,155.00 TRY".
_AMOUNT_TOKEN_RE = re.compile(
    r"(?:[€$£¥₹]\s?-?\d(?:[\d,.]*\d)?|\d[\d,.]*[.,]\d{2}\s?[A-Z]{3}\b)"
)

#: Horizontal tolerance (points) for two labels to be in one column.
_COLUMN_TOLERANCE = 3.0
#: Largest gap (points) between a field label and the value after it.
_FIELD_GAP = 20.0
#: Largest gap (points) to a value in an aligned value column: joint-account
#: statements print the values about 40pt right of the labels. A BIC value
#: that far is taken only if it is left-aligned with the anchor's value.
_VALUE_COLUMN_GAP = 60.0


def _starts_table(text: str) -> bool:
    """True if the line *text* begins a table: the account details end here.

    A section heading, a column-header row, the "Reverted" marker or a row
    that begins with a date and carries an amount (pending tables included).
    """
    return bool(
        _SECTION_RE.match(text)
        or _looks_like_header_row(text)
        or _REVERTED_RE.match(text)
        or _is_dated_row(text)
    )


def _header_words(words: list) -> list:
    """The words above the first table on the page (see _starts_table)."""
    lines: dict[int, list] = {}
    for w in words:
        lines.setdefault(round(w["top"] / 3) * 3, []).append(w)
    header: list = []
    for _, line in sorted(lines.items()):
        text = " ".join(str(w["text"]) for w in sorted(line, key=lambda w: w["x0"]))
        if _starts_table(text.strip()):
            break
        header.extend(line)
    return header


def _bic_in_details_column(words: list, block: str = "iban") -> str:
    """The BIC printed in the account-details column, located by position.

    Revolut prints IBAN (or Sort Code, Account Number) and BIC as labelled
    fields in one column, beside the holder's name and address; text
    extraction interleaves the two columns, and "BIC" also starts words in
    names and addresses. So the BIC is read only from a field that is
    verifiably the bank's: a "BIC" label left-aligned with a verified IBAN or
    Sort Code field (label followed by a matching value), nearest to it
    above or below, whose value directly follows the label. Only the words
    above the first table are considered. *block* names the details block
    the ACCTID comes from (``"iban"``, or ``"sort"`` for UK details), and
    only that block's column is searched, so BANKID and ACCTID never come
    from different blocks. Returns "" if there is no such field; the
    statement's BANKID must then be configured.
    """
    words = [
        part
        for w in _header_words(words)
        if str(w["text"]) != ":"  # "BIC : REVOLT21"
        for part in _split_label_value(w)
    ]

    def label(w: dict) -> str:
        return str(w["text"]).rstrip(":").casefold()

    def value_after(lab: dict, gap: float = _FIELD_GAP) -> dict | None:
        """The word directly right of *lab* on its line, if any."""
        after = [
            w
            for w in words
            if abs(w["top"] - lab["top"]) <= 2 and 0 <= w["x0"] - lab["x1"] <= gap
        ]
        return min(after, key=lambda w: w["x0"]) if after else None

    def anchor_value(w: dict) -> dict | None:
        """The value of an anchor field: inline, or in a value column."""
        if label(w) == "iban":
            v = value_after(w, _VALUE_COLUMN_GAP)
            ok = v is not None and re.fullmatch(
                r"[A-Z]{2}\d{2}[A-Z0-9]{8,30}", str(v["text"])
            )
            return v if ok else None
        if label(w) == "sort":
            code = value_after(w)
            v = (
                value_after(code, _VALUE_COLUMN_GAP)
                if code is not None and label(code) == "code"
                else None
            )
            ok = v is not None and re.fullmatch(r"\d{6}", str(v["text"]))
            return v if ok else None
        return None

    def bic_value(lab: dict, anchor: dict, anchor_val: dict) -> dict | None:
        """The BIC label's value: inline, or left-aligned with the anchor's value
        (a value column; the labels differ in width). If the anchor's own value
        is in a value column, the BIC's must be aligned with it."""
        inline_anchor = anchor_val["x0"] - anchor["x1"] <= _FIELD_GAP
        v = value_after(lab)
        if v is not None and (
            inline_anchor or abs(v["x0"] - anchor_val["x0"]) <= _COLUMN_TOLERANCE
        ):
            return v
        v = value_after(lab, _VALUE_COLUMN_GAP)
        if v is not None and abs(v["x0"] - anchor_val["x0"]) <= _COLUMN_TOLERANCE:
            return v
        return None

    # Every verified field of the block (a label may repeat in the header).
    for anchor in (w for w in words if label(w) == block):
        anchor_val = anchor_value(anchor)
        if anchor_val is None:
            continue
        labels = sorted(
            (
                w
                for w in words
                if label(w) == "bic"
                and abs(w["x0"] - anchor["x0"]) <= _COLUMN_TOLERANCE
            ),
            key=lambda w: abs(w["top"] - anchor["top"]),
        )
        for lab in labels:
            v = bic_value(lab, anchor, anchor_val)
            if v is not None:
                m = _BIC_RE.match(f"BIC {v['text']}")
                if m and m.end() == len(f"BIC {v['text']}"):
                    return m.group(1)
    return ""


def _split_label_value(w: dict) -> list[dict]:
    """Split a word like ``BIC:REVOLT21`` into its label and value words.

    Positions are apportioned by character count, so the value stays
    directly right of its label.
    """
    text = str(w["text"])
    head, sep, tail = text.partition(":")
    if not sep or not head or not tail:
        return [w]
    split_x = w["x0"] + (w["x1"] - w["x0"]) * (len(head) + 1) / len(text)
    return [
        {**w, "text": head + ":", "x1": split_x},
        {**w, "text": tail, "x0": split_x},
    ]


def _is_dated_row(text: str) -> bool:
    """True if *text* is a transaction row: a real date, then an amount.

    Header text that starts like a date ("10 Markt 2000", a statement period
    "1 January 2025 to 31 January 2025") is not a row.
    """
    m = _DATED_ROW_RE.match(text)
    if not m or not _AMOUNT_TOKEN_RE.search(text, m.end()):
        return False
    try:
        _parse_date(m.group(1))
    except ValueError:
        return False
    return True


_IBAN_RE = re.compile(r"IBAN[:\s]+([A-Z]{2}\d{2}[A-Z0-9]+)")
_BIC_RE = re.compile(r"\bBIC[:\s]+([A-Za-z]{6}[A-Za-z0-9]{2}(?:[A-Za-z0-9]{3})?)\b")

# Currency detection. Revolut writes "<CUR> Statement" as a page heading.
# The word "Statement" is translated on non-English exports, so we accept
# any of the known localized equivalents. Using an explicit list instead
# of "<CUR> <any-word>" avoids false matches on lines like "CEO JANE".
_STATEMENT_WORDS: tuple[str, ...] = (
    "Statement",  # EN
    "Kontoauszug",
    "Kontoauszüge",  # DE
    "Relevé",
    "Releve",  # FR
    "Extracto",  # ES
    "Estratto",  # IT
    "Extrato",  # PT
    "Afschrift",
    "Rekeningafschrift",  # NL
    "Wyciąg",
    "Wyciag",  # PL
)
_CURRENCY_RE = re.compile(
    r"^([A-Z]{3})\s+(?:" + "|".join(re.escape(w) for w in _STATEMENT_WORDS) + r")\b.*$",
    re.MULTILINE,
)
# Label and value on one line ("Sort Code: 040004"), never across lines.
_SORT_CODE_RE = re.compile(r"Sort Code[: \t]+(\d{6})(?=\s|$)")
_ACCOUNT_NUMBER_RE = re.compile(r"Account Number[: \t]+(\d{6,})(?=\s|$)")

# End-of-table marker for the "Reverted" sub-section that Revolut appends
# at the end of some statements. It lists transactions that were charged
# and then reversed (net impact zero), uses a 4-column `Start date |
# Description | Money out | Money in` header (no Balance), and must NOT
# be treated as part of the regular transaction table.
#
# English-only: add localizations when real non-English samples appear.
_REVERTED_RE = re.compile(r"^Reverted\b", re.IGNORECASE)

# A statement of one savings account ("Savings Statement"): one table under
# "Transactions from <date> to <date>", columns Date | Description |
# (interest rate) | Money in | Money out | Balance, descriptions wrapped
# above and below the date line.
_SAVINGS_TITLE_RE = re.compile(r"^Savings Statement\b")
_SAVINGS_SECTION_RE = re.compile(
    rf"^Transactions from ({_SECTION_DATE_PATTERN}) to ({_SECTION_DATE_PATTERN})$",
    re.IGNORECASE,
)
_RATE_RE = re.compile(r"^-?\d+(?:[.,]\d+)?%$")
# How far (pt) below the column header its second line (the rate column's
# "Interest" / "rate") sits.
_SAVINGS_HEADER_SPAN = 9
# Lines further apart than this many text heights belong to different rows.
_SAVINGS_ROW_GAP = 1.75


# ── Column header aliases ────────────────────────────────────────────────────
#
# Used both to detect the transaction-table header row AND to calibrate
# column x-positions from its word coordinates. Aliases are grouped by
# logical column, with English first followed by translations for every
# language Revolut is known to localize into. Matching is case-insensitive.
#
# Add a new language by appending its column labels to each list. The header
# detector matches on the *first* token of a multi-word alias (so "Money out"
# and "Paid out" are distinguished at x-classification time, not at the
# alias level).
_HEADER_ALIASES: dict[str, list[str]] = {
    "date": [
        "Date",  # EN / FR
        "Datum",  # DE / NL
        "Fecha",  # ES
        "Data",  # IT / PT / PL
    ],
    "description": [
        "Description",  # EN / FR
        "Details",  # EN
        "Beschreibung",  # DE
        "Descripción",
        "Descripcion",  # ES
        "Descrizione",  # IT
        "Descrição",
        "Descricao",  # PT
        "Omschrijving",  # NL
        "Opis",  # PL
        "Libellé",
        "Libelle",  # FR (alt.)
    ],
    "money_out": [
        "Money out",
        "Withdrawals",
        "Paid out",
        "Debit",  # EN
        "Ausgehend",
        "Ausgänge",
        "Ausgaenge",
        "Abhebung",
        "Soll",  # DE
        "Débit",
        "Debit",
        "Sortie",
        "Retrait",  # FR
        "Débito",
        "Debito",
        "Retiros",
        "Cargo",  # ES
        "Uscite",
        "Prelievi",
        "Addebito",  # IT
        "Saída",
        "Saida",
        "Débito",
        "Retirada",  # PT
        "Uit",
        "Opnames",  # NL
        "Obciążenia",
        "Obciazenia",
        "Wypłaty",
        "Wyplaty",  # PL
    ],
    "money_in": [
        "Money in",
        "Deposits",
        "Paid in",
        "Credit",  # EN
        "Eingehend",
        "Eingänge",
        "Eingaenge",
        "Einzahlung",
        "Haben",  # DE
        "Crédit",
        "Credit",
        "Entrée",
        "Entree",  # FR
        "Crédito",
        "Credito",
        "Depósitos",
        "Depositos",
        "Abono",  # ES
        "Entrate",
        "Versamenti",
        "Accredito",  # IT
        "Entrada",
        "Depósito",
        "Deposito",  # PT
        "In",
        "Stortingen",  # NL
        "Uznania",
        "Wpłaty",
        "Wplaty",  # PL
    ],
    "balance": [
        "Balance",  # EN / FR
        "Saldo",  # DE / ES / IT / PT / NL / PL
        "Solde",  # FR
    ],
}

# Keywords used by the generic fee fallback when no transaction-type prefix
# matches. Multilingual so "Gebühr" / "frais" / "tassa" / "tarifa" / "taxa"
# / "opłata" trigger FEE classification.
_FEE_WORDS: tuple[str, ...] = (
    "fee",  # EN
    "gebühr",
    "gebuhr",  # DE
    "frais",  # FR
    "tarifa",
    "comisión",
    "comision",  # ES
    "tassa",
    "commissione",  # IT
    "taxa",
    "tarifa",  # PT
    "kosten",
    "vergoeding",  # NL
    "opłata",
    "oplata",  # PL
)
_FEE_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in _FEE_WORDS) + r")\b",
    re.IGNORECASE,
)


def _first_tokens(aliases: list[str]) -> set[str]:
    """Lowercased first tokens of each alias, for position-based matching."""
    return {a.split(" ", 1)[0].casefold() for a in aliases}


_HEADER_FIRST_TOKENS: dict[str, set[str]] = {
    col: _first_tokens(_HEADER_ALIASES[col]) for col in _HEADER_ALIASES
}


def _looks_like_header_row(line_text: str) -> bool:
    """True if `line_text` looks like the transaction-table header row.

    Language-agnostic: requires one token-start alias from each of the five
    logical columns (date, description, money_out, money_in, balance). Does
    NOT require a specific word at the line boundary — Revolut's localized
    PDFs can reorder or split column labels in ways that break a strict
    startswith/endswith match.
    """
    tokens = [t.casefold() for t in line_text.split()]
    if not tokens:
        return False

    found: dict[str, bool] = {col: False for col in _HEADER_ALIASES}
    # money_out/money_in share first tokens in some languages ("Paid out" /
    # "Paid in"); count matches separately so "Paid out Paid in" counts as
    # both columns rather than one.
    money_matches = 0
    for tok in tokens:
        for col in ("date", "description", "balance"):
            if tok in _HEADER_FIRST_TOKENS[col]:
                found[col] = True
        if (
            tok in _HEADER_FIRST_TOKENS["money_out"]
            or tok in _HEADER_FIRST_TOKENS["money_in"]
        ):
            money_matches += 1
    return (
        found["date"]
        and found["description"]
        and found["balance"]
        and money_matches >= 2
    )


def _parse_date(date_str: str) -> datetime:
    """Parse a transaction date, locale-independently.

    Numeric formats (ISO, DD/MM/YYYY) go through strptime. Month-name
    formats (both "Jan 15, 2025" and "15 Jan 2025" orders) are matched
    against the multilingual _MONTH_NAMES table, so a German "15. Januar
    2025" or French "15 janvier 2025" parses even under a C locale.
    """
    date_str = date_str.strip()

    for fmt in _NUMERIC_DATE_FORMATS:
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue

    m = _MONTH_NAME_DATE_RE.match(date_str)
    if m:
        if m.group(1) is not None:  # "Month D, YYYY"
            mon_raw, day, year = m.group(1), m.group(2), m.group(3)
        else:  # "D Month YYYY"
            day, mon_raw, year = m.group(4), m.group(5), m.group(6)
        mon = _MONTH_NAMES.get(mon_raw.casefold().rstrip("."))
        if mon is not None:
            return datetime(int(year), mon, int(day))

    raise ValueError(f"Unrecognized date format: {date_str!r}")


class RevolutPDFFormatError(ValueError):
    """Raised when the PDF has content but nothing the parser recognises."""


class RevolutNoTransactionsError(ParseError):
    """Raised for a summary-only statement whose period is not configured.

    A statement of a period without transactions prints only the "Balance
    summary" and the date it was generated, not its period. It is read and
    checked (identity, balances) and kept in ``statement``; with
    ``period_start`` and ``period_end`` set it converts to a statement
    without lines, otherwise the conversion stops with this error.
    """

    def __init__(self, message: str, statement: Statement) -> None:
        super().__init__(0, message)
        self.statement = statement


# Currencies Revolut writes with a leading symbol (e.g. "$19.61", "€50.00").
# Anything not in this map is written with a trailing ISO code
# (e.g. "29,155.00 TRY", "120.50 CHF").
_PREFIX_SYMBOLS: dict[str, str] = {
    "EUR": "€",
    "USD": "$",
    "GBP": "£",
    "JPY": "¥",
    "INR": "₹",
    "AUD": "A$",
    "CAD": "C$",
    "NZD": "NZ$",
}

# All known prefixes, longest first so "A$" matches before "$".
_ALL_PREFIXES = sorted(set(_PREFIX_SYMBOLS.values()), key=len, reverse=True)

_LEADING_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(re.escape(p) for p in _ALL_PREFIXES) + r")\s*"
)

# An amount as Revolut prints it: "€5.00", "-£1,234.56", "A$3.00",
# "29,155.00 TRY".
_AMOUNT_TOKEN = (
    r"-?(?:"
    + "|".join(re.escape(p) for p in _ALL_PREFIXES)
    + r")-?[\d,]*\d(?:\.\d+)?|-?[\d,]*\d\.\d{2} [A-Z]{3}"
)
# A row of the "Balance summary" table: product, then opening balance,
# money out, money in, closing balance.
_SUMMARY_ROW_RE = re.compile(
    rf"^(?P<product>.+?) (?P<opening>{_AMOUNT_TOKEN}) (?P<out>{_AMOUNT_TOKEN}) "
    rf"(?P<inn>{_AMOUNT_TOKEN}) (?P<closing>{_AMOUNT_TOKEN})$"
)


def _starts_with_date(text: str) -> bool:
    """Whether a line starts with a date ("Jan 5, 2025 Deposit ...")."""
    tokens = text.split()
    return any(_DATE_RE.match(" ".join(tokens[:k])) for k in range(1, 5))


def _starts_with_month_day(text: str) -> bool:
    """Whether a line starts with a month and day ("Jan 5," of a wrapped date)."""
    tokens = text.split()
    return (
        len(tokens) >= 2
        and tokens[0].rstrip(".,").casefold() in _MONTH_NAMES
        and re.fullmatch(r"\d{1,2},?", tokens[1]) is not None
    )


def _balance_summary(text: str) -> list[tuple[str, str, str, str, str]]:
    """Rows of the "Balance summary" table: (product, opening, out, in, closing).

    Only rows under the "Balance summary" heading and its column labels
    count, up to the "Total" row.
    """
    rows: list[tuple[str, str, str, str, str]] = []
    state = "before"
    for line in text.splitlines():
        line = line.strip()
        if state == "before":
            if line == "Balance summary":
                state = "heading"
        elif state == "heading":
            if line.startswith("Product") and "Opening balance" in line:
                state = "rows"
        else:
            m = _SUMMARY_ROW_RE.match(line)
            if m and m["product"].lower().startswith("total"):
                break
            if m:
                rows.append(
                    (m["product"], m["opening"], m["out"], m["inn"], m["closing"])
                )
    return rows


def _amount_currency(text: str) -> str | None:
    """The currency an amount is printed in ("€5.00" -> EUR), if known."""
    body = text.strip().lstrip("-")
    for code, prefix in sorted(
        _PREFIX_SYMBOLS.items(), key=lambda kv: len(kv[1]), reverse=True
    ):
        if body.startswith(prefix):
            return code
    m = re.search(r"\s([A-Z]{3})$", body)
    return m.group(1) if m else None


# Trailing three-letter ISO code, optionally preceded by whitespace.
_TRAILING_CODE_RE = re.compile(r"\s*[A-Z]{3}$")

# ── OFX transaction type mapping ─────────────────────────────────────────────
#
# Maps description keywords to OFX ttype strings.  The first match wins, so
# more specific entries come before generic ones.
#
# Entries marked ★ are confirmed against real Revolut EUR statements (2026).
# Entries marked ○ are best-effort for keywords not yet observed in the wild.
# If you encounter a misclassified transaction, please open an issue.
PDF_TXN_TYPE_MAP: list[tuple[str, str]] = [
    # ── Transfers ─────────────────────────────────────────────────────────
    ("Transfer to", "XFER"),  # ★ outgoing transfer to person/account
    ("Transfer from", "XFER"),  # ★ incoming transfer from person/account
    ("SWIFT Transfer to", "XFER"),  # ★ outgoing SWIFT / international transfer
    ("SWIFT Transfer from", "XFER"),  # ○ incoming SWIFT / international transfer
    # ── Incoming payments ─────────────────────────────────────────────────
    ("Payment from", "DEP"),  # ★ incoming payment (SEPA credit transfer)
    # ── Interest ──────────────────────────────────────────────────────────
    ("Net Interest Paid", "INT"),  # ★ daily interest on savings/deposit
    ("Withheld Tax Refund", "INT"),  # ★ tax refund on interest (Freistellungsauftrag)
    ("Interest earned", "INT"),  # ○ alternate interest label
    # ── Fees and charges ──────────────────────────────────────────────────
    ("Premium plan fee", "FEE"),  # ★ monthly subscription fee
    ("Plus plan fee", "FEE"),  # ★ monthly subscription fee (Plus tier)
    # ── Currency exchange ─────────────────────────────────────────────────
    ("Exchanged to", "XFER"),  # ★ currency exchange (outgoing leg)
    ("Exchanged from", "XFER"),  # ○ currency exchange (incoming leg)
    # ── Internal savings moves ────────────────────────────────────────────
    ("To EUR", "XFER"),  # ★ move to savings vault / pocket
    ("From EUR", "XFER"),  # ★ move from savings vault / pocket
    # ── Pockets ───────────────────────────────────────────────────────────
    ("To pocket", "XFER"),  # ★ move money into a pocket
    ("Pocket Withdrawal", "XFER"),  # ★ withdraw money from a pocket
    # ── ATM ───────────────────────────────────────────────────────────────
    ("Cash withdrawal at", "ATM"),  # ★ ATM cash withdrawal
    # ── Top-ups ───────────────────────────────────────────────────────────
    ("Top-up by", "DEP"),  # ★ incoming top-up
    # ── Plan refunds ─────────────────────────────────────────────────────
    ("Plan termination refund", "FEE"),  # ★ refund of a cancelled plan
]


def _parse_amount(text: str) -> Decimal:
    """Strip leading symbol / trailing ISO code / thousands separators.

    A minus sign may precede the symbol ("-€12.50") or follow it.
    """
    text = text.strip()
    negative = text.startswith("-")
    if negative:
        text = text[1:]
    cleaned = _LEADING_PREFIX_RE.sub("", text)
    cleaned = _TRAILING_CODE_RE.sub("", cleaned)
    cleaned = cleaned.replace(",", "").strip()
    return -Decimal(cleaned) if negative else Decimal(cleaned)


def _is_primary_amount(text: str, currency: str) -> bool:
    """True if `text` is an amount in the given primary currency.

    Prefix currencies match with `startswith(symbol)`;
    suffix currencies match with `endswith(code)`.
    """
    if currency in _PREFIX_SYMBOLS:
        return text.startswith(_PREFIX_SYMBOLS[currency])
    return text.rstrip().endswith(currency)


def _is_foreign_amount(text: str, currency: str) -> bool:
    """True if `text` is an amount in a *different* (non-primary) currency.

    Used to discard secondary-currency continuation lines and columns.
    """
    if _is_primary_amount(text, currency):
        return False
    if _LEADING_PREFIX_RE.match(text):
        return True
    # Trailing three-letter code that isn't our currency
    m = _TRAILING_CODE_RE.search(text)
    return bool(m and text.rstrip()[-3:] != currency)


def _make_id(date: datetime, amount: Decimal, memo: str) -> str:
    """Stable 16-hex-char transaction ID derived from key fields."""
    raw = f"{date.isoformat()}|{amount}|{memo}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _match_txn_type(description: str) -> str:
    """Match a PDF transaction description to an OFX transaction type.

    Uses the PDF_TXN_TYPE_MAP entries first (prefix match), then falls back
    to a generic word-boundary check for "fee", and finally to amount-sign
    heuristics.
    """
    for prefix, ttype in PDF_TXN_TYPE_MAP:
        if description.lower().startswith(prefix.lower()):
            return ttype
    # Multilingual fee-word fallback (EN, DE, FR, ES, IT, PT, NL, PL). Word-
    # boundary-matched so "Coffee" doesn't spuriously match "fee".
    if _FEE_RE.search(description):
        return "FEE"
    return ""  # empty = caller should use amount-sign fallback


class _RawTransaction:
    def __init__(
        self,
        date_str: str,
        description: str,
        money_out: str | None,
        money_in: str | None,
        balance: str | None,
        section: str,
        owner: str | None,
    ):
        self.date_str = date_str
        self.description = description
        self.detail_lines: list[str] = []
        self.money_out = money_out
        self.money_in = money_in
        self.balance = balance
        self.section = section
        self.owner = owner


def _savings_columns(line_words: list) -> dict[str, dict]:
    """The savings table's columns from its header row, by whole label.

    "Money in" and "Money out" share their first token and their order
    differs from the account table's, so labels are matched whole; a label
    split into two words ("Money", "in") is joined.
    """
    labels = {
        a.casefold(): col for col, aliases in _HEADER_ALIASES.items() for a in aliases
    }
    words = sorted(line_words, key=lambda w: w["x0"])
    columns: dict[str, dict] = {}
    i = 0
    while i < len(words):
        one = words[i]["text"].strip().casefold()
        two = (
            f"{one} {words[i + 1]['text'].strip().casefold()}"
            if i + 1 < len(words)
            else None
        )
        if two in labels:
            columns.setdefault(
                labels[two], {**words[i], "x1": words[i + 1]["x1"], "text": two}
            )
            i += 2
            continue
        if one in labels:
            columns.setdefault(labels[one], words[i])
        i += 1
    return columns


class RevolutPDFParser(AbstractStatementParser):
    def __init__(
        self,
        filename: str,
        account: str = "Current",
        currency: str | None = None,
        account_id: str = "",
        exclude_internal_pocket_transfers: bool = False,
        bank_id: str = "",
        period: tuple[datetime, datetime] | None = None,
    ):
        self.filename = filename
        self.account_filter = account
        # The configured statement period (period_start, period_end): needed
        # by a summary-only statement, which prints none.
        self.period = period
        self.bank_id = bank_id
        # The account's own ID from the statement (IBAN, or the UK sort code
        # and account number); the statement's ACCTID derives from it.
        self._base_account_id = ""
        # PDFs are single-currency by design (Revolut emits one PDF per
        # currency account). _extract_header_info overrides this from the
        # "<CUR> Statement" page heading; "EUR" is just the fallback if
        # neither config nor heading provides a value.
        self.currency = currency or "EUR"
        self._configured_currency = currency
        self.account_id = account_id
        self.exclude_internal_pocket_transfers = exclude_internal_pocket_transfers
        # Column x-thresholds — recalibrated when the header row is parsed.
        self._desc_x = _DEFAULT_DESC_X
        self._money_out_x = _DEFAULT_MONEY_OUT_X
        self._money_in_x = _DEFAULT_MONEY_IN_X
        self._balance_x = _DEFAULT_BALANCE_X
        # A "Savings Statement" (one savings account; see _SAVINGS_TITLE_RE).
        self._savings = False
        # Rows of the first page's "Balance summary" table:
        # (product, opening, money out, money in, closing).
        self._summary: list[tuple[str, str, str, str, str]] = []
        # Statement period per section, from the section headings
        # ("<section> transactions from <date> to <date>"):
        # (section, owner) -> (start, end), owner lower-cased or None.
        self._periods: dict[tuple[str, str | None], tuple[datetime, datetime]] = {}
        # Sections with a heading whose period could not be read: their
        # period is unknown, so it is not taken from the other headings.
        self._unreadable_periods: set[tuple[str, str | None]] = set()
        # Diagnostic counters populated by _extract_all_transactions.
        self._n_pages = 0
        self._sections_seen = 0
        self._header_rows_seen = 0

    def parse(self) -> Statement:
        # Version line first so the user reading the convert output can
        # confirm which install of the plugin actually ran (helps when
        # several checkouts / pip / pipx installs coexist).
        logger.info(
            "ofxstatement-revolut version %s (memo format %d)",
            plugin_version(),
            MEMO_FORMAT_VERSION,
        )
        logger.info("Parsing PDF %s", self.filename)
        statement = Statement()

        # Header extraction (inside _extract_all_transactions) may update
        # self.currency, self.bank_id and the base account ID, so the
        # identity is set on the statement afterwards.
        raw_transactions = self._extract_all_transactions()

        # A statement of an account without transactions in its period is
        # only the "Balance summary" table: an empty statement, with the
        # balances of the selected product.
        if (
            not raw_transactions
            and self._sections_seen == 0
            and self._header_rows_seen == 0
            and self._summary
        ):
            summary = self._summary_only_statement(statement)
            if self.period is None:
                # Revolut prints no period on it, only when it was generated;
                # the balances belong to a period that must not be guessed.
                raise RevolutNoTransactionsError(
                    f"{self.filename!r} has no transactions in its period (a "
                    "summary-only statement) and does not print the period. "
                    "Set period_start and period_end (YYYY-MM-DD) to the "
                    "period it was requested for, to convert it.",
                    summary,
                )
            summary.start_date, summary.end_date = self.period
            return summary

        # Loud-fail when the PDF has content but we recognised nothing — a
        # silent empty OFX would make the user think the statement was empty.
        # Zero transactions WITH section headers is legitimate (empty account).
        if (
            not raw_transactions
            and self._n_pages > 0
            and self._sections_seen == 0
            and self._header_rows_seen == 0
        ):
            raise RevolutPDFFormatError(
                f"Could not recognise any transaction table in "
                f"{self.filename!r}. Pages={self._n_pages}, "
                f"section_headers=0, header_rows=0. "
                f"The PDF layout may have changed — please open an issue "
                f"at https://github.com/eduralph/ofxstatement-revolut/issues."
            )

        statement.bank_id = self._statement_bank_id()
        filtered = self._filter_transactions(raw_transactions)
        # The account's own rows before any exclusion: the last one carries
        # the bank's closing balance.
        selected = filtered
        if self.exclude_internal_pocket_transfers:
            before = len(filtered)
            filtered = [
                t for t in filtered if not is_internal_pocket_transfer(t.description)
            ]
            dropped = before - len(filtered)
            if dropped:
                logger.info(
                    "Dropped %d internal pocket-transfer row(s) "
                    "(exclude_internal_pocket_transfers=true)",
                    dropped,
                )
        statement.currency = self.currency
        logger.info(
            "Extracted %d total transactions, %d match account=%r",
            len(raw_transactions),
            len(filtered),
            self.account_filter,
        )

        for raw in filtered:
            sl = self._to_statement_line(raw)
            statement.lines.append(sl)

        statement.account_id = self._statement_account_id()

        # The statement period is the one printed in the section headings,
        # not the first and last line: a month whose first payment is on
        # the 5th still starts on the 1st, and an empty period has dates.
        period = self._selected_period()
        # A configured period is only for summary-only statements; on one
        # with transactions it is checked against the printed period, never
        # used in its place.
        if self.period is not None:
            if period is None:
                raise ParseError(
                    0,
                    f"{self.filename!r} has transactions, and its period cannot "
                    "be read to check period_start and period_end against; "
                    "those settings are for summary-only statements",
                )
            if (period[0], period[1]) != self.period:
                raise ParseError(
                    0,
                    f"{self.filename!r} prints the period "
                    f"{period[0]:%Y-%m-%d} to {period[1]:%Y-%m-%d}, but "
                    f"period_start and period_end say "
                    f"{self.period[0]:%Y-%m-%d} to {self.period[1]:%Y-%m-%d}",
                )
        if period is not None:
            # Never narrower than the lines it contains.
            dates = [line.date for line in statement.lines if line.date]
            statement.start_date = min([period[0], *dates])
            statement.end_date = max([period[1], *dates])
        elif statement.lines:
            logger.warning(
                "No statement period found in the section headings; "
                "using the first and last transaction dates"
            )
            statement.start_date = statement.lines[0].date
            statement.end_date = statement.lines[-1].date

        if statement.lines:
            # Derive balances from first and last transaction
            cur = self.currency
            # With rows excluded the kept lines no longer add up from the
            # bank's opening balance: only its closing balance is written
            # (from the last row before the exclusion, and the period ends no
            # earlier than that row), and no opening balance is claimed.
            excluded = len(filtered) != len(selected)
            closing: _RawTransaction | None = selected[-1]
            if excluded:
                logger.info("Rows were excluded: no opening balance written")
                closing = self._closing_row_after_exclusion(selected, filtered)
                if closing is None:
                    # As before: the last kept row's balance.
                    closing = filtered[-1]
                else:
                    last_date = _parse_date(closing.date_str)
                    if statement.end_date is None or statement.end_date < last_date:
                        statement.end_date = last_date
            elif filtered[0].balance:
                first_amount = (
                    -_parse_amount(filtered[0].money_out)
                    if filtered[0].money_out
                    and _is_primary_amount(filtered[0].money_out, cur)
                    else (
                        _parse_amount(filtered[0].money_in)
                        if filtered[0].money_in
                        and _is_primary_amount(filtered[0].money_in, cur)
                        else Decimal(0)
                    )
                )
                first_balance = _parse_amount(filtered[0].balance)
                statement.start_balance = first_balance - first_amount
            if closing is not None and closing.balance:
                statement.end_balance = _parse_amount(closing.balance)
            logger.info(
                "Statement: %s to %s, %d lines, start_balance=%s, end_balance=%s",
                (
                    statement.start_date.strftime("%Y-%m-%d")
                    if statement.start_date
                    else "?"
                ),
                statement.end_date.strftime("%Y-%m-%d") if statement.end_date else "?",
                len(statement.lines),
                statement.start_balance,
                statement.end_balance,
            )
        else:
            logger.warning("No transactions found for account=%r", self.account_filter)

        return statement

    @staticmethod
    def _closing_row_after_exclusion(
        selected: list[_RawTransaction], kept: list[_RawTransaction]
    ) -> _RawTransaction | None:
        """The row whose balance closes a statement that lost rows, or None.

        The last row before the exclusion in the same ledger (section and
        owner) as the last kept row, if its date and balance are readable;
        otherwise None.
        """

        def ledger(r: _RawTransaction) -> tuple[str, str | None]:
            return r.section, r.owner.lower() if r.owner else None

        last = next(r for r in reversed(selected) if ledger(r) == ledger(kept[-1]))
        try:
            _parse_date(last.date_str)
            _parse_amount(last.balance or "")
        except (ValueError, ArithmeticError):
            logger.warning(
                "Unreadable date or balance on the last excluded row (%r, %r)",
                last.date_str,
                last.balance,
            )
            return None
        return last

    def _record_period(
        self, section: str, owner: str | None, start: str, end: str
    ) -> None:
        """Record the period of a section heading (widened on repeats)."""
        key = (section, owner.lower() if owner else None)
        try:
            period = (_parse_date(start), _parse_date(end))
        except ValueError:
            period = None
        if period is None or period[0] > period[1]:
            logger.warning("Unreadable section period %r to %r", start, end)
            self._unreadable_periods.add(key)
            return
        if key in self._periods:
            old = self._periods[key]
            period = (min(old[0], period[0]), max(old[1], period[1]))
        self._periods[key] = period

    def _selected_period(self) -> tuple[datetime, datetime] | None:
        """The period of the sections the account setting selects.

        The same selection as _filter_transactions: "Current" and "Deposit"
        are the holder's own section; an owner name covers all of that
        owner's sections, so its period spans them.
        """
        acct = self.account_filter.lower()
        if acct in ("current", "deposit"):
            section = "Deposit" if acct == "deposit" else "Account"
            keys: list[tuple[str, str | None]] = [(section, None)]
        else:
            keys = [
                k for k in (*self._periods, *self._unreadable_periods) if k[1] == acct
            ]
        if any(k in self._unreadable_periods for k in keys):
            return None
        spans = [self._periods[k] for k in keys if k in self._periods]
        if not spans:
            return None
        return min(p[0] for p in spans), max(p[1] for p in spans)

    def _summary_only_statement(self, statement: Statement) -> Statement:
        """An empty statement from a summary-only PDF (no transactions).

        Its balances are the selected product's opening and closing balance
        from the "Balance summary" table; money in and out must be zero, or
        transactions exist that the parser did not find.
        """
        statement.currency = self.currency
        # The same identity as a statement with transactions (fails without).
        statement.bank_id = self._statement_bank_id()
        statement.account_id = self._statement_account_id()
        row = self._summary_row()
        if row is None:
            # Without the selected product's row, nothing shows that it had
            # no activity in the period.
            raise RevolutPDFFormatError(
                f"{self.filename!r}: no transaction table was recognised and "
                f"the balance summary has no row for account="
                f"{self.account_filter!r}."
            )
        _, opening, out, inn, closing = row
        if _parse_amount(out) != 0 or _parse_amount(inn) != 0:
            raise RevolutPDFFormatError(
                f"{self.filename!r}: the balance summary shows money in or "
                "out, but no transaction table was recognised."
            )
        if _amount_currency(closing) != self.currency:
            raise RevolutPDFFormatError(
                f"{self.filename!r}: the balance summary is in "
                f"{_amount_currency(closing)}, the statement in {self.currency}."
            )
        logger.info("Summary-only statement (no transactions in the period)")
        statement.start_balance = _parse_amount(opening)
        statement.end_balance = _parse_amount(closing)
        return statement

    def _summary_row(self) -> tuple[str, str, str, str, str] | None:
        """The "Balance summary" row of the selected account, if any.

        "Current" is the first "Account (...)" row and "Deposit" the
        "Deposit" row; a summary-only statement lists no owner rows.
        """
        acct = self.account_filter.lower()
        for row in self._summary:
            product = row[0].lower()
            if acct == "current" and product.startswith("account"):
                return row
            if acct == "deposit" and product.startswith("deposit"):
                return row
        return None

    def _filter_transactions(
        self, raw_transactions: list[_RawTransaction]
    ) -> list[_RawTransaction]:
        """Filter raw transactions based on the account setting.

        The account setting can be:
        - "Current" (default): main account holder's current account transactions
        - "Deposit": main account holder's deposit/savings transactions
        - An owner name (e.g. "Alex", "SAM"): all transactions belonging
          to that sub-account (current account, pockets, and savings combined)
        """
        if self._savings:
            # A savings statement holds one account: every row is its own.
            return raw_transactions

        acct = self.account_filter.lower()

        if acct in ("current", "deposit"):
            section_type = "Deposit" if acct == "deposit" else "Account"
            return [
                t
                for t in raw_transactions
                if t.section.lower() == section_type.lower() and t.owner is None
            ]

        # Sub-account: match owner name case-insensitively, include all sections
        return [
            t
            for t in raw_transactions
            if t.owner is not None and t.owner.lower() == acct
        ]

    def _extract_all_transactions(self) -> list:
        """Parse every transaction from the PDF across all pages and sections."""
        transactions: list = []
        current_section: str | None = None
        current_owner: str | None = None
        current_txn: _RawTransaction | None = None
        in_table = False
        self._sections_seen = 0
        self._header_rows_seen = 0
        self._periods = {}
        self._unreadable_periods = set()

        with pdfplumber.open(self.filename) as pdf:
            self._n_pages = len(pdf.pages)
            first_page_text = pdf.pages[0].extract_text() or ""
            self._extract_header_info(first_page_text, pdf.pages[0].extract_words())
            self._summary = _balance_summary(first_page_text)
            first_line = first_page_text.lstrip().split("\n", 1)[0]
            if _SAVINGS_TITLE_RE.match(first_line):
                self._savings = True
                return self._extract_savings_transactions(pdf)
            logger.info(
                "PDF: %d page(s), currency=%s, account_id=%s",
                self._n_pages,
                self.currency,
                self.account_id or self._base_account_id or "(not found)",
            )

            for page_num, page in enumerate(pdf.pages, 1):
                words = page.extract_words(keep_blank_chars=True)
                word_lines = self._group_words_by_line(words)
                logger.debug(
                    "  Page %d/%d: %d word-lines",
                    page_num,
                    self._n_pages,
                    len(word_lines),
                )

                for y, line_words in sorted(word_lines.items()):
                    line_text = " ".join(
                        w["text"] for w in sorted(line_words, key=lambda w: w["x0"])
                    )

                    # Check for "Reverted" sub-table — these transactions
                    # were charged and then reversed (net zero) and must
                    # not be included in the statement. Close any pending
                    # transaction and stop capturing until the next proper
                    # section header or balanced table header appears.
                    if _REVERTED_RE.match(line_text.strip()):
                        if current_txn:
                            transactions.append(current_txn)
                            current_txn = None
                        in_table = False
                        continue

                    # Check for section header
                    m = _SECTION_RE.match(line_text.strip())
                    if m:
                        if current_txn:
                            transactions.append(current_txn)
                            current_txn = None
                        current_owner = m.group(1)
                        current_section = _canonical_section(m.group(2))
                        in_table = False
                        self._sections_seen += 1
                        self._record_period(
                            current_section, current_owner, m.group(3), m.group(4)
                        )
                        logger.debug(
                            "  Page %d: section=%r owner=%r (%s to %s)",
                            page_num,
                            current_section,
                            current_owner,
                            m.group(3),
                            m.group(4),
                        )
                        continue

                    # Check for table header
                    if _looks_like_header_row(line_text):
                        in_table = True
                        self._header_rows_seen += 1
                        self._calibrate_from_header(line_words)
                        continue

                    if not in_table or current_section is None:
                        continue

                    # Skip footer
                    if "Report lost or stolen card" in line_text:
                        if current_txn:
                            transactions.append(current_txn)
                            current_txn = None
                        in_table = False
                        continue

                    # Classify words by x position
                    date_words = []
                    desc_words = []
                    money_out_words = []
                    money_in_words = []
                    balance_words = []

                    for w in sorted(line_words, key=lambda w: w["x0"]):
                        x = w["x0"]
                        if x < self._desc_x:
                            date_words.append(w["text"])
                        elif x < self._money_out_x:
                            desc_words.append(w["text"])
                        elif x < self._money_in_x:
                            money_out_words.append(w["text"])
                        elif x < self._balance_x:
                            money_in_words.append(w["text"])
                        else:
                            balance_words.append(w["text"])

                    date_text = " ".join(date_words).strip()
                    desc_text = " ".join(desc_words).strip()
                    money_out_text = " ".join(money_out_words).strip() or None
                    money_in_text = " ".join(money_in_words).strip() or None
                    balance_text = " ".join(balance_words).strip() or None

                    # New transaction line?
                    if _DATE_RE.match(date_text) and desc_text:
                        if current_txn:
                            transactions.append(current_txn)

                        # Filter secondary-currency amounts (keep only primary)
                        cur = self.currency
                        if money_out_text and not _is_primary_amount(
                            money_out_text, cur
                        ):
                            logger.debug(
                                "  Skipping non-%s money_out %r on %s %s",
                                cur,
                                money_out_text,
                                date_text,
                                desc_text,
                            )
                            money_out_text = None
                        if money_in_text and not _is_primary_amount(money_in_text, cur):
                            logger.debug(
                                "  Skipping non-%s money_in %r on %s %s",
                                cur,
                                money_in_text,
                                date_text,
                                desc_text,
                            )
                            money_in_text = None

                        current_txn = _RawTransaction(
                            date_str=date_text,
                            description=desc_text,
                            money_out=money_out_text,
                            money_in=money_in_text,
                            balance=balance_text,
                            section=current_section,
                            owner=current_owner,
                        )
                    elif (
                        current_txn
                        and desc_text
                        and not _is_foreign_amount(desc_text, self.currency)
                    ):
                        # Detail/continuation line; secondary currency lines are skipped
                        current_txn.detail_lines.append(desc_text)

        if current_txn:
            transactions.append(current_txn)

        return transactions

    def _extract_savings_transactions(self, pdf) -> list[_RawTransaction]:  # type: ignore[no-untyped-def]
        """Rows of a "Savings Statement" (see _SAVINGS_TITLE_RE).

        Per page: the table starts at its column-header row. Each date line
        is a transaction; a description line belongs to the nearest date line
        (descriptions wrap above and below it). Amounts are right-aligned,
        so each goes to the header (Money in, Money out, Balance) whose right
        edge is nearest to its own; the interest-rate column is ignored.
        """
        transactions: list[_RawTransaction] = []
        currencies: set[str | None] = set()
        table_started = False
        for page in pdf.pages:
            words = page.extract_words(keep_blank_chars=True)
            lines = self._group_words_by_line(words)
            header_y = None
            columns: dict[str, dict] = {}
            for y, line_words in sorted(lines.items()):
                text = " ".join(
                    w["text"] for w in sorted(line_words, key=lambda w: w["x0"])
                ).strip()
                if _SAVINGS_SECTION_RE.match(text):
                    self._sections_seen += 1
                    continue
                if header_y is None and _looks_like_header_row(text):
                    header_y = y
                    self._header_rows_seen += 1
                    columns = _savings_columns(line_words)
                    missing = {
                        "date",
                        "description",
                        "money_in",
                        "money_out",
                        "balance",
                    } - set(columns)
                    if missing:
                        raise RevolutPDFFormatError(
                            f"{self.filename!r}: savings-statement table header "
                            f"without the column(s) {sorted(missing)}."
                        )
            if header_y is None:
                # A page with transaction rows but no recognised header would
                # lose its rows without trace. Before the table, a row starts
                # with a date and holds an amount (the summary page's lines do
                # not), or its date wraps: a line starts with month and day
                # ("Jan 1,") on a page with amounts. After it, any amount counts.
                texts = [
                    " ".join(w["text"] for w in sorted(lw, key=lambda w: w["x0"]))
                    for _, lw in sorted(lines.items())
                ]
                has_amount = [bool(re.search(_AMOUNT_TOKEN, t)) for t in texts]
                # A wrapped date: "Jan 1," (not a full date, such as a cover
                # page's period) with its row's amount on one of the next lines.
                wrapped_row = any(
                    _starts_with_month_day(t)
                    and not _starts_with_date(t)
                    and any(has_amount[i : i + 3])
                    for i, t in enumerate(texts)
                )
                if any(has_amount) and (
                    table_started
                    or any(
                        _starts_with_date(t) and a for t, a in zip(texts, has_amount)
                    )
                    or wrapped_row
                ):
                    raise RevolutPDFFormatError(
                        f"{self.filename!r}: a savings-statement page has "
                        "transaction rows but no recognisable header."
                    )
                continue
            table_started = True
            desc_x = columns["description"]["x0"]
            money_cols = {
                k: columns[k]["x1"] for k in ("money_in", "money_out", "balance")
            }
            # Amounts are right-aligned under their header, so they end past
            # the leftmost money header's start; an amount quoted in a
            # description ends well before it.
            amounts_from_x = min(
                columns[k]["x0"] for k in ("money_in", "money_out", "balance")
            )
            # A row is anchored on its amount line; its date and description
            # wrap onto the lines around it ("Mar 12," above, "2025" below).
            anchors: list[dict] = []
            fragments: list[tuple[int, str, str]] = []  # (y, date, desc)
            for y, line_words in sorted(lines.items()):
                if y <= header_y:
                    continue
                date_parts, desc_parts, amounts = [], [], {}
                for w in sorted(line_words, key=lambda w: w["x0"]):
                    t = w["text"].strip()
                    if w["x1"] <= desc_x:
                        date_parts.append(t)
                    elif _RATE_RE.match(t) and w["x0"] > desc_x + 2:
                        # The interest-rate column (a percentage that starts
                        # a description line is description text).
                        continue
                    elif re.fullmatch(_AMOUNT_TOKEN, t) and w["x1"] > amounts_from_x:
                        col = min(
                            money_cols, key=lambda k: abs(money_cols[k] - w["x1"])
                        )
                        # Money in/out are magnitudes (the column is the
                        # direction); only the balance keeps its sign.
                        amounts[col] = t if col == "balance" else t.replace("-", "")
                    else:
                        desc_parts.append(t)
                if "money_in" in amounts and "money_out" in amounts:
                    # A 0.00 placeholder in one column is no movement.
                    for col in ("money_in", "money_out"):
                        if _parse_amount(amounts[col]) == 0:
                            del amounts[col]
                            break
                if amounts:
                    anchors.append({"y": y, "amounts": amounts, "frags": []})
                fragments.append((y, " ".join(date_parts), " ".join(desc_parts)))
            # A row's lines (amount line plus wrapped date/description lines)
            # sit at most one text line apart (about 1.3 text heights); rows
            # are separated by a wider gap (about 2.3). Group the lines at
            # gaps wider than _SAVINGS_ROW_GAP text heights; each group with
            # an amount line is one row.
            items = sorted(
                [(r["y"], r) for r in anchors]
                + [
                    (y, (y, d, t))
                    for y, d, t in fragments
                    if (d or t) and y - header_y > _SAVINGS_HEADER_SPAN
                ],
                key=lambda item: item[0],
            )
            heights = sorted(w["bottom"] - w["top"] for w in words)
            split_gap = _SAVINGS_ROW_GAP * heights[len(heights) // 2]
            groups: list[list] = []
            prev_y = None
            for y, item in items:
                if prev_y is None or y - prev_y > split_gap:
                    groups.append([])
                groups[-1].append((y, item))
                prev_y = y
            for group in groups:
                rows_in = [item for _, item in group if isinstance(item, dict)]
                if not rows_in:
                    continue  # not part of a row (e.g. a note under the table)
                for y, item in group:
                    if isinstance(item, tuple):
                        row = min(rows_in, key=lambda r: abs(r["y"] - y))
                        row["frags"].append(item)
            for r in anchors:
                frags = sorted(r["frags"])
                date_text = " ".join(d for _, d, _ in frags if d)
                description = " ".join(t for _, _, t in frags if t)
                if not _DATE_RE.match(date_text):
                    raise RevolutPDFFormatError(
                        f"{self.filename!r}: a savings-statement row with amounts "
                        "has no readable date."
                    )
                currencies.update(_amount_currency(a) for a in r["amounts"].values())
                transactions.append(
                    _RawTransaction(
                        date_str=date_text,
                        description=description,
                        money_out=r["amounts"].get("money_out"),
                        money_in=r["amounts"].get("money_in"),
                        balance=r["amounts"].get("balance"),
                        section="Deposit",
                        owner=None,
                    )
                )
        # The title names no currency; the amounts do.
        if currencies:
            if len(currencies) != 1 or None in currencies:
                raise RevolutPDFFormatError(
                    f"{self.filename!r}: savings-statement amounts are not in "
                    "one recognisable currency."
                )
            (found,) = currencies
            assert found is not None
            if self._configured_currency and found != self._configured_currency:
                raise RevolutPDFFormatError(
                    f"{self.filename!r}: the savings statement is in {found}, "
                    f"currency = {self._configured_currency} is configured."
                )
            self.currency = found
        return transactions

    def _calibrate_from_header(self, line_words: list) -> None:
        """Update column x-thresholds from the observed header row.

        Amount columns are right-aligned, so a number's x0 can be *less* than
        its header word's x0. To keep all numbers in the right bucket we use
        the midpoint between adjacent header x0's as each threshold. The
        description threshold uses the midpoint between Date and Description
        for the same reason applied to left-aligned columns: description
        words share the Description column's x0 to within PDF rendering
        jitter, so a threshold set exactly at that x0 will misclassify any
        description word whose rasterised x0 drifts even 0.001 below it.

        Falls back to keeping existing thresholds if the header words can't be
        resolved or if the resulting thresholds aren't strictly increasing
        (which would indicate we mis-identified one of the columns).
        """
        date_x: float | None = None
        desc_x: float | None = None
        balance_x: float | None = None
        money_positions: list[float] = []

        date_first = _HEADER_FIRST_TOKENS["date"]
        desc_first = _HEADER_FIRST_TOKENS["description"]
        balance_first = _HEADER_FIRST_TOKENS["balance"]
        money_first = (
            _HEADER_FIRST_TOKENS["money_out"] | _HEADER_FIRST_TOKENS["money_in"]
        )

        for w in sorted(line_words, key=lambda w: w["x0"]):
            # pdfplumber with keep_blank_chars=True returns multi-word labels
            # like "Money out" as a single word. Match on the first token so
            # both single-word ("Withdrawals") and multi-word ("Money out")
            # aliases calibrate identically.
            first = w["text"].strip().split(" ", 1)[0].casefold()
            x0 = w["x0"]
            if date_x is None and first in date_first:
                date_x = x0
            elif desc_x is None and first in desc_first:
                desc_x = x0
            elif first in money_first:
                money_positions.append(x0)
            elif balance_x is None and first in balance_first:
                balance_x = x0

        if desc_x is None or len(money_positions) < 2 or balance_x is None:
            logger.debug(
                "Header row incomplete (date=%s, desc=%s, money=%s, balance=%s) "
                "— keeping existing thresholds",
                date_x,
                desc_x,
                money_positions,
                balance_x,
            )
            return

        money_out_x, money_in_x = money_positions[0], money_positions[1]
        # If Date was matched, use the midpoint. Otherwise fall back to the
        # Description x0 itself — still wrong at sub-point precision, but the
        # best we can do without both endpoints.
        new_desc_x = (date_x + desc_x) / 2 if date_x is not None else desc_x
        new_money_out_x = (desc_x + money_out_x) / 2
        new_money_in_x = (money_out_x + money_in_x) / 2
        new_balance_x = (money_in_x + balance_x) / 2

        # Sanity check: thresholds must be strictly left-to-right. Anything
        # else means we mislabelled a word (e.g. "Balance" appearing before
        # "Description") and committing these values would misclassify every
        # subsequent transaction row.
        if not (new_desc_x < new_money_out_x < new_money_in_x < new_balance_x):
            logger.warning(
                "Calibration produced non-monotonic thresholds "
                "(desc=%.1f money_out=%.1f money_in=%.1f balance=%.1f) — "
                "keeping previous values",
                new_desc_x,
                new_money_out_x,
                new_money_in_x,
                new_balance_x,
            )
            return

        self._desc_x = new_desc_x
        self._money_out_x = new_money_out_x
        self._money_in_x = new_money_in_x
        self._balance_x = new_balance_x

        logger.debug(
            "Calibrated columns: desc=%.1f money_out=%.1f money_in=%.1f balance=%.1f",
            self._desc_x,
            self._money_out_x,
            self._money_in_x,
            self._balance_x,
        )

    def _extract_header_info(
        self, first_page_text: str, first_page_words: list | None = None
    ) -> None:
        m = _CURRENCY_RE.search(first_page_text)
        if m:
            self.currency = m.group(1)
            logger.debug("Currency extracted from PDF: %s", self.currency)

        # The account details stand above the first table; below it a
        # transaction description ("BIC SERVICES", an IBAN in a transfer)
        # must not be taken for the account's own. A table starts at a
        # section heading, a column-header row, the "Reverted" marker or a
        # row that begins with a date (pending tables included).
        header_lines: list[str] = []
        for line in first_page_text.splitlines():
            if _starts_table(line.strip()):
                break
            header_lines.append(line)
        header_text = "\n".join(header_lines)

        # A configured account_id is the identity; the printed one is then
        # neither needed nor logged.
        if not self.account_id:
            self._base_account_id = self._extract_account_id(header_text)
            if self._base_account_id:
                logger.debug("Account ID from PDF: %s", self._base_account_id)

        if not self.bank_id and self._details_block(header_text) == "sort":
            # UK details carry no BIC; a UK account's bank is identified by
            # its sort code (the OFX BANKID for UK banks), read from the same
            # field as the ACCTID.
            sc = _SORT_CODE_RE.search(header_text)
            if sc:
                self.bank_id = sc.group(1)
                logger.debug("Sort code as BANKID: %s", self.bank_id)
        if not self.bank_id:
            bic = _bic_in_details_column(
                first_page_words or [], block=self._details_block(header_text)
            )
            if bic:
                # Normalised: the same BIC printed with or without "XXX"
                # gives one identity. A configured bank_id is kept as is.
                self.bank_id = normalize_bic(bic)
                logger.debug("BIC from PDF: %s", self.bank_id)

    def _statement_bank_id(self) -> str:
        """BANKID: the configured ``bank_id``, else the BIC on the statement."""
        if not self.bank_id:
            raise ParseError(
                0,
                f"{self.filename!r}: no BIC found on the statement; "
                "set bank_id in the plugin configuration.",
            )
        return check_bank_id(self.bank_id, self.filename)

    def _statement_account_id(self) -> str:
        """ACCTID: one identity per sub-account.

        The configured ``account_id`` wins. Otherwise the main account
        ("Current") is identified by the statement's IBAN (or UK sort code and
        account number) and every other sub-account — the deposit, or a
        shared owner's account — by an ID derived from it
        (``sub_account_id``), so no two sub-accounts share an identity.
        """
        if self.account_id:
            return self.account_id
        if not self._base_account_id:
            raise ParseError(
                0,
                f"{self.filename!r}: no IBAN or account number found on the "
                "statement; set account_id in the plugin configuration.",
            )
        # Lower-cased like _filter_transactions, so two owners it tells apart
        # never share an identity.
        acct = self.account_filter.lower()
        if acct == "current":
            return self._base_account_id
        sub_account = "deposit" if acct == "deposit" else f"owner:{acct}"
        return sub_account_id(self._base_account_id, sub_account)

    def _details_block(self, text: str) -> str:
        """The details block the account ID is read from: "sort" or "iban".

        The same rule as _extract_account_id: a GBP statement with UK
        coordinates is identified by them, any other by its IBAN.
        """
        if self.currency == "GBP" and ("Sort Code" in text or "Account Number" in text):
            if _SORT_CODE_RE.search(text) and _ACCOUNT_NUMBER_RE.search(text):
                return "sort"
            # UK details that cannot be read must not fall back to the
            # IBAN block: that is another account (the EUR one).
            raise ParseError(
                0,
                f"{self.filename!r}: the UK account details (Sort Code, "
                "Account Number) cannot be read; set account_id and bank_id "
                "in the plugin configuration.",
            )
        return "iban"

    def _extract_account_id(self, text: str) -> str:
        """Extract a stable per-currency account identifier.

        GBP statements use Sort Code + Account Number (UK bank coordinates)
        and the IBAN field contains the main EUR account — so for GBP we
        prefer the UK coordinates. For other currencies, the first IBAN
        wins. Returns an empty string if nothing is found.
        """
        if self._details_block(text) == "sort":
            sc = _SORT_CODE_RE.search(text)
            an = _ACCOUNT_NUMBER_RE.search(text)
            if sc and an:
                return f"GB-{sc.group(1)}-{an.group(1)}"

        m = _IBAN_RE.search(text)
        if m:
            return m.group(1)
        return ""

    def _group_words_by_line(self, words: list) -> dict[int, list]:
        lines: dict[int, list] = {}
        for w in words:
            y = round(w["top"] / 3) * 3
            if y not in lines:
                lines[y] = []
            lines[y].append(w)
        return lines

    def _to_statement_line(self, raw: _RawTransaction) -> StatementLine:
        sl = StatementLine()
        sl.date = _parse_date(raw.date_str)

        cur = self.currency
        if raw.money_out and _is_primary_amount(raw.money_out, cur):
            sl.amount = -_parse_amount(raw.money_out)
        elif raw.money_in and _is_primary_amount(raw.money_in, cur):
            sl.amount = _parse_amount(raw.money_in)
        else:
            sl.amount = Decimal(0)
            logger.warning(
                "Transaction on %s has no %s amount: %r (out=%r, in=%r)",
                raw.date_str,
                cur,
                raw.description,
                raw.money_out,
                raw.money_in,
            )

        sl.memo = raw.description
        if raw.detail_lines:
            sl.memo = raw.description + " | " + " | ".join(raw.detail_lines)

        sl.id = _make_id(sl.date, sl.amount, sl.memo)

        ttype = _match_txn_type(raw.description)
        if ttype:
            sl.trntype = ttype
        elif sl.amount > 0:
            sl.trntype = "CREDIT"
            logger.debug(
                "No type-map match for %r — falling back to CREDIT (amount=%s)",
                raw.description,
                sl.amount,
            )
        else:
            sl.trntype = "DEBIT"
            logger.debug(
                "No type-map match for %r — falling back to DEBIT (amount=%s)",
                raw.description,
                sl.amount,
            )

        return sl
