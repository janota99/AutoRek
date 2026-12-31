"""The Transaction Cleanup screen: uploads, options, the Run Cleanup flow, and the results display."""

from __future__ import annotations


import html
from calendar import month_name
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from shared import database
from shared.identity import current_identity
from shared.messages import friendly_error
from shared import workflow
from shared.sample_data import sample_downloads, sample_uploader

from . import ingestion, ui
from .reporting import invoice_date_column, month_bounds, parse_invoice_dates, previous_reporting_month
from .ingestion import (
    clear_trial_balance_cache,
    extra_sheet_note,
    IngestionError,
    load_trial_balance_cache_snapshot,
    parse_excluded_ids,
    read_excel_upload,
    restore_trial_balance_cache_backup,
    save_trial_balance_cache,
)
from .cleanup import (
    AMOUNT_COL_IDX,
    clean_key_series,
    compute_input_fingerprint,
    DEFAULT_EXCLUDED_IDS,
    detect_mapping_conflicts,
    detect_trial_balance_conflicts,
    get_controlled_options,
    header_position_warnings,
    input_digests,
    MAIN_SHEET_NAME,
    process_transactions,
    run_status,
    validate_inputs,
    validate_new_vendor_classifications,
    VENDOR_COL_IDX,
)
from .excel_output import (
    build_updated_mapping_workbook,
    build_workbook,
    group_output_sheets,
)

# The shared trial balance lives in the organization's database when one is configured, else on disk (see ingestion.py).
ingestion.configure_database(database.config, lambda: current_identity().name or "app")


@st.cache_data(show_spinner=False, max_entries=8)
def _upload_summary(data: bytes, kind: str) -> dict:
    """Facts for the check-your-file strip under an upload. Display only: nothing here feeds the cleanup."""
    try:
        df = read_excel_upload(data)
    except IngestionError as exc:
        return {"error": str(exc)}
    summary = {"rows": len(df), "columns": df.shape[1], "missing": []}
    if kind == "source":
        if df.shape[1] != 11:
            summary["missing"].append(f"11 columns (found {df.shape[1]})")
        if df.shape[1] > AMOUNT_COL_IDX:
            amounts = pd.to_numeric(df.iloc[:, AMOUNT_COL_IDX], errors="coerce")
            bad = int(amounts.isna().sum())
            if bad:
                summary["missing"].append(f"{bad} blank or non-numeric Amount")
            summary["total_cents"] = int((amounts.dropna() * 100).round().sum())
    elif df.shape[1] < 5:
        summary["missing"].append(f"5 columns (found {df.shape[1]})")
    if kind == "source":
        try:
            date_col = invoice_date_column(df)
        except ValueError:
            summary["missing"].append("VDEDT8 (invoice date)")
        else:
            dates = parse_invoice_dates(df[date_col]).dropna()
            if not dates.empty:
                summary["dates"] = f"{dates.min():%b %d, %Y} to {dates.max():%b %d, %Y}"
    return summary


def _render_upload_summary(uploaded, kind: str) -> None:
    summary = _upload_summary(uploaded.getvalue(), kind)
    if "error" in summary:
        st.markdown(
            f"<div class='st-chips'><span class='st-chip st-chip-warn'><b>Could not read</b> "
            f"{html.escape(summary['error'])}</span></div>",
            unsafe_allow_html=True,
        )
        return
    chips = [("File", uploaded.name), ("Rows", f"{summary['rows']:,}"), ("Columns", str(summary["columns"]))]
    if "dates" in summary:
        chips.append(("Dates", summary["dates"]))
    if "total_cents" in summary:
        cents = summary["total_cents"]
        chips.append(("Signed total", f"{'-' if cents < 0 else ''}${abs(cents) / 100:,.2f}"))
    markup = "".join(
        f"<span class='st-chip'><b>{label}</b> {html.escape(value)}</span>" for label, value in chips
    )
    if summary["missing"]:
        markup += (
            "<span class='st-chip st-chip-warn'><b>Missing</b> "
            + html.escape("; ".join(summary["missing"])) + "</span>"
        )
    else:
        markup += "<span class='st-chip st-chip-ok'><b>Required fields</b> &#10003; Found</span>"
    st.markdown(f"<div class='st-chips'>{markup}</div>", unsafe_allow_html=True)


