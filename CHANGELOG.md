# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.0] - 2026-12-06

### Added
- `period_start` and `period_end` settings (PDF only): the statement
  period, for a summary-only statement, which prints none. With them such
  a statement converts to one without transactions, carrying the account,
  its balances and the period. On a statement with transactions they are
  only checked against its printed period, never used in its place.

### Changed
- Requires ofxstatement 0.9.4 or later, whose writer writes a statement
  without transactions.
- `RevolutNoTransactionsError` is raised only when a summary-only
  statement's period is not configured; its message names the settings.

## [0.6.1] - 2026-12-06

### Changed
- All test fixtures and examples use synthetic values. The code is
  unchanged from 0.6.0, whose release was withdrawn.

## [0.6.0] - 2026-12-05

### Added
- `MEMO_FORMAT_VERSION` (currently 1): the payee/memo format is documented
  in the README, logged with the plugin version, and pinned by golden tests,
  so a change to it is always a deliberate, versioned one.

### Changed
- **Every statement has its own account identity.** `BANKID` is the BIC
  printed on the PDF (or the new `bank_id` setting) instead of the literal
  `Revolut`; for a GBP statement identified by its UK details, the sort
  code. Without a configured `account_id`, the main account is
  identified by its IBAN and every other sub-account (`Deposit`, a shared
  owner) by a short ID derived from it, so sub-accounts no longer share one
  identity. A statement whose identity cannot be established — no IBAN, no
  BIC, or a CSV export without `account_id` and `bank_id` configured — now
  fails the conversion instead of writing an empty `ACCTID`.

### Fixed
- **PDF statement period from the section heading.** `DTSTART`/`DTEND` are
  the period printed in the selected account's section heading instead of
  the first and last transaction date, so a statement whose first payment
  is after the 1st still starts on the 1st and an empty period has dates.
  CSV exports carry no period and keep the transaction dates.
- **Balances when rows are excluded.** When
  `exclude_internal_pocket_transfers` drops rows from the statement, the
  closing balance is the account's balance after its last row (excluded or
  not) and the period ends no earlier than that row; no opening balance is
  set, since the kept lines no longer add up from the one Revolut printed.
- **Summary-only PDF statements** (a period without transactions) are
  recognised: instead of "Could not recognise any transaction table" they
  stop with `RevolutNoTransactionsError` ("no transactions in its period"),
  after their balance summary and account identity are checked.
  ofxstatement writes no statement without transactions, so nothing is
  converted rather than an OFX without the account and its balances.
- **Savings statements** ("Savings Statement") are parsed: Money in/out
  columns are matched by label (their order differs), wrapped dates and
  descriptions are joined, and the interest-rate column is ignored. They
  print no IBAN or BIC, so `account_id` and `bank_id` must be configured.

## [0.5.0] - 2026-05-09

### Added
- **`exclude_internal_pocket_transfers` config option** (default `false`)
  on both the PDF and CSV parsers. When enabled, rows whose Description
  matches `(To|From) <CCY> <pocket name>`, `To pocket <CCY> …`, or
  `Pocket Withdrawal` are dropped before the OFX is written. Useful when
  importing the main-account OFX and the deposit-pocket OFX into the
  same accounting tool — the transfer would otherwise double-count.
- **README "Multi-account exports" section** with a worked example of
  stacking config sections to produce one OFX per account/pocket from a
  single Revolut PDF, and guidance on when to enable the new filter.
- Reusable `is_internal_pocket_transfer(description)` helper in
  `ofxstatement_revolut/__init__.py`. Uses an explicit ISO-4217
  currency-code allowlist so real merchants whose name happens to be
  three uppercase letters (e.g. `To Example Motors …`) are not misidentified
  as pocket transfers.

## [0.4.2] - 2026-05-08

### Developer tooling
- Added `build` and `twine` to `[project.optional-dependencies].dev` so
  contributors can `python -m build --sdist --wheel` and `twine upload`
  without an extra `pip install`.
