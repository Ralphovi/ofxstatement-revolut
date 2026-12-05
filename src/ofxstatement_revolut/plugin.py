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

        if filename.lower().endswith(".pdf"):
            return RevolutPDFParser(
                filename,
                account,
                currency,
                account_id,
                exclude_internal_pocket_transfers=exclude_internal_pocket_transfers,
                bank_id=bank_id,
            )
        return RevolutCSVParser(
            filename,
            account,
            currency,
            account_id,
            exclude_internal_pocket_transfers=exclude_internal_pocket_transfers,
            bank_id=bank_id,
        )


def _to_bool(value: object) -> bool:
    """Coerce a config-file string ("true"/"false"/"1"/"0"/"yes"/"no") to bool."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes", "on")
