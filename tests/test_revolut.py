from __future__ import annotations

import csv
import logging
import os
import tempfile
from datetime import datetime
from decimal import Decimal
from typing import Optional

import pytest
from fpdf import FPDF
from ofxstatement.exceptions import ParseError
from ofxstatement.ofx import OfxWriter
from ofxstatement.statement import Statement
from ofxstatement.ui import UI

from ofxstatement_revolut import (
    is_internal_pocket_transfer,
    normalize_bic,
    sub_account_id,
)
from ofxstatement_revolut.csv_parser import (
    RevolutCSVFormatError,
    _parse_csv_amount,
)
from ofxstatement_revolut.pdf_parser import (
    _CURRENCY_RE,
    _SECTION_RE,
    RevolutNoTransactionsError,
    RevolutPDFFormatError,
    RevolutPDFParser,
    _canonical_section,
    _looks_like_header_row,
    _match_txn_type,
    _parse_date,
    _RawTransaction,
)
from ofxstatement_revolut.plugin import RevolutPlugin

# fpdf mm coordinates that produce the pdfplumber point-coordinates the parser expects
_X_DATE = 15.2  # -> ~43pt
_X_DESC = 44.1  # -> ~125pt
_X_MONEY_OUT = 118.2  # -> ~335pt
_X_MONEY_IN = 147.1  # -> ~417pt
_X_BALANCE = 185.6  # -> ~526pt

_FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _write_section(
    pdf: FPDF,
    y: float,
    header: str,
    transactions: list[tuple[str, str, str | None, str | None, str]],
) -> float:
    """Write a section header, table header, transaction rows, and footer.

    Returns the updated y position.
    """
    pdf.set_font("dejavu", size=12)
    pdf.text(10, y, header)
    y += 8

    pdf.set_font("dejavu", size=10)
    pdf.text(_X_DATE, y, "Date")
    pdf.text(_X_DESC, y, "Description")
    pdf.text(_X_MONEY_OUT, y, "Money out")
    pdf.text(_X_MONEY_IN, y, "Money in")
    pdf.text(_X_BALANCE, y, "Balance")
    y += 6

    for date, desc, money_out, money_in, balance in transactions:
        pdf.text(_X_DATE, y, date)
        pdf.text(_X_DESC, y, desc)
        if money_out:
            pdf.text(_X_MONEY_OUT, y, money_out)
        if money_in:
            pdf.text(_X_MONEY_IN, y, money_in)
        pdf.text(_X_BALANCE, y, balance)
        y += 6

    y += 4
    pdf.text(10, y, "Report lost or stolen card")
    y += 10
    return y


# Type alias for sub-account sections: (owner, section_type, transactions)
_SubAccountSection = tuple[
    str, str, list[tuple[str, str, Optional[str], Optional[str], str]]
]


def _make_pdf(
    transactions: list[tuple[str, str, str | None, str | None, str]],
    iban: str = "DE89370400440532013000",
    currency: str = "EUR",
    section: str = "Account",
    date_range: tuple[str, str] = ("January 1, 2025", "January 31, 2025"),
    deposit_transactions: (
        list[tuple[str, str, str | None, str | None, str]] | None
    ) = None,
    sub_accounts: list[_SubAccountSection] | None = None,
    sort_code: str | None = None,
    account_number: str | None = None,
) -> str:
    """Generate a minimal Revolut-style PDF and return its path.

    Each transaction is (date, description, money_out, money_in, balance).

    sub_accounts is a list of (owner, section_type, transactions) tuples.
    section_type is "account" or "Deposit" (lowercase "account" matches real
    Revolut PDFs for sub-accounts).  The header is rendered as:
        "Alice's account transactions from ..."
    """
    pdf = FPDF()
    pdf.add_font("dejavu", "", _FONT_PATH)
    pdf.set_font("dejavu", size=10)

    pdf.add_page()
    y = 15.0

    # Header
    pdf.set_font("dejavu", size=16)
    pdf.text(140, y, f"{currency} Statement")
    y += 8
    pdf.set_font("dejavu", size=10)
    pdf.text(10, y, "JANE DOE")
    y += 6
    if iban:
        pdf.text(10, y, f"IBAN {iban}")
        y += 4
        pdf.text(10, y, "BIC TESTDE2XXXX")
        y += 4
    if sort_code and account_number:
        pdf.text(10, y, f"Sort Code {sort_code}")
        y += 4
        pdf.text(10, y, f"Account Number {account_number}")
        y += 4
    y += 6

    # Main account section
    header = f"{section} transactions from {date_range[0]} to {date_range[1]}"
    y = _write_section(pdf, y, header, transactions)

    # Optional deposit section
    if deposit_transactions:
        header = f"Deposit transactions from {date_range[0]} to {date_range[1]}"
        y = _write_section(pdf, y, header, deposit_transactions)

    # Optional sub-account sections
    if sub_accounts:
        for owner, section_type, sub_txns in sub_accounts:
            header = (
                f"{owner}'s {section_type} transactions from "
                f"{date_range[0]} to {date_range[1]}"
            )
            y = _write_section(pdf, y, header, sub_txns)

    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    pdf.output(path)
    return path


def _make_csv(
    rows: list[tuple[str, str, str, str, str, str, str, str, str, str]],
) -> str:
    """Generate a minimal Revolut CSV file and return its path.

    Each row is (Type, Product, Started Date, Completed Date, Description,
                 Amount, Fee, Currency, State, Balance).
    """
    fd, path = tempfile.mkstemp(suffix=".csv")
    os.close(fd)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "Type",
                "Product",
                "Started Date",
                "Completed Date",
                "Description",
                "Amount",
                "Fee",
                "Currency",
                "State",
                "Balance",
            ]
        )
        for row in rows:
            writer.writerow(row)
    return path


class TestIsInternalPocketTransfer:
    """Pure-function tests for the description-pattern matcher."""

    @pytest.mark.parametrize(
        "description",
        [
            "To EUR Savings",
            "From EUR Savings",
            "To EUR Shared Savings",
            "From EUR Shared Savings",
            "To EUR Pocket Money",
            "From USD Travel Fund",
            "To GBP Holiday",
            "To pocket EUR New Laptop from EUR",
            "Pocket Withdrawal",
        ],
    )
    def test_matches_pocket_transfer_shapes(self, description: str) -> None:
        assert is_internal_pocket_transfer(description)

    @pytest.mark.parametrize(
        "description",
        [
            # Real transfers to people / entities — must NOT match
            "Transfer to JANE DOE",
            "Transfer from ACME CORP",
            "To PayPal (Europe) S.a r.l. et Cie, S.C.A.",
            "To John Smith",  # Person name (not a 3-letter currency code)
            "To Example Collect",
            # Card payments — start with merchant name, not "To"
            "Amazon",
            "BAUHAUS",
            # Three-letter merchant name not followed by typical pocket structure
            # — protected by the explicit ISO-4217 currency-code allowlist.
            "To Example Motors",
            "From Example Employer",
            # Empty / blank
            "",
            "   ",
        ],
    )
    def test_does_not_match_real_transactions(self, description: str) -> None:
        assert not is_internal_pocket_transfer(description)


