# Sales Tax Review: overview, rules, known issues

A Streamlit port of a VBA macro with three tools, picked with the segmented control under the page
title: **Transaction Cleanup**, **Vendor Reconciliation**, **Sales Tax Calculator**, and **Texas Tax Rules** (a searchable reference).

## Module map

| File | Owns |
|---|---|
| `app.py` | The page: loads its stylesheet (`shared/styles/pages/sales-tax.css`) and switches between the two tools. |
| `transaction_cleanup.py` | The Transaction Cleanup screen: uploads, sidebar options, trial balance cache controls, Run Cleanup, results, new-vendor classification. |
| `reporting.py` | Calendar-month boundaries, default previous month, explicit invoice-date column selection and Infinium/ISO date parsing. No Streamlit. |
| `cleanup.py` | Transaction Cleanup logic, no Streamlit: `validate_inputs`, GL account building, conflict detectors, `process_transactions`, new-vendor checks, the input fingerprint. Also `input_digests` (which input changed) and `run_status` (what blocks the next step), both display wording only. Also `clean_key_series`, which Vendor Reconciliation shares. |
| `excel_output.py` | Sheet naming and grouping, the formatted cleanup workbook, the updated mapping workbook. |
| `ui.py` | Markup only: page title, progress stepper, numbered upload-card heading, KPI tiles (styles: `shared/styles/pages/sales-tax.css`, `st-*` classes). Reads no file and changes no number. |
| `vendor_reconciliation.py` | Compares two vendor listings by Vendor ID (Added/Removed/Renamed/Unchanged) and builds an updated 6-column mapping file. |
| `tax_calculator.py` | Sales Tax Calculator logic, no Streamlit: Texas 6.25% State rate, 2.00% local cap (8.25% combined), SaaS 80% taxable base, the two permanent preset `Location`s (Standard Texas 8.25% and AFI at 6.75%: State 6.25% + Randall County 0.50%, still 80% taxable for SaaS) plus custom ones, `parse_price` (blank is $0.00), `calculate`, `compare`. `Decimal`; each tax line rounded half-up to the cent. Standalone: reads no upload and feeds no workbook. Tests: `tests/test_tax_calculator.py`. |
| `tax_calculator_ui.py` | The calculator screen: a live price field (no Enter needed), location (AFI preselected), and sale-type inputs, a Copy snip button (clipboard image of the tape), the summary card, the scenario comparison table, and the custom-location form (kept in session state only). Styles: `stc-*` in `sales-tax.css`. |
| `tax_rules.py` | Texas Tax Rules logic, no Streamlit: loads the `taxRules` documents (Atlas when configured, else `mongodb/taxRules.json`), `search` (every query word must match, case-insensitive) and the category / treatment / provision / industry filters, `provision_labels`. Reads no upload and changes no number. Tests: `tests/test_tax_rules.py`. |
| `tax_rules_ui.py` | The Texas Tax Rules screen: search box, filters, one expander per principle with its scenarios, authorities, source links, and a drafted/verified status; also "Add your own rule", which keeps a visitor's rules in their session only (labeled as theirs, removable, exportable to and importable from a JSON file) and never writes to the shared collection. Styles: `tr-*` in `sales-tax.css`. |
| `contractor_guide.py` / `contractor_guide.js` | The click-through "Should we pay Texas sales tax on this contractor bill?" guide on the Texas Tax Rules tab. The Python module holds the decision tree as data (5 outcomes, each pointing at scenario numbers in the rules), validates it, and emits it as JSON plus a no-script outline; the script draws it as buttons with a trail, back/start-over, a ripple and slide animation (off under reduced motion), and remembers the path in `sessionStorage`. Computes nothing. Tests: `tests/test_contractor_guide.py`. |
| `tax_calculator_live.js` | Browser side of the calculator: applies the price a moment after each keystroke and copies the tape picture to the clipboard. Keep it free of `<` (the page sanitizer drops such a script). The numbers are still computed in Python. |
| `tax_tape.py` | Draws the compact PNG/PDF "tape" of one calculator result (Pillow) for attaching to invoices as backup. Draws a `TaxResult` that was already computed; recomputes nothing. |
| `ingestion.py` | File reading with size limits, the on-disk trial balance cache, excluded vendor IDs. No Streamlit. Unreadable uploads get a hint about what the file looks like (CSV, web page, old `.xls` or password-protected, damaged) and the real error is logged. The cache is memoized by path, mtime and size, so an unchanged file is not re-parsed each rerun (callers get a copy); `CacheStatus.duplicate_count` is display only. The exclusion CSV accepts a BOM, trailing delimiters, and header labels containing "vendor" or "exclu" (never a value with a digit). |
| `data/` | `trial_balance_cache.xlsx` (the live cache) plus sample input files. Real company data, gitignored. |

