import hashlib
import re
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

#: Version of the payee/memo format this plugin writes (see README, "Payee,
#: memo and transaction IDs"). The memo also feeds the synthesised transaction
#: ID, so a consumer that recognises re-converted lines by date, amount and
#: memo depends on it staying the same. Any change to how payee or memo are
#: built must bump this number and be noted in the CHANGELOG; a golden test
#: pins the current format.
MEMO_FORMAT_VERSION = 1


def plugin_version() -> str:
    """Installed package version, or ``"unknown"`` when unavailable.

    Logged as the first INFO line of each parser's ``parse()`` so a user
    reading the convert output can confirm which install actually ran,
    without having to drop out and ``pip show ofxstatement-revolut``.
    Useful when multiple checkouts or a mix of pip / pipx / system
    installs are in play.

    Resolved at runtime via ``importlib.metadata`` so editable installs
    pick up whatever the last reinstall pinned. Falls back to
    ``"unknown"`` when the distribution metadata is absent (running
    tests directly out of a source tree without ``pip install -e``).
    """
    try:
        return _pkg_version("ofxstatement-revolut")
    except PackageNotFoundError:
        return "unknown"


# ── Internal pocket-transfer detection ───────────────────────────────────────
#
# Revolut renders transfers between an account and one of its own savings
# pockets ("To EUR Savings", "From EUR Shared Savings", etc.) inside the
# main account section of the PDF. They balance against entries in the
# corresponding "Deposit transactions" section. If a user imports both
# OFX exports into accounting software they double-count, so the parsers
# expose an `exclude_internal_pocket_transfers` toggle that drops them.
#
# Three description shapes are recognised:
#   - "(To|From) <CCY> <pocket name>"        — main statement form
#   - "To pocket <CCY> <name> from <CCY>"    — sub-account-side form
#   - "Pocket Withdrawal"                    — sub-account withdrawal
#
# Matching the 3-letter currency code positively (against ISO 4217 codes
# Revolut actually supports) avoids false positives from real merchants
# whose name happens to be three uppercase letters (e.g. "Example Motors").

_REVOLUT_CURRENCY_CODES = (
    "EUR",
    "USD",
    "GBP",
    "JPY",
    "INR",
    "TRY",
    "CHF",
    "SEK",
    "NOK",
    "DKK",
    "PLN",
    "CZK",
    "HUF",
    "RON",
    "BGN",
    "AUD",
    "CAD",
    "NZD",
    "SGD",
    "HKD",
    "CNY",
    "AED",
    "ZAR",
    "MXN",
    "ILS",
    "THB",
)

_INTERNAL_POCKET_RE = re.compile(
    r"^(?:"
    r"(?:To|From) (?:" + "|".join(_REVOLUT_CURRENCY_CODES) + r")\b"
    r"|To pocket (?:" + "|".join(_REVOLUT_CURRENCY_CODES) + r")\b"
    r"|Pocket Withdrawal\b"
    r")"
)


def is_internal_pocket_transfer(description: str) -> bool:
    """True if *description* looks like a transfer to/from an internal pocket.

    Used by both the PDF and CSV parsers to optionally drop these rows;
    see the module-level comment above for why and the patterns matched.
    """
    return bool(_INTERNAL_POCKET_RE.match(description.strip()))


def sub_account_id(base_id: str, sub_account: str) -> str:
    """A short, stable account ID for a sub-account of the account *base_id*.

    Revolut prints only the main account's IBAN; a deposit or a shared
    owner's account has none of its own. The ID is the base ID's country
    code followed by the first 16 hex digits (upper case) of the SHA-256 of
    ``"<base_id>|<sub-account>"``, where the sub-account is ``deposit`` or
    ``owner:<name>`` (lower-cased): 18 characters, within OFX's 22-character
    ACCTID. It changes if Revolut renames the owner; configure ``account_id``
    to pin an ID.
    """
    digest = hashlib.sha256(f"{base_id}|{sub_account}".encode()).hexdigest()
    return base_id[:2] + digest[:16].upper()


def normalize_bic(bic: str) -> str:
    """The BIC in one spelling: upper case, without the ``XXX`` branch code.

    ``REVOLT21`` and ``REVOLT21XXX`` name the same institution; writing one
    form keeps one account identity, and the 8-character form fits OFX's
    9-character BANKID. A real branch code is kept.
    """
    bic = bic.strip().upper()
    return bic[:8] if len(bic) == 11 and bic.endswith("XXX") else bic


#: OFX limits BANKID to 9 characters.
MAX_BANK_ID_LENGTH = 9


def check_bank_id(bank_id: str, filename: str) -> str:
    """*bank_id* if it fits OFX's BANKID, else a ParseError naming the fix."""
    from ofxstatement.exceptions import ParseError

    if len(bank_id) > MAX_BANK_ID_LENGTH:
        raise ParseError(
            0,
            f"{filename!r}: BANKID {bank_id!r} is longer than OFX's "
            f"{MAX_BANK_ID_LENGTH} characters; set a shorter bank_id in the "
            "plugin configuration.",
        )
    return bank_id