class TestPDFParser:
    def test_pdf_parse_logs_plugin_version_first(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """First INFO line records the plugin version, for install diagnostics."""
        path = _make_pdf(
            [
                ("Jan 5, 2025", "Coffee", "€5.00", None, "€995.00"),
            ]
        )
        try:
            with caplog.at_level("INFO", logger="ofxstatement_revolut.pdf_parser"):
                RevolutPlugin(UI(), {}).get_parser(path).parse()
            assert caplog.records, "no log records captured"
            first = caplog.records[0]
            assert "ofxstatement-revolut version" in first.getMessage()
        finally:
            os.unlink(path)

    def test_pdf_pocket_transfers_kept_by_default(self) -> None:
        """Default behaviour preserves pocket-transfer rows."""
        path = _make_pdf(
            [
                ("Jan 5, 2025", "Coffee Shop", "€3.50", None, "€996.50"),
                ("Jan 6, 2025", "To EUR Savings", "€100.00", None, "€896.50"),
                ("Jan 8, 2025", "From EUR Savings", None, "€50.00", "€946.50"),
            ]
        )
        try:
            stmt = RevolutPlugin(UI(), {"account": "Current"}).get_parser(path).parse()
            assert len(stmt.lines) == 3
            memos = [sl.memo or "" for sl in stmt.lines]
            assert any("To EUR Savings" in m for m in memos)
            assert any("From EUR Savings" in m for m in memos)
        finally:
            os.unlink(path)

    def test_pdf_pocket_transfers_dropped_when_setting_enabled(self) -> None:
        """`exclude_internal_pocket_transfers = true` drops "(To|From) <CCY> …" rows."""
        path = _make_pdf(
            [
                ("Jan 5, 2025", "Coffee Shop", "€3.50", None, "€996.50"),
                ("Jan 6, 2025", "To EUR Savings", "€100.00", None, "€896.50"),
                ("Jan 8, 2025", "From EUR Savings", None, "€50.00", "€946.50"),
                ("Jan 10, 2025", "Transfer to JANE DOE", "€25.00", None, "€921.50"),
            ]
        )
        try:
            plugin = RevolutPlugin(
                UI(),
                {
                    "account": "Current",
                    "exclude_internal_pocket_transfers": "true",
                },
            )
            stmt = plugin.get_parser(path).parse()
            assert len(stmt.lines) == 2
            memos = " | ".join(sl.memo or "" for sl in stmt.lines)
            assert "EUR Savings" not in memos
            assert "Coffee Shop" in memos
            assert "Transfer to JANE DOE" in memos
        finally:
            os.unlink(path)

    def test_parse_account_transactions(self) -> None:
        path = _make_pdf(
            [
                ("Jan 5, 2025", "Transfer to John Smith", "€50.00", None, "€950.00"),
                (
                    "Jan 10, 2025",
                    "Payment from Acme Corp",
                    None,
                    "€200.00",
                    "€1,150.00",
                ),
                ("Jan 15, 2025", "Grocery Store", "€35.50", None, "€1,114.50"),
            ]
        )
        try:
            plugin = RevolutPlugin(UI(), {"account": "Current"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()

            assert stmt.currency == "EUR"
            assert stmt.account_id == "DE89370400440532013000"
            assert stmt.bank_id == "TESTDE2X"  # the printed BIC, 8-character form
            assert len(stmt.lines) == 3

            assert stmt.lines[0].amount == Decimal("-50.00")
            assert stmt.lines[0].trntype == "XFER"
            assert stmt.lines[0].date is not None
            assert stmt.lines[0].date.strftime("%Y-%m-%d") == "2025-01-05"
            assert stmt.lines[0].memo == "Transfer to John Smith"

            assert stmt.lines[1].amount == Decimal("200.00")
            assert stmt.lines[1].trntype == "DEP"
            assert stmt.lines[1].date is not None
            assert stmt.lines[1].date.strftime("%Y-%m-%d") == "2025-01-10"

            assert stmt.lines[2].amount == Decimal("-35.50")
            assert stmt.lines[2].date is not None
            assert stmt.lines[2].date.strftime("%Y-%m-%d") == "2025-01-15"

            # Balances: start = first_balance - first_amount = 950 - (-50) = 1000
            assert stmt.start_balance == Decimal("1000.00")
            assert stmt.end_balance == Decimal("1114.50")

            # IDs should be stable SHA256 hashes, not index-based
            assert stmt.lines[0].id is not None
            assert len(stmt.lines[0].id) == 16
            assert all(c in "0123456789abcdef" for c in stmt.lines[0].id)
        finally:
            os.unlink(path)

    def test_stable_ids_across_runs(self) -> None:
        """Same input should produce the same IDs every time."""
        path = _make_pdf(
            [
                ("Jan 5, 2025", "Transfer to John Smith", "€50.00", None, "€950.00"),
            ]
        )
        try:
            plugin = RevolutPlugin(UI(), {"account": "Current"})
            id1 = plugin.get_parser(path).parse().lines[0].id
            id2 = plugin.get_parser(path).parse().lines[0].id
            assert id1 == id2
        finally:
            os.unlink(path)

    def test_parse_deposit_transactions(self) -> None:
        path = _make_pdf(
            transactions=[
                ("Jan 5, 2025", "Transfer to someone", "€50.00", None, "€950.00"),
            ],
            deposit_transactions=[
                (
                    "Jan 1, 2025",
                    "Net Interest Paid for Jan 1",
                    None,
                    "€0.05",
                    "€10,000.05",
                ),
                (
                    "Jan 2, 2025",
                    "Net Interest Paid for Jan 2",
                    None,
                    "€0.05",
                    "€10,000.10",
                ),
                ("Jan 3, 2025", "From EUR Savings", "€100.00", None, "€9,900.10"),
            ],
        )
        try:
            plugin = RevolutPlugin(UI(), {"account": "Deposit"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()

            assert len(stmt.lines) == 3
            assert stmt.lines[0].memo == "Net Interest Paid for Jan 1"
            assert stmt.lines[0].amount == Decimal("0.05")
            assert stmt.lines[0].trntype == "INT"
            assert stmt.lines[2].amount == Decimal("-100.00")
        finally:
            os.unlink(path)

    def test_account_id_from_settings_overrides_iban(self) -> None:
        path = _make_pdf(
            [
                ("Jan 5, 2025", "Some payment", "€10.00", None, "€90.00"),
            ]
        )
        try:
            plugin = RevolutPlugin(UI(), {"account_id": "MY_CUSTOM_ID"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()
            assert stmt.account_id == "MY_CUSTOM_ID"
        finally:
            os.unlink(path)

    def test_negative_amounts_for_outgoing(self) -> None:
        path = _make_pdf(
            [
                ("Jan 5, 2025", "To EUR Savings", "€500.00", None, "€500.00"),
                ("Jan 10, 2025", "From EUR Savings", None, "€200.00", "€700.00"),
            ]
        )
        try:
            plugin = RevolutPlugin(UI(), {"account": "Current"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()

            assert stmt.lines[0].amount == Decimal("-500.00")
            assert stmt.lines[0].trntype == "XFER"
            assert stmt.lines[1].amount == Decimal("200.00")
            assert stmt.lines[1].trntype == "XFER"
        finally:
            os.unlink(path)

    def test_transaction_type_detection(self) -> None:
        path = _make_pdf(
            [
                ("Jan 1, 2025", "Transfer to Someone", "€10.00", None, "€990.00"),
                ("Jan 2, 2025", "Payment from Someone", None, "€50.00", "€1,040.00"),
                ("Jan 3, 2025", "Premium plan fee", "€7.99", None, "€1,032.01"),
                ("Jan 4, 2025", "Exchanged to GBP", "€100.00", None, "€932.01"),
                ("Jan 5, 2025", "Coffee Shop", "€4.50", None, "€927.51"),
                ("Jan 6, 2025", "Net Interest Paid", None, "€0.05", "€927.56"),
            ]
        )
        try:
            plugin = RevolutPlugin(UI(), {"account": "Current"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()

            assert stmt.lines[0].trntype == "XFER"
            assert stmt.lines[1].trntype == "DEP"
            assert stmt.lines[2].trntype == "FEE"
            assert stmt.lines[3].trntype == "XFER"
            assert stmt.lines[4].trntype == "DEBIT"
            assert stmt.lines[5].trntype == "INT"
        finally:
            os.unlink(path)

    def test_detail_lines_in_memo(self) -> None:
        """Detail/continuation lines should be appended to memo."""
        pdf = FPDF()
        pdf.add_font("dejavu", "", _FONT_PATH)
        pdf.set_font("dejavu", size=10)
        pdf.add_page()

        y = 15.0
        pdf.set_font("dejavu", size=16)
        pdf.text(140, y, "EUR Statement")
        y += 8
        pdf.set_font("dejavu", size=10)
        pdf.text(10, y, "IBAN DE89370400440532013000")
        y += 10

        pdf.set_font("dejavu", size=12)
        pdf.text(10, y, "Account transactions from January 1, 2025 to January 31, 2025")
        y += 8

        pdf.set_font("dejavu", size=10)
        pdf.text(_X_DATE, y, "Date")
        pdf.text(_X_DESC, y, "Description")
        pdf.text(_X_MONEY_OUT, y, "Money out")
        pdf.text(_X_MONEY_IN, y, "Money in")
        pdf.text(_X_BALANCE, y, "Balance")
        y += 6

        # Transaction with detail lines
        pdf.text(_X_DATE, y, "Jan 5, 2025")
        pdf.text(_X_DESC, y, "Online Store")
        pdf.text(_X_MONEY_OUT, y, "€29.90")
        pdf.text(_X_BALANCE, y, "€970.10")
        y += 5
        pdf.text(_X_DESC, y, "To: Example Shop GmbH, Berlin")
        y += 5
        pdf.text(_X_DESC, y, "Card: 1234******5678")
        y += 8

        pdf.text(10, y, "Report lost or stolen card")

        fd, path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        pdf.output(path)

        try:
            plugin = RevolutPlugin(UI(), {"account": "Current", "bank_id": "TESTDE2X"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()

            assert len(stmt.lines) == 1
            assert stmt.lines[0].memo is not None
            assert "Online Store" in stmt.lines[0].memo
            assert "Example Shop GmbH" in stmt.lines[0].memo
            assert "1234******5678" in stmt.lines[0].memo
        finally:
            os.unlink(path)

    def test_start_and_end_dates(self) -> None:
        path = _make_pdf(
            [
                ("Mar 1, 2025", "First txn", "€10.00", None, "€990.00"),
                ("Mar 15, 2025", "Middle txn", None, "€50.00", "€1,040.00"),
                ("Mar 31, 2025", "Last txn", "€5.00", None, "€1,035.00"),
            ],
            date_range=("March 1, 2025", "March 31, 2025"),
        )
        try:
            plugin = RevolutPlugin(UI(), {"account": "Current"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()

            assert stmt.start_date is not None
            assert stmt.end_date is not None
            assert stmt.start_date.strftime("%Y-%m-%d") == "2025-03-01"
            assert stmt.end_date.strftime("%Y-%m-%d") == "2025-03-31"
        finally:
            os.unlink(path)

    def test_sub_account_selection(self) -> None:
        """account="Alice" returns only Alice's transactions across all sections."""
        path = _make_pdf(
            transactions=[
                ("Jan 5, 2025", "Transfer to someone", "€50.00", None, "€950.00"),
            ],
            sub_accounts=[
                (
                    "Alice",
                    "account",
                    [
                        (
                            "Jan 3, 2025",
                            "Transfer from Bob",
                            None,
                            "€100.00",
                            "€600.00",
                        ),
                        (
                            "Jan 7, 2025",
                            "To pocket Vacation",
                            "€50.00",
                            None,
                            "€550.00",
                        ),
                    ],
                ),
                (
                    "Alice",
                    "Deposit",
                    [
                        (
                            "Jan 2, 2025",
                            "Net Interest Paid",
                            None,
                            "€0.03",
                            "€2,000.03",
                        ),
                    ],
                ),
                (
                    "Bob",
                    "account",
                    [
                        (
                            "Jan 4, 2025",
                            "Transfer from Alice",
                            None,
                            "€50.00",
                            "€350.00",
                        ),
                    ],
                ),
            ],
        )
        try:
            plugin = RevolutPlugin(UI(), {"account": "Alice"})
            stmt = plugin.get_parser(path).parse()

            # Alice has 2 account + 1 deposit = 3 transactions
            assert len(stmt.lines) == 3
            assert stmt.lines[0].memo == "Transfer from Bob"
            assert stmt.lines[0].trntype == "XFER"
            assert stmt.lines[1].memo == "To pocket Vacation"
            assert stmt.lines[1].trntype == "XFER"
            assert stmt.lines[2].memo == "Net Interest Paid"
            assert stmt.lines[2].trntype == "INT"
        finally:
            os.unlink(path)

    def test_sub_account_excluded_from_current(self) -> None:
        """account="Current" must not include sub-account transactions."""
        path = _make_pdf(
            transactions=[
                ("Jan 5, 2025", "Main account txn", "€50.00", None, "€950.00"),
            ],
            sub_accounts=[
                (
                    "Alice",
                    "account",
                    [
                        ("Jan 3, 2025", "Alice txn", None, "€100.00", "€600.00"),
                    ],
                ),
            ],
        )
        try:
            plugin = RevolutPlugin(UI(), {"account": "Current"})
            stmt = plugin.get_parser(path).parse()

            assert len(stmt.lines) == 1
            assert stmt.lines[0].memo == "Main account txn"
        finally:
            os.unlink(path)

    def test_pocket_transaction_types(self) -> None:
        """Pocket transactions should be classified as XFER."""
        path = _make_pdf(
            transactions=[
                ("Jan 1, 2025", "To pocket Holiday", "€200.00", None, "€800.00"),
                (
                    "Jan 2, 2025",
                    "Pocket Withdrawal Holiday",
                    None,
                    "€100.00",
                    "€900.00",
                ),
            ],
        )
        try:
            plugin = RevolutPlugin(UI(), {"account": "Current"})
            stmt = plugin.get_parser(path).parse()

            assert stmt.lines[0].trntype == "XFER"
            assert stmt.lines[1].trntype == "XFER"
        finally:
            os.unlink(path)

    def test_usd_statement(self) -> None:
        """USD statements use $ as amount prefix."""
        path = _make_pdf(
            currency="USD",
            transactions=[
                ("Jan 5, 2025", "OnlyFans", "$8.93", None, "$100.00"),
                ("Jan 10, 2025", "Exchanged to USD", None, "$150.00", "$250.00"),
            ],
        )
        try:
            stmt = RevolutPlugin(UI(), {}).get_parser(path).parse()
            assert stmt.currency == "USD"
            assert len(stmt.lines) == 2
            assert stmt.lines[0].amount == Decimal("-8.93")
            assert stmt.lines[1].amount == Decimal("150.00")
            assert stmt.lines[1].trntype == "XFER"
        finally:
            os.unlink(path)

    def test_gbp_statement_with_sort_code(self) -> None:
        """GBP statements use £ prefix and Sort Code + Account Number as ID."""
        path = _make_pdf(
            currency="GBP",
            iban="",
            sort_code="042909",
            account_number="78370523",
            transactions=[
                ("Jan 23, 2025", "NOW TV", "£34.99", None, "£165.01"),
                (
                    "Jan 26, 2025",
                    "SWIFT Transfer to Buckles",
                    "£100.00",
                    None,
                    "£65.01",
                ),
            ],
        )
        try:
            stmt = RevolutPlugin(UI(), {"bank_id": "REVOGB21"}).get_parser(path).parse()
            assert stmt.currency == "GBP"
            assert stmt.account_id == "GB-042909-78370523"
            assert len(stmt.lines) == 2
            assert stmt.lines[0].amount == Decimal("-34.99")
            assert stmt.lines[1].trntype == "XFER"  # SWIFT Transfer to → XFER
        finally:
            os.unlink(path)

    def test_try_suffix_currency(self) -> None:
        """Turkish Lira uses 'TRY' as trailing code, not a prefix symbol."""
        path = _make_pdf(
            currency="TRY",
            transactions=[
                (
                    "Dec 1, 2025",
                    "Exchanged to TRY",
                    None,
                    "2,452.59 TRY",
                    "2,452.59 TRY",
                ),
                (
                    "Dec 27, 2025",
                    "Example Telecom",
                    "695.00 TRY",
                    None,
                    "1,757.59 TRY",
                ),
            ],
        )
        try:
            stmt = RevolutPlugin(UI(), {}).get_parser(path).parse()
            assert stmt.currency == "TRY"
            assert len(stmt.lines) == 2
            assert stmt.lines[0].amount == Decimal("2452.59")
            assert stmt.lines[1].amount == Decimal("-695.00")
        finally:
            os.unlink(path)

    def test_column_thresholds_calibrated_from_header(self) -> None:
        """Parser must adapt to PDFs whose columns are offset from defaults.

        Shifts every column by +40 mm so the date/desc/amount words land
        well outside the hardcoded default thresholds. Without runtime
        calibration from the header row, parsing would misclassify every
        word.
        """
        x_offset = 40.0
        pdf = FPDF()
        pdf.add_font("dejavu", "", _FONT_PATH)
        pdf.set_font("dejavu", size=10)
        pdf.add_page()
        y = 15.0
        pdf.set_font("dejavu", size=16)
        pdf.text(140, y, "EUR Statement")
        y += 8
        pdf.set_font("dejavu", size=10)
        pdf.text(10, y, "JANE DOE")
        y += 6
        pdf.text(10, y, "IBAN DE89370400440532013000")
        y += 10

        pdf.set_font("dejavu", size=12)
        pdf.text(10, y, "Account transactions from January 1, 2025 to January 31, 2025")
        y += 8

        pdf.set_font("dejavu", size=10)
        pdf.text(_X_DATE + x_offset, y, "Date")
        pdf.text(_X_DESC + x_offset, y, "Description")
        pdf.text(_X_MONEY_OUT + x_offset, y, "Money out")
        pdf.text(_X_MONEY_IN + x_offset, y, "Money in")
        pdf.text(_X_BALANCE + x_offset, y, "Balance")
        y += 6

        pdf.text(_X_DATE + x_offset, y, "Jan 5, 2025")
        pdf.text(_X_DESC + x_offset, y, "Transfer to John Smith")
        pdf.text(_X_MONEY_OUT + x_offset, y, "€50.00")
        pdf.text(_X_BALANCE + x_offset, y, "€950.00")
        y += 10
        pdf.text(10, y, "Report lost or stolen card")

        fd, path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        pdf.output(path)

        try:
            plugin = RevolutPlugin(UI(), {"account": "Current", "bank_id": "TESTDE2X"})
            parser = plugin.get_parser(path)
            assert isinstance(parser, RevolutPDFParser)
            stmt = parser.parse()

            # Calibrated thresholds must have shifted well past the defaults
            # (a +40mm shift is ~113pt; defaults are 120/300/400/500).
            # desc_x is the midpoint between Date (~156pt) and Description
            # (~238pt), so ~197pt — well above the 120pt default.
            assert parser._desc_x > 150
            assert parser._money_out_x > 320
            assert parser._money_in_x > 450
            assert parser._balance_x > 550

            assert len(stmt.lines) == 1
            assert stmt.lines[0].amount == Decimal("-50.00")
            assert stmt.lines[0].memo == "Transfer to John Smith"
        finally:
            os.unlink(path)

    def test_header_row_fuzzy_match_renamed_columns(self) -> None:
        """A renamed column (e.g. Withdrawals/Deposits) must still be parsed."""
        pdf = FPDF()
        pdf.add_font("dejavu", "", _FONT_PATH)
        pdf.add_page()
        y = 15.0
        pdf.set_font("dejavu", size=16)
        pdf.text(140, y, "EUR Statement")
        y += 8
        pdf.set_font("dejavu", size=10)
        pdf.text(10, y, "IBAN DE89370400440532013000")
        y += 10

        pdf.set_font("dejavu", size=12)
        pdf.text(10, y, "Account transactions from January 1, 2025 to January 31, 2025")
        y += 8

        pdf.set_font("dejavu", size=10)
        pdf.text(_X_DATE, y, "Date")
        pdf.text(_X_DESC, y, "Details")
        pdf.text(_X_MONEY_OUT, y, "Withdrawals")
        pdf.text(_X_MONEY_IN, y, "Deposits")
        pdf.text(_X_BALANCE, y, "Balance")
        y += 6
        pdf.text(_X_DATE, y, "Jan 5, 2025")
        pdf.text(_X_DESC, y, "Transfer to John Smith")
        pdf.text(_X_MONEY_OUT, y, "€50.00")
        pdf.text(_X_BALANCE, y, "€950.00")
        y += 10
        pdf.text(10, y, "Report lost or stolen card")

        fd, path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        pdf.output(path)
        try:
            stmt = RevolutPlugin(UI(), {"bank_id": "TESTDE2X"}).get_parser(path).parse()
            assert len(stmt.lines) == 1
            assert stmt.lines[0].amount == Decimal("-50.00")
            assert stmt.lines[0].memo == "Transfer to John Smith"
        finally:
            os.unlink(path)

    def test_alternate_date_format_is_parsed(self) -> None:
        """`15 Jan 2025` must be parsed as a transaction date."""
        path = _make_pdf(
            transactions=[
                ("15 Jan 2025", "Transfer to John", "€50.00", None, "€950.00"),
                ("20 Jan 2025", "Payment from Acme", None, "€100.00", "€1,050.00"),
            ],
            date_range=("15 Jan 2025", "31 Jan 2025"),
        )
        try:
            stmt = RevolutPlugin(UI(), {}).get_parser(path).parse()
            assert len(stmt.lines) == 2
            assert stmt.lines[0].date is not None
            assert stmt.lines[1].date is not None
            assert stmt.lines[0].date.strftime("%Y-%m-%d") == "2025-01-15"
            assert stmt.lines[1].date.strftime("%Y-%m-%d") == "2025-01-20"
        finally:
            os.unlink(path)

    def test_reverted_subtable_is_excluded(self) -> None:
        """A trailing "Reverted from … to …" sub-table must not contribute.

        Revolut appends a sub-table of reverted (charged-then-reversed)
        transactions at the end of some PDFs. The sub-table uses a 4-column
        "Start date | Description | Money out | Money in" header (no
        Balance) and the listed transactions have no running balance.
        Including them would double-count a charge that was already undone
        AND produce a None end_balance (because the last listed transaction
        has no balance).
        """
        pdf = FPDF()
        pdf.add_font("dejavu", "", _FONT_PATH)
        pdf.add_page()
        y = 15.0
        pdf.set_font("dejavu", size=16)
        pdf.text(140, y, "TRY Statement")
        y += 8
        pdf.set_font("dejavu", size=10)
        pdf.text(10, y, "IBAN DE89370400440532013000")
        y += 10

        pdf.set_font("dejavu", size=12)
        pdf.text(
            10, y, "Account transactions from December 1, 2025 to December 31, 2025"
        )
        y += 8

        pdf.set_font("dejavu", size=10)
        pdf.text(_X_DATE, y, "Date")
        pdf.text(_X_DESC, y, "Description")
        pdf.text(_X_MONEY_OUT, y, "Money out")
        pdf.text(_X_MONEY_IN, y, "Money in")
        pdf.text(_X_BALANCE, y, "Balance")
        y += 6
        pdf.text(_X_DATE, y, "Dec 1, 2025")
        pdf.text(_X_DESC, y, "Real transaction")
        pdf.text(_X_MONEY_OUT, y, "100.00 TRY")
        pdf.text(_X_BALANCE, y, "900.00")
        y += 10

        # Reverted sub-table: different header (no Balance), no balances
        # on its rows. Must not be captured.
        pdf.set_font("dejavu", size=12)
        pdf.text(10, y, "Reverted from December 1, 2025 to December 31, 2025")
        y += 8
        pdf.set_font("dejavu", size=10)
        pdf.text(_X_DATE, y, "Start date")
        pdf.text(_X_DESC, y, "Description")
        pdf.text(_X_MONEY_OUT, y, "Money out")
        pdf.text(_X_MONEY_IN, y, "Money in")
        y += 6
        pdf.text(_X_DATE, y, "Dec 15, 2025")
        pdf.text(_X_DESC, y, "Reverted transaction")
        pdf.text(_X_MONEY_OUT, y, "9,999.99 TRY")
        y += 10
        pdf.text(10, y, "Report lost or stolen card")

        fd, path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        pdf.output(path)
        try:
            stmt = RevolutPlugin(UI(), {"bank_id": "TESTDE2X"}).get_parser(path).parse()
            assert len(stmt.lines) == 1
            assert stmt.lines[0].memo is not None
            assert stmt.lines[0].memo.startswith("Real transaction")
            assert stmt.end_balance == Decimal("900.00")
        finally:
            os.unlink(path)

    def test_unrecognised_pdf_raises_format_error(self) -> None:
        """A PDF with no section headers and no table must fail loudly."""
        pdf = FPDF()
        pdf.add_font("dejavu", "", _FONT_PATH)
        pdf.add_page()
        pdf.set_font("dejavu", size=12)
        pdf.text(20, 30, "This is definitely not a Revolut statement.")
        pdf.text(20, 40, "Nothing to see here.")
        fd, path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        pdf.output(path)
        try:
            parser = RevolutPlugin(UI(), {}).get_parser(path)
            with pytest.raises(RevolutPDFFormatError, match="layout may have changed"):
                parser.parse()
        finally:
            os.unlink(path)

    def test_calibration_rejects_non_monotonic_thresholds(self) -> None:
        """If calibration produces out-of-order thresholds, defaults are kept."""
        # Build a fake header row where "Balance" appears before the Money
        # words — calibration must detect this and refuse to commit.
        plugin = RevolutPlugin(UI(), {})
        parser = plugin.get_parser("ignored.pdf")
        assert isinstance(parser, RevolutPDFParser)
        before = (
            parser._desc_x,
            parser._money_out_x,
            parser._money_in_x,
            parser._balance_x,
        )
        bogus_words = [
            {"text": "Date", "x0": 40.0},
            {"text": "Description", "x0": 125.0},
            {"text": "Balance", "x0": 200.0},  # out of order
            {"text": "Money out", "x0": 335.0},
            {"text": "Money in", "x0": 417.0},
        ]
        parser._calibrate_from_header(bogus_words)
        after = (
            parser._desc_x,
            parser._money_out_x,
            parser._money_in_x,
            parser._balance_x,
        )
        assert before == after

    def test_calibration_tolerates_description_x0_jitter(self) -> None:
        """Description words whose x0 drifts ~0.0002 below the header must
        still classify as description, not date.

        Regression: real Revolut PDFs render "Description" at x0=124.7600 on
        the header row but rows below at x0=124.7598. With the desc_x
        threshold set exactly at the header's x0 and an exclusive `<`
        comparison, jittered rows fell into the date bucket and were
        silently dropped — producing statements that failed the
        start + sum == end validation.
        """
        plugin = RevolutPlugin(UI(), {})
        parser = plugin.get_parser("ignored.pdf")
        assert isinstance(parser, RevolutPDFParser)
        header = [
            {"text": "Date", "x0": 42.67},
            {"text": "Description", "x0": 124.76},
            {"text": "Money out", "x0": 335.06},
            {"text": "Money in", "x0": 417.11},
            {"text": "Balance", "x0": 526.28},
        ]
        parser._calibrate_from_header(header)
        # A description word whose rendered x0 drifts below the header's x0
        # must still be considered in the description column.
        assert 124.7598 >= parser._desc_x
        # And a date word (x0 ~ 42.67) must still be in the date column.
        assert 42.67 < parser._desc_x

    # ── Multi-language resilience ──────────────────────────────────────────

    @pytest.mark.parametrize(
        "date_str,year,month,day",
        [
            ("Jan 15, 2025", 2025, 1, 15),  # English
            ("15 January 2025", 2025, 1, 15),  # English, alternate order
            ("15 Januar 2025", 2025, 1, 15),  # German
            ("15 janvier 2025", 2025, 1, 15),  # French
            ("15 enero 2025", 2025, 1, 15),  # Spanish
            ("15 gennaio 2025", 2025, 1, 15),  # Italian
            ("15 janeiro 2025", 2025, 1, 15),  # Portuguese
            ("15 januari 2025", 2025, 1, 15),  # Dutch
            ("15 stycznia 2025", 2025, 1, 15),  # Polish (genitive — standard form)
            ("15 sierpnia 2025", 2025, 8, 15),  # Polish genitive
            ("15 grudnia 2025", 2025, 12, 15),  # Polish genitive
            ("15 März 2025", 2025, 3, 15),  # German (umlaut)
            ("15 août 2025", 2025, 8, 15),  # French (circumflex)
            ("15 października 2025", 2025, 10, 15),  # Polish (diacritics)
            ("2025-01-15", 2025, 1, 15),  # ISO
            ("15/01/2025", 2025, 1, 15),  # Numeric
        ],
    )
    def test_parse_date_multilingual(
        self,
        date_str: str,
        year: int,
        month: int,
        day: int,
    ) -> None:
        """Month-name dates must parse across supported languages."""
        d = _parse_date(date_str)
        assert (d.year, d.month, d.day) == (year, month, day)

    @pytest.mark.parametrize(
        "line",
        [
            "Date Description Money out Money in Balance",  # EN
            "Datum Beschreibung Ausgehend Eingehend Saldo",  # DE
            "Date Description Débit Crédit Solde",  # FR
            "Fecha Descripción Débito Crédito Saldo",  # ES
            "Data Descrizione Uscite Entrate Saldo",  # IT
            "Data Descrição Saída Entrada Saldo",  # PT
            "Datum Omschrijving Uit In Saldo",  # NL
            "Data Opis Wypłaty Wpłaty Saldo",  # PL
        ],
    )
    def test_looks_like_header_row_multilingual(self, line: str) -> None:
        """Column-header detection must accept all supported languages."""
        assert _looks_like_header_row(line), line

    @pytest.mark.parametrize(
        "line,currency",
        [
            ("EUR Statement", "EUR"),  # EN
            ("USD Kontoauszug", "USD"),  # DE
            ("GBP Relevé", "GBP"),  # FR
            ("USD Extracto", "USD"),  # ES
            ("EUR Estratto conto", "EUR"),  # IT (multi-word)
            ("EUR Extrato", "EUR"),  # PT
            ("EUR Afschrift", "EUR"),  # NL
            ("PLN Wyciąg", "PLN"),  # PL
        ],
    )
    def test_currency_detection_multilingual(
        self,
        line: str,
        currency: str,
    ) -> None:
        m = _CURRENCY_RE.search(line)
        assert m and m.group(1) == currency

    def test_currency_detection_rejects_non_statement_line(self) -> None:
        """A 3-letter uppercase word followed by any word must NOT match."""
        # "CEO JANE" would have matched the loose `[A-Z]{3}\s+\S+` pattern;
        # the statement-word whitelist prevents that.
        assert _CURRENCY_RE.search("CEO JANE") is None
        assert _CURRENCY_RE.search("BIC TESTDE2XXXX") is None

    @pytest.mark.parametrize(
        "header,section,owner",
        [
            (
                "Account transactions from January 1, 2025 to January 31, 2025",
                "Account",
                None,
            ),
            (
                "Alice's Account transactions from Jan 1, 2025 to Jan 31, 2025",
                "Account",
                "Alice",
            ),
            (
                "Konto Transaktionen vom 1. Januar 2025 bis 31. Januar 2025",
                "Account",
                None,
            ),
            (
                "Compte transactions du 1 janvier 2025 au 31 janvier 2025",
                "Account",
                None,
            ),
            ("Cuenta movimientos del 1 enero 2025 al 31 enero 2025", "Account", None),
            ("Depot Umsätze vom 1. Januar 2025 bis 31. Januar 2025", "Deposit", None),
            ("Deposit transactions from Jan 1, 2025 to Jan 31, 2025", "Deposit", None),
        ],
    )
    def test_section_regex_multilingual(
        self,
        header: str,
        section: str,
        owner: str | None,
    ) -> None:
        """Section header must be recognised across languages + connectors."""
        m = _SECTION_RE.match(header)
        assert m is not None, header
        assert m.group(1) == owner
        assert _canonical_section(m.group(2)) == section

    @pytest.mark.parametrize(
        "memo",
        [
            "Monthly fee",  # EN
            "Monatliche Gebühr",  # DE
            "Frais de dossier",  # FR
            "Comisión mensual",  # ES
            "Tassa mensile",  # IT (via _FEE_WORDS "tassa")
            "Taxa de serviço",  # PT
            "Opłata miesięczna",  # PL
        ],
    )
    def test_fee_fallback_multilingual(self, memo: str) -> None:
        """_match_txn_type must map multilingual fee keywords to FEE."""
        assert _match_txn_type(memo) == "FEE", memo

    def test_fee_fallback_does_not_match_inside_words(self) -> None:
        """Word-boundary match must not misfire on 'Coffee' → 'fee'."""
        assert _match_txn_type("Coffee shop") == ""

    def test_german_pdf_end_to_end(self) -> None:
        """Full German PDF must parse correctly: header, section, dates."""
        x_offset = 0.0
        pdf = FPDF()
        pdf.add_font("dejavu", "", _FONT_PATH)
        pdf.set_font("dejavu", size=10)
        pdf.add_page()
        y = 15.0
        pdf.set_font("dejavu", size=16)
        pdf.text(140, y, "EUR Kontoauszug")
        y += 8
        pdf.set_font("dejavu", size=10)
        pdf.text(10, y, "JANE DOE")
        y += 6
        pdf.text(10, y, "IBAN DE89370400440532013000")
        y += 10

        pdf.set_font("dejavu", size=12)
        pdf.text(10, y, "Konto Umsätze vom 1. Januar 2025 bis 31. Januar 2025")
        y += 8

        pdf.set_font("dejavu", size=10)
        pdf.text(_X_DATE + x_offset, y, "Datum")
        pdf.text(_X_DESC + x_offset, y, "Beschreibung")
        pdf.text(_X_MONEY_OUT + x_offset, y, "Ausgehend")
        pdf.text(_X_MONEY_IN + x_offset, y, "Eingehend")
        pdf.text(_X_BALANCE + x_offset, y, "Saldo")
        y += 6

        pdf.text(_X_DATE + x_offset, y, "5 Januar 2025")
        pdf.text(_X_DESC + x_offset, y, "Monatliche Gebühr")
        pdf.text(_X_MONEY_OUT + x_offset, y, "€10.00")
        pdf.text(_X_BALANCE + x_offset, y, "€90.00")
        y += 10
        pdf.text(10, y, "Report lost or stolen card")

        fd, path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        pdf.output(path)
        try:
            stmt = (
                RevolutPlugin(UI(), {"account": "Current", "bank_id": "TESTDE2X"})
                .get_parser(path)
                .parse()
            )
            assert stmt.currency == "EUR"
            assert stmt.account_id == "DE89370400440532013000"
            assert len(stmt.lines) == 1
            assert stmt.lines[0].amount == Decimal("-10.00")
            assert stmt.lines[0].memo == "Monatliche Gebühr"
            assert stmt.lines[0].trntype == "FEE"  # matched via _FEE_RE
            assert stmt.lines[0].date is not None
            assert stmt.lines[0].date.month == 1
            assert stmt.lines[0].date.day == 5
        finally:
            os.unlink(path)

    def test_secondary_currency_amount_filtered(self) -> None:
        """An amount in a non-primary currency must be ignored."""
        # In a USD statement, an EUR amount appearing in the Money in column
        # must be filtered (it's noise from a currency-exchange entry).
        path = _make_pdf(
            currency="USD",
            transactions=[
                ("Feb 1, 2025", "Exchanged to USD", None, "€150.00", "$150.00"),
            ],
        )
        try:
            stmt = RevolutPlugin(UI(), {}).get_parser(path).parse()
            # No primary (USD) amount present → falls back to 0
            assert stmt.lines[0].amount == Decimal(0)
        finally:
            os.unlink(path)


# A CSV export names neither account nor bank: the configuration supplies both.
_CSV_IDENTITY = {"account_id": "TEST-ACCOUNT", "bank_id": "TESTDE2X"}


class TestCSVParser:
    def test_csv_parse_logs_plugin_version_first(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """First INFO line records the plugin version, for install diagnostics."""
        path = _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-01-01 10:00:00",
                    "2025-01-01 10:00:00",
                    "Merchant",
                    "-10.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "90.00",
                ),
            ]
        )
        try:
            with caplog.at_level("INFO", logger="ofxstatement_revolut.csv_parser"):
                RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert caplog.records, "no log records captured"
            first = caplog.records[0]
            assert "ofxstatement-revolut version" in first.getMessage()
        finally:
            os.unlink(path)

    def test_parse_csv_transactions(self) -> None:
        path = _make_csv(
            [
                (
                    "Transfer",
                    "Current",
                    "2025-01-05 10:00:00",
                    "2025-01-05 10:00:00",
                    "Transfer from Jane Doe",
                    "200.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "1200.00",
                ),
                (
                    "Card Payment",
                    "Current",
                    "2025-01-06 14:30:00",
                    "2025-01-07 09:00:00",
                    "Grocery Store",
                    "-45.50",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "1154.50",
                ),
                (
                    "Transfer",
                    "Current",
                    "2025-01-08 08:00:00",
                    "2025-01-08 08:00:00",
                    "To EUR Savings",
                    "-500.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "654.50",
                ),
            ]
        )
        try:
            plugin = RevolutPlugin(UI(), {**_CSV_IDENTITY, "account": "Current"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()

            assert stmt.currency == "EUR"
            assert (
                stmt.bank_id == "TESTDE2X"
            )  # configured (a CSV carries no BIC), 8-character form
            assert len(stmt.lines) == 3

            assert stmt.lines[0].amount == Decimal("200.00")
            assert stmt.lines[0].trntype == "XFER"
            assert stmt.lines[0].date is not None
            assert stmt.lines[0].date.strftime("%Y-%m-%d") == "2025-01-05"

            assert stmt.lines[1].amount == Decimal("-45.50")
            assert stmt.lines[1].trntype == "POS"

            assert stmt.lines[2].amount == Decimal("-500.00")
            assert stmt.lines[2].trntype == "XFER"

            # Balances: start = first_balance - first_amount = 1200 - 200 = 1000
            assert stmt.start_balance == Decimal("1000.00")
            assert stmt.end_balance == Decimal("654.50")

            # IDs should be stable hex hashes
            assert stmt.lines[0].id is not None
            assert len(stmt.lines[0].id) == 16
            assert all(c in "0123456789abcdef" for c in stmt.lines[0].id)
        finally:
            os.unlink(path)

    def test_csv_deposit_filter(self) -> None:
        path = _make_csv(
            [
                (
                    "Transfer",
                    "Current",
                    "2025-01-05 10:00:00",
                    "2025-01-05 10:00:00",
                    "Some transfer",
                    "100.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "1100.00",
                ),
                (
                    "Interest",
                    "Deposit",
                    "2025-01-05 02:00:00",
                    "2025-01-05 02:00:00",
                    "Interest earned - Savings",
                    "0.05",
                    "0.01",
                    "EUR",
                    "COMPLETED",
                    "5000.04",
                ),
                (
                    "Transfer",
                    "Deposit",
                    "2025-01-06 10:00:00",
                    "2025-01-06 10:00:00",
                    "To EUR Savings",
                    "300.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "5300.04",
                ),
            ]
        )
        try:
            plugin = RevolutPlugin(UI(), {**_CSV_IDENTITY, "account": "Deposit"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()

            # Interest row (amount=0.05, fee=0.01) splits into a parent
            # INT line + a FEE line; the To EUR Savings row stays as one.
            assert len(stmt.lines) == 3
            assert stmt.lines[0].payee == "Interest earned - Savings"
            assert stmt.lines[0].trntype == "INT"
            assert stmt.lines[0].amount == Decimal("0.05")
            assert stmt.lines[1].trntype == "FEE"
            assert stmt.lines[1].payee == "Revolut"
            assert stmt.lines[1].amount == Decimal("-0.01")
            assert stmt.lines[2].payee == "To EUR Savings"
        finally:
            os.unlink(path)

    def test_csv_pure_fee_row_emits_single_fee_line(self) -> None:
        path = _make_csv(
            [
                (
                    "Charge",
                    "Current",
                    "2025-01-09 02:00:00",
                    "2025-01-09 02:00:00",
                    "Premium plan fee",
                    "0.00",
                    "7.99",
                    "EUR",
                    "COMPLETED",
                    "992.01",
                ),
            ]
        )
        try:
            plugin = RevolutPlugin(UI(), {**_CSV_IDENTITY, "account": "Current"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()

            assert len(stmt.lines) == 1
            assert stmt.lines[0].amount == Decimal("-7.99")
            assert stmt.lines[0].trntype == "FEE"
            assert stmt.lines[0].payee == "Premium plan fee"
        finally:
            os.unlink(path)

    def test_csv_fee_on_real_transaction_splits_into_parent_and_fee(self) -> None:
        """A non-zero amount with a non-zero fee yields parent + FEE lines."""
        path = _make_csv(
            [
                (
                    "Transfer",
                    "Current",
                    "2025-02-15 12:00:00",
                    "2025-02-15 12:00:00",
                    "International transfer to Bob",
                    "-50.00",
                    "1.50",
                    "EUR",
                    "COMPLETED",
                    "948.50",
                ),
            ]
        )
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert len(stmt.lines) == 2
            parent, fee_line = stmt.lines
            # Parent carries the raw transaction amount, fee is separate
            assert parent.amount == Decimal("-50.00")
            assert parent.payee == "International transfer to Bob"
            assert parent.trntype == "XFER"
            assert fee_line.amount == Decimal("-1.50")
            assert fee_line.payee == "Revolut"
            assert fee_line.memo == "Fee for International transfer to Bob"
            assert fee_line.trntype == "FEE"
            # Fee ID derives deterministically from the parent
            assert parent.id is not None
            assert fee_line.id == parent.id + "-fee"
            # Net effect on the account = -51.50, matches the Balance delta
            assert parent.amount + fee_line.amount == Decimal("-51.50")
            # start_balance back-derives from the first row's net delta
            assert stmt.start_balance == Decimal("1000.00")
            assert stmt.end_balance == Decimal("948.50")
        finally:
            os.unlink(path)

    def test_csv_fee_split_preserves_parent_id_across_migration(self) -> None:
        """Parent ID is hashed against net amount so re-imports don't dupe."""
        # Two CSVs differing only in fee column — same row otherwise.
        # The net delta is identical, so the parent ID must be identical.
        no_fee_path = _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-03-01 10:00:00",
                    "2025-03-01 10:00:00",
                    "Merchant",
                    "-10.50",  # Net amount, no separate fee
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "989.50",
                ),
            ]
        )
        with_fee_path = _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-03-01 10:00:00",
                    "2025-03-01 10:00:00",
                    "Merchant",
                    "-10.00",  # Same net (-10.50) but split as -10.00 + 0.50 fee
                    "0.50",
                    "EUR",
                    "COMPLETED",
                    "989.50",
                ),
            ]
        )
        try:
            stmt_a = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(no_fee_path).parse()
            stmt_b = (
                RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(with_fee_path).parse()
            )
            assert stmt_a.lines[0].id == stmt_b.lines[0].id
        finally:
            os.unlink(no_fee_path)
            os.unlink(with_fee_path)

    def test_csv_skips_non_completed(self) -> None:
        path = _make_csv(
            [
                (
                    "Transfer",
                    "Current",
                    "2025-01-05 10:00:00",
                    "2025-01-05 10:00:00",
                    "Completed one",
                    "100.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "1100.00",
                ),
                (
                    "Transfer",
                    "Current",
                    "2025-01-06 10:00:00",
                    "",
                    "Pending one",
                    "50.00",
                    "0.00",
                    "EUR",
                    "PENDING",
                    "1150.00",
                ),
                (
                    "Transfer",
                    "Current",
                    "2025-01-07 10:00:00",
                    "",
                    "Reverted one",
                    "-50.00",
                    "0.00",
                    "EUR",
                    "REVERTED",
                    "1100.00",
                ),
            ]
        )
        try:
            plugin = RevolutPlugin(UI(), {**_CSV_IDENTITY, "account": "Current"})
            parser = plugin.get_parser(path)
            stmt = parser.parse()

            assert len(stmt.lines) == 1
            assert stmt.lines[0].payee == "Completed one"
        finally:
            os.unlink(path)

    def test_csv_payee_set_from_description_memo_unset(self) -> None:
        """Description routes to payee; memo stays None to avoid duplication."""
        path = _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-03-01 10:00:00",
                    "2025-03-01 10:00:00",
                    "Some merchant",
                    "-12.34",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "100.00",
                ),
            ]
        )
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert len(stmt.lines) == 1
            assert stmt.lines[0].payee == "Some merchant"
            assert stmt.lines[0].memo is None
        finally:
            os.unlink(path)

    def test_csv_date_user_populated_from_started_date(self) -> None:
        """Started Date is preserved as date_user; Completed Date stays as date."""
        path = _make_csv(
            [
                (
                    "Transfer",
                    "Current",
                    "2025-04-10 09:00:00",  # Started
                    "2025-04-12 15:30:00",  # Completed (settles 2 days later)
                    "International transfer",
                    "-100.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "900.00",
                ),
            ]
        )
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert len(stmt.lines) == 1
            sl = stmt.lines[0]
            assert sl.date is not None and sl.date.strftime("%Y-%m-%d") == "2025-04-12"
            assert (
                sl.date_user is not None
                and sl.date_user.strftime("%Y-%m-%d") == "2025-04-10"
            )
        finally:
            os.unlink(path)

    def test_csv_auto_detects_non_eur_currency(self) -> None:
        """statement.currency must reflect the CSV's Currency column."""
        path = _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-01-23 10:30:10",
                    "2025-01-23 19:56:30",
                    "NOW TV",
                    "-34.99",
                    "0.00",
                    "GBP",
                    "COMPLETED",
                    "166.00",
                ),
                (
                    "Card Payment",
                    "Current",
                    "2025-02-01 08:00:00",
                    "2025-02-01 08:00:00",
                    "Shop",
                    "-12.50",
                    "0.00",
                    "GBP",
                    "COMPLETED",
                    "153.50",
                ),
            ]
        )
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert stmt.currency == "GBP"
            assert len(stmt.lines) == 2
        finally:
            os.unlink(path)

    def _mixed_currency_csv(self) -> str:
        return _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-01-01 10:00:00",
                    "2025-01-01 10:00:00",
                    "A",
                    "-10.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "90.00",
                ),
                (
                    "Card Payment",
                    "Current",
                    "2025-01-02 10:00:00",
                    "2025-01-02 10:00:00",
                    "B",
                    "-5.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "85.00",
                ),
                (
                    "Exchange",
                    "Current",
                    "2025-01-03 10:00:00",
                    "2025-01-03 10:00:00",
                    "Exchanged to USD",
                    "8.50",
                    "0.00",
                    "USD",
                    "COMPLETED",
                    "8.50",
                ),
            ]
        )

    def test_csv_multi_currency_without_filter_raises(self) -> None:
        """Mixed-currency CSV with no `currency` setting must error loudly."""
        path = self._mixed_currency_csv()
        try:
            with pytest.raises(ParseError) as exc_info:
                RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            msg = str(exc_info.value)
            assert "multiple currencies" in msg
            assert "EUR=2" in msg
            assert "USD=1" in msg
            assert "currency" in msg.lower()
        finally:
            os.unlink(path)

    def test_csv_filter_keeps_only_target_currency(self) -> None:
        """`currency` setting acts as an explicit filter on mixed-currency files."""
        path = self._mixed_currency_csv()
        try:
            stmt = (
                RevolutPlugin(UI(), {**_CSV_IDENTITY, "currency": "USD"})
                .get_parser(path)
                .parse()
            )
            assert stmt.currency == "USD"
            assert len(stmt.lines) == 1
            assert stmt.lines[0].payee == "Exchanged to USD"
        finally:
            os.unlink(path)

    def _mixed_main_and_pocket_csv(self) -> str:
        """A CSV with a real merchant payment + a transfer to a savings pocket."""
        return _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-04-01 10:00:00",
                    "2025-04-01 10:00:00",
                    "Coffee shop",
                    "-3.50",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "996.50",
                ),
                (
                    "Transfer",
                    "Current",
                    "2025-04-02 09:00:00",
                    "2025-04-02 09:00:00",
                    "To EUR Savings",
                    "-100.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "896.50",
                ),
                (
                    "Transfer",
                    "Current",
                    "2025-04-05 09:00:00",
                    "2025-04-05 09:00:00",
                    "From EUR Savings",
                    "50.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "946.50",
                ),
                (
                    "Transfer",
                    "Current",
                    "2025-04-06 09:00:00",
                    "2025-04-06 09:00:00",
                    "Transfer to JANE DOE",
                    "-25.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "921.50",
                ),
            ]
        )

    def test_csv_pocket_transfers_kept_by_default(self) -> None:
        """Default behaviour preserves pocket-transfer rows (no surprise migration)."""
        path = self._mixed_main_and_pocket_csv()
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert len(stmt.lines) == 4
            payees = [sl.payee for sl in stmt.lines]
            assert "To EUR Savings" in payees
            assert "From EUR Savings" in payees
        finally:
            os.unlink(path)

    def test_csv_pocket_transfers_dropped_when_setting_enabled(self) -> None:
        """`exclude_internal_pocket_transfers = true` drops "(To|From) <CCY> …" rows."""
        path = self._mixed_main_and_pocket_csv()
        try:
            stmt = (
                RevolutPlugin(
                    UI(), {**_CSV_IDENTITY, "exclude_internal_pocket_transfers": "true"}
                )
                .get_parser(path)
                .parse()
            )
            assert len(stmt.lines) == 2
            payees = {sl.payee for sl in stmt.lines}
            assert payees == {"Coffee shop", "Transfer to JANE DOE"}
        finally:
            os.unlink(path)

    def test_csv_filter_currency_not_in_file_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A configured currency absent from the file produces a warning, not an error."""
        path = self._mixed_currency_csv()
        try:
            with caplog.at_level("WARNING", logger="ofxstatement_revolut.csv_parser"):
                stmt = (
                    RevolutPlugin(UI(), {**_CSV_IDENTITY, "currency": "GBP"})
                    .get_parser(path)
                    .parse()
                )
            assert len(stmt.lines) == 0
            assert any(
                "currency=GBP is not present" in record.getMessage()
                for record in caplog.records
            ), [r.getMessage() for r in caplog.records]
        finally:
            os.unlink(path)

    def test_csv_tolerates_reordered_columns(self) -> None:
        """Columns resolved by name — order in the file should not matter."""
        fd, path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            # Reordered header + a trailing unknown column.
            w.writerow(
                [
                    "Balance",
                    "State",
                    "Currency",
                    "Fee",
                    "Amount",
                    "Description",
                    "Completed Date",
                    "Started Date",
                    "Product",
                    "Type",
                    "Extra",
                ]
            )
            w.writerow(
                [
                    "90.00",
                    "COMPLETED",
                    "EUR",
                    "0.00",
                    "-10.00",
                    "Coffee",
                    "2025-01-01 10:00:00",
                    "2025-01-01 10:00:00",
                    "Current",
                    "Card Payment",
                    "ignored",
                ]
            )
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert stmt.currency == "EUR"
            assert len(stmt.lines) == 1
            assert stmt.lines[0].amount == Decimal("-10.00")
            assert stmt.lines[0].trntype == "POS"
            assert stmt.end_balance == Decimal("90.00")
        finally:
            os.unlink(path)

    def test_csv_missing_required_column_raises(self) -> None:
        """Dropping a required column must fail loudly, not silently."""
        fd, path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            # Missing "Amount" column.
            w.writerow(
                [
                    "Type",
                    "Product",
                    "Started Date",
                    "Completed Date",
                    "Description",
                    "Fee",
                    "Currency",
                    "State",
                    "Balance",
                ]
            )
            w.writerow(
                [
                    "Card Payment",
                    "Current",
                    "2025-01-01 10:00:00",
                    "2025-01-01 10:00:00",
                    "Coffee",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "90.00",
                ]
            )
        try:
            parser = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path)
            with pytest.raises(RevolutCSVFormatError, match="amount"):
                parser.parse()
        finally:
            os.unlink(path)

    def test_csv_optional_column_missing_is_tolerated(self) -> None:
        """A CSV without Fee/Balance/Currency still parses (they are optional)."""
        fd, path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(
                [
                    "Type",
                    "Product",
                    "Started Date",
                    "Completed Date",
                    "Description",
                    "Amount",
                    "State",
                ]
            )
            w.writerow(
                [
                    "Card Payment",
                    "Current",
                    "2025-01-01 10:00:00",
                    "2025-01-01 10:00:00",
                    "Coffee",
                    "-10.00",
                    "COMPLETED",
                ]
            )
        try:
            # currency setting survives since the CSV has no Currency column
            stmt = (
                RevolutPlugin(UI(), {**_CSV_IDENTITY, "currency": "EUR"})
                .get_parser(path)
                .parse()
            )
            assert stmt.currency == "EUR"
            assert len(stmt.lines) == 1
            assert stmt.lines[0].amount == Decimal("-10.00")
        finally:
            os.unlink(path)

    def test_csv_accepts_alternate_date_formats(self) -> None:
        """ISO-8601 and date-only timestamps must parse."""
        path = _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-01-01T10:30:00",
                    "2025-01-01T10:30:00",
                    "ISO row",
                    "-10.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "90.00",
                ),
                (
                    "Card Payment",
                    "Current",
                    "2025-01-02",
                    "2025-01-02",
                    "Date only row",
                    "-5.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "85.00",
                ),
            ]
        )
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert len(stmt.lines) == 2
            assert stmt.lines[0].date is not None
            assert stmt.lines[1].date is not None
            assert stmt.lines[0].date.strftime("%Y-%m-%d") == "2025-01-01"
            assert stmt.lines[1].date.strftime("%Y-%m-%d") == "2025-01-02"
        finally:
            os.unlink(path)

    def test_csv_accepts_state_synonyms_case_insensitive(self) -> None:
        """`Completed` / `SETTLED` / `POSTED` must be treated as successful."""
        path = _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-01-01 10:00:00",
                    "2025-01-01 10:00:00",
                    "lowercase state",
                    "-10.00",
                    "0.00",
                    "EUR",
                    "Completed",
                    "90.00",
                ),
                (
                    "Card Payment",
                    "Current",
                    "2025-01-02 10:00:00",
                    "2025-01-02 10:00:00",
                    "settled state",
                    "-5.00",
                    "0.00",
                    "EUR",
                    "SETTLED",
                    "85.00",
                ),
                (
                    "Card Payment",
                    "Current",
                    "2025-01-03 10:00:00",
                    "2025-01-03 10:00:00",
                    "pending row",
                    "-3.00",
                    "0.00",
                    "EUR",
                    "PENDING",
                    "82.00",
                ),
            ]
        )
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert len(stmt.lines) == 2
            assert {sl.payee for sl in stmt.lines} == {
                "lowercase state",
                "settled state",
            }
        finally:
            os.unlink(path)

    def test_csv_resolves_case_insensitive_headers_with_bom(self) -> None:
        """BOM + lowercased headers must resolve to the same logical fields."""
        fd, path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        # Write a UTF-8 BOM manually and lowercase every header name.
        with open(path, "wb") as f:
            f.write(b"\xef\xbb\xbf")
            f.write(
                b"type,product,started date,completed date,description,"
                b"amount,fee,currency,state,balance\n"
            )
            f.write(
                b"Card Payment,Current,2025-01-01 10:00:00,2025-01-01 10:00:00,"
                b"Coffee,-10.00,0.00,EUR,COMPLETED,90.00\n"
            )
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert len(stmt.lines) == 1
            assert stmt.lines[0].amount == Decimal("-10.00")
            assert stmt.currency == "EUR"
        finally:
            os.unlink(path)

    def test_csv_diagnostic_log_when_nothing_matches(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """0 kept rows from a non-empty CSV must log products/states seen."""
        path = _make_csv(
            [
                # Neither row passes: product is "Savings" (not the Current default).
                (
                    "Card Payment",
                    "Savings",
                    "2025-01-01 10:00:00",
                    "2025-01-01 10:00:00",
                    "A",
                    "-10.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "90.00",
                ),
                (
                    "Card Payment",
                    "Savings",
                    "2025-01-02 10:00:00",
                    "2025-01-02 10:00:00",
                    "B",
                    "-5.00",
                    "0.00",
                    "EUR",
                    "PENDING",
                    "85.00",
                ),
            ]
        )
        try:
            import logging as _logging

            with caplog.at_level(_logging.WARNING):
                stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert len(stmt.lines) == 0
            msg = caplog.text
            assert "Savings" in msg
            assert "COMPLETED" in msg
            assert "PENDING" in msg
        finally:
            os.unlink(path)

    def test_csv_amount_accepts_european_locale(self) -> None:
        """A localized CSV with `.` thousands and `,` decimals must parse."""
        path = _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-01-01 10:00:00",
                    "2025-01-01 10:00:00",
                    "Rent",
                    "-1.234,56",
                    "0,00",
                    "EUR",
                    "COMPLETED",
                    "8.765,44",
                ),
                (
                    "Topup",
                    "Current",
                    "2025-01-02 10:00:00",
                    "2025-01-02 10:00:00",
                    "Salary",
                    "2.000,00",
                    "",
                    "EUR",
                    "COMPLETED",
                    "10.765,44",
                ),
            ]
        )
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert len(stmt.lines) == 2
            assert stmt.lines[0].amount == Decimal("-1234.56")
            assert stmt.lines[1].amount == Decimal("2000.00")
            assert stmt.end_balance == Decimal("10765.44")
        finally:
            os.unlink(path)

    def test_parse_csv_amount_handles_both_separators(self) -> None:
        """Unit test: rightmost of `.` or `,` wins as decimal separator."""
        # English locale: `,` thousands, `.` decimal
        assert _parse_csv_amount("1,234.56") == Decimal("1234.56")
        assert _parse_csv_amount("-1,234.56") == Decimal("-1234.56")
        # European locale: `.` thousands, `,` decimal
        assert _parse_csv_amount("1.234,56") == Decimal("1234.56")
        assert _parse_csv_amount("-1.234,56") == Decimal("-1234.56")
        # Single separator + 1-2 trailing digits -> decimal point
        assert _parse_csv_amount("10.00") == Decimal("10.00")
        assert _parse_csv_amount("10,00") == Decimal("10.00")
        assert _parse_csv_amount("1,5") == Decimal("1.5")
        # Thousands-only (no decimal)
        assert _parse_csv_amount("1,234") == Decimal(1234)
        assert _parse_csv_amount("1.234") == Decimal(1234)
        assert _parse_csv_amount("1,234,567") == Decimal(1234567)
        # Plain integers / negatives / whitespace
        assert _parse_csv_amount("0") == Decimal(0)
        assert _parse_csv_amount("  -42  ") == Decimal(-42)

    def test_csv_header_resolves_localized_aliases(self) -> None:
        """CSV with German column headers must resolve via alias table."""
        path = tempfile.mktemp(suffix=".csv")
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(
                [
                    "Typ",
                    "Produkt",
                    "Startdatum",
                    "Buchungsdatum",
                    "Beschreibung",
                    "Betrag",
                    "Gebühr",
                    "Währung",
                    "Status",
                    "Saldo",
                ]
            )
            w.writerow(
                [
                    "Card Payment",
                    "Current",
                    "2025-01-01 10:00:00",
                    "2025-01-01 10:00:00",
                    "Kaffee",
                    "-3.50",
                    "0",
                    "EUR",
                    "COMPLETED",
                    "96.50",
                ]
            )
        try:
            stmt = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse()
            assert len(stmt.lines) == 1
            assert stmt.lines[0].amount == Decimal("-3.50")
            assert stmt.currency == "EUR"
        finally:
            os.unlink(path)

    def test_csv_file_auto_detection(self) -> None:
        plugin = RevolutPlugin(UI(), _CSV_IDENTITY)
        csv_parser = plugin.get_parser("test.csv")
        pdf_parser = plugin.get_parser("test.pdf")

        assert type(csv_parser).__name__ == "RevolutCSVParser"
        assert type(pdf_parser).__name__ == "RevolutPDFParser"


# ── Statement period (#20) ─────────────────────────────────────────────────────


class TestStatementPeriod:
    def _parse(self, path: str, settings: dict[str, str] | None = None):
        try:
            return RevolutPlugin(UI(), settings or {}).get_parser(path).parse()
        finally:
            os.unlink(path)

    def test_period_is_the_heading_not_the_first_and_last_line(self) -> None:
        stmt = self._parse(
            _make_pdf(
                [
                    ("Mar 5, 2025", "First txn", "€10.00", None, "€990.00"),
                    ("Mar 20, 2025", "Last txn", "€5.00", None, "€985.00"),
                ],
                date_range=("March 1, 2025", "March 31, 2025"),
            )
        )
        assert stmt.start_date == datetime(2025, 3, 1)
        assert stmt.end_date == datetime(2025, 3, 31)

    def test_balances_unchanged_without_exclusion(self) -> None:
        stmt = self._parse(
            _make_pdf(
                [
                    ("Jan 5, 2025", "Coffee", "€10.00", None, "€990.00"),
                    ("Jan 10, 2025", "To EUR Savings", "€100.00", None, "€890.00"),
                ]
            )
        )
        assert (stmt.start_balance, stmt.end_balance) == (
            Decimal("1000.00"),
            Decimal("890.00"),
        )
        stmt.assert_valid()

    def test_empty_period_has_dates(self) -> None:
        stmt = self._parse(
            _make_pdf([], date_range=("April 1, 2025", "April 30, 2025"))
        )
        assert stmt.lines == []
        assert (stmt.start_date, stmt.end_date) == (
            datetime(2025, 4, 1),
            datetime(2025, 4, 30),
        )

    def test_deposit_and_owner_use_their_own_sections(self) -> None:
        path = _make_pdf(
            [("Jan 5, 2025", "Coffee", "€5.00", None, "€995.00")],
            deposit_transactions=[
                ("Jan 9, 2025", "Net Interest Paid", None, "€0.05", "€100.05")
            ],
            sub_accounts=[
                (
                    "Alice",
                    "account",
                    [("Jan 3, 2025", "Transfer from Bob", None, "€10.00", "€60.00")],
                )
            ],
        )
        for account in ("Deposit", "Alice"):
            stmt = RevolutPlugin(UI(), {"account": account}).get_parser(path).parse()
            assert (stmt.start_date, stmt.end_date) == (
                datetime(2025, 1, 1),
                datetime(2025, 1, 31),
            )
        os.unlink(path)

    def test_repeated_headings_widen_and_owner_spans_its_sections(self) -> None:
        parser = RevolutPDFParser("unused.pdf", account="alice")
        parser._record_period("Account", "Alice", "Jan 1, 2025", "Jan 31, 2025")
        parser._record_period("Deposit", "ALICE", "Dec 1, 2024", "Jan 15, 2025")
        parser._record_period("Account", None, "Feb 1, 2025", "Feb 28, 2025")
        parser._record_period("Account", None, "Mar 1, 2025", "Mar 31, 2025")
        assert parser._selected_period() == (
            datetime(2024, 12, 1),
            datetime(2025, 1, 31),
        )
        parser.account_filter = "Current"
        assert parser._selected_period() == (
            datetime(2025, 2, 1),
            datetime(2025, 3, 31),
        )
        parser.account_filter = "Deposit"
        assert parser._selected_period() is None

    def test_an_unreadable_heading_leaves_the_period_unknown(self) -> None:
        parser = RevolutPDFParser("unused.pdf")
        parser._record_period("Account", None, "Jan 1, 2025", "Jan 31, 2025")
        parser._record_period("Account", None, "Fbr 1, 2025", "Fbr 28, 2025")
        assert parser._selected_period() is None

    def test_a_reversed_heading_is_unreadable(self) -> None:
        parser = RevolutPDFParser("unused.pdf")
        parser._record_period("Account", None, "Jan 31, 2025", "Jan 1, 2025")
        assert parser._selected_period() is None

    def test_closing_row_after_exclusion(self) -> None:
        def row(date: str, section: str = "Account") -> _RawTransaction:
            return _RawTransaction(date, "x", None, None, "€1.00", section, "Alice")

        kept = [row("Jan 5, 2025")]
        same = [*kept, row("Jan 9, 2025")]
        other = [*kept, row("Jan 9, 2025", "Deposit")]
        unreadable = [*kept, row("Fbr 3, 2025")]
        closing = RevolutPDFParser._closing_row_after_exclusion
        assert closing(same, kept) is same[-1]
        assert closing(other, kept) is kept[-1]
        later = [*same, row("Jan 9, 2025", "Deposit")]
        assert closing(later, kept) is same[-1]
        assert closing(unreadable, kept) is None
        bad_balance = [
            *kept,
            _RawTransaction("Jan 9, 2025", "x", None, None, "n/a", "Account", "Alice"),
        ]
        assert closing(bad_balance, kept) is None
        no_balance = [
            *kept,
            _RawTransaction("Jan 9, 2025", "x", None, None, None, "Account", "Alice"),
        ]
        assert closing(no_balance, kept) is None
        other_case = [
            *kept,
            _RawTransaction(
                "Jan 9, 2025", "x", None, None, "€2.00", "Account", "ALICE"
            ),
        ]
        assert closing(other_case, kept) is other_case[-1]

    def test_period_never_excludes_a_line(self) -> None:
        stmt = self._parse(
            _make_pdf(
                [("Feb 2, 2025", "Late booking", "€5.00", None, "€995.00")],
                date_range=("January 1, 2025", "January 31, 2025"),
            )
        )
        assert (stmt.start_date, stmt.end_date) == (
            datetime(2025, 1, 1),
            datetime(2025, 2, 2),
        )

    def test_only_the_closing_balance_when_rows_are_excluded(self) -> None:
        # The kept lines no longer add up from the bank's opening balance;
        # the closing balance is the bank's, after the excluded transfer.
        stmt = self._parse(
            _make_pdf(
                [
                    ("Jan 5, 2025", "Coffee", "€10.00", None, "€990.00"),
                    ("Jan 10, 2025", "To EUR Savings", "€100.00", None, "€890.00"),
                ]
            ),
            {"exclude_internal_pocket_transfers": "true"},
        )
        assert len(stmt.lines) == 1
        assert (stmt.start_balance, stmt.end_balance) == (None, Decimal("890.00"))
        assert stmt.end_date == datetime(2025, 1, 31)
        stmt.assert_valid()

    def test_closing_balance_never_dated_before_its_row(self) -> None:
        # The excluded transfer is booked after the printed period.
        stmt = self._parse(
            _make_pdf(
                [
                    ("Jan 5, 2025", "Coffee", "€10.00", None, "€990.00"),
                    ("Feb 3, 2025", "To EUR Savings", "€100.00", None, "€890.00"),
                ]
            ),
            {"exclude_internal_pocket_transfers": "true"},
        )
        assert stmt.end_balance == Decimal("890.00")
        assert stmt.end_date == datetime(2025, 2, 3)


# ── Account identity (#18, #19) ────────────────────────────────────────────────


def _identity_pdf(iban: str | None = "DE89370400440532013000") -> str:
    """Current, deposit and one shared owner's account in one statement."""
    return _make_pdf(
        transactions=[("Jan 5, 2025", "Coffee", "€5.00", None, "€995.00")],
        iban=iban,  # type: ignore[arg-type]
        deposit_transactions=[
            ("Jan 1, 2025", "Net Interest Paid", None, "€0.05", "€100.05"),
        ],
        sub_accounts=[
            (
                "Alice",
                "account",
                [("Jan 3, 2025", "Transfer from Bob", None, "€10.00", "€60.00")],
            ),
        ],
    )


def _identity(settings: dict[str, str], iban: str | None = "DE89370400440532013000"):
    path = _identity_pdf(iban)
    try:
        stmt = RevolutPlugin(UI(), settings).get_parser(path).parse()
    finally:
        os.unlink(path)
    return stmt.bank_id, stmt.account_id


def _parse_header_pdf(
    header: list[str | tuple[float, str]],
    currency: str = "EUR",
    settings: dict[str, str] | None = None,
    description: str = "Coffee",
):
    """Parse a one-line statement whose account details are *header*."""
    symbol = {"EUR": "€", "USD": "$", "GBP": "£"}[currency]
    pdf = FPDF()
    pdf.add_font("dejavu", "", _FONT_PATH)
    pdf.add_page()
    pdf.set_font("dejavu", size=16)
    pdf.text(140, 15, f"{currency} Statement")
    pdf.set_font("dejavu", size=10)
    y = 23
    for entry in header:
        # (x, text): a second column, on the line of the entry before it.
        if isinstance(entry, tuple):
            pdf.text(entry[0], y - 4, entry[1])
            continue
        pdf.text(10, y, entry)
        y += 4
    pdf.set_font("dejavu", size=12)
    pdf.text(10, y + 6, "Account transactions from January 1, 2025 to January 31, 2025")
    pdf.set_font("dejavu", size=10)
    for x, label in (
        (_X_DATE, "Date"),
        (_X_DESC, "Description"),
        (_X_MONEY_OUT, "Money out"),
        (_X_MONEY_IN, "Money in"),
        (_X_BALANCE, "Balance"),
    ):
        pdf.text(x, y + 14, label)
    pdf.text(_X_DATE, y + 20, "Jan 5, 2025")
    pdf.text(_X_DESC, y + 20, description)
    pdf.text(_X_MONEY_OUT, y + 20, f"{symbol}5.00")
    pdf.text(_X_BALANCE, y + 20, f"{symbol}995.00")
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    pdf.output(path)
    try:
        return RevolutPlugin(UI(), settings or {}).get_parser(path).parse()
    finally:
        os.unlink(path)


class TestAccountIdentity:
    def test_each_sub_account_has_its_own_identity(self) -> None:
        ids = [
            _identity({"account": acct})[1] for acct in ("Current", "Deposit", "Alice")
        ]
        assert ids[0] == "DE89370400440532013000"
        assert len(set(ids)) == 3

    def test_derived_ids_are_stable_and_fit_ofx(self) -> None:
        # Pinned: a changed derivation would move every sub-account's
        # statements to a new account.
        assert _identity({"account": "Deposit"})[1] == "DE1DBE77E552BBA715"
        assert (
            sub_account_id("DE89370400440532013000", "deposit") == "DE1DBE77E552BBA715"
        )
        for acct in ("Deposit", "Alice", "alice"):
            account_id = _identity({"account": acct})[1]
            assert len(account_id) <= 22
        assert _identity({"account": "Alice"}) == _identity({"account": "ALICE"})

    def test_configured_account_id_wins(self) -> None:
        assert (
            _identity({"account": "Deposit", "account_id": "MY-DEPOSIT"})[1]
            == "MY-DEPOSIT"
        )

    def test_bank_id_is_the_statement_bic(self) -> None:
        assert _identity({})[0] == "TESTDE2X"

    def test_configured_bank_id_wins(self) -> None:
        # Used as written: a user can keep an importer's existing identity.
        assert _identity({"bank_id": "Revolut"})[0] == "Revolut"

    def test_bank_id_longer_than_ofx_allows_fails(self) -> None:
        with pytest.raises(ParseError, match="longer than OFX"):
            _identity({"bank_id": "REVOGB21ABC"})

    def test_bic_in_a_transaction_is_not_the_bank(self) -> None:
        # No BIC in the account details; a transaction named "BIC SERVICES".
        with pytest.raises(ParseError, match="set bank_id"):
            _parse_header_pdf(
                ["IBAN DE89370400440532013000"], description="BIC SERVICES"
            )

    def test_uk_details_without_bic_take_the_sort_code(self) -> None:
        # UK details identify the bank by the sort code.
        path = _make_pdf(
            [("Jan 5, 2025", "BIC SERVICES", "€5.00", None, "€995.00")],
            iban=None,  # type: ignore[arg-type]
            sort_code="040004",
            account_number="12345678",
            currency="GBP",
        )
        try:
            stmt = RevolutPlugin(UI(), {}).get_parser(path).parse()
        finally:
            os.unlink(path)
        assert stmt.bank_id == "040004"

    @pytest.mark.parametrize("bic", ["REVOLT21", "REVOLT21XXX", "revolt21xxx"])
    def test_equivalent_bics_give_one_bank_id(self, bic: str) -> None:
        assert normalize_bic(bic) == "REVOLT21"

    def test_labels_with_a_colon(self) -> None:
        stmt = _parse_header_pdf(["IBAN: DE89370400440532013000", "BIC: REVOLT21XXX"])
        assert (stmt.bank_id, stmt.account_id) == ("REVOLT21", "DE89370400440532013000")

    def test_bic_in_a_pending_row_is_not_the_bank(self) -> None:
        # A pending table above the first section heading, no BIC printed.
        with pytest.raises(ParseError, match="set bank_id"):
            _parse_header_pdf(
                [
                    "IBAN DE89370400440532013000",
                    "Pending from January 30, 2025",
                    "Jan 30, 2025 BIC SERVICES €5.00",
                ]
            )

    def test_bic_inside_an_address_is_not_the_bank(self) -> None:
        stmt = _parse_header_pdf(
            ["12 BIC BUILDING", "IBAN DE89370400440532013000", "BIC REVOLT21"]
        )
        assert stmt.bank_id == "REVOLT21"

    def test_bic_beside_the_address_in_a_two_column_header(self) -> None:
        # Address column at x=10, account details at x=110; the address line
        # between IBAN and BIC contains "BIC BUILDING".
        stmt = _parse_header_pdf(
            [
                "JANE DOE",
                (110, "IBAN DE89370400440532013000"),
                "12 BIC BUILDING",
                (110, "BIC REVOLT21"),
                "LONDON",
            ]
        )
        assert stmt.bank_id == "REVOLT21"

    def test_address_bic_is_not_used_when_the_details_column_has_none(self) -> None:
        with pytest.raises(ParseError, match="set bank_id"):
            _parse_header_pdf(
                ["JANE DOE", (110, "IBAN DE89370400440532013000"), "12 BIC BUILDING"]
            )

    def test_uk_labels_with_a_colon(self) -> None:
        stmt = _parse_header_pdf(
            ["Sort Code: 040004", "Account Number: 12345678", "BIC: REVOGB21"],
            currency="GBP",
        )
        assert (stmt.bank_id, stmt.account_id) == ("040004", "GB-040004-12345678")

    def test_no_details_field_means_no_bic_read(self) -> None:
        # Without a verified IBAN/Sort Code field no BIC is guessed.
        with pytest.raises(ParseError, match="set bank_id"):
            _parse_header_pdf(["12 BIC BUILDING"], settings={"account_id": "X1"})

    @pytest.mark.parametrize(
        "header",
        [
            ["IBAN:DE89370400440532013000", "BIC:REVOLT21"],
            ["IBAN: DE89370400440532013000", "BIC:REVOLT21"],
        ],
    )
    def test_value_attached_to_the_label(self, header: list[str]) -> None:
        assert _parse_header_pdf(header).bank_id == "REVOLT21"  # type: ignore[arg-type]

    def test_colon_as_a_separate_word(self) -> None:
        stmt = _parse_header_pdf(["IBAN : DE89370400440532013000", "BIC : REVOLT21"])
        assert stmt.bank_id == "REVOLT21"

    def test_gbp_uk_details_are_identified_by_the_sort_code(self) -> None:
        """BANKID and ACCTID both come from the UK details, never the IBAN's."""
        stmt = _parse_header_pdf(
            [
                (110, "Sort Code 040004"),
                "JANE DOE",
                (110, "Account Number 12345678"),
                "LONDON",
                "IBAN DE89370400440532013000",
                "BIC REVOLT21",
            ],
            currency="GBP",
        )
        assert (stmt.bank_id, stmt.account_id) == ("040004", "GB-040004-12345678")

    def test_blank_inline_bic_does_not_take_a_nearby_column(self) -> None:
        with pytest.raises(ParseError, match="set bank_id"):
            _parse_header_pdf(
                [
                    "JANE DOE",
                    (110, "IBAN DE89370400440532013000"),
                    "LONDON",
                    (110, "BIC"),
                    (130, "BUILDING"),
                ]
            )

    def test_aligned_bic_after_a_wider_label(self) -> None:
        # Values left-aligned in one column: "IBAN" leaves an inline gap
        # (about 16pt), the narrower "BIC" a wider one (about 23pt).
        stmt = _parse_header_pdf(
            [
                "JANE DOE",
                (110, "IBAN"),
                (124, "DE89370400440532013000"),
                "LONDON",
                (110, "BIC"),
                (124, "REVOLT21"),
            ]
        )
        assert stmt.bank_id == "REVOLT21"

    def test_blank_sort_code_does_not_take_the_next_line(self) -> None:
        with pytest.raises(ParseError):
            _parse_header_pdf(
                ["Sort Code:", "123456 HIGH STREET", "Account Number: 12345678"],
                currency="GBP",
            )

    def test_unreadable_uk_details_do_not_fall_back_to_the_iban(self) -> None:
        header: list[str | tuple[float, str]] = [
            "IBAN DE89370400440532013000",
            "BIC REVOLT21",
            "Sort Code: 04000A",
            "Account Number: 12345678",
        ]
        with pytest.raises(ParseError, match="UK account details"):
            _parse_header_pdf(header, currency="GBP")
        stmt = _parse_header_pdf(
            header,
            currency="GBP",
            settings={"account_id": "GB-UK-ACCOUNT", "bank_id": "040004"},
        )
        assert (stmt.bank_id, stmt.account_id) == ("040004", "GB-UK-ACCOUNT")

    def test_wide_iban_anchor_takes_only_an_aligned_bic(self) -> None:
        # An address word "IBAN" borrows an IBAN-shaped token from the next
        # column; the inline "BUILDING" after "BIC" is not aligned with it.
        with pytest.raises(ParseError, match="set bank_id"):
            _parse_header_pdf(
                [
                    "IBAN",
                    (35, "DE89370400440532013000"),
                    "BIC BUILDING",
                ]
            )

    @pytest.mark.parametrize("code", ["0400047", "040004A"])
    def test_malformed_sort_code_is_not_truncated(self, code: str) -> None:
        with pytest.raises(ParseError):
            _parse_header_pdf(
                [f"Sort Code: {code}", "Account Number: 12345678"], currency="GBP"
            )

    def test_joint_account_values_in_an_aligned_column(self) -> None:
        """Joint-account headers print values in a column ~40pt from labels."""
        stmt = _parse_header_pdf(
            [
                "JANE DOE",
                (125, "Account"),
                (146, "JANE DOE & JOHN DOE"),
                "1 HIGH STREET",
                (125, "IBAN"),
                (146, "DE89370400440532013000"),
                "BERLIN",
                (125, "BIC"),
                (146, "REVOLT21"),
            ]
        )
        assert (stmt.bank_id, stmt.account_id) == ("REVOLT21", "DE89370400440532013000")

    def test_bic_above_the_iban(self) -> None:
        stmt = _parse_header_pdf(["BIC REVOLT21", "IBAN DE89370400440532013000"])
        assert stmt.bank_id == "REVOLT21"

    def test_holder_named_iban_does_not_anchor(self) -> None:
        stmt = _parse_header_pdf(
            [
                "Iban Garcia",
                (110, "IBAN DE89370400440532013000"),
                "12 Main Street",
                (110, "BIC REVOLT21"),
            ]
        )
        assert stmt.bank_id == "REVOLT21"

    def test_blank_bic_field_does_not_take_the_next_column(self) -> None:
        with pytest.raises(ParseError, match="set bank_id"):
            _parse_header_pdf(
                [
                    "JANE DOE",
                    (110, "IBAN DE89370400440532013000"),
                    "LONDON",
                    (110, "BIC"),
                    (160, "BUILDING"),
                ]
            )

    @pytest.mark.parametrize(
        "line", ["10 Markt 2000 Antwerpen", "1 January 2025 to 31 January 2025"]
    )
    def test_header_text_that_starts_like_a_date_does_not_end_the_header(
        self, line: str
    ) -> None:
        stmt = _parse_header_pdf([line, "IBAN DE89370400440532013000", "BIC REVOLT21"])
        assert stmt.bank_id == "REVOLT21"

    def test_lowercase_bic(self) -> None:
        stmt = _parse_header_pdf(["IBAN DE89370400440532013000", "BIC revolt21xxx"])
        assert stmt.bank_id == "REVOLT21"

    def test_configured_account_id_skips_the_printed_one(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.DEBUG, logger="ofxstatement_revolut"):
            stmt = _parse_header_pdf(
                ["IBAN DE89370400440532013000", "BIC REVOLT21"],
                settings={"account_id": "MY-ACCOUNT"},
            )
        assert stmt.account_id == "MY-ACCOUNT"
        assert "DE89370400440532013000" not in caplog.text

    def test_owners_told_apart_by_selection_get_different_ids(self) -> None:
        # Selection lower-cases ("Maß" and "Mass" are different owners); the
        # identity must not merge them, as casefold() would.
        assert sub_account_id("DE89370400440532013000", "owner:maß") != sub_account_id(
            "DE89370400440532013000", "owner:mass"
        )

    def test_no_iban_fails_without_configured_account_id(self) -> None:
        with pytest.raises(ParseError, match="set account_id"):
            _identity({"bank_id": "REVOLT21"}, iban=None)
        assert (
            _identity({"bank_id": "REVOLT21", "account_id": "X1"}, iban=None)[1] == "X1"
        )

    def test_no_bic_fails_without_configured_bank_id(self) -> None:
        # The BIC line is printed with the IBAN; without an IBAN there is none.
        with pytest.raises(ParseError, match="set bank_id"):
            _identity({"account_id": "X1"}, iban=None)

    @pytest.mark.parametrize(
        "settings",
        [{}, {"account_id": "X1"}, {"bank_id": "REVOLT21"}],
    )
    def test_csv_requires_configured_identity(self, settings: dict[str, str]) -> None:
        path = _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-01-01 10:00:00",
                    "2025-01-01 10:00:00",
                    "Merchant",
                    "-10.00",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "90.00",
                )
            ]
        )
        try:
            with pytest.raises(ParseError, match="carries no account identity"):
                RevolutPlugin(UI(), settings).get_parser(path).parse()
        finally:
            os.unlink(path)