- Refreshed `Makefile`: typo-free `.PHONY:` declarations (the previous
  file said `PHONY:` without the leading dot, so the directive did
  nothing); added a `ruff` target and a `package` target (`python3 -m
  build --sdist --wheel`); dropped stale references to `bin/pytest`
  and `setup.py` (the latter was deleted in the pyproject.toml
  migration). Mirrors the cleanup the upstream paypal-2 maintainer
  applied to that plugin.

## [0.4.1] - 2026-05-04

### Added
- Both parsers now log the installed plugin version as the first INFO
  line of `parse()`. Lets a user reading the convert output confirm
  which install actually ran, without having to drop out and
  `pip show ofxstatement-revolut`. Resolved at runtime via
  `importlib.metadata.version` with a graceful `"unknown"` fallback.

## [0.4.0] - 2026-05-04

### Changed
- **CSV: fees emitted as separate `FEE` transactions** instead of being
  netted into the parent transaction's amount. Each row with a non-zero
  amount AND a non-zero fee now produces two OFX transactions: the
  parent (amount as recorded by Revolut) plus a `FEE` line with payee
  `Revolut`, memo `Fee for <description>`, and amount `-fee`.
  Downstream tools (GnuCash, HomeBank) can now categorise fees on
  their own. Sum of the two equals the original net delta, so balances
  stay consistent. Pure-fee rows (amount=0 with a non-zero fee — e.g.
  a standalone "Premium plan fee" charge) collapse to a single `FEE`
  line. The parent's transaction ID is hashed against the *net* delta
  for stability across the migration: rows that previously had a fee
  netted into amount keep the same parent ID, so re-imports of past
  statements don't show duplicates.
- **CSV: Description routes to `<NAME>` (payee) instead of `<MEMO>`.**
  Revolut's Description column is the counterparty/merchant, which is
  what OFX `<NAME>` is for. Memo stays unset to avoid duplicating the
  same string in tools that show both fields. Aligns with the
  upstream [mlaitinen/ofxstatement-revolut][m] convention.
- **CSV: Started Date preserved as `<DTUSER>` on every line.** OFX
  consumers now show the user-initiated timestamp alongside the
  bank-completed `<DTPOSTED>`, useful for transactions that take a
  day or more to settle (international transfers, top-ups in
  transit). Falls back gracefully when the column is absent or
  unparseable.

[m]: https://github.com/mlaitinen/ofxstatement-revolut

## [0.3.0] - 2026-05-04

### Changed
- **CSV: multi-currency files without `currency` set now error.**
  Previously the parser silently picked the dominant currency and
  dropped the rest, which masked real activity on accounts that mix
  currencies (rare on Revolut — the typical export is one CSV per
  currency account — but still a data-loss path). Single-currency
  CSVs are unchanged. To export every currency from a mixed file,
  define one config section per currency and rerun the converter once
  per section. Mirrors the same behaviour adopted by
  `ofxstatement-paypal-2 3.3.0`.
- **CSV: configured `currency` now wins over auto-detection.** When
  `currency` is set in config it is honoured as the explicit filter;
  detection only fills in when `currency` is unset. Previously
  detection always overrode the configured value.
- **CSV: warns when the configured `currency` isn't present** in the
  file (instead of silently producing an empty OFX with no signal).
- **Plugin: `currency` no longer defaults to `"EUR"`.** Unset stays
  unset so the parser can distinguish "auto-detect" from "filter to
  EUR". The PDF parser still falls back to `"EUR"` internally if the
  PDF heading doesn't yield a currency, preserving today's PDF
  behaviour.

## [0.2.1] - 2026-04-13

