# Instructions for agents

## Privacy: never publish real financial data

This repository is public. Its git history, tags, releases and pull requests are
permanent: a later commit does not remove anything, releases are immutable, and
GitHub keeps pull-request refs and edit histories. Treat every push as publishing.

1. **No real statement data in the repository, ever.** Real statements (PDFs,
   CSV exports, extracted or OCR text, OFX output) and anything copied from them
   stay out of fixtures, tests, documentation, code comments, commit messages,
   branch names, issues and pull-request text.
2. **Fixtures are synthetic, written from the layout, not edited from a real
   statement.** Use invented names (`Max Mustermann`), example IBANs
   (`DE89370400440532013000`, or ones full of zeros), card numbers that are
   clearly fake, merchants such as `EXAMPLE SHOP`, and invented dates and
   amounts. Values that merely look plausible still identify a person: account
   and card endings, pocket or sub-account names, family members' names,
   counterparties, employers, insurers, order and reference numbers, trade
   times, and real date-and-amount combinations.
3. **Working with real statements to verify the parser** is allowed only
   outside the repository, in a private temporary directory (mode 700),
   read-only, and only with local tools: never send a real statement or
   anything derived from it to an online service (OCR, PDF or parsing
   services, paste sites). Raw statement content never appears in tool
   output, logs or prompts: print only counts, pass/fail, and layout structure
   with every value masked (digits as `9`; names, merchants and other free
   text as `X`). Delete the directory when done. Never paste real output into
   an issue, a pull request or a commit message.
4. **Check before every commit, push and upload** everything that will be
   published: the staged diff and every commit on the branch (not just the
   final tree), binary files, tags, release assets such as the built sdist
   and wheel, and files attached to issues or pull requests. Search them for
   each real value you have seen, and treat any statement-like file (PDF, CSV,
   OFX) you did not create as a leak even if no known value matches.
5. **If real data has been pushed or uploaded, stop and tell the maintainer
   privately,** without repeating the exposed values in the report. A
   follow-up commit does not fix it: it takes a history rewrite, withdrawing
   affected releases, deleting attachments, and asking GitHub Support to purge
   pull-request refs.