def _drop_zone(number: int, title: str, hint: str, glyph: str, key: str, sample_file: str, kind: str):
    """A numbered, labeled upload card section: icon, title, status pill (Uploaded / Demo data / Missing) and
    what the file should be; once a file is in, a strip of facts to check it against the export it came from."""
    status = st.empty()
    uploaded, is_sample = sample_uploader(
        title, key=key, sample_file=sample_file, types=["xlsx", "xlsm"], show_badge=False,
    )
    if is_sample:
        pill = "<span class='st-pill st-pill-sample'>&#9679; Demo data</span>"
    elif uploaded is not None:
        pill = "<span class='st-pill st-pill-ok'>&#10003; Uploaded</span>"
    else:
        pill = "<span class='st-pill st-pill-missing'>Missing</span>"
    status.markdown(ui.drop_head(number, title, hint, glyph, pill), unsafe_allow_html=True)
    if uploaded is not None:
        _render_upload_summary(uploaded, kind)
    return uploaded


_CLEANUP_STEPS = [
    ("Add files", "Source, mapping, trial balance"),
    ("Run cleanup", "Apply the rules"),
    ("Review", "Check results and new vendors"),
    ("Download", "Needs a $0.00 control"),
]


_SUMMARY_LABELS = {
    "rows_kept": "Rows kept", "letter_rows_deleted": "Removed for a letter-prefixed code",
    "duplicate_rows_deleted": "Removed as duplicates", "excluded_rows_deleted": "Removed for an excluded vendor",
    "outside_month_rows_deleted": "Outside reporting month",
    "outside_month_amount_total": "Outside reporting month (signed amount)",
    "new_vendor_rows": "Rows for new vendors", "original_amount_total": "Original total",
    "retained_amount_total": "Retained total", "removed_amount_total": "Removed total",
    "control_difference": "Control difference",
}
_MONEY_KEYS = ("original_amount_total", "retained_amount_total", "removed_amount_total",
               "outside_month_amount_total", "control_difference")


def _summary(stats: dict, rows_kept: int) -> dict:
    """The figures worth comparing between two runs, copied out of the run's own stats."""
    return {"rows_kept": rows_kept, **{k: stats[k] for k in _SUMMARY_LABELS if k in stats}}


def _draw_status(slot, missing: list, has_result: bool, inputs_current: bool, stats, changed: list) -> None:
    """The step strip, what is blocking the next step, and what changed since the previous run."""
    state = run_status(
        missing, has_result, inputs_current,
        stats["control_difference"] if stats else 0.0, changed, stats["new_vendor_rows"] if stats else 0)
    money = {k: (lambda v: f"${v:,.2f}") for k in _MONEY_KEYS}
    lines = []
    if has_result and inputs_current:
        lines = workflow.changes_since(
            st.session_state.get("tc_prev_summary") or {}, st.session_state.get("tc_summary") or {},
            _SUMMARY_LABELS, money)
    slot.html(
        ui.stepper_html(_CLEANUP_STEPS, state["step"])
        + workflow.status_html(state["blockers"], state["ready"], tone=state["tone"], next_step=state["next_step"])
        + workflow.changes_html(lines, "Since the previous run"))