### Fixed
- PDF column-threshold calibration is now robust to sub-point x0 jitter
  between the header row and body rows (e.g. `Description` header at
  x0=124.7600 vs description words at x0=124.7598). The threshold is
  placed at the midpoint between the `Date` and `Description` header
  x0 positions instead of at `Description`'s exact x0. Previously this
  caused whole transactions to be silently dropped — diagnosed on a
  65-page EUR statement whose running balance was off by -1,300.00 due
  to 8 dropped transactions on one page.
- Revolut's `Reverted` sub-table (appended after the main transaction
  table with a different layout and no `Balance` column) is now
  recognised and excluded. Previously its rows were parsed as normal
  transactions, which left the last real row's `end_balance` as `None`
  on statements that had reverted entries (observed on TRY).

### Changed
- Refactored the month-name lookup from a flat 165-entry table into a
  2D `Dict[lang_code, Tuple[12 aliases]]` structure, mirroring the
  layout used by ofxstatement-consorsbank. Build-time assertions verify
  every language row has 12 months and flag cross-language collisions.

## [0.2.0] - 2026-04-12

### Added
- Multi-currency PDF support: USD, GBP, JPY, INR, CHF, TRY and any ISO-coded
  currency are now detected and parsed. Prefix-style (`$100.00`) and
  suffix-style (`100.00 TRY`) amount formats are both handled.
- Multi-currency CSV support: the `Currency` column is auto-detected and
  `statement.currency` is set accordingly. Mixed-currency files keep only the
  dominant currency's rows.
- GBP statements: account ID is derived from Sort Code + Account Number
  (`GB-<sort>-<acct>`) instead of the shared EUR IBAN.
- PDF transaction-type mappings: `SWIFT Transfer to`, `SWIFT Transfer from`.
- Test fixtures for USD, GBP (Sort Code), and TRY (suffix-style) statements,
  plus a test that secondary-currency amounts are filtered.
- "Supported currencies" section in the README.
- Runtime calibration of PDF column x-thresholds from the
  `Date | Description | Money out | Money in | Balance` header row. Thresholds
  now adapt to layout shifts between Revolut PDF versions instead of relying
  on hardcoded point positions; the old constants remain as initial defaults.
- PDF header detection is fuzzy and alias-driven — renaming a column (e.g.
  `Money out` → `Withdrawals`, `Description` → `Details`) no longer produces
  a silent empty statement. New aliases can be added to `_HEADER_ALIASES`.
- PDF transaction dates accept multiple formats (`Jan 15, 2025`, `15 Jan 2025`,
  `2025-01-15`, `15/01/2025`); the section-header date range accepts the same
  set. Protects against future wording changes in Revolut's PDF generator.
- Calibration sanity check: thresholds that come out non-monotonic (e.g. when
  a header word is mislabelled) are rejected and the previous values are kept.
- New `RevolutPDFFormatError`: raised when a PDF has pages but no section
  headers and no table header rows are recognised, instead of silently
  emitting an empty OFX. Points the user at the issue tracker.
- CSV columns are now resolved by name from the header row (with a per-field
  alias list) instead of by hardcoded positional index. Reordered or newly
  inserted columns are tolerated, optional columns (`Fee`, `Balance`,
  `Currency`) can be absent, and missing *required* columns raise
  `RevolutCSVFormatError` instead of silently writing wrong data.
- CSV header lookups are case-insensitive and tolerate a UTF-8 BOM
  (`utf-8-sig`) on the first cell.
- CSV timestamps accept multiple formats (`2025-01-15 10:30:00`,
  `2025-01-15T10:30:00`, `2025-01-15T10:30:00.123456`, `2025-01-15`).
- CSV `State` filter now accepts `COMPLETED`, `COMPLETE`, `SETTLED`, and
  `POSTED` case-insensitively, instead of only the literal `COMPLETED`.
- When a non-empty CSV produces zero statement lines, the warning log now
  lists the distinct products, states, and currencies observed so users can
  tell a wrong account filter from a schema change.