# ── Memo format is pinned (#22) ────────────────────────────────────────────────
#
# A change to how payee or memo are built changes what a consumer sees for an
# already-imported line (and, through the memo, every FITID). If one of these
# tests fails, the change is deliberate only with MEMO_FORMAT_VERSION bumped,
# the README section updated and the expected values below replaced.


def _make_detail_pdf() -> str:
    """A PDF whose transaction has detail lines, one of them a foreign amount."""
    pdf = FPDF()
    pdf.add_font("dejavu", "", _FONT_PATH)
    pdf.add_page()
    pdf.set_font("dejavu", size=16)
    pdf.text(140, 15, "EUR Statement")
    pdf.set_font("dejavu", size=10)
    pdf.text(10, 23, "IBAN DE89370400440532013000")
    pdf.text(10, 27, "BIC TESTDE2XXXX")
    pdf.set_font("dejavu", size=12)
    pdf.text(10, 33, "Account transactions from January 1, 2025 to January 31, 2025")
    pdf.set_font("dejavu", size=10)
    y = 41.0
    for x, label in (
        (_X_DATE, "Date"),
        (_X_DESC, "Description"),
        (_X_MONEY_OUT, "Money out"),
        (_X_MONEY_IN, "Money in"),
        (_X_BALANCE, "Balance"),
    ):
        pdf.text(x, y, label)
    y += 6
    pdf.text(_X_DATE, y, "Jan 5, 2025")
    pdf.text(_X_DESC, y, "Online Store")
    pdf.text(_X_MONEY_OUT, y, "€29.90")
    pdf.text(_X_BALANCE, y, "€970.10")
    for detail in ("To: Example Shop GmbH, Berlin", "$32.50", "Card: 1234******5678"):
        y += 5
        pdf.text(_X_DESC, y, detail)
    pdf.text(10, y + 8, "Report lost or stolen card")
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    pdf.output(path)
    return path