def render_transaction_cleanup():
    steps_slot = st.empty()  # filled once the page knows what is uploaded and run
    ui.section("Transaction Cleanup", "Clean the source transactions against the vendor mapping and trial balance. "
               "Every removed row is kept on its own sheet.")
    with st.expander("How the cleanup works"):
        st.markdown(
            "Columns are read **by position**, so the source file must keep the original layout: "
            "Vendor = A, Transaction ID = C, Account # = E, Cost Center = F, Amount = G, Code = J.\n\n"
            "1. Rows whose Code starts with a letter are removed.\n"
            "2. Rows for excluded vendor IDs are removed.\n"
            "3. Only invoices dated within the selected calendar month are kept (VDEDT8, or Invoice Date "
            "in the sample template). Missing or invalid dates on otherwise eligible rows must be corrected.\n"
            "4. A repeated in-month Transaction ID is a duplicate: the first eligible row is kept.\n"
            "5. Each kept row gets Taxability and Grouping from the vendor mapping. Vendors not in the "
            "mapping are flagged as new, to classify.\n"
            "6. The GL account is built from Cost Center and Account #, and its Account Name comes from the "
            "cached trial balance.\n"
            "7. Negative Taxable, Tax Exempt and Needs Review transactions are grouped into CREDITS, "
            "with their original worksheet noted. All Transactions is unchanged.\n\n"
            "Original total = retained total + removed total, to the cent."
        )

    left, right = st.columns(2, gap="large")
    with left:
        with st.container(key="st-card-uploads", border=True):
            st.markdown("<div class='st-card-title'>1 &middot; Add your files</div>", unsafe_allow_html=True)
            source_file = _drop_zone(
                1, "Source Transactions", "XLSX with 11 columns (A-K), read by position", "receipt_long",
                "source_file", "sales_tax_source_transactions.xlsx", "source",
            )
            mapping_file = _drop_zone(
                2, "Vendor Mapping", "XLSX vendor mapping: Vendor ID, Taxability, Grouping", "account_tree",
                "mapping_file", "sales_tax_vendor_mapping.xlsx", "mapping",
            )
            tb_slot = st.empty()  # the trial balance is cached; its status tile is drawn after the cache is read

            sample_downloads([
                ("Source Transactions (.xlsx)", "sales_tax_source_transactions.xlsx"),
                ("Vendor Mapping (.xlsx)", "sales_tax_vendor_mapping.xlsx"),
                ("Trial Balance (.xlsx or .xlsm)", "sales_tax_trial_balance.xlsx"),
            ], key="st_cleanup")
            st.caption(
                "The sample trial balance is a download only, because the real one is cached on "
                "disk and shared. Sample GL accounts will show no Account Name unless you load it."
            )

        with st.container(key="st-card-options", border=True):
            st.markdown("<div class='st-card-title'>Process options</div>", unsafe_allow_html=True)
            default_month = previous_reporting_month(datetime.now(ZoneInfo("America/Chicago")).date())
            month_col, year_col = st.columns(2)
            reporting_month_number = month_col.selectbox(
                "Reporting month", list(range(1, 13)), index=default_month.month - 1,
                format_func=lambda month: month_name[month], key="tc_reporting_month")
            reporting_year = year_col.number_input(
                "Reporting year", min_value=1900, max_value=2099, value=default_month.year,
                step=1, key="tc_reporting_year")
            reporting_month = date(int(reporting_year), int(reporting_month_number), 1)
            start, end = month_bounds(reporting_month)
            st.caption(f"Invoice date (VDEDT8): {start:%m/%d/%Y} through "
                       f"{end - timedelta(days=1):%m/%d/%Y}, inclusive. Sample data: July 2026.")
            excluded_text = st.text_area(
                "Excluded Vendor IDs (comma or newline separated)",
                value="\n".join(DEFAULT_EXCLUDED_IDS),
                height=100,
            )
            exclusion_file = st.file_uploader(
                "Or upload a CSV of Vendor IDs to exclude",
                type=["csv"],
                help="One vendor ID per row, no header row. Added on top of the list above.",
            )
            excluded_ids, exclusion_error = parse_excluded_ids(excluded_text, exclusion_file)
            if exclusion_error:
                st.error(exclusion_error)

            legacy_pad = st.checkbox(
                "Use legacy right-padding for GL account segments",
                value=True,
                help="Uncheck to use conventional leading-zero padding instead.",
            )
            pad_side = "right" if legacy_pad else "left"

    # Load and validate the cache exactly once during this rerun. The status
    # and DataFrame describe the same byte snapshot, so clicking Run Cleanup
    # does not parse the workbook a second time.
    cached_tb_df, cached_tb_status = load_trial_balance_cache_snapshot()

    with st.sidebar:
        st.subheader("Trial Balance File")
        st.caption(
            "Looks up the Account Name for each transaction's GL account. "
            "Cached on disk - you only need to upload this when it changes."
        )

        if cached_tb_status.valid:
            st.markdown(
                "<div class='st-status-badge'><span class='st-dot'></span>"
                f"<div><b>{cached_tb_status.row_count:,} GL Accounts Cached</b>"
                f"<small>Updated {cached_tb_status.modified_at:%b %d, %Y %I:%M %p}</small></div></div>",
                unsafe_allow_html=True,
            )
            if cached_tb_status.incomplete_count:
                st.caption(
                    f"{cached_tb_status.incomplete_count} GL account(s) in this file "
                    "have no Account Name yet."
                )
            if cached_tb_status.duplicate_count:
                st.caption(
                    f"{cached_tb_status.duplicate_count} GL account(s) are listed on "
                    "more than one row (no conflicting names)."
                )
            with st.expander("Replace or clear cached file"):
                replacement = st.file_uploader(
                    "Upload a new Trial Balance (.xlsx or .xlsm)",
                    type=["xlsx", "xlsm"],
                    key="tb_replace",
                    help="Replaces the cached trial balance used for GL account lookups.",
                )
                if replacement is not None:
                    try:
                        save_trial_balance_cache(replacement.getvalue())
                    except IngestionError as exc:
                        st.error(str(exc))
                    else:
                        st.success("Cache updated.")
                        st.rerun()

                col_clear, col_restore = st.columns(2)
                if col_clear.button("Clear cached Trial Balance"):
                    try:
                        clear_trial_balance_cache()
                    except IngestionError as exc:
                        st.error(str(exc))
                    else:
                        st.rerun()
                if col_restore.button("Restore previous version"):
                    try:
                        restore_trial_balance_cache_backup()
                    except IngestionError as exc:
                        st.error(str(exc))
                    else:
                        st.success("Restored the previous cached version.")
                        st.rerun()
        elif cached_tb_status.exists:
            # A cache file is present but failed validation - surfacing the
            # specific reason here matters: without it, this would look
            # identical to "nothing has ever been uploaded", which is a
            # different (and less alarming) situation than "the cached
            # file is broken and GL matching is currently unavailable".
            st.error(f"Cached Trial Balance is invalid: {cached_tb_status.error}")
            replacement = st.file_uploader(
                "Upload a replacement Trial Balance (.xlsx or .xlsm)",
                type=["xlsx", "xlsm"],
                key="tb_initial",
                help="The company trial balance export, used to match each GL account to an Account Name.",
            )
            if replacement is not None:
                try:
                    save_trial_balance_cache(replacement.getvalue())
                except IngestionError as exc:
                    st.error(str(exc))
                else:
                    st.success("Trial Balance cached for future runs.")
                    st.rerun()
        else:
            st.warning("No Trial Balance file cached yet.")
            initial_upload = st.file_uploader(
                "Upload Trial Balance (.xlsx or .xlsm)",
                type=["xlsx", "xlsm"],
                key="tb_initial",
                help="The company trial balance export, used to match each GL account to an Account Name.",
            )
            if initial_upload is not None:
                try:
                    save_trial_balance_cache(initial_upload.getvalue())
                except IngestionError as exc:
                    st.error(str(exc))
                else:
                    st.success("Trial Balance cached for future runs.")
                    st.rerun()

    if cached_tb_status.valid:
        tb_pill = f"<span class='st-pill st-pill-ok'>&#10003; {cached_tb_status.row_count:,} accounts cached</span>"
    else:
        tb_pill = "<span class='st-pill st-pill-missing'>Missing</span>"
    tb_slot.markdown(
        ui.drop_head(3, "Trial Balance", "Cached on disk and managed in the sidebar; upload it once, when it changes",
                     "table_chart", tb_pill),
        unsafe_allow_html=True,
    )

    ready = bool(source_file and mapping_file and cached_tb_status.valid)
    missing = []
    if not source_file:
        missing.append("Source Transactions")
    if not mapping_file:
        missing.append("Vendor Mapping")
    if not cached_tb_status.valid:
        missing.append("Trial Balance (upload once in the sidebar)")
    with left:
        run_clicked = st.button(
            "Run Cleanup", type="primary", disabled=not ready,
            icon=":material/play_arrow:", key="st-run-cleanup", width="stretch",
        )
        if not ready:
            st.caption("Still needed: " + ", ".join(missing))

    source_bytes = source_file.getvalue() if source_file else None
    mapping_bytes = mapping_file.getvalue() if mapping_file else None
    has_result = st.session_state.get("tc_result") is not None
    prior = has_result and st.session_state.get("tc_fingerprint") == compute_input_fingerprint(
        source_bytes, mapping_bytes, cached_tb_status.fingerprint, excluded_ids, pad_side,
        reporting_month=reporting_month)
    digests = input_digests(source_bytes, mapping_bytes, cached_tb_status.fingerprint, excluded_ids, pad_side,
        reporting_month=reporting_month)
    changed = [] if prior or not has_result else workflow.changed_inputs(st.session_state.get("tc_digests", {}), digests)
    _draw_status(steps_slot, missing, has_result, prior, st.session_state.get("tc_stats") if has_result else None, changed)

    with right:
        st.markdown("<div class='st-card-title'>Output &amp; Preview</div>", unsafe_allow_html=True)
        right_card = st.container(key="st-card-output", border=True)

    with right_card:
        if run_clicked:
            try:
                df_source = read_excel_upload(source_file)
                df_mapping = read_excel_upload(mapping_file)
                # Warn-only: kept so the notes show with the result, never gates the run.
                st.session_state["tc_header_warnings"] = header_position_warnings(df_source, df_mapping) + [
                    note for note in (
                        extra_sheet_note(source_file, label="Source Transactions"),
                        extra_sheet_note(mapping_file, label="Vendor Mapping"),
                    ) if note
                ]
                validation_errors = validate_inputs(df_source, df_mapping, cached_tb_df)
                # Conflicting master-data duplicates (a vendor ID mapped to two
                # different Taxability/Grouping combos, or a GL account tied to
                # two different Account Names) must block processing - silently
                # keeping whichever row happens to come last would make the
                # result depend on worksheet row order, not on a real decision.
                validation_errors += detect_mapping_conflicts(df_mapping)
                validation_errors += detect_trial_balance_conflicts(cached_tb_df)
                if validation_errors:
                    for note in st.session_state["tc_header_warnings"]:
                        st.warning(note)
                    st.error(
                        "Please fix the following before running cleanup:\n\n"
                        + "\n".join(f"- {e}" for e in validation_errors)
                    )
                else:
                    result_df, new_vendor_flags, stats, removed_df = process_transactions(
                        df_source, df_mapping, cached_tb_df, excluded_ids, pad_side,
                        reporting_month=reporting_month,
                    )
                    # What the page showed before this run, kept so the new one can say what moved.
                    st.session_state["tc_prev_summary"] = st.session_state.get("tc_summary")
                    st.session_state["tc_summary"] = _summary(stats, len(result_df))
                    st.session_state["tc_digests"] = digests
                    st.session_state["tc_result"] = result_df
                    st.session_state["tc_flags"] = new_vendor_flags
                    st.session_state["tc_stats"] = stats
                    st.session_state["tc_removed"] = removed_df
                    st.session_state["tc_fingerprint"] = compute_input_fingerprint(
                        source_file.getvalue(), mapping_file.getvalue(),
                        cached_tb_status.fingerprint, excluded_ids, pad_side,
                        reporting_month=reporting_month,
                    )
                    # Clear any updated-mapping-file download left over from a
                    # previous run - its vendor classifications belonged to a
                    # different result set and shouldn't still be offered here.
                    st.session_state.pop("tc_updated_mapping_buf", None)
                    st.session_state.pop("tc_updated_mapping_count", None)
                    _draw_status(steps_slot, [], True, True, stats, [])

                    # Fires once, right when the run that found them completes - not
                    # on every later rerun of the script (e.g. from touching an
                    # unrelated widget), which is what would happen if this lived in
                    # the persistent display block below alongside a static banner.
                    if stats["new_vendor_rows"] > 0:
                        st.toast(
                            f"{stats['new_vendor_rows']} transaction row(s) belong to "
                            "vendors not found in the mapping file.",
                            icon="⚠️",
                        )
            except ValueError as e:
                friendly_error(
                    "Cleanup couldn't run",
                    f"{e}\n\nCheck the files against the sample templates, then run it again. Nothing was changed.",
                )

        if "tc_result" in st.session_state:
            # Stale-result protection: if any input has changed since this run
            # completed (different file, different exclusions, different
            # padding option, or a replaced/cleared trial balance), the
            # fingerprint won't match, and the old results are hidden entirely
            # rather than left on screen looking current.
            current_fingerprint = compute_input_fingerprint(
                source_file.getvalue() if source_file else None,
                mapping_file.getvalue() if mapping_file else None,
                cached_tb_status.fingerprint, excluded_ids, pad_side,
                reporting_month=reporting_month,
            )
            if current_fingerprint != st.session_state.get("tc_fingerprint"):
                st.warning("Inputs have changed. Run Cleanup again before downloading.")
                return

            for note in st.session_state.get("tc_header_warnings", []):
                st.warning(note)

            result_df = st.session_state["tc_result"]
            new_vendor_flags = st.session_state["tc_flags"]
            stats = st.session_state["tc_stats"]
            removed_df = st.session_state["tc_removed"]

            control_ok = stats["control_difference"] == 0
            amount_col_name = result_df.columns[AMOUNT_COL_IDX]
            vendor_col_name = result_df.columns[VENDOR_COL_IDX]

            # One row per DISTINCT new vendor (grouped on the same normalized key used for matching, not
            # exact text), not one row per transaction - several transactions can share the same unmapped
            # vendor, and this also collapses near-duplicates that differ only by casing/spacing into a
            # single row to classify.
            new_vendor_names = pd.Series([], dtype=object)
            if stats["new_vendor_rows"] > 0:
                new_vendor_subset = result_df.loc[new_vendor_flags, [vendor_col_name]].copy()
                new_vendor_subset["_key"] = clean_key_series(new_vendor_subset[vendor_col_name])
                new_vendor_names = (
                    new_vendor_subset.drop_duplicates(subset="_key", keep="first")[vendor_col_name]
                    .sort_values()
                    .reset_index(drop=True)
                )

            # The headline: one figure and one sentence. The full counts are one click away.
            if not control_ok:
                st.html(workflow.headline_html(
                    f"${stats['control_difference']:,.2f}", "control difference",
                    "Original Total does not equal Retained + Removed, which points to a problem in the cleanup "
                    "itself. Do not use this run's output; the download stays disabled.", "bad"))
            elif len(new_vendor_names):
                st.html(workflow.headline_html(
                    f"{len(new_vendor_names):,}", "vendor(s) need a decision",
                    f"They are not in your mapping ({stats['new_vendor_rows']:,} transaction row(s)). Classify them "
                    f"below. {len(result_df):,} rows kept; the dollar control check passed ($0.00 difference).",
                    "warn"))
            else:
                st.html(workflow.headline_html(
                    f"{len(result_df):,}", "rows kept",
                    "Every vendor was found in your mapping and the dollar control check passed ($0.00 "
                    "difference). The workbook is ready to download.", "good"))

            # Dollar control totals prove Original = Retained + Removed, not just row counts. A non-zero
            # control difference would mean the reconciliation itself is broken (a real bug), so the
            # expander opens by itself in that case.
            if result_df.empty:
                st.warning("No transactions remain in the selected reporting month. Check the dates and exclusions.")
            with st.expander("Row counts and dollar control", expanded=not control_ok):
                st.caption(f"Outside {reporting_month:%B %Y}: "
                           f"{stats['outside_month_rows_deleted']:,} row(s), "
                           f"${stats['outside_month_amount_total']:,.2f} signed total. "
                           "These rows are recorded on Removed Transactions.")
                st.markdown(ui.kpi_row([
                    ("Removed - Prefixes", f"{stats['letter_rows_deleted']:,}", "remove"),
                    ("Removed - Duplicates", f"{stats['duplicate_rows_deleted']:,}", "remove"),
                    ("Removed - Excluded", f"{stats['excluded_rows_deleted']:,}", "remove"),
                    ("Rows Kept", f"{len(result_df):,}", "keep"),
                ]) + ui.kpi_row([
                    ("Vendors Matched", f"{stats['matched_vendor_rows']:,}", "good"),
                    ("GL Accounts Matched", f"{stats['matched_gl_rows']:,}", "good"),
                    ("New Vendors", f"{stats['new_vendor_rows']:,}", "warn"),
                ]) + ui.kpi_row([
                    ("Original Total", f"${stats['original_amount_total']:,.2f}", "keep"),
                    ("Retained Total", f"${stats['retained_amount_total']:,.2f}", "keep"),
                    ("Removed Total", f"${stats['removed_amount_total']:,.2f}", "keep"),
                    ("Control Difference", f"${stats['control_difference']:,.2f}", "good" if control_ok else "bad"),
                ]), unsafe_allow_html=True)

            if stats["new_vendor_rows"] > 0:
                st.subheader(f"Classify {len(new_vendor_names):,} new vendor(s)")
                st.caption("Assign Taxability and Grouping, then download an updated mapping file to use next run.")

                new_vendor_df = pd.DataFrame({
                    "Vendor": new_vendor_names,
                    "Taxability": "",
                    "Grouping": "",
                })

                # Reads the mapping file once for this section: used to derive
                # controlled dropdown options below, and again as the guardrail
                # / collision check just before building. A fresh read each
                # section-render keeps this in sync if the user swaps the
                # uploaded mapping file without re-running cleanup.
                df_mapping_for_editor = read_excel_upload(mapping_file) if mapping_file is not None else pd.DataFrame()

                tax_options = get_controlled_options(df_mapping_for_editor, 3)
                group_options = get_controlled_options(df_mapping_for_editor, 4)

                # Dropdowns restricted to the mapping file's own existing values
                # where any exist - prevents variations like "Taxable" /
                # "TAXABLE" / "Tax" from being entered as different values. If
                # the mapping file has no established values yet (e.g. it's
                # brand new), there's nothing to constrain against, so this
                # falls back to free text.
                tax_col_config = (
                    st.column_config.SelectboxColumn("Taxability", options=tax_options, required=True)
                    if tax_options else st.column_config.TextColumn("Taxability")
                )
                group_col_config = (
                    st.column_config.SelectboxColumn("Grouping", options=group_options, required=True)
                    if group_options else st.column_config.TextColumn("Grouping")
                )

                edited_new_vendors = st.data_editor(
                    new_vendor_df,
                    width="stretch",
                    hide_index=True,
                    num_rows="fixed",
                    key="new_vendor_editor",
                    column_config={
                        "Vendor": st.column_config.TextColumn("Vendor", disabled=True),
                        "Taxability": tax_col_config,
                        "Grouping": group_col_config,
                    },
                )

                if st.button("Build Updated Mapping File", type="primary", key="build_updated_mapping"):
                    if mapping_file is None:
                        st.error("Re-upload the Vendor Mapping file to build an updated mapping workbook.")
                    else:
                        guardrail_errors = validate_new_vendor_classifications(
                            edited_new_vendors, df_mapping_for_editor
                        )
                        if guardrail_errors:
                            st.error(
                                "Please fix the following before building the mapping file:\n\n"
                                + "\n".join(f"- {e}" for e in guardrail_errors)
                            )
                        else:
                            mapping_buf = build_updated_mapping_workbook(df_mapping_for_editor, edited_new_vendors)
                            # Stored as raw bytes (not the BytesIO object) so the
                            # download button below stays available across any
                            # later rerun (e.g. editing an unrelated widget),
                            # instead of only appearing for the single run where
                            # the button was clicked.
                            st.session_state["tc_updated_mapping_buf"] = mapping_buf.getvalue()
                            st.session_state["tc_updated_mapping_count"] = len(edited_new_vendors)

                if "tc_updated_mapping_buf" in st.session_state:
                    st.caption(f"{st.session_state['tc_updated_mapping_count']} new vendor(s) added.")
                    st.download_button(
                        "Download Updated Mapping File",
                        data=st.session_state["tc_updated_mapping_buf"],
                        file_name="Vendor_Mapping_Updated.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        key="dl_updated_mapping",
                    )

            with st.expander("Preview output sheets", expanded=False):
                st.caption(
                    "Showing the first 10 rows of each output sheet - the downloaded "
                    "workbook contains the full data."
                )

                # Same New Vendor indicator used before, but only on the All
                # Transactions tab - it's a UI-only aid (never written to the
                # workbook), so the other tabs, which are plain slices of the
                # actual output sheets, don't carry it.
                display_df = result_df.copy()
                display_df.insert(0, "New Vendor", new_vendor_flags.map({True: "New", False: ""}))

                base_col_config = {
                    amount_col_name: st.column_config.NumberColumn("Amount", format="$%.2f"),
                    vendor_col_name: st.column_config.TextColumn(width="medium"),
                }
                all_transactions_col_config = {
                    **base_col_config,
                    "New Vendor": st.column_config.TextColumn(
                        "New Vendor", width="small",
                        help="Vendor not found in the mapping file",
                    ),
                }

                # Same grouping the workbook itself uses, so each tab here lines up
                # one-to-one with a sheet in the download.
                preview_sheets = {MAIN_SHEET_NAME: (display_df, all_transactions_col_config)}
                for label, sub_df in group_output_sheets(result_df, new_vendor_flags).items():
                    preview_sheets[label] = (sub_df, base_col_config)
                if removed_df is not None and len(removed_df) > 0:
                    preview_sheets["Removed Transactions"] = (removed_df, base_col_config)

                tabs = st.tabs(list(preview_sheets.keys()))
                for tab, (label, (sheet_df, sheet_col_config)) in zip(tabs, preview_sheets.items()):
                    with tab:
                        st.caption(f"{min(10, len(sheet_df)):,} of {len(sheet_df):,} row(s) shown")
                        st.dataframe(
                            sheet_df.head(10),
                            width="stretch",
                            column_config=sheet_col_config,
                            hide_index=True,
                        )

            buf, sheet_count = build_workbook(result_df, new_vendor_flags, removed_df)
            st.download_button(
                "Download Cleaned Workbook",
                data=buf,
                file_name=f"Cleaned_Transactions_{reporting_month:%Y-%m}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                disabled=not control_ok,
            )
            if not control_ok:
                st.caption("Download disabled: the dollar control check above must reconcile to $0.00 first.")
            st.caption(f"Workbook contains {sheet_count + 1} sheet(s): {MAIN_SHEET_NAME} plus {sheet_count} grouped sheet(s).")
        else:
            st.markdown(
                "<div class='st-empty'><div class='st-empty-icon'>&#128196;</div>"
                "<b>Upload files to preview cleaned transactions</b>"
                "<span>Cleaned transactions, the summary and the download appear here after Run Cleanup.</span></div>",
                unsafe_allow_html=True,
            )