- CSV amount parser is now locale-aware: both `.` (English) and `,`
  (European) decimal separators are accepted, with the other treated as a
  thousands grouping. A localized Revolut export (`-1.234,56`) no longer
  silently fails every row through the Decimal conversion fallback. Applies
  to the `Amount`, `Fee`, and `Balance` columns.
- Multi-language PDF/CSV resilience: column headers, section headers,
  currency heading, date parsing, and fee-word fallback now recognise
  German, French, Spanish, Italian, Portuguese, Dutch, and Polish
  translations in addition to English. Specifically:
  - Transaction-date parser replaces locale-sensitive `strptime("%b")`
    with an explicit month-name lookup covering standard + genitive forms
    (e.g. German `Januar`, French `janvier`, Polish `stycznia`).
  - PDF column-header detection is alias-driven instead of requiring
    literal `Date` / `Balance` at the line boundary, so `Datum … Saldo`
    or `Fecha … Saldo` is recognised.
  - PDF section regex accepts section-type words in every supported
    language (`Konto`, `Compte`, `Cuenta`, …) and range connectors
    (`bis`, `au`, `até`, `hasta`, …); matches are canonicalised back to
    `Account`/`Deposit` via `_canonical_section` so downstream filtering
    stays language-independent.
  - PDF currency detection accepts localized equivalents of "Statement"
    (`Kontoauszug`, `Relevé`, `Extracto`, `Estratto`, `Extrato`,
    `Afschrift`, `Wyciąg`). The whitelist prevents the old loose
    `<CUR> <any-word>` pattern from false-matching lines like
    `CEO JANE` or `BIC TESTDE2XXXX`.
  - Fee-word fallback in `_match_txn_type` triggers on `Gebühr`, `frais`,
    `tarifa`, `comisión`, `tassa`, `taxa`, `opłata`, `vergoeding`, etc.,
    not only the English `fee`.
  - CSV header aliases cover common translations of every field
    (`Betrag`, `Montant`, `Importe`, `Kwota`; `Währung`, `Devise`,
    `Valuta`; …).
  - Transaction-type prefix maps (PDF `PDF_TXN_TYPE_MAP`, CSV
    `CSV_TXN_TYPE_MAP`) remain English-only. Adding language variants
    requires a real non-English Revolut sample to verify wording —
    open an issue if you hit one.

### Fixed
- Currency detection: `_CURRENCY_RE` was missing `re.MULTILINE`, so the
  currency extracted from a PDF's `"<CUR> Statement"` header line never
  matched and every statement silently defaulted to EUR. Non-EUR statements
  therefore lost every transaction to the "no EUR amount" fallback.
- `statement.currency` is now assigned after header extraction, not before,
  so the reported currency matches the detected currency.

## [0.1.0] - 2026-04-11

### Added
- PDF parser using pdfplumber with x-coordinate column classification to
  handle Revolut's positional layout across multi-page statements, detail /
  continuation lines, and sub-account sections.
- CSV parser with fee subtraction and `State = COMPLETED` filtering.
- Account selection: `Current`, `Deposit`, or sub-account owner name
  (PDF only — CSV exports don't contain sub-account data).
- Transaction-type maps for PDF (description prefix) and CSV (`Type` column)
  covering transfers, card payments, interest, fees, currency exchange,
  pockets, ATM withdrawals, top-ups and refunds.
- Stable SHA-256-based transaction IDs so re-importing a statement is
  idempotent in GnuCash.
- Start / end balance extraction from the first and last transaction lines.
- 16 tests using synthetic PDF / CSV fixtures (no real-statement dependency).
- GPLv3 license headers on all source files.

[Unreleased]: https://github.com/Ralphovi/ofxstatement-revolut/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/Ralphovi/ofxstatement-revolut/releases/tag/v0.6.0
[0.2.1]: https://github.com/eduralph/ofxstatement-revolut/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/eduralph/ofxstatement-revolut/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/eduralph/ofxstatement-revolut/releases/tag/v0.1.0