Dependency direction:

- `app` → `transaction_cleanup` → `excel_output` → `cleanup`
- `app` → `vendor_reconciliation` → `cleanup`

`transaction_cleanup` also uses `ingestion`. Nothing imports `app.py`, and `cleanup` imports no
other app module.

## Rules

- **The source file is read by position.** The 11 columns are A = Vendor, C = Transaction ID,
  E = Account #, F = Cost Center, G = Amount, J = Code (constants at the top of `cleanup.py`).
  Invoice date is the exception: use the explicitly named `VDEDT8` column in Infinium
  (normally K, compact MDDYYYY/MMDDYYYY) or `Invoice Date` in the synthetic template
  (B, YYYY-MM-DD). Never interpret the vendor name or fiscal-period column as a date.
- **Calendar reporting scope.** The page selects a month and year (previous calendar month
  by default, Central time). Letter-prefix and excluded-vendor removals retain their
  existing priority; otherwise eligible invoices outside the selected calendar month are
  removed before duplicate selection, with the reason and original row in Removed Transactions.
  A missing/invalid invoice date on an otherwise eligible row blocks processing with its
  source row number. The pure engine's optional `reporting_month` parameter preserves
  legacy behavior when omitted; the page always supplies it. The selected month participates
  in the input fingerprint, so changing the month invalidates the previous download.
- **Credit worksheet.** Negative transactions classified Taxable, Tax Exempt (including
  the sample's Exempt alias), or Needs Review are routed to CREDITS, with `Original Worksheet`
  recording the normalized category-tab name. They remain in All Transactions but not their
  original category tabs. Zero balances and other taxability groups are unchanged. The
  CREDITS tab appears when there are qualifying credits.
- **The mapping file is positional too.** Column 0 = vendor **name** (what transactions match on),
  3 = taxability, 4 = grouping. Keep `vendor_reconciliation.MAPPING_SCHEMA_COLS` in step with
  what `cleanup.py` reads.
- **Header position warnings are warn-only.** `cleanup.header_position_warnings` flags a
  positionally-read column whose expected header word is missing at its position but present in
  another column (for example a mapping with Vendor ID first). It never blocks a run, reorders
  columns, or changes a number; blank or unusual headers are never flagged. The page shows the
  notes with the result.
- **Only the first worksheet is read.** `ingestion.extra_sheet_note` names it, and the ignored
  ones, when an uploaded workbook has several (warn-only; the read itself is unchanged).
- **Two identifier normalizers, one behavior.** `ingestion._normalize_identifier` and
  `cleanup.clean_key` / `clean_key_series` are separate on purpose; a test feeds them the same
  messy values so they cannot drift apart.
- **Blank ≠ conflict.** A blank value on a duplicate row is an incomplete entry. Only two or more
  *different* non-blank values sharing a key are a conflict. `ingestion.py` and `cleanup.py`
  each apply this rule, so change both together.
- **ID vs name normalization.** IDs strip *all* internal whitespace (`clean_key_series`).
  Vendor names only collapse repeated spaces (`clean_name_key_series`), because "ACME CO" and
  "ACMECO" are different names.
- **The download stays disabled** until the dollar control check reconciles to $0.00.
- **GL account padding:** "legacy right-padding" is the default and reproduces the original
  macro. Left padding is the alternative.

## Verifying changes

`py -m pytest apps/sales_tax` runs `tests/test_golden.py` (the sample files, frozen), `tests/test_rules.py`
(each rule on tiny frames, plus the trial balance cache redirected to a scratch folder), and
`tests/test_tax_calculator.py`. Neither touches `data/`. They do not drive the page. For a larger
refactor, also prove nothing changed by running old and new
`process_transactions` + `build_workbook` on the files in `data/`. Do it for both padding
modes, with and without `DEFAULT_EXCLUDED_IDS`, and compare the frames, stats, and every
workbook cell. The September 2026 split was verified this way on 104,446 rows.

## Known issues

- With a database configured (`[database]` secrets), the trial balance cache and the Workspace fiscal calendar live in PostgreSQL per organization (migration 005; `trial_balance_store.py`, `shared/settings_store.py`) and the disk is not used. If the database cannot be reached the page shows an error; it never falls back to a different file. Without one, both stay on the server's disk.
- The trial balance cache is shared by everyone using the app, with no access control. The
  `ingestion.py` docstring describes it as a convenience cache, not a system of record.
- `cleanup.get_controlled_options` (column index) and `vendor_reconciliation.get_controlled_options`
  (column name) share a name but take different arguments.