PDF_GOLDEN = [
    (None, "Coffee Shop", "eaf88b6e2cd1a818"),
    (None, "Salary", "b0a3534b3911d218"),
    (
        None,
        "Online Store | To: Example Shop GmbH, Berlin | Card: 1234******5678",
        "afe1bc3bf5f5413e",
    ),
]

CSV_GOLDEN = [
    ("Merchant", None, "b06dc4f69d374b7d"),
    ("Revolut", "Fee for Merchant", "b06dc4f69d374b7d-fee"),
    ("Premium plan fee", None, "cabbef91644a5f0d"),
    ("Top-up by *1234", None, "3c19e9be37697095"),
    ("", None, "b5c3a4914a86cfa5"),
    ("Revolut", "Fee", "b5c3a4914a86cfa5-fee"),
]


class TestMemoFormat:
    def test_memo_format_version(self) -> None:
        from ofxstatement_revolut import MEMO_FORMAT_VERSION

        assert MEMO_FORMAT_VERSION == 1

    def test_pdf_memo_format_is_pinned(self) -> None:
        paths = [
            _make_pdf(
                [
                    ("Jan 5, 2025", "Coffee Shop", "€3.50", None, "€996.50"),
                    ("Jan 8, 2025", "Salary", None, "€1,500.00", "€2,496.50"),
                ]
            ),
            _make_detail_pdf(),
        ]
        try:
            lines = [
                sl
                for path in paths
                for sl in RevolutPlugin(UI(), {}).get_parser(path).parse().lines
            ]
        finally:
            for path in paths:
                os.unlink(path)
        assert [(sl.payee, sl.memo, sl.id) for sl in lines] == PDF_GOLDEN

    def test_csv_memo_format_is_pinned(self) -> None:
        path = _make_csv(
            [
                (
                    "Card Payment",
                    "Current",
                    "2025-01-01 10:00:00",
                    "2025-01-02 11:00:00",
                    "Merchant",
                    "-10.00",
                    "0.50",
                    "EUR",
                    "COMPLETED",
                    "89.50",
                ),
                (
                    "Fee",
                    "Current",
                    "2025-01-03 09:00:00",
                    "2025-01-03 09:00:00",
                    "Premium plan fee",
                    "0.00",
                    "7.99",
                    "EUR",
                    "COMPLETED",
                    "81.51",
                ),
                (
                    "Topup",
                    "Current",
                    "2025-01-04 09:00:00",
                    "2025-01-04 09:00:00",
                    "Top-up by *1234",
                    "50",
                    "0.00",
                    "EUR",
                    "COMPLETED",
                    "131.51",
                ),
                (
                    "Transfer",
                    "Current",
                    "2025-01-05 09:00:00",
                    "2025-01-05 09:00:00",
                    "",
                    "-20.00",
                    "1.00",
                    "EUR",
                    "COMPLETED",
                    "110.51",
                ),
            ]
        )
        try:
            lines = RevolutPlugin(UI(), _CSV_IDENTITY).get_parser(path).parse().lines
        finally:
            os.unlink(path)
        assert [(sl.payee, sl.memo, sl.id) for sl in lines] == CSV_GOLDEN

    def test_version_log_names_the_memo_format(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = _make_pdf([("Jan 5, 2025", "Coffee", "€5.00", None, "€995.00")])
        try:
            with caplog.at_level("INFO", logger="ofxstatement_revolut.pdf_parser"):
                RevolutPlugin(UI(), {}).get_parser(path).parse()
        finally:
            os.unlink(path)
        assert "(memo format 1)" in caplog.records[0].getMessage()


# --- Layouts without a transaction table (summary-only, savings) -----------

_PT = 72 / 25.4  # points per mm


def _new_pdf() -> FPDF:
    pdf = FPDF()
    pdf.add_font("dejavu", "", _FONT_PATH)
    pdf.set_font("dejavu", size=10)
    pdf.add_page()
    return pdf


def _right(pdf: FPDF, right_pt: float, y: float, text: str) -> None:
    """Write text right-aligned at right_pt (points), as Revolut prints amounts."""
    pdf.text(right_pt / _PT - pdf.get_string_width(text), y, text)


def _save(pdf: FPDF) -> str:
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    pdf.output(path)
    return path


def _make_summary_only_pdf(
    rows: list[tuple[str, str, str, str, str]],
    currency: str = "EUR",
    identity: bool = True,
) -> str:
    """A statement of a period without transactions: only "Balance summary".

    Each row is (product, opening, money out, money in, closing).
    """
    pdf = _new_pdf()
    pdf.set_font("dejavu", size=16)
    pdf.text(140, 15, f"{currency} Statement")
    pdf.set_font("dejavu", size=10)
    pdf.text(140, 22, "Generated on the Feb 1, 2025")
    pdf.text(10, 30, "JANE DOE")
    if identity:
        pdf.text(10, 34, "IBAN DE89370400440532013000")
        pdf.text(10, 38, "BIC TESTDE2XXXX")
    pdf.text(10, 50, "Balance summary")
    pdf.text(180, 56, "Closing")
    pdf.text(10, 60, "Product")
    pdf.text(80, 60, "Opening balance")
    pdf.text(120, 60, "Money out")
    pdf.text(150, 60, "Money in")
    pdf.text(180, 64, "balance")
    y = 72.0
    for product, *amounts in rows:
        pdf.text(10, y, product)
        for x, amount in zip((80, 120, 150, 180), amounts):
            pdf.text(x, y, amount)
        y += 6
    pdf.text(10, y + 6, "The balance on your statement might differ from the balance")
    return _save(pdf)


# Savings-statement columns: right edges (pt) of the header labels.
_SAV_MONEY_IN = 434.0
_SAV_MONEY_OUT = 492.0
_SAV_BALANCE = 550.0


_SavingsRow = tuple[
    tuple[str, ...], tuple[str, ...], Optional[str], Optional[str], str, Optional[str]
]


def _make_savings_pdf(
    pages: list[list[_SavingsRow]],
    split_header: bool = False,
    drop_header_on: int | None = None,
    cover_lines: list[str] | None = None,
) -> str:
    """A "Savings Statement": one account, one table, wrapped cells.

    Each row is (date lines, description lines, money in, money out, balance,
    rate). A cell's lines are centred on the amount line, as Revolut wraps
    them ("Jan 12," above, "2025" below).
    """
    pdf = _new_pdf()
    first = True
    for page_no, rows in enumerate(pages):
        if not first:
            pdf.add_page()
        pdf.set_font("dejavu", size=16)
        pdf.text(130, 25, "Savings Statement")
        pdf.set_font("dejavu", size=10)
        pdf.text(150, 37, "Generated on the Apr 2, 2025")
        pdf.text(148, 41, "Period: Jan 1, 2025 – Mar 31, 2025")
        y = 55.0
        if first:
            pdf.text(15, y, "Transactions from Jan 1, 2025 to Mar 31, 2025")
            y += 10
            first = False
        header = page_no != drop_header_on
        if page_no == 0:
            # Lines of a first page before (or instead of) the table.
            for text in cover_lines or []:
                pdf.text(15, y, text)
                y += 6
        if header:
            pdf.text(115, y - 2, "Interest")
            pdf.text(15, y, "Date")
            pdf.text(42, y, "Description")
        for right, label in (
            (_SAV_MONEY_IN, "Money in"),
            (_SAV_MONEY_OUT, "Money out"),
            (_SAV_BALANCE, "Balance"),
        ):
            if not header:
                continue
            if split_header and " " in label:
                # Two words far enough apart to be extracted separately.
                word1, word2 = label.split(" ")
                _right(pdf, right - 20, y, word1)
                _right(pdf, right, y, word2)
            else:
                _right(pdf, right, y, label)
        if header:
            pdf.text(115, y + 2, "rate")
        y += 14
        for date_lines, desc_lines, money_in, money_out, balance, rate in rows:
            # A row is as tall as its longest wrapped cell.
            half = (max(len(date_lines), len(desc_lines)) - 1) * 2.1
            y += half
            for col_x, cell in ((15, date_lines), (42, desc_lines)):
                top = y - (len(cell) - 1) * 2.1
                for i, part in enumerate(cell):
                    pdf.text(col_x, top + i * 4.2, part)
            if rate:
                pdf.text(115, y, rate)
            for right, amount in (
                (_SAV_MONEY_IN, money_in),
                (_SAV_MONEY_OUT, money_out),
                (_SAV_BALANCE, balance),
            ):
                if amount:
                    _right(pdf, right, y, amount)
            y += 12 + half
    return _save(pdf)


def _summary_statement(settings: dict[str, str], path: str) -> Statement:
    """The statement a summary-only PDF was read into (conversion stops)."""
    parser = RevolutPlugin(UI(), settings).get_parser(path)
    with pytest.raises(RevolutNoTransactionsError, match="no transactions") as exc:
        parser.parse()
    return exc.value.statement


class TestSummaryOnlyPDF:
    @pytest.mark.parametrize(
        ("account", "opening", "closing"),
        [("Current", "12.50", "12.50"), ("Deposit", "300.00", "300.00")],
    )
    def test_converts_to_an_empty_statement_with_the_product_balances(
        self, account: str, opening: str, closing: str
    ) -> None:
        path = _make_summary_only_pdf(
            [
                ("Account (Current Account)", "€12.50", "€0.00", "€0.00", "€12.50"),
                ("Deposit", "€300.00", "€0.00", "€0.00", "€300.00"),
                ("Total", "€312.50", "€0.00", "€0.00", "€312.50"),
            ]
        )
        try:
            stmt = _summary_statement({"account": account}, path)
        finally:
            os.unlink(path)
        assert stmt.lines == []
        assert stmt.currency == "EUR"
        assert stmt.start_balance == Decimal(opening)
        assert stmt.end_balance == Decimal(closing)

    @pytest.mark.parametrize("account", ["Current", "Deposit"])
    def test_has_the_same_identity_as_a_statement_with_transactions(
        self, account: str
    ) -> None:
        path = _make_summary_only_pdf(
            [
                ("Account (Current Account)", "€12.50", "€0.00", "€0.00", "€12.50"),
                ("Deposit", "€300.00", "€0.00", "€0.00", "€300.00"),
                ("Total", "€312.50", "€0.00", "€0.00", "€312.50"),
            ]
        )
        try:
            stmt = _summary_statement({"account": account}, path)
        finally:
            os.unlink(path)
        assert stmt.bank_id == "TESTDE2X"
        assert stmt.account_id == _identity({"account": account})[1]
        assert stmt.account_id

    def test_without_an_iban_fails_unless_configured(self) -> None:
        # Foreign-currency statements print no IBAN and no BIC.
        rows = [
            (
                "Account (Current Account)",
                "1.00 TRY",
                "0.00 TRY",
                "0.00 TRY",
                "1.00 TRY",
            )
        ]
        path = _make_summary_only_pdf(rows, currency="TRY", identity=False)
        try:
            with pytest.raises(ParseError, match="set account_id"):
                RevolutPlugin(UI(), {"bank_id": "TESTDE2X"}).get_parser(path).parse()
            settings = {"account_id": "TRY-1", "bank_id": "TESTDE2X"}
            stmt = _summary_statement(settings, path)
        finally:
            os.unlink(path)
        assert (stmt.bank_id, stmt.account_id) == ("TESTDE2X", "TRY-1")

    def test_suffix_currency_amounts(self) -> None:
        path = _make_summary_only_pdf(
            [
                (
                    "Account (Current Account)",
                    "1,250.00 TRY",
                    "0.00 TRY",
                    "0.00 TRY",
                    "1,250.00 TRY",
                ),
                ("Total", "1,250.00 TRY", "0.00 TRY", "0.00 TRY", "1,250.00 TRY"),
            ],
            currency="TRY",
        )
        try:
            stmt = _summary_statement({}, path)
        finally:
            os.unlink(path)
        assert stmt.lines == []
        assert stmt.end_balance == Decimal("1250.00")

    def test_without_a_configured_period_names_the_settings(self) -> None:
        path = _make_summary_only_pdf(
            [("Account (Current Account)", "€12.50", "€0.00", "€0.00", "€12.50")]
        )
        try:
            with pytest.raises(
                RevolutNoTransactionsError, match="period_start and period_end"
            ):
                RevolutPlugin(UI(), {}).get_parser(path).parse()
        finally:
            os.unlink(path)

    def test_converts_with_a_configured_period(self) -> None:
        path = _make_summary_only_pdf(
            [("Account (Current Account)", "€12.50", "€0.00", "€0.00", "€12.50")]
        )
        settings = {"period_start": "2030-01-01", "period_end": "2030-01-31"}
        try:
            stmt = RevolutPlugin(UI(), settings).get_parser(path).parse()
        finally:
            os.unlink(path)
        assert stmt.lines == []
        assert (stmt.start_date, stmt.end_date) == (
            datetime(2030, 1, 1),
            datetime(2030, 1, 31),
        )
        assert (stmt.start_balance, stmt.end_balance) == (
            Decimal("12.50"),
            Decimal("12.50"),
        )
        # ofxstatement (>= 0.9.4) writes it: the account, its balance and
        # an empty transaction list for the period.
        ofx = OfxWriter(stmt).toxml()
        assert "<STMTTRN>" not in ofx
        assert "<DTSTART>20300101" in ofx and "<DTEND>20300131" in ofx
        assert "<BALAMT>12.50</BALAMT>" in ofx
        assert f"<ACCTID>{stmt.account_id}</ACCTID>" in ofx

    def test_money_moved_without_a_table_fails(self) -> None:
        """Money in or out with no table means transactions were missed."""
        path = _make_summary_only_pdf(
            [
                ("Account (Current Account)", "€12.50", "€2.50", "€0.00", "€10.00"),
                ("Total", "€12.50", "€2.50", "€0.00", "€10.00"),
            ]
        )
        try:
            parser = RevolutPlugin(UI(), {}).get_parser(path)
            with pytest.raises(RevolutPDFFormatError, match="money in or out"):
                parser.parse()
        finally:
            os.unlink(path)


class TestConfiguredPeriod:
    @pytest.mark.parametrize(
        ("settings", "message"),
        [
            ({"period_start": "2030-01-01"}, "both period_start and period_end"),
            ({"period_end": "2030-01-31"}, "both period_start and period_end"),
            (
                {"period_start": "01.01.2030", "period_end": "31.01.2030"},
                "YYYY-MM-DD",
            ),
            (
                {"period_start": "2030-02-01", "period_end": "2030-01-31"},
                "before period_start",
            ),
        ],
    )
    def test_invalid_settings_fail(
        self, settings: dict[str, str], message: str
    ) -> None:
        with pytest.raises(ParseError, match=message):
            RevolutPlugin(UI(), settings).get_parser("statement.pdf")

    def test_csv_exports_do_not_take_a_period(self) -> None:
        settings = {"period_start": "2030-01-01", "period_end": "2030-01-31"}
        with pytest.raises(ParseError, match="PDF statements only"):
            RevolutPlugin(UI(), settings).get_parser("statement.csv")

    def _pdf(self) -> str:
        return _make_pdf(
            [
                ("Mar 5, 2025", "First txn", "€10.00", None, "€990.00"),
                ("Mar 20, 2025", "Last txn", "€5.00", None, "€985.00"),
            ],
            date_range=("March 1, 2025", "March 31, 2025"),
        )

    def test_a_printed_period_must_match_the_configured_one(self) -> None:
        path = self._pdf()
        settings = {"period_start": "2025-03-01", "period_end": "2025-03-30"}
        try:
            with pytest.raises(ParseError, match="prints the period"):
                RevolutPlugin(UI(), settings).get_parser(path).parse()
        finally:
            os.unlink(path)

    def test_a_matching_configured_period_is_accepted(self) -> None:
        path = self._pdf()
        settings = {"period_start": "2025-03-01", "period_end": "2025-03-31"}
        try:
            stmt = RevolutPlugin(UI(), settings).get_parser(path).parse()
        finally:
            os.unlink(path)
        assert (stmt.start_date, stmt.end_date) == (
            datetime(2025, 3, 1),
            datetime(2025, 3, 31),
        )
        assert len(stmt.lines) == 2


_SAVINGS_PAGE1: list[_SavingsRow] = [
    (
        ("Jan 1, 2025",),
        ("Deposit to 'Rainy Day Savings'",),
        "€500.00",
        None,
        "€500.00",
        None,
    ),
    (
        ("Jan 2, 2025",),
        ("Net Interest Paid to 'Rainy Day Savings' for Jan 1,", "2025"),
        "€0.04",
        None,
        "€500.04",
        "2.50%",
    ),
]
_SAVINGS_PAGE2: list[_SavingsRow] = [
    (
        ("Jan 15,", "2025"),
        ("Withdrawal from 'Rainy Day Savings'",),
        None,
        "€200.00",
        "€300.04",
        None,
    ),
    (
        ("Jan 16,", "2025"),
        ("Net Interest Paid to 'Rainy Day Savings' for Jan 15,", "2025"),
        "€0.02",
        None,
        "€300.06",
        "2.50%",
    ),
]


class TestSavingsStatementPDF:
    def _parse(
        self,
        pages: list[list[_SavingsRow]] | None = None,
        settings: dict[str, str] | None = None,
        split_header: bool = False,
    ) -> Statement:
        path = _make_savings_pdf(
            pages or [_SAVINGS_PAGE1, _SAVINGS_PAGE2], split_header=split_header
        )
        try:
            # A savings statement prints no IBAN or BIC: configured.
            settings = {
                "account_id": "SAVINGS-1",
                "bank_id": "TESTDE2X",
                **(settings or {}),
            }
            return RevolutPlugin(UI(), settings).get_parser(path).parse()
        finally:
            os.unlink(path)

    def test_rows_across_pages_with_wrapped_dates(self) -> None:
        stmt = self._parse()
        assert [
            (line.date.day if line.date else None, line.amount) for line in stmt.lines
        ] == [
            (1, Decimal("500.00")),
            (2, Decimal("0.04")),
            (15, Decimal("-200.00")),
            (16, Decimal("0.02")),
        ]
        assert stmt.end_balance == Decimal("300.06")
        assert stmt.start_balance == Decimal("0.00")
        stmt.assert_valid()

    def test_interest_rows_are_interest(self) -> None:
        stmt = self._parse()
        assert [line.trntype for line in stmt.lines] == [
            "CREDIT",
            "INT",
            "DEBIT",
            "INT",
        ]

    def test_signed_money_out_is_a_debit_either_way(self) -> None:
        rows: list[_SavingsRow] = [
            (
                ("Jan 1, 2025",),
                ("Deposit to 'Rainy Day Savings'",),
                "€5.00",
                None,
                "€5.00",
                None,
            ),
            (
                ("Jan 2, 2025",),
                ("Withdrawal from 'Rainy Day Savings'",),
                None,
                "-€1.00",
                "€4.00",
                None,
            ),
            (
                ("Jan 3, 2025",),
                ("Withdrawal from 'Rainy Day Savings'",),
                None,
                "€-1.00",
                "€3.00",
                None,
            ),
        ]
        stmt = self._parse([rows])
        assert [line.amount for line in stmt.lines] == [
            Decimal("5.00"),
            Decimal("-1.00"),
            Decimal("-1.00"),
        ]

    def test_long_description_on_a_single_row_page(self) -> None:
        row: _SavingsRow = (
            ("Jan 20,", "2025"),
            ("Transfer to 'Rainy Day Savings'", "line two", "line three", "line four"),
            "€1.00",
            None,
            "€1.00",
            None,
        )
        stmt = self._parse([[row]])
        text = " ".join(filter(None, (stmt.lines[0].payee, stmt.lines[0].memo)))
        for part in ("Transfer to", "line two", "line three", "line four"):
            assert part in text

    def test_wrapped_description_is_joined_in_reading_order(self) -> None:
        stmt = self._parse()
        assert "for Jan 1, 2025" in (stmt.lines[1].payee or "") + (
            stmt.lines[1].memo or ""
        )

    def test_money_in_left_of_money_out_keeps_signs(self) -> None:
        """The savings layout puts Money in before Money out."""
        stmt = self._parse()
        assert stmt.lines[0].amount == Decimal("500.00")
        assert stmt.lines[2].amount == Decimal("-200.00")

    def test_header_labels_split_into_words(self) -> None:
        stmt = self._parse(split_header=True)
        assert [line.amount for line in stmt.lines][:3] == [
            Decimal("500.00"),
            Decimal("0.04"),
            Decimal("-200.00"),
        ]

    def test_currency_comes_from_the_amounts(self) -> None:
        def pounds(a: str | None) -> str | None:
            return a.replace("€", "£") if a else a

        pages: list[list[_SavingsRow]] = [
            [
                (
                    dates,
                    desc,
                    pounds(m_in),
                    pounds(m_out),
                    balance.replace("€", "£"),
                    rate,
                )
                for dates, desc, m_in, m_out, balance, rate in page
            ]
            for page in (_SAVINGS_PAGE1, _SAVINGS_PAGE2)
        ]
        assert self._parse(pages).currency == "GBP"
        with pytest.raises(RevolutPDFFormatError, match="is in GBP"):
            self._parse(pages, {"currency": "EUR"})

    def test_long_wrapped_description_keeps_every_line(self) -> None:
        long_row: _SavingsRow = (
            ("Jan 20,", "2025"),
            ("Transfer to 'Rainy Day Savings'", "line two", "line three", "line four"),
            "€1.00",
            None,
            "€301.06",
            None,
        )
        stmt = self._parse([_SAVINGS_PAGE1, [*_SAVINGS_PAGE2, long_row]])
        text = " ".join(filter(None, (stmt.lines[-1].payee, stmt.lines[-1].memo)))
        for part in ("Transfer to", "line two", "line three", "line four"):
            assert part in text

    def test_rows_of_different_heights_keep_their_lines(self) -> None:
        tall: _SavingsRow = (
            ("Jan 20,", "2025"),
            tuple(f"part {i}" for i in range(1, 9)),
            "€1.00",
            None,
            "€301.06",
            None,
        )
        short: _SavingsRow = (
            ("Jan 21, 2025",),
            ("Deposit to 'Rainy Day Savings'",),
            "€2.00",
            None,
            "€303.06",
            None,
        )
        stmt = self._parse([_SAVINGS_PAGE1, [*_SAVINGS_PAGE2, tall, short]])
        tall_text = " ".join(filter(None, (stmt.lines[-2].payee, stmt.lines[-2].memo)))
        short_text = " ".join(filter(None, (stmt.lines[-1].payee, stmt.lines[-1].memo)))
        assert "part 8" in tall_text
        assert "part" not in short_text

    def test_continuation_page_without_header_fails(self) -> None:
        path = _make_savings_pdf([_SAVINGS_PAGE1, _SAVINGS_PAGE2], drop_header_on=1)
        try:
            parser = RevolutPlugin(UI(), {}).get_parser(path)
            with pytest.raises(RevolutPDFFormatError, match="no recognisable header"):
                parser.parse()
        finally:
            os.unlink(path)

    def test_zero_placeholder_does_not_mask_a_credit(self) -> None:
        rows: list[_SavingsRow] = [
            (
                ("Jan 1, 2025",),
                ("Deposit to 'Rainy Day Savings'",),
                "€5.00",
                "€0.00",
                "€5.00",
                None,
            ),
            (
                ("Jan 2, 2025",),
                ("Withdrawal from 'Rainy Day Savings'",),
                "€0.00",
                "€1.00",
                "€4.00",
                None,
            ),
        ]
        stmt = self._parse([rows])
        assert [line.amount for line in stmt.lines] == [
            Decimal("5.00"),
            Decimal("-1.00"),
        ]

    def test_percentage_in_a_description_is_kept(self) -> None:
        rows: list[_SavingsRow] = [
            (
                ("Jan 1, 2025",),
                ("Interest rate changed to", "2.75%", "for 'Rainy Day Savings'"),
                "€5.00",
                None,
                "€5.00",
                None,
            ),
        ]
        stmt = self._parse([rows])
        text = " ".join(filter(None, (stmt.lines[0].payee, stmt.lines[0].memo)))
        assert "2.75%" in text

    def test_first_table_page_without_header_fails(self) -> None:
        path = _make_savings_pdf([_SAVINGS_PAGE1, _SAVINGS_PAGE2], drop_header_on=0)
        try:
            parser = RevolutPlugin(UI(), {}).get_parser(path)
            with pytest.raises(RevolutPDFFormatError, match="no recognisable header"):
                parser.parse()
        finally:
            os.unlink(path)

    def test_first_page_without_header_and_wrapped_dates_fails(self) -> None:
        # "Jan 15," above the amount line and "2025" below it: no line holds
        # both a full date and an amount.
        wrapped = [r for r in _SAVINGS_PAGE2 if len(r[0]) > 1]
        assert wrapped
        path = _make_savings_pdf([wrapped, _SAVINGS_PAGE1], drop_header_on=0)
        try:
            parser = RevolutPlugin(UI(), {}).get_parser(path)
            with pytest.raises(RevolutPDFFormatError, match="no recognisable header"):
                parser.parse()
        finally:
            os.unlink(path)

    def test_cover_page_period_and_balance_are_not_rows(self) -> None:
        # A first page without the table: a printed period (full dates) and
        # a balance on a separate line; the rows follow on the next page.
        path = _make_savings_pdf(
            [[], _SAVINGS_PAGE1],
            drop_header_on=0,
            cover_lines=["Jan 1, 2025 – Mar 31, 2025", "Closing balance €520.00"],
        )
        try:
            settings = {"account_id": "SAVINGS-1", "bank_id": "TESTDE2X"}
            stmt = RevolutPlugin(UI(), settings).get_parser(path).parse()
        finally:
            os.unlink(path)
        assert len(stmt.lines) == len(_SAVINGS_PAGE1)


class TestSummaryOnlyChecks:
    def test_missing_product_row_fails(self) -> None:
        path = _make_summary_only_pdf(
            [
                ("Account (Current Account)", "€12.50", "€2.50", "€0.00", "€10.00"),
                ("Total", "€12.50", "€2.50", "€0.00", "€10.00"),
            ]
        )
        try:
            parser = RevolutPlugin(UI(), {"account": "Deposit"}).get_parser(path)
            with pytest.raises(RevolutPDFFormatError, match="no row for account"):
                parser.parse()
        finally:
            os.unlink(path)

    def test_negative_balance_with_sign_before_symbol(self) -> None:
        path = _make_summary_only_pdf(
            [
                ("Account (Current Account)", "-€3.20", "€0.00", "€0.00", "-€3.20"),
                ("Total", "-€3.20", "€0.00", "€0.00", "-€3.20"),
            ]
        )
        try:
            stmt = _summary_statement({}, path)
        finally:
            os.unlink(path)
        assert stmt.end_balance == Decimal("-3.20")

    def test_multi_character_prefix(self) -> None:
        path = _make_summary_only_pdf(
            [
                ("Account (Current Account)", "A$7.00", "A$0.00", "A$0.00", "A$7.00"),
                ("Total", "A$7.00", "A$0.00", "A$0.00", "A$7.00"),
            ],
            currency="AUD",
        )
        try:
            stmt = _summary_statement({}, path)
        finally:
            os.unlink(path)
        assert stmt.end_balance == Decimal("7.00")


def test_summary_rows_outside_the_balance_summary_are_ignored() -> None:
    """Without a "Balance summary" table, the PDF is still unrecognised."""
    pdf = _new_pdf()
    pdf.text(140, 15, "EUR Statement")
    pdf.text(10, 40, "Account (Current Account) €1.00 €0.00 €0.00 €1.00")
    path = _save(pdf)
    try:
        parser = RevolutPlugin(UI(), {}).get_parser(path)
        with pytest.raises(RevolutPDFFormatError, match="layout may have changed"):
            parser.parse()
    finally:
        os.unlink(path)


def test_configured_period_is_refused_where_the_printed_one_is_not_read() -> None:
    """A savings statement's period is not read: no unchecked period."""
    path = _make_savings_pdf([_SAVINGS_PAGE1, _SAVINGS_PAGE2])
    settings = {
        "account_id": "SAVINGS-1",
        "bank_id": "TESTDE2X",
        "period_start": "2030-01-01",
        "period_end": "2030-01-31",
    }
    try:
        with pytest.raises(ParseError, match="for summary-only statements"):
            RevolutPlugin(UI(), settings).get_parser(path).parse()
    finally:
        os.unlink(path)
