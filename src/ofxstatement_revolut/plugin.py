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

from collections.abc import Mapping
from datetime import datetime

from ofxstatement.exceptions import ParseError
from ofxstatement.parser import AbstractStatementParser
from ofxstatement.plugin import Plugin

from ofxstatement_revolut.csv_parser import RevolutCSVParser
from ofxstatement_revolut.pdf_parser import RevolutPDFParser


class RevolutPlugin(Plugin):
    """Revolut bank statement parser (PDF and CSV)"""

    def get_parser(self, filename: str) -> AbstractStatementParser:
        account = self.settings.get("account", "Current")
        # `currency` is left None when not configured so the parser can
        # distinguish "auto-detect from file" from "filter to this code".
        # The PDF parser still falls back to "EUR" if extraction fails;
        # the CSV parser errors out on multi-currency files with no filter.
        currency = self.settings.get("currency")
        account_id = self.settings.get("account_id", "")
        # BANKID: the configured value, else the BIC printed on a PDF
        # statement; a CSV export carries no BIC and needs the setting.
        bank_id = self.settings.get("bank_id", "")
        # Drop "(To|From) <CCY> <pocket>" rows that represent transfers
        # between an account and one of its own savings pockets, so that
        # importing both the main-account and the pocket OFX into
        # accounting software doesn't double-count the same flow. Default
        # off — preserves the previous behaviour for users who weren't
        # asking for the filter; opt in via config when needed.
        exclude_internal_pocket_transfers = _to_bool(
            self.settings.get("exclude_internal_pocket_transfers", "false")
        )

        # The statement period, for PDF statements that do not print one: a
        # summary-only statement (no transactions in its period) shows only
        # the date it was generated. Both settings or neither.
        period = _period(self.settings)

        if filename.lower().endswith(".pdf"):
            return RevolutPDFParser(
                filename,
                account,
                currency,
                account_id,
                exclude_internal_pocket_transfers=exclude_internal_pocket_transfers,
                bank_id=bank_id,
                period=period,
            )
        if period is not None:
            raise ParseError(
                0,
                "period_start and period_end apply to PDF statements only; "
                "a CSV export's period is its rows'",
            )
        return RevolutCSVParser(
            filename,
            account,
            currency,
            account_id,
            exclude_internal_pocket_transfers=exclude_internal_pocket_transfers,
            bank_id=bank_id,
        )


def _period(settings: Mapping[str, str]) -> tuple[datetime, datetime] | None:
    """The configured statement period (``period_start``, ``period_end``)."""
    start = settings.get("period_start", "").strip()
    end = settings.get("period_end", "").strip()
    if not start and not end:
        return None
    if not start or not end:
        raise ParseError(0, "set both period_start and period_end, or neither")
    try:
        first = datetime.strptime(start, "%Y-%m-%d")
        last = datetime.strptime(end, "%Y-%m-%d")
    except ValueError:
        raise ParseError(
            0,
            f"period_start and period_end must be dates as YYYY-MM-DD, "
            f"not {start!r} and {end!r}",
        ) from None
    if last < first:
        raise ParseError(0, f"period_end {end} is before period_start {start}")
    return first, last


def _to_bool(value: object) -> bool:
    """Coerce a config-file string ("true"/"false"/"1"/"0"/"yes"/"no") to bool."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes", "on")
